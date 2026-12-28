#pragma once

#include <algorithm>
#include <array>
#include <atomic>
#include <chrono>
#include <condition_variable>
#include <cstdint>
#include <list>
#include <mutex>
#include <string>
#include <unordered_map>
#include <utility>
#include <vector>

/// Per-key-slot concurrency gate + per-key-slot failure states.
///
/// Thread-safe, all state in memory: a single proxy serves one database (the
/// request-log spool holds an exclusive lock, see store/durable_spool.cpp),
/// and a restart simply re-learns every state from the upstream.
///
/// Concurrency is tracked PER KEY SLOT (one upstream credential per slot) and
/// counted for every slot, including `max_concurrency <= 0` (unlimited): the
/// cost ledger reads in_flight() so concurrent requests can see the
/// allocations already in progress instead of piling onto the same key.
///
/// Failure states are PER KEY SLOT, stay distinct by kind, and act as soft
/// deprioritization hints (never hard local refusals): healthy keys are always
/// tried first, while degraded keys remain available to the fallback pass when
/// no healthy candidate can serve the request (including single-key routes).
///   - subscription quota cooldown: an explicit quota-exhaustion 429 on a
///     plan key (or terminal billing/quota text on any key) demotes it until
///     the trusted window reset (5h fallback when no reset is known); a real
///     2xx completion, a fresh usage reset observation, or a 2xx probe lifts
///     it early.
///   - rate limit: an ordinary 429 demotes the key for the upstream's
///     Retry-After (60s default); a later success clears it.
///   - auth error: 401/403 demotes the key for 15 minutes; a later success
///     clears it.
///   - provider fault: 5xx/timeouts demote the key for 30 seconds; a later
///     success clears it.
/// Ordinary request-level failures (400-class) never create state.
///
/// `kSubscriptionLapsed` is not gate state: AttemptExecutor::acquire() returns
/// it from the usage snapshot before consulting the gate so healthy siblings
/// take traffic first, while the fallback pass still tries it when no healthy
/// candidate exists.  The gate itself never produces it.
///
/// Slots are never reclaimed solely because they are old: a healthy long
/// stream must keep its reservation. Every successful acquire has a matching
/// release in the request paths, and client disconnect handling releases it.
class AccountGate {
public:
    enum class KeyAcquireResult {
        kAcquired,
        kConcurrencyFull,
        kSubscriptionCooldown,
        kRateLimited,
        kAuthError,
        kProviderFault,
        /// Fresh usage evidence says the upstream refused this key's
        /// subscription.  Produced by AttemptExecutor, not by the gate; the
        /// key is deferred behind healthy candidates and only tried in the
        /// fallback pass when no healthy candidate can serve the request.
        kSubscriptionLapsed,
    };

    /// Outcome of a recovery-driven cooldown clear.  Only kCleared means the
    /// cooldown the recovery evidence observed was lifted; the other results
    /// let the caller log a dropped clear instead of losing it silently.
    enum class CooldownClearResult {
        kCleared,
        /// The slot is no longer cooling (expired, or already cleared).
        kNotCooling,
        /// A newer cooldown replaced the observed one between the recovery
        /// observation and this call: the evidence does not cover it, so it
        /// stays in force.
        kSuperseded,
    };

    static constexpr auto PLAN_COOLDOWN = std::chrono::hours(5);
    static constexpr auto RATE_LIMIT_AVOID = std::chrono::seconds(60);
    static constexpr auto AUTH_ERROR_AVOID = std::chrono::minutes(15);
    static constexpr auto PROVIDER_FAULT_AVOID = std::chrono::seconds(30);
    static constexpr int DEFAULT_CONCURRENCY_WAIT_MS = 2000;

    /// Evidence recorded when a quota cooldown is marked: which window's reset
    /// drove the deadline and that stamp at marking time.  The usage watch
    /// lifts the cooldown early only when the window has since begun a new
    /// cycle — a report that merely reads below 100% again (integer rounding)
    /// is not reset evidence.
    struct CooldownEvidence {
        std::string window;               // "5h" / "week" / "month" / ""
        std::int64_t resets_at = 0;       // wall epoch of that window's reset
        std::int64_t marked_wall = 0;     // wall epoch when the cooldown was set
    };

