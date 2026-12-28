#include "attempt_executor.h"

#include "error_render.h"
#include "logging.h"
#include "upstream_error_body.h"

#include <algorithm>
#include <chrono>
#include <cstdint>
#include <cstdlib>
#include <thread>
#include <unordered_set>

namespace {
// Same-key retry for the opaque model-only 400.  One second is enough for the
// gateway to route to a different replica, and short enough that the blocked
// worker thread stays cheap.
constexpr std::int64_t kOpaqueModel400BackoffMs = 1000;

int resolve_concurrency_wait_ms(int requested) {
    if (requested >= 0) return requested;
    const char *env = std::getenv("TB_CONCURRENCY_WAIT_MS");
    if (env != nullptr && env[0] != '\0') {
        char *end = nullptr;
        const long parsed = std::strtol(env, &end, 10);
        if (end != env && parsed >= 0)
            return static_cast<int>(std::clamp<long>(parsed, 0, 30000));
    }
    return AccountGate::DEFAULT_CONCURRENCY_WAIT_MS;
}

std::int64_t remaining_budget_ms(
    std::chrono::steady_clock::time_point deadline) {
    return std::chrono::duration_cast<std::chrono::milliseconds>(
               deadline - std::chrono::steady_clock::now()).count();
}

// Persisted attempt reason (04-C-19②): the classification text plus the
// upstream's own words, so request_attempts.error is not one fixed string per
// status.  The excerpt is bounded here and again by the journal writer.
std::string attempt_error_text(const UpstreamClient::ForwardResult &result) {
    if (result.success || result.body.empty()) return result.error;
    const std::string excerpt = upstream_text_excerpt(result.body);
    if (excerpt.empty()) return result.error;
    if (result.error.empty()) return excerpt;
    return result.error + ": " + excerpt;
}

struct DeferredCandidate {
    std::size_t candidate_index = 0;
    AccountGate::KeyAcquireResult reason =
        AccountGate::KeyAcquireResult::kProviderFault;
    int remaining_seconds = 0;
    bool skip_reported = false;
    bool attempted = false;
};

int deferred_severity(AccountGate::KeyAcquireResult reason) noexcept {
    switch (reason) {
        case AccountGate::KeyAcquireResult::kProviderFault: return 0;
        case AccountGate::KeyAcquireResult::kRateLimited: return 1;
        case AccountGate::KeyAcquireResult::kAuthError: return 2;
        case AccountGate::KeyAcquireResult::kSubscriptionCooldown: return 3;
        case AccountGate::KeyAcquireResult::kSubscriptionLapsed: return 4;
        case AccountGate::KeyAcquireResult::kAcquired:
        case AccountGate::KeyAcquireResult::kConcurrencyFull:
            return 5;
    }
    return 5;
}

Database::AttemptInfo to_attempt(const UpstreamCandidate &candidate,
                                 const UpstreamClient::ForwardResult &result) {
    Database::AttemptInfo out;
    out.account_id = candidate.account().id;
    out.upstream_id = candidate.account().upstream_id;
    out.upstream_key_id = candidate.key_slot_id;
    out.status_code = result.status_code;
    out.duration_ms = result.duration_ms;
    out.ttft_ms = result.ttft_ms;
    out.is_timeout = result.is_timeout;
    out.error = attempt_error_text(result);
    out.dns_ms = result.dns_ms;
    out.connect_ms = result.connect_ms;
    out.tls_ms = result.tls_ms;
    out.lease_wait_ms = result.lease_wait_ms;
    out.first_byte_ms = result.first_byte_ms;
    out.connection_reused = result.connection_reused;
    return out;
}
}  // namespace

AccountGate::KeyAcquireResult AttemptExecutor::acquire(
    const UpstreamCandidate &candidate) const {
    // A fresh "subscription inactive" verdict demotes the key behind healthy
    // siblings during Pass 1; Pass 2 still tries it when no healthy candidate
    // can serve the request so the upstream stays authoritative.
    if (candidate_subscription_lapsed(candidate, wall_now_epoch()))
        return AccountGate::KeyAcquireResult::kSubscriptionLapsed;
    return gate_.try_acquire_eligible(candidate.key_slot_id,
                                      candidate.account().max_concurrency);
}