    /// Atomically verify the slot's failure states and acquire a concurrency
    /// slot.  Request-level upstream failures never affect this result.
    KeyAcquireResult try_acquire_eligible(int key_slot_id, int max_per_key) {
        auto &state = shard(key_slot_id);
        std::lock_guard<std::mutex> lock(state.mutex);
        const auto now = std::chrono::steady_clock::now();
        if (in_cooldown_locked(state, key_slot_id, now))
            return KeyAcquireResult::kSubscriptionCooldown;
        if (const auto *avoid = avoid_locked(state, key_slot_id, now)) {
            switch (avoid->kind) {
                case AvoidKind::kRateLimit: return KeyAcquireResult::kRateLimited;
                case AvoidKind::kAuthError: return KeyAcquireResult::kAuthError;
                case AvoidKind::kProviderFault:
                    return KeyAcquireResult::kProviderFault;
            }
        }
        auto it = state.count.find(key_slot_id);
        const int current = it == state.count.end() ? 0 : it->second;
        if (max_per_key > 0 && current >= max_per_key)
            return KeyAcquireResult::kConcurrencyFull;
        if (it == state.count.end())
            state.count.emplace(key_slot_id, 1);
        else
            ++it->second;
        return KeyAcquireResult::kAcquired;
    }

    /// Acquire a concurrency slot regardless of advisory failure/cooldown
    /// states.  Used by the fallback pass when no healthy candidate served the
    /// request: local max_concurrency remains enforced, while cached failure
    /// history never refuses a downstream request on its own.
    KeyAcquireResult try_acquire_any(int key_slot_id, int max_per_key) {
        auto &state = shard(key_slot_id);
        std::lock_guard<std::mutex> lock(state.mutex);
        auto it = state.count.find(key_slot_id);
        const int current = it == state.count.end() ? 0 : it->second;
        if (max_per_key > 0 && current >= max_per_key)
            return KeyAcquireResult::kConcurrencyFull;
        if (it == state.count.end())
            state.count.emplace(key_slot_id, 1);
        else
            ++it->second;
        return KeyAcquireResult::kAcquired;
    }

    /// Free one concurrency slot (must be balanced with a successful
    /// acquire). Safe to call for untracked keys.  When no request is waiting
    /// on a full slot, takes only the shard lock with zero extra contention;
    /// otherwise hands the freed slot directly to the oldest FIFO waiter.
    void release(int key_slot_id) {
        if (active_waiters_.load(std::memory_order_seq_cst) == 0) {
            {
                auto &state = shard(key_slot_id);
                std::lock_guard<std::mutex> lock(state.mutex);
                auto it = state.count.find(key_slot_id);
                if (it != state.count.end() && it->second > 0) {
                    if (--it->second == 0) state.count.erase(it);
                }
            }
            if (active_waiters_.load(std::memory_order_seq_cst) == 0) return;
            try_grant_waiter_for_slot(key_slot_id);
            return;
        }
        std::lock_guard<std::mutex> wlock(wait_mutex_);
        auto &state = shard(key_slot_id);
        std::lock_guard<std::mutex> slock(state.mutex);
        auto it = state.count.find(key_slot_id);
        if (it == state.count.end() || it->second <= 0) return;
        const int after_release = it->second - 1;
        for (auto wit = waiters_.begin(); wit != waiters_.end(); ++wit) {
            SlotWaiter *waiter = *wit;
            if (!waiter_wants_slot(*waiter, key_slot_id, after_release))
                continue;
            // Atomic handoff: keep `it->second` unchanged so in_flight never
            // exceeds max_per_key and no newcomer can steal the freed slot.
            erase_waiter_locked(wit);
            waiter->granted_slot = key_slot_id;
            waiter->granted = true;
            waiter->cv.notify_one();
            return;
        }
        if (--it->second == 0) state.count.erase(it);
    }

    /// Bounded FIFO grace wait when every candidate key is at max_concurrency.
    /// Absorbs millisecond-level disconnect/release races without holding
    /// requests indefinitely: enforces a per-key queue cap and polls `canceled`
    /// so disconnected clients leave immediately.  Returns the acquired
    /// key_slot_id (ownership transferred to caller) or -1 on timeout/cap/cancel.
    template <typename Canceled>
    int wait_and_acquire_any(const std::vector<std::pair<int, int>> &targets,
                             std::chrono::milliseconds max_wait,
                             Canceled &&canceled) {
        if (targets.empty() || max_wait.count() <= 0) return -1;
        const auto deadline = std::chrono::steady_clock::now() + max_wait;
        std::unique_lock<std::mutex> wlock(wait_mutex_);
        if (canceled()) return -1;

        active_waiters_.fetch_add(1, std::memory_order_seq_cst);
        struct ActiveGuard {
            std::atomic<std::size_t> *counter;
            ~ActiveGuard() {
                counter->fetch_sub(1, std::memory_order_seq_cst);
            }
        } active_guard{&active_waiters_};

        // Re-check every target after publishing active_waiters_: a concurrent
        // release() either happened before this lock (we claim the slot now)
        // or will observe active_waiters_ > 0 and grant it to us below.
        std::vector<std::pair<int, int>> admitted;
        admitted.reserve(targets.size());
        for (const auto &[slot, limit] : targets) {
            auto &state = shard(slot);
            std::lock_guard<std::mutex> slock(state.mutex);
            auto it = state.count.find(slot);
            const int current = it == state.count.end() ? 0 : it->second;
            if (limit <= 0 || current < limit) {
                if (it == state.count.end())
                    state.count.emplace(slot, 1);
                else
                    ++it->second;
                return slot;
            }
            const auto qit = queued_per_slot_.find(slot);
            const std::size_t queued =
                qit == queued_per_slot_.end() ? 0 : qit->second;
            if (queued < max_waiters_for_limit(limit))
                admitted.emplace_back(slot, limit);
        }
        if (admitted.empty()) return -1;

        SlotWaiter waiter;
        waiter.targets = std::move(admitted);
        waiters_.push_back(&waiter);
        auto it = std::prev(waiters_.end());
        for (const auto &[slot, _] : waiter.targets) ++queued_per_slot_[slot];

        struct QueueGuard {
            AccountGate *gate;
            std::list<SlotWaiter *>::iterator entry;
            SlotWaiter *waiter;
            ~QueueGuard() {
                if (!waiter->granted) gate->erase_waiter_locked(entry);
            }
        } queue_guard{this, it, &waiter};

        constexpr auto kCancelSlice = std::chrono::milliseconds(50);
        while (!waiter.granted) {
            if (canceled()) return -1;
            const auto now = std::chrono::steady_clock::now();
            if (now >= deadline) return -1;
            waiter.cv.wait_until(wlock, std::min(deadline, now + kCancelSlice));
        }
        return waiter.granted_slot;
    }

    /// Outstanding allocations for one slot — the "already assigned but not
    /// finished" count the routing ledger weighs when ordering candidates.
    int in_flight(int key_slot_id) const {
        auto &state = shard(key_slot_id);
        std::lock_guard<std::mutex> lock(state.mutex);
        auto it = state.count.find(key_slot_id);
        return it == state.count.end() ? 0 : it->second;
    }

    /// Mark a plan key slot as provider-quota-exhausted.  Callers must only
    /// invoke this after observing the explicit upstream quota error envelope
    /// and must pass the trusted recovery time when one is known (the reset
    /// of the exhausted window; PLAN_COOLDOWN is the fallback).  Per-key:
    /// sibling keys of the same account stay usable.
    void mark_subscription_cooldown(int key_slot_id,
                                    std::chrono::seconds duration,
                                    CooldownEvidence evidence) {
        auto &state = shard(key_slot_id);
        std::lock_guard<std::mutex> lock(state.mutex);
        state.cooldown_until[key_slot_id] =
            std::chrono::steady_clock::now() + duration;
        state.cooldown_evidence[key_slot_id] = std::move(evidence);
    }

    void mark_rate_limited(int key_slot_id, std::chrono::seconds avoid) {
        mark_avoid(key_slot_id, AvoidKind::kRateLimit, avoid);
    }
    void mark_auth_error(int key_slot_id) {
        mark_avoid(key_slot_id, AvoidKind::kAuthError, AUTH_ERROR_AVOID);
    }
    void mark_provider_fault(int key_slot_id) {
        mark_avoid(key_slot_id, AvoidKind::kProviderFault, PROVIDER_FAULT_AVOID);
    }

    /// A completed successful call is upstream ground truth and clears every
    /// short-lived avoid and quota cooldown recorded on this slot.
    void note_success(int key_slot_id) {
        auto &state = shard(key_slot_id);
        std::lock_guard<std::mutex> lock(state.mutex);
        state.avoid.erase(key_slot_id);
        state.cooldown_until.erase(key_slot_id);
        state.cooldown_evidence.erase(key_slot_id);
    }