void AttemptExecutor::complete(
    const UpstreamCandidate &candidate,
    const UpstreamClient::ForwardResult &result) const {
    const int slot = candidate.key_slot_id;
    const std::int64_t now = wall_now_epoch();
    if (result.success) {
        // A completed call is upstream ground truth and clears every failure
        // and cooldown state on this slot.
        gate_.note_success(slot);
    } else if (result.status_code == 429 &&
               (result.usage_limit_terminal ||
                (result.usage_limit &&
                 candidate.account().extended_usage_limit_cooldown))) {
        // Explicit quota exhaustion: either the usage-limit envelope a plan
        // account opted into, or terminal billing/quota text that holds for
        // every account kind (04-C-18: Google's monthly spending cap,
        // insufficient_quota, "exceeded your current quota").  Prefer the
        // trusted window reset over the fixed fallback and record the
        // evidence; the ordinary 60s rate-limit cycle would just burn one
        // upstream call per minute until the quota is restored by hand.
        const auto plan = quota_cooldown_plan(candidate, result.limit_window,
                                              now);
        const auto cooldown = std::chrono::seconds(
            std::max<std::int64_t>(1, plan.until_wall - now));
        gate_.mark_subscription_cooldown(
            slot, cooldown,
            AccountGate::CooldownEvidence{plan.window, plan.evidence_resets_at,
                                          now});
        // Never silent: the terminal classification and the hold it produced
        // are logged, so an operator can see why a key stopped serving.
        TB_LOG_WARN(
            "[Quota] terminal quota 429 held: key_slot=%d account=%d "
            "classification=%s cooldown_s=%lld window=%s resets_at=%lld\n",
            slot, candidate.account().id,
            result.usage_limit_terminal ? "billing_quota_text"
                                        : "usage_limit_envelope",
            static_cast<long long>(cooldown.count()), plan.window.c_str(),
            static_cast<long long>(plan.evidence_resets_at));
    } else if (result.status_code == 429) {
        // An ordinary 429 is rate limiting, not a subscription quota: a short
        // avoid honoring the upstream's Retry-After, never the retained
        // cooldown.
        const int seconds = result.retry_after_seconds > 0
            ? std::min(result.retry_after_seconds, 86400)
            : static_cast<int>(std::chrono::duration_cast<std::chrono::seconds>(
                                   AccountGate::RATE_LIMIT_AVOID)
                                   .count());
        gate_.mark_rate_limited(slot, std::chrono::seconds(seconds));
    } else if (result.status_code == 401 || result.status_code == 403) {
        gate_.mark_auth_error(slot);
    } else if ((result.status_code >= 500 || result.is_timeout) &&
               result.failure_kind != UpstreamFailureKind::RequestConversion) {
        // Provider faults (5xx, transport timeouts) get a short avoid that a
        // later success clears; local conversion failures never blame the
        // key.
        gate_.mark_provider_fault(slot);
    }
    gate_.release(slot);
}

bool AttemptExecutor::should_retry(
    const UpstreamClient::ForwardResult &result, bool downstream_gone,
    bool has_next) noexcept {
    return has_next && !downstream_gone &&
           candidate_failure_retryable(result.status_code);
}

AttemptOutcome AttemptExecutor::execute(const ExecutionRequest &request) const {
    std::uint64_t inflight_id = 0;
    Forward forward = request.forward;
    if (request.inflight_start) {
        // Start the live-request entry on the first attempt actually
        // forwarded, then finish it after the loop.  Handlers no longer own an
        // inflight_id + scope guard; streaming passes empty hooks and keeps its
        // own bookkeeping.
        const Forward base = request.forward;
        forward = [&, base](const AttemptRequest &attempt) {
            if (inflight_id == 0)
                inflight_id = request.inflight_start(attempt.candidate.upstream_model());
            return base(attempt);
        };
    }
    AttemptOutcome outcome = run(*request.candidates, request.order,
                                 request.deadline, request.budget_seconds,
                                 forward, request.disconnected,
                                 request.attempt_failed,
                                 request.candidate_skipped,
                                 request.concurrency_wait_ms,
                                 request.client_gone);
    if (inflight_id != 0 && request.inflight_end)
        request.inflight_end(inflight_id);
    return outcome;
}