    /// Remaining seconds of an active quota cooldown (0 = none), used to order
    /// cooling candidates by soonest recovery during the fallback pass.
    int cooldown_remaining_seconds(int key_slot_id) const {
        auto &state = shard(key_slot_id);
        std::lock_guard<std::mutex> lock(state.mutex);
        const auto now = std::chrono::steady_clock::now();
        auto it = state.cooldown_until.find(key_slot_id);
        if (it == state.cooldown_until.end() || now >= it->second) return 0;
        const auto remaining_ms = std::chrono::duration_cast<
            std::chrono::milliseconds>(it->second - now).count();
        return static_cast<int>(std::max<std::int64_t>(
            1, (remaining_ms + 999) / 1000));
    }

    /// Remaining seconds of any active short-lived avoid (0 = none), used to
    /// order degraded candidates by soonest recovery during the fallback pass.
    int avoid_remaining_seconds(int key_slot_id) const {
        auto &state = shard(key_slot_id);
        std::lock_guard<std::mutex> lock(state.mutex);
        const auto now = std::chrono::steady_clock::now();
        auto it = state.avoid.find(key_slot_id);
        if (it == state.avoid.end() || now >= it->second.until) return 0;
        return remaining_seconds_locked(it->second, now);
    }

    /// Slots currently inside the quota cooldown window (probe candidates).
    /// Expired entries are erased lazily here.
    std::vector<int> cooling_keys(std::chrono::steady_clock::time_point now) {
        std::vector<int> out;
        for (auto &state : shards_) {
            std::lock_guard<std::mutex> lock(state.mutex);
            for (auto it = state.cooldown_until.begin();
                 it != state.cooldown_until.end();) {
                if (now < it->second) {
                    out.push_back(it->first);
                    ++it;
                } else {
                    state.cooldown_evidence.erase(it->first);
                    it = state.cooldown_until.erase(it);
                }
            }
        }
        return out;
    }

    /// Evidence recorded when the slot's active quota cooldown was marked;
    /// false when the slot is not cooling.
    bool cooldown_evidence(int key_slot_id, CooldownEvidence *out) const {
        auto &state = shard(key_slot_id);
        std::lock_guard<std::mutex> lock(state.mutex);
        auto it = state.cooldown_evidence.find(key_slot_id);
        if (it == state.cooldown_evidence.end()) return false;
        *out = it->second;
        return true;
    }

    /// Clear the quota cooldown the recovery evidence observed.
    ///
    /// `observation_wall` is the wall epoch at which the recovery evidence was
    /// gathered (`CooldownEvidence::marked_wall` of the observed cooldown, the
    /// usage snapshot's `observed_at`, or a probe's start time).  A cooldown
    /// marked after that instant was created by a failure the evidence never
    /// saw, so lifting it would let the key hit the same 429 again for free:
    /// the call reports kSuperseded and leaves it in force.
    CooldownClearResult clear_cooldown_if_current(int key_slot_id,
                                                  std::int64_t observation_wall) {
        auto &state = shard(key_slot_id);
        std::lock_guard<std::mutex> lock(state.mutex);
        auto cooling = state.cooldown_until.find(key_slot_id);
        if (cooling == state.cooldown_until.end()) return CooldownClearResult::kNotCooling;
        auto evidence = state.cooldown_evidence.find(key_slot_id);
        if (evidence != state.cooldown_evidence.end() &&
            evidence->second.marked_wall > observation_wall)
            return CooldownClearResult::kSuperseded;
        state.cooldown_until.erase(cooling);
        state.cooldown_evidence.erase(key_slot_id);
        return CooldownClearResult::kCleared;
    }

private:
    enum class AvoidKind { kRateLimit, kAuthError, kProviderFault };

    struct Avoid {
        AvoidKind kind = AvoidKind::kRateLimit;
        std::chrono::steady_clock::time_point until;
    };

    struct Shard {
        std::mutex mutex;
        std::unordered_map<int, int> count;
        std::unordered_map<int, std::chrono::steady_clock::time_point>
            cooldown_until;
        std::unordered_map<int, CooldownEvidence> cooldown_evidence;
        std::unordered_map<int, Avoid> avoid;
    };

    struct SlotWaiter {
        std::condition_variable cv;
        std::vector<std::pair<int, int>> targets;
        int granted_slot = -1;
        bool granted = false;
    };

    static std::size_t max_waiters_for_limit(int max_per_key) noexcept {
        return std::max<std::size_t>(
            4, static_cast<std::size_t>(std::max(1, max_per_key)) * 2);
    }

    static bool waiter_wants_slot(const SlotWaiter &waiter, int key_slot_id,
                                  int current_count) noexcept {
        for (const auto &[slot, limit] : waiter.targets) {
            if (slot == key_slot_id && (limit <= 0 || current_count < limit))
                return true;
        }
        return false;
    }

    void erase_waiter_locked(std::list<SlotWaiter *>::iterator it) {
        SlotWaiter *waiter = *it;
        for (const auto &[slot, _] : waiter->targets) {
            auto qit = queued_per_slot_.find(slot);
            if (qit != queued_per_slot_.end() && qit->second > 0) {
                if (--qit->second == 0) queued_per_slot_.erase(qit);
            }
        }
        waiters_.erase(it);
    }

    void try_grant_waiter_for_slot(int key_slot_id) {
        std::lock_guard<std::mutex> wlock(wait_mutex_);
        auto &state = shard(key_slot_id);
        std::lock_guard<std::mutex> slock(state.mutex);
        auto it = state.count.find(key_slot_id);
        const int current = it == state.count.end() ? 0 : it->second;
        for (auto wit = waiters_.begin(); wit != waiters_.end(); ++wit) {
            SlotWaiter *waiter = *wit;
            if (!waiter_wants_slot(*waiter, key_slot_id, current)) continue;
            if (it == state.count.end())
                state.count.emplace(key_slot_id, 1);
            else
                ++it->second;
            erase_waiter_locked(wit);
            waiter->granted_slot = key_slot_id;
            waiter->granted = true;
            waiter->cv.notify_one();
            return;
        }
    }

    static constexpr std::size_t kShardCount = 32;

    std::mutex wait_mutex_;
    std::list<SlotWaiter *> waiters_;
    std::unordered_map<int, std::size_t> queued_per_slot_;
    std::atomic<std::size_t> active_waiters_{0};

    Shard &shard(int key_slot_id) const noexcept {
        const auto value = static_cast<std::uint32_t>(key_slot_id);
        return shards_[value % kShardCount];
    }

    void mark_avoid(int key_slot_id, AvoidKind kind,
                    std::chrono::seconds duration) {
        auto &state = shard(key_slot_id);
        std::lock_guard<std::mutex> lock(state.mutex);
        state.avoid[key_slot_id] = Avoid{
            kind, std::chrono::steady_clock::now() + duration};
    }

    /// Whole seconds until `avoid.until`, rounded up so a live avoid never
    /// reports 0 before it actually expires.
    static int remaining_seconds_locked(
        const Avoid &avoid, std::chrono::steady_clock::time_point now) {
        const auto remaining_ms = std::chrono::duration_cast<
            std::chrono::milliseconds>(avoid.until - now).count();
        return static_cast<int>(std::max<std::int64_t>(
            1, (remaining_ms + 999) / 1000));
    }

    static bool in_cooldown_locked(
        Shard &state, int key_slot_id,
        std::chrono::steady_clock::time_point now) {
        auto it = state.cooldown_until.find(key_slot_id);
        if (it != state.cooldown_until.end()) {
            if (now < it->second) return true;
            state.cooldown_until.erase(it);  // expired — lazily cleaned up
            state.cooldown_evidence.erase(key_slot_id);
        }
        return false;
    }

    static const Avoid *avoid_locked(Shard &state, int key_slot_id,
                                     std::chrono::steady_clock::time_point now) {
        auto it = state.avoid.find(key_slot_id);
        if (it == state.avoid.end()) return nullptr;
        if (now < it->second.until) return &it->second;
        state.avoid.erase(it);  // expired — lazily cleaned up
        return nullptr;
    }

    mutable std::array<Shard, kShardCount> shards_;
};

/// RAII companion for one acquired key slot: every path that acquires a slot
/// either completes normally (which releases) or passes through this guard,
/// so an exception inside an attempt callback can never strand the slot —
/// and the in-flight count the ledger reads stays honest.
class GateLease {
public:
    GateLease(AccountGate &gate, int key_slot_id) noexcept
        : gate_(&gate), key_slot_id_(key_slot_id) {}
    GateLease(const GateLease &) = delete;
    GateLease &operator=(const GateLease &) = delete;
    ~GateLease() { release(); }
    void release() {
        if (!gate_) return;
        gate_->release(key_slot_id_);
        gate_ = nullptr;
    }
    /// Disarm after another owner released the slot (e.g. complete()).
    void disarm() noexcept { gate_ = nullptr; }
private:
    AccountGate *gate_;
    int key_slot_id_;
};