AttemptOutcome AttemptExecutor::run(
    const std::vector<UpstreamCandidate> &candidates,
    const std::vector<std::size_t> &order,
    std::chrono::steady_clock::time_point deadline, int budget_seconds,
    const Forward &forward, const Disconnected &disconnected,
    const AttemptFailed &attempt_failed,
    const CandidateSkipped &candidate_skipped,
    int concurrency_wait_ms,
    const std::function<bool()> &client_gone) const {
    AttemptOutcome outcome;
    bool saw_concurrency_full = false;
    bool stop_loop = false;
    std::vector<DeferredCandidate> deferred;
    deferred.reserve(order.size());
    std::vector<std::size_t> capacity_candidates;
    capacity_candidates.reserve(order.size());
    bool capacity_skips_reported = false;

    auto flush_capacity_skips = [&]() {
        if (capacity_skips_reported || !candidate_skipped) return;
        capacity_skips_reported = true;
        for (const std::size_t idx : capacity_candidates) {
            candidate_skipped(candidates[idx],
                              AccountGate::KeyAcquireResult::kConcurrencyFull);
        }
    };

    auto flush_deferred_skips = [&](bool skip_attempted) {
        if (!candidate_skipped) return;
        for (auto &entry : deferred) {
            if (entry.skip_reported) continue;
            if (skip_attempted && entry.attempted) continue;
            entry.skip_reported = true;
            candidate_skipped(candidates[entry.candidate_index], entry.reason);
        }
    };

    // Execute one acquired slot (owned by GateLease until complete() releases
    // it).  Returns true when the caller may try another candidate.
    auto run_acquired = [&](const UpstreamCandidate &candidate,
                            std::size_t index, bool has_next) -> bool {
        GateLease lease(gate_, candidate.key_slot_id);

        const auto now = std::chrono::steady_clock::now();
        const auto remaining = std::chrono::duration_cast<
            std::chrono::milliseconds>(deadline - now).count();
        if (remaining <= 0) {
            lease.disarm();
            gate_.release(candidate.key_slot_id);
            outcome.result.status_code = 504;
            outcome.result.is_timeout = true;
            outcome.result.failure_kind = UpstreamFailureKind::Timeout;
            outcome.result.timeout_secs = budget_seconds;
            outcome.result.error = "request retry budget exhausted";
            outcome.budget_exhausted = true;
            if (attempt_failed)
                attempt_failed(
                    AttemptRequest{candidate, index, remaining}, outcome.result,
                    outcome.attempts.size() + 1, false);
            return false;
        }

        outcome.result = forward(AttemptRequest{candidate, index, remaining});
        outcome.last_attempted = &candidate;
        outcome.attempts.push_back(to_attempt(candidate, outcome.result));

        bool same_key_retried = false;
        std::size_t logged_attempts = 0;
        std::int64_t terminal_remaining = remaining;

        // The opaque model-only 400 gets one retry on the SAME key.  The gate
        // lease stays armed and complete() is deferred to the terminal
        // result: a 400 records no gate state, so holding the slot is
        // lossless and guarantees the retry cannot switch keys (a key switch
        // would lose the prompt cache).
        if (!disconnected(outcome.result) &&
            is_opaque_model_400(outcome.result) &&
            remaining_budget_ms(deadline) > kOpaqueModel400BackoffMs) {
            std::this_thread::sleep_for(
                std::chrono::milliseconds(kOpaqueModel400BackoffMs));
            if (remaining_budget_ms(deadline) > 0 &&
                !disconnected(outcome.result)) {
                if (attempt_failed) {
                    attempt_failed(
                        AttemptRequest{candidate, index, remaining},
                        outcome.result, outcome.attempts.size(),
                        /*retrying=*/true);
                    logged_attempts = outcome.attempts.size();
                }
                terminal_remaining = remaining_budget_ms(deadline);
                outcome.result = forward(
                    AttemptRequest{candidate, index, terminal_remaining});
                outcome.last_attempted = &candidate;
                outcome.attempts.push_back(
                    to_attempt(candidate, outcome.result));
                same_key_retried = true;
            }
        }

        const bool downstream_gone = disconnected(outcome.result);
        outcome.successful = outcome.result.success &&
            outcome.result.status_code >= 200 &&
            outcome.result.status_code < 300;
        complete(candidate, outcome.result);
        lease.disarm();

        // A same-key retry is terminal: even a retryable status on the second
        // attempt must not fall through to another key.
        const bool retry = !same_key_retried &&
            should_retry(outcome.result, downstream_gone, has_next);
        if (!outcome.successful && attempt_failed &&
            outcome.attempts.size() > logged_attempts)
            attempt_failed(AttemptRequest{candidate, index,
                                          terminal_remaining},
                           outcome.result, outcome.attempts.size(), retry);
        if (retry) return true;
        outcome.used = &candidate;
        return false;
    };

    // Pass 1: try healthy candidates first in candidate_order().  Candidates
    // carrying advisory failure/cooldown/lapsed states are deferred rather
    // than rejected so multi-key routes steer around them while single-key or
    // all-degraded routes still reach the upstream in Pass 2.
    for (std::size_t position = 0; position < order.size(); ++position) {
        const std::size_t index = order[position];
        if (index >= candidates.size()) continue;
        const auto &candidate = candidates[index];
        const auto acquire_result = acquire(candidate);
        if (acquire_result == AccountGate::KeyAcquireResult::kConcurrencyFull) {
            saw_concurrency_full = true;
            capacity_candidates.push_back(index);
            continue;
        }
        if (acquire_result != AccountGate::KeyAcquireResult::kAcquired) {
            const int wait =
                acquire_result ==
                        AccountGate::KeyAcquireResult::kSubscriptionCooldown
                    ? gate_.cooldown_remaining_seconds(candidate.key_slot_id)
                : acquire_result ==
                        AccountGate::KeyAcquireResult::kSubscriptionLapsed
                    ? 0
                    : gate_.avoid_remaining_seconds(candidate.key_slot_id);
            deferred.push_back(DeferredCandidate{index, acquire_result, wait});
            continue;
        }
        // A healthy candidate is taking precedence over earlier deferred or
        // full keys: report those bypassed keys now.
        flush_capacity_skips();
        flush_deferred_skips(/*skip_attempted=*/false);
        const bool has_next = (position + 1 < order.size()) || !deferred.empty();
        if (!run_acquired(candidate, index, has_next)) {
            stop_loop = true;
            break;
        }
    }

    // Pass 2: fallback over deferred candidates when Pass 1 did not finish the
    // request.  Least severe (transient faults) and soonest-recovering keys
    // lead; local max_concurrency remains enforced.
    if (!stop_loop && !deferred.empty()) {
        std::stable_sort(
            deferred.begin(), deferred.end(),
            [](const DeferredCandidate &a, const DeferredCandidate &b) {
                const int sa = deferred_severity(a.reason);
                const int sb = deferred_severity(b.reason);
                if (sa != sb) return sa < sb;
                return a.remaining_seconds < b.remaining_seconds;
            });
        for (std::size_t pos = 0; pos < deferred.size(); ++pos) {
            auto &entry = deferred[pos];
            const auto &candidate = candidates[entry.candidate_index];
            const auto acquire_result = gate_.try_acquire_any(
                candidate.key_slot_id, candidate.account().max_concurrency);
            if (acquire_result != AccountGate::KeyAcquireResult::kAcquired) {
                if (acquire_result ==
                    AccountGate::KeyAcquireResult::kConcurrencyFull) {
                    saw_concurrency_full = true;
                    capacity_candidates.push_back(entry.candidate_index);
                } else if (candidate_skipped) {
                    candidate_skipped(candidate, acquire_result);
                }
                continue;
            }
            flush_capacity_skips();
            entry.attempted = true;
            const bool has_next = pos + 1 < deferred.size();
            if (!run_acquired(candidate, entry.candidate_index, has_next)) {
                stop_loop = true;
                break;
            }
        }
    }

    // Pass 3 (short bounded FIFO grace wait): only reached when every candidate
    // was blocked by local max_concurrency and zero attempts were made.
    // Absorbs millisecond-level disconnect/release races (e.g. client closed a
    // prior stream and immediately sent the next turn) without holding the
    // request indefinitely.
    const int wait_ms = resolve_concurrency_wait_ms(concurrency_wait_ms);
    if (!stop_loop && outcome.attempts.empty() && !outcome.budget_exhausted &&
        !capacity_candidates.empty() && wait_ms > 0) {
        std::vector<std::pair<int, int>> targets;
        targets.reserve(capacity_candidates.size());
        std::unordered_set<int> seen_slots;
        for (const std::size_t idx : capacity_candidates) {
            const auto &c = candidates[idx];
            if (seen_slots.insert(c.key_slot_id).second)
                targets.emplace_back(c.key_slot_id,
                                     c.account().max_concurrency);
        }
        const auto wait_started = std::chrono::steady_clock::now();
        const int granted_slot = gate_.wait_and_acquire_any(
            targets, std::chrono::milliseconds(wait_ms),
            [&] { return client_gone && client_gone(); });
        if (granted_slot >= 0) {
            // Do not let the brief slot-grace wait eat into the upstream
            // attempt's own first-byte/total timeout budget.
            deadline += std::chrono::steady_clock::now() - wait_started;
            for (const std::size_t idx : capacity_candidates) {
                if (candidates[idx].key_slot_id == granted_slot) {
                    for (auto &entry : deferred) {
                        if (entry.candidate_index == idx) entry.attempted = true;
                    }
                    run_acquired(candidates[idx], idx, /*has_next=*/false);
                    break;
                }
            }
        } else if (client_gone && client_gone()) {
            outcome.result.client_disconnected = true;
            outcome.result.status_code = 499;
            outcome.result.error = "Client disconnected";
        }
    }

    if (outcome.attempts.empty() && !outcome.result.client_disconnected) {
        flush_capacity_skips();
    }
    flush_deferred_skips(/*skip_attempted=*/true);

    if (outcome.attempts.empty() && !outcome.budget_exhausted &&
        !outcome.result.client_disconnected) {
        outcome.no_candidate_reason = saw_concurrency_full
            ? NoCandidateReason::kLocalCapacity
            : NoCandidateReason::kNone;
    }
    return outcome;
}
