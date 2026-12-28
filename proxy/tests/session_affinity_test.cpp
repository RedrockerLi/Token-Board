#include "proxy_server.h"

#include <atomic>
#include <cassert>
#include <chrono>
#include <cstdint>
#include <iostream>
#include <thread>
#include <utility>
#include <vector>

namespace {

routing::UsageWindow win(const char *name, int percent, std::int64_t resets,
                         routing::WindowState state =
                             routing::WindowState::kStarted) {
    routing::UsageWindow window;
    window.name = name;
    window.percent = percent;
    window.resets_at = resets;
    window.state = state;
    return window;
}

std::shared_ptr<const routing::CredentialUsage> usage_of(
    std::int64_t observed,
    std::initializer_list<routing::UsageWindow> windows) {
    auto usage = std::make_shared<routing::CredentialUsage>();
    usage->observed_at = observed;
    usage->windows.assign(windows.begin(), windows.end());
    return std::shared_ptr<const routing::CredentialUsage>(usage);
}

std::vector<size_t> order_of(const std::vector<UpstreamCandidate> &cands,
                             std::int64_t now,
                             std::optional<size_t> bound = std::nullopt,
                             size_t rr = 0, const KeyCostLedger *ledger = nullptr,
                             const AccountGate *gate = nullptr) {
    return candidate_order(cands, bound, rr, now, ledger, gate);
}

}  // namespace

int main() {
    const std::int64_t now = wall_now_epoch();
    const std::int64_t hour = 3600;
    const std::int64_t day = 24 * hour;

    // ── SessionAffinity: a binding store, nothing else ────────────────
    SessionAffinity affinity;
    const std::string scope_a = "local-key-1:openai_responses";
    const std::string scope_b = "local-key-2:openai_responses";
    const std::vector<int> slots{101, 202, 303};

    // No binding, empty session: no preference either way.
    assert(!affinity.bound_index(scope_a, "session-a", slots).has_value());
    assert(!affinity.bound_index(scope_a, "", slots).has_value());

    // A successful key becomes the session's bound key.
    affinity.bind(scope_a, "session-a", 202);
    assert(affinity.bound_index(scope_a, "session-a", slots) == 1);
    affinity.bind(scope_a, "response_abc", 202);
    assert(affinity.bound_index(scope_a, "response_abc", slots) == 1);

    // Bindings cannot cross local credentials / route scope boundaries.
    affinity.bind(scope_b, "session-a", 303);
    assert(affinity.bound_index(scope_a, "session-a", slots) == 1);
    assert(affinity.bound_index(scope_b, "session-a", slots) == 2);
    assert(!affinity.bound_index("other-scope", "session-a", slots).has_value());

    // A bound key outside this request's candidate set yields no preference.
    assert(!affinity.bound_index(scope_a, "session-a",
                                 std::vector<int>{404}).has_value());

    // ── Candidate ordering ────────────────────────────────────────────
    const auto fresh = [&](std::initializer_list<routing::UsageWindow> windows) {
        return usage_of(now, windows);
    };

    // Monthly pressure decides: with the same reset time, the key with more
    // remaining quota leads — a single percentage point is enough, because
    // the comparison is exact.
    std::vector<UpstreamCandidate> month(2);
    month[0].key_slot_id = 10;
    month[0].usage_ref = fresh({win("month", 20, now + 30 * day)});
    month[1].key_slot_id = 11;
    month[1].usage_ref = fresh({win("month", 21, now + 30 * day)});
    assert((order_of(month, now) == std::vector<size_t>{0, 1}));
    month[0].usage_ref = fresh({win("month", 21, now + 30 * day)});
    month[1].usage_ref = fresh({win("month", 20, now + 30 * day)});
    assert((order_of(month, now) == std::vector<size_t>{1, 0}));

    // Shorter time to reset raises pressure at equal quota.
    std::vector<UpstreamCandidate> urgency(2);
    urgency[0].key_slot_id = 10;
    urgency[0].usage_ref = fresh({win("month", 50, now + 50 * hour)});
    urgency[1].key_slot_id = 11;
    urgency[1].usage_ref = fresh({win("month", 50, now + 5 * hour)});
    assert((order_of(urgency, now) == std::vector<size_t>{1, 0}));

    // Exactly proportional pressures tie; the next stage (cumulative cost)
    // decides.  A: 50% left in 50s; B: 100% left in 100s — same burn rate.
    KeyCostLedger ledger;
    ledger.refresh({
        {10, 2.0, 1000, 0, 1},  // slot 10 already spent 2.0
        {11, 1.0, 1000, 0, 1},  // slot 11 spent 1.0
    });
    std::vector<UpstreamCandidate> proportional(2);
    proportional[0].key_slot_id = 10;
    proportional[0].usage_ref = fresh({win("month", 50, now + 50)});
    proportional[1].key_slot_id = 11;
    proportional[1].usage_ref = fresh({win("month", 0, now + 100)});
    assert((order_of(proportional, now, std::nullopt, 0, &ledger) ==
            std::vector<size_t>{1, 0}));

    // Windows are compared in the fixed order month, then week, then 5h:
    // only when the month stage cannot decide does the weekly window speak.
    std::vector<UpstreamCandidate> tiers(2);
    tiers[0].key_slot_id = 10;
    tiers[0].usage_ref = fresh({win("month", 40, now + 30 * day),
                                win("week", 10, now + 5 * day)});
    tiers[1].key_slot_id = 11;
    tiers[1].usage_ref = fresh({win("month", 40, now + 30 * day),
                                win("week", 60, now + 5 * day)});
    assert((order_of(tiers, now) == std::vector<size_t>{0, 1}));

    // The rolling window counts only when started: an idle window has no
    // countdown, so nothing is expiring yet and it supplies no signal.  A
    // started window with a real deadline does.
    UpstreamCandidate idle_cand, started_cand;
    idle_cand.key_slot_id = 10;
    idle_cand.usage_ref = fresh({win("5h", 0, now + 5 * hour,
                                     routing::WindowState::kIdle)});
    started_cand.key_slot_id = 11;
    started_cand.usage_ref = fresh({win("5h", 0, now + 2 * hour,
                                        routing::WindowState::kStarted)});
    WindowPressure pressure;
    assert(!window_pressure(idle_cand, UsageWindowKind::kRolling, now,
                            &pressure));
    assert(window_pressure(started_cand, UsageWindowKind::kRolling, now,
                           &pressure));
    assert(pressure.remaining == 100 && pressure.seconds == 2 * hour);
    std::vector<UpstreamCandidate> rolling{idle_cand, started_cand};
    assert((order_of(rolling, now) == std::vector<size_t>{1, 0}));

    // An unknown rolling state is never guessed into a signal.
    UpstreamCandidate unknown_cand;
    unknown_cand.key_slot_id = 12;
    unknown_cand.usage_ref = fresh({win("5h", 0, now + 2 * hour,
                                        routing::WindowState::kUnknown)});
    assert(!window_pressure(unknown_cand, UsageWindowKind::kRolling, now,
                            &pressure));

    // Stale snapshots supply no signals at all: cost decides instead.
    std::vector<UpstreamCandidate> stale(2);
    stale[0].key_slot_id = 10;
    stale[0].usage_ref = usage_of(now - kUsageFreshSeconds - 1,
                                  {win("month", 90, now + 30 * day)});
    stale[1].key_slot_id = 11;
    stale[1].usage_ref = usage_of(now - kUsageFreshSeconds - 1,
                                  {win("month", 10, now + 30 * day)});
    assert((order_of(stale, now, std::nullopt, 0, &ledger) ==
            std::vector<size_t>{1, 0}));
    // Boundary: exactly kUsageFreshSeconds still counts as fresh.
    stale[1].usage_ref = usage_of(now - kUsageFreshSeconds,
                                  {win("month", 10, now + 30 * day)});
    assert((order_of(stale, now) == std::vector<size_t>{1, 0}));

    // Exhaustion: any window at 100% with its trusted reset ahead vetoes the
    // key; it is scheduled last but never dropped, and exhausted keys queue
    // by their earliest trusted reset.  A soon-resetting sibling window does
    // not override the veto.
    std::vector<UpstreamCandidate> mixed(4);
    mixed[0].key_slot_id = 10;
    mixed[0].usage_ref = fresh({win("month", 100, now + 20 * day),
                                win("5h", 40, now + 60)});
    mixed[1].key_slot_id = 11;
    mixed[1].usage_ref = fresh({win("month", 20, now + 30 * day)});
    mixed[2].key_slot_id = 12;
    mixed[2].usage_ref = fresh({win("month", 100, now + 2 * day)});
    // 3 has no usage data and takes part in the rotation like any other.
    assert(candidate_usage_exhausted(mixed[0], now));
    assert(!candidate_usage_exhausted(mixed[1], now));
    assert((order_of(mixed, now) == std::vector<size_t>{1, 3, 2, 0}));

    // A window whose trusted reset has passed reopens the key (the 100%
    // reading belonged to the old cycle, so it supplies no pressure signal —
    // the next poll reports the fresh percentage); a 100% report without a
    // reset stamp counts only while the snapshot is fresh — stale data may
    // neither declare nor lift exhaustion.
    std::vector<UpstreamCandidate> reset(2);
    reset[0].key_slot_id = 10;
    reset[0].usage_ref = fresh({win("month", 100, now - 10)});
    reset[1].key_slot_id = 11;
    reset[1].usage_ref = fresh({win("month", 50, now + 30 * day)});
    assert(!candidate_usage_exhausted(reset[0], now));
    assert((order_of(reset, now) == std::vector<size_t>{1, 0}));
    UpstreamCandidate no_reset;
    no_reset.key_slot_id = 10;
    no_reset.usage_ref = fresh({win("month", 100, 0)});
    assert(candidate_usage_exhausted(no_reset, now));
    no_reset.usage_ref = usage_of(now - kUsageFreshSeconds - 1,
                                  {win("month", 100, 0)});
    assert(!candidate_usage_exhausted(no_reset, now));

    // A lapsed subscription (the upstream refused it with its entitlement
    // error; the snapshot then carries no windows) sinks behind every other
    // candidate — behind even the exhausted, because a spent window reopens
    // at its trusted reset while a lapsed key needs an external action.
    // AttemptExecutor::acquire() refuses these candidates outright; this
    // case pins the ordering-only contract that keeps them last.
    auto lapsed_usage = [&](std::int64_t error_at) {
        auto usage = std::make_shared<routing::CredentialUsage>();
        usage->subscription_inactive = true;
        usage->error_at = error_at;
        return std::shared_ptr<const routing::CredentialUsage>(usage);
    };
    std::vector<UpstreamCandidate> lapsed(3);
    lapsed[0].key_slot_id = 10;
    lapsed[0].usage_ref = lapsed_usage(now);
    lapsed[1].key_slot_id = 11;
    lapsed[1].usage_ref = fresh({win("month", 100, now + 2 * day)});
    lapsed[2].key_slot_id = 12;
    lapsed[2].usage_ref = fresh({win("month", 60, now + 30 * day)});
    assert(candidate_subscription_lapsed(lapsed[0], now));
    assert(!candidate_subscription_lapsed(lapsed[1], now));
    assert((order_of(lapsed, now) == std::vector<size_t>{2, 1, 0}));
    std::vector<UpstreamCandidate> only_lapsed(1);
    only_lapsed[0].key_slot_id = 10;
    only_lapsed[0].usage_ref = lapsed_usage(now);
    assert((order_of(only_lapsed, now) == std::vector<size_t>{0}));

    // The verdict holds while its evidence is refreshed by the poller's
    // failures and expires once nothing polled for kLapseEvidenceSeconds:
    // the key then re-enters normal scheduling.
    std::vector<UpstreamCandidate> expired(2);
    expired[0].key_slot_id = 10;
    expired[0].usage_ref = lapsed_usage(now - kLapseEvidenceSeconds - 1);
    expired[1].key_slot_id = 11;
    expired[1].usage_ref = fresh({win("month", 60, now + 30 * day)});
    assert(!candidate_subscription_lapsed(expired[0], now));
    assert((order_of(expired, now) == std::vector<size_t>{1, 0}));

    // The session-bound key leads its own group even against higher pressure
    // — cache affinity wins inside the group — but exhaustion still outranks
    // a binding, and groups keep their configured order.
    std::vector<UpstreamCandidate> bound(3);
    bound[0].key_slot_id = 10;  // group 0
    bound[0].priority_group = 0;
    bound[1].key_slot_id = 11;  // group 1, higher month pressure
    bound[1].priority_group = 1;
    bound[1].usage_ref = fresh({win("month", 10, now + 30 * day)});
    bound[2].key_slot_id = 12;  // group 1, bound
    bound[2].priority_group = 1;
    bound[2].usage_ref = fresh({win("month", 60, now + 30 * day)});
    assert((order_of(bound, now, /*bound=*/2) ==
            std::vector<size_t>{0, 2, 1}));
    // The same binding against an exhausted group-1 key: the veto holds.
    bound[2].usage_ref = fresh({win("month", 100, now + 30 * day)});
    assert((order_of(bound, now, /*bound=*/2) ==
            std::vector<size_t>{0, 1, 2}));

    // ── Month reset kill line ─────────────────────────────────────────
    // A month window resetting in strictly less than seven days leads its
    // priority group, even over a higher pressure and over the session
    // binding.  Exhaustion, lapse, group boundaries and data freshness keep
    // their existing precedence.

    // The tier beats raw pressure: the kill-line key has only 1% left and
    // resets in six days, while the sibling has the full quota over 30 days.
    std::vector<UpstreamCandidate> kill_pressure(2);
    kill_pressure[0].key_slot_id = 10;
    kill_pressure[0].usage_ref = fresh({win("month", 99, now + 6 * day)});
    kill_pressure[1].key_slot_id = 11;
    kill_pressure[1].usage_ref = fresh({win("month", 0, now + 30 * day)});
    assert(candidate_in_kill_line(kill_pressure[0], now));
    assert(!candidate_in_kill_line(kill_pressure[1], now));
    assert((order_of(kill_pressure, now) == std::vector<size_t>{0, 1}));

    // Strict boundary: exactly seven days is outside; one second less is in.
    std::vector<UpstreamCandidate> boundary(2);
    boundary[0].key_slot_id = 10;
    boundary[0].usage_ref = fresh(
        {win("month", 0, now + kKillLineSeconds)});
    boundary[1].key_slot_id = 11;  // no usage data, session-bound
    assert(!candidate_in_kill_line(boundary[0], now));
    assert((order_of(boundary, now, /*bound=*/1) ==
            std::vector<size_t>{1, 0}));
    boundary[0].usage_ref = fresh(
        {win("month", 0, now + kKillLineSeconds - 1)});
    assert(candidate_in_kill_line(boundary[0], now));
    assert((order_of(boundary, now, /*bound=*/1) ==
            std::vector<size_t>{0, 1}));

    // Inside the tier the session binding still leads; without it the
    // pressure stage would prefer the sibling with more remaining quota.
    std::vector<UpstreamCandidate> kill_bound(2);
    kill_bound[0].key_slot_id = 10;
    kill_bound[0].usage_ref = fresh({win("month", 99, now + 6 * day)});
    kill_bound[1].key_slot_id = 11;
    kill_bound[1].usage_ref = fresh({win("month", 0, now + 6 * day)});
    assert((order_of(kill_bound, now) == std::vector<size_t>{1, 0}));
    assert((order_of(kill_bound, now, /*bound=*/0) ==
            std::vector<size_t>{0, 1}));

    // The tier never crosses priority groups: a non-kill-line group stays
    // ahead, and the tier only reorders inside its own group.
    std::vector<UpstreamCandidate> kill_groups(3);
    kill_groups[0].key_slot_id = 10;
    kill_groups[0].priority_group = 0;
    kill_groups[0].usage_ref = fresh({win("month", 0, now + 30 * day)});
    kill_groups[1].key_slot_id = 11;
    kill_groups[1].priority_group = 1;
    kill_groups[1].usage_ref = fresh({win("month", 99, now + 6 * day)});
    kill_groups[2].key_slot_id = 12;
    kill_groups[2].priority_group = 1;
    kill_groups[2].usage_ref = fresh({win("month", 0, now + 30 * day)});
    assert((order_of(kill_groups, now, /*bound=*/2) ==
            std::vector<size_t>{0, 1, 2}));

    // Exhaustion outranks the tier: the 100% month key stays last even
    // though its reset is inside the window.  The helper is month-only, so a
    // key exhausted by another window reads in the kill line but is still
    // sunk by the exhaustion partition.
    std::vector<UpstreamCandidate> kill_exhausted(3);
    kill_exhausted[0].key_slot_id = 10;
    kill_exhausted[0].usage_ref = fresh({win("month", 100, now + 2 * day)});
    kill_exhausted[1].key_slot_id = 11;
    kill_exhausted[1].usage_ref = fresh({win("month", 0, now + 30 * day)});
    kill_exhausted[2].key_slot_id = 12;
    kill_exhausted[2].usage_ref = fresh({win("month", 99, now + 6 * day)});
    assert(candidate_usage_exhausted(kill_exhausted[0], now));
    assert(!candidate_in_kill_line(kill_exhausted[0], now));
    assert((order_of(kill_exhausted, now) ==
            std::vector<size_t>{2, 1, 0}));
    std::vector<UpstreamCandidate> kill_week_exhausted(2);
    kill_week_exhausted[0].key_slot_id = 10;
    kill_week_exhausted[0].usage_ref = fresh(
        {win("month", 0, now + 6 * day),
         win("week", 100, now + 2 * day)});
    kill_week_exhausted[1].key_slot_id = 11;
    kill_week_exhausted[1].usage_ref = fresh(
        {win("month", 0, now + 30 * day)});
    assert(candidate_in_kill_line(kill_week_exhausted[0], now));
    assert(candidate_usage_exhausted(kill_week_exhausted[0], now));
    assert((order_of(kill_week_exhausted, now) ==
            std::vector<size_t>{1, 0}));

    // Untrusted month signals never qualify: stale snapshots, unknown state,
    // a reset at/past now, or no month window at all.  The bound sibling
    // wins whenever the candidate is outside the tier.
    std::vector<UpstreamCandidate> kill_stale(2);
    kill_stale[0].key_slot_id = 10;
    kill_stale[0].usage_ref = usage_of(
        now - kUsageFreshSeconds - 1, {win("month", 0, now + 1 * day)});
    kill_stale[1].key_slot_id = 11;
    assert(!candidate_in_kill_line(kill_stale[0], now));
    assert((order_of(kill_stale, now, /*bound=*/1) ==
            std::vector<size_t>{1, 0}));
    kill_stale[0].usage_ref = fresh(
        {win("month", 0, now + 1 * day, routing::WindowState::kUnknown)});
    assert(!candidate_in_kill_line(kill_stale[0], now));
    assert((order_of(kill_stale, now, /*bound=*/1) ==
            std::vector<size_t>{1, 0}));
    kill_stale[0].usage_ref = fresh({win("month", 0, now)});
    assert(!candidate_in_kill_line(kill_stale[0], now));
    assert((order_of(kill_stale, now, /*bound=*/1) ==
            std::vector<size_t>{1, 0}));
    kill_stale[0].usage_ref = fresh({win("month", 0, now - 10)});
    assert(!candidate_in_kill_line(kill_stale[0], now));
    assert((order_of(kill_stale, now, /*bound=*/1) ==
            std::vector<size_t>{1, 0}));

    // Month-only: a near-reset week or rolling window does not qualify, and
    // the normal month pressure stage still prefers the month signal.
    std::vector<UpstreamCandidate> kill_month_only(2);
    kill_month_only[0].key_slot_id = 10;
    kill_month_only[0].usage_ref = fresh(
        {win("week", 0, now + 1 * day)});
    kill_month_only[1].key_slot_id = 11;
    kill_month_only[1].usage_ref = fresh(
        {win("month", 0, now + 30 * day)});
    assert(!candidate_in_kill_line(kill_month_only[0], now));
    assert((order_of(kill_month_only, now) ==
            std::vector<size_t>{1, 0}));
    kill_month_only[0].usage_ref = fresh(
        {win("5h", 0, now + 1 * day, routing::WindowState::kStarted)});
    assert(!candidate_in_kill_line(kill_month_only[0], now));
    assert((order_of(kill_month_only, now) ==
            std::vector<size_t>{1, 0}));

    // A lapsed key with a near-reset month reads in the tier, but the global
    // lapsed partition still sinks it behind every other candidate.
    auto lapsed_near = std::make_shared<routing::CredentialUsage>();
    lapsed_near->observed_at = now;
    lapsed_near->subscription_inactive = true;
    lapsed_near->error_at = now;
    lapsed_near->windows.push_back(win("month", 0, now + 1 * day));
    std::vector<UpstreamCandidate> kill_lapsed(2);
    kill_lapsed[0].key_slot_id = 10;
    kill_lapsed[0].usage_ref = lapsed_near;
    kill_lapsed[1].key_slot_id = 11;
    kill_lapsed[1].usage_ref = fresh({win("month", 0, now + 30 * day)});
    assert(candidate_in_kill_line(kill_lapsed[0], now));
    assert(candidate_subscription_lapsed(kill_lapsed[0], now));
    assert((order_of(kill_lapsed, now) == std::vector<size_t>{1, 0}));

    // Both in the tier: all stages tie, so the request rotation still decides.
    std::vector<UpstreamCandidate> kill_tied(2);
    kill_tied[0].key_slot_id = 10;
    kill_tied[0].usage_ref = fresh({win("month", 0, now + 6 * day)});
    kill_tied[1].key_slot_id = 11;
    kill_tied[1].usage_ref = fresh({win("month", 0, now + 6 * day)});
    assert((order_of(kill_tied, now, std::nullopt, 0) ==
            std::vector<size_t>{0, 1}));
    assert((order_of(kill_tied, now, std::nullopt, 1) ==
            std::vector<size_t>{1, 0}));

    // Existing tiers exercise both sides of the tier boundary; pin that the
    // membership predicate agrees with the intended construction.
    assert(candidate_in_kill_line(urgency[0], now));
    assert(candidate_in_kill_line(urgency[1], now));
    assert(candidate_in_kill_line(proportional[0], now));
    assert(candidate_in_kill_line(proportional[1], now));
    assert(!candidate_in_kill_line(tiers[0], now));
    assert(!candidate_in_kill_line(mixed[2], now));
    assert(!candidate_in_kill_line(lapsed[1], now));

    // Exact ties keep the rotated base order: the request round-robin spreads
    // them instead of pinning the lowest index.
    std::vector<UpstreamCandidate> tied(3);
    tied[0].key_slot_id = 10;
    tied[1].key_slot_id = 11;
    tied[2].key_slot_id = 12;
    assert((order_of(tied, now, std::nullopt, 0) ==
            std::vector<size_t>{0, 1, 2}));
    assert((order_of(tied, now, std::nullopt, 1) ==
            std::vector<size_t>{1, 2, 0}));
    assert((order_of(tied, now, std::nullopt, 2) ==
            std::vector<size_t>{2, 0, 1}));

    // Candidates without usage data balance by cumulative cost alone; an
    // outstanding allocation raises a key's effective cost so concurrent
    // requests do not all pick the same cheapest key.
    AccountGate gate;
    std::vector<UpstreamCandidate> costed(2);
    costed[0].key_slot_id = 10;
    costed[1].key_slot_id = 11;
    KeyCostLedger wear;
    wear.refresh({
        {10, 0.7, 100, 0, 1},  // per-request 0.7
        {11, 0.4, 100, 0, 1},  // per-request 0.4
    });
    assert((order_of(costed, now, std::nullopt, 0, &wear, &gate) ==
            std::vector<size_t>{1, 0}));
    assert(gate.try_acquire_eligible(11, 0) ==
           AccountGate::KeyAcquireResult::kAcquired);
    // Slot 11 now carries one in-flight request at its expected cost 0.4:
    // 0.4 + 0.4 = 0.8 > slot 10's 0.7.
    assert((order_of(costed, now, std::nullopt, 0, &wear, &gate) ==
            std::vector<size_t>{0, 1}));
    gate.release(11);

    // Unpriced consumption is never zero: tokens on rows without a priced
    // cost fold in at the global priced cost per token.
    KeyCostLedger unpriced;
    unpriced.refresh({
        {10, 1.0, 1000, 0, 1},       // priced: 1.0 per 1000 tokens
        {11, 0.0, 0, 1000, 1},       // unpriced: 1000 tokens => 1.0
    });
    assert(unpriced.accrued_cost(11) > 0.99);
    assert(unpriced.accrued_cost(11) < 1.01);

    // ── Focused unit checks ───────────────────────────────────────────
    // A revoked credential is local to one candidate; sibling keys must be
    // eligible for fallback just like rate-limit and provider failures.
    assert(candidate_failure_retryable(401));
    assert(candidate_failure_retryable(403));
    assert(candidate_failure_retryable(429));
    assert(candidate_failure_retryable(502));
    assert(!candidate_failure_retryable(400));

    // The gate counts every slot's outstanding allocations, including
    // unlimited keys, so the ledger can see in-flight work.
    AccountGate counting;
    assert(counting.in_flight(101) == 0);
    assert(counting.try_acquire_eligible(101, 0) ==
           AccountGate::KeyAcquireResult::kAcquired);
    assert(counting.try_acquire_eligible(101, 0) ==
           AccountGate::KeyAcquireResult::kAcquired);
    assert(counting.in_flight(101) == 2);
    counting.release(101);
    counting.release(101);
    assert(counting.in_flight(101) == 0);
    assert(counting.try_acquire_eligible(101, 1) ==
           AccountGate::KeyAcquireResult::kAcquired);
    assert(counting.try_acquire_eligible(101, 1) ==
           AccountGate::KeyAcquireResult::kConcurrencyFull);
    counting.release(101);

    // Failure states stay distinct per kind and act as soft deprioritization:
    // try_acquire_eligible() reports them for Pass 1, while try_acquire_any()
    // still acquires the slot for Pass 2 (respecting max_concurrency).  A real
    // 2xx completion (note_success) clears every avoid and quota cooldown.
    AccountGate gate2;
    gate2.mark_subscription_cooldown(
        101, std::chrono::seconds(42),
        AccountGate::CooldownEvidence{"5h", 12345, 999});
    assert(gate2.try_acquire_eligible(101, 1) ==
           AccountGate::KeyAcquireResult::kSubscriptionCooldown);
    assert(gate2.cooldown_remaining_seconds(101) > 35 &&
           gate2.cooldown_remaining_seconds(101) <= 42);
    // Fallback acquire ignores the cooldown while still enforcing concurrency.
    assert(gate2.try_acquire_any(101, 1) ==
           AccountGate::KeyAcquireResult::kAcquired);
    assert(gate2.try_acquire_any(101, 1) ==
           AccountGate::KeyAcquireResult::kConcurrencyFull);
    gate2.release(101);
    AccountGate::CooldownEvidence evidence;
    assert(gate2.cooldown_evidence(101, &evidence));
    assert(evidence.window == "5h" && evidence.resets_at == 12345 &&
           evidence.marked_wall == 999);
    // A real 2xx completion proves the key recovered and clears the cooldown.
    gate2.note_success(101);
    assert(gate2.cooldown_remaining_seconds(101) == 0);
    assert(!gate2.cooldown_evidence(101, &evidence));
    assert(gate2.try_acquire_eligible(101, 1) ==
           AccountGate::KeyAcquireResult::kAcquired);
    gate2.release(101);

    // Explicit clear_cooldown_if_current honors observation timestamps.
    gate2.mark_subscription_cooldown(
        101, std::chrono::seconds(42),
        AccountGate::CooldownEvidence{"5h", 12345, 999});
    assert(gate2.clear_cooldown_if_current(101, 999) ==
           AccountGate::CooldownClearResult::kCleared);
    assert(gate2.try_acquire_eligible(101, 1) ==
           AccountGate::KeyAcquireResult::kAcquired);
    gate2.release(101);

    // A newer cooldown outlives an older observation, and the dropped clear is
    // reported instead of vanishing.
    gate2.mark_subscription_cooldown(
        101, std::chrono::seconds(42),
        AccountGate::CooldownEvidence{"5h", 12345, 1000});
    assert(gate2.clear_cooldown_if_current(101, 999) ==
           AccountGate::CooldownClearResult::kSuperseded);
    assert(gate2.try_acquire_eligible(101, 1) ==
           AccountGate::KeyAcquireResult::kSubscriptionCooldown);
    assert(gate2.clear_cooldown_if_current(101, 1000) ==
           AccountGate::CooldownClearResult::kCleared);
    assert(gate2.try_acquire_eligible(101, 1) ==
           AccountGate::KeyAcquireResult::kAcquired);
    gate2.release(101);
    assert(gate2.clear_cooldown_if_current(101, 1000) ==
           AccountGate::CooldownClearResult::kNotCooling);

    gate2.mark_rate_limited(101, std::chrono::seconds(60));
    assert(gate2.try_acquire_eligible(101, 1) ==
           AccountGate::KeyAcquireResult::kRateLimited);
    assert(gate2.avoid_remaining_seconds(101) == 60);
    assert(gate2.try_acquire_any(101, 1) ==
           AccountGate::KeyAcquireResult::kAcquired);
    gate2.release(101);
    gate2.note_success(101);
    assert(gate2.try_acquire_eligible(101, 1) ==
           AccountGate::KeyAcquireResult::kAcquired);
    gate2.release(101);

    gate2.mark_auth_error(201);
    assert(gate2.try_acquire_eligible(201, 1) ==
           AccountGate::KeyAcquireResult::kAuthError);
    assert(gate2.avoid_remaining_seconds(201) > 14 * 60);
    assert(gate2.avoid_remaining_seconds(201) <= 15 * 60);
    assert(gate2.try_acquire_any(201, 1) ==
           AccountGate::KeyAcquireResult::kAcquired);
    gate2.release(201);
    gate2.mark_provider_fault(301);
    assert(gate2.try_acquire_eligible(301, 1) ==
           AccountGate::KeyAcquireResult::kProviderFault);
    assert(gate2.avoid_remaining_seconds(301) > 25);
    assert(gate2.avoid_remaining_seconds(301) <= 30);
    assert(gate2.try_acquire_any(301, 1) ==
           AccountGate::KeyAcquireResult::kAcquired);
    gate2.release(301);
    gate2.note_success(201);
    gate2.note_success(301);
    assert(gate2.try_acquire_eligible(201, 1) ==
           AccountGate::KeyAcquireResult::kAcquired);
    gate2.release(201);
    assert(gate2.try_acquire_eligible(301, 1) ==
           AccountGate::KeyAcquireResult::kAcquired);
    gate2.release(301);

    // Cooling keys expose the evidence the usage watch needs.
    AccountGate gate3;
    gate3.mark_subscription_cooldown(
        101, std::chrono::seconds(30),
        AccountGate::CooldownEvidence{"month", 777, 111});
    auto cooling = gate3.cooling_keys(std::chrono::steady_clock::now());
    assert(cooling.size() == 1 && cooling[0] == 101);

    // Quota recovery planning prefers the soonest trusted reset, falls back
    // to the reset the upstream envelope named, then to the fixed cooldown.
    UpstreamCandidate quota_cand;
    quota_cand.key_slot_id = 10;
    quota_cand.usage_ref = fresh({win("month", 100, now + 20 * day),
                                  win("5h", 100, now + 2 * hour)});
    auto plan = quota_cooldown_plan(quota_cand, "month", now);
    assert(plan.until_wall == now + 2 * hour);
    assert(plan.window == "5h" && plan.evidence_resets_at == now + 2 * hour);
    quota_cand.usage_ref = fresh({win("month", 90, now + 20 * day),
                                  win("5h", 10, now + 2 * hour)});
    plan = quota_cooldown_plan(quota_cand, "5h", now);
    assert(plan.until_wall == now + 2 * hour && plan.window == "5h");
    // No exhausted window and no named window: the duration falls back to
    // PLAN_COOLDOWN, but the most-used window still supplies reset evidence
    // so the watch never clears on a percentage that merely dipped.
    plan = quota_cooldown_plan(quota_cand, "", now);
    assert(plan.until_wall ==
           now + std::chrono::duration_cast<std::chrono::seconds>(
                     AccountGate::PLAN_COOLDOWN)
                     .count());
    assert(plan.window == "month" &&
           plan.evidence_resets_at == now + 20 * day);
    // With no usable window at all there is nothing to wait for: the fixed
    // cooldown is the whole plan, and a newer observation may lift it.
    quota_cand.usage_ref = nullptr;
    plan = quota_cooldown_plan(quota_cand, "", now);
    assert(plan.window.empty() && plan.evidence_resets_at == 0);

    // ── 03-F-14 guard: candidate_exhausted_reset ──────────────────────────
    // t6 collapsed the two-branch veto test into `resets_at <= now` and
    // dropped the snapshot-freshness input.  These are semantics-preserving
    // guards, not red→green tests: the old and the current implementation
    // agree over 128304 brute-forced inputs.
    {
        // A reset still ahead of `now` is reported as the recovery deadline.
        UpstreamCandidate future_reset;
        future_reset.key_slot_id = 20;
        future_reset.usage_ref = fresh({win("month", 100, now + 30 * day)});
        assert(candidate_exhausted_reset(future_reset, now) == now + 30 * day);

        // An unknown reset stamp is not a deadline: 0 means "no schedule".
        UpstreamCandidate unknown_reset;
        unknown_reset.key_slot_id = 21;
        unknown_reset.usage_ref = fresh({win("month", 100, 0)});
        assert(candidate_exhausted_reset(unknown_reset, now) == 0);

        // A stale snapshot still reports a future reset.  This is the branch
        // the removed `fresh` local used to decide ("a reset ahead of now
        // wins regardless of snapshot age"), so a regression that re-couples
        // freshness to the reset stamp fails here.
        UpstreamCandidate stale_future;
        stale_future.key_slot_id = 22;
        stale_future.usage_ref = usage_of(now - kUsageFreshSeconds - 1,
                                          {win("month", 100, now + 100)});
        assert(candidate_exhausted_reset(stale_future, now) == now + 100);

        // Several exhausted windows: the earliest future reset wins, because
        // the ordering key is "recovers soonest".
        UpstreamCandidate two_windows;
        two_windows.key_slot_id = 23;
        two_windows.usage_ref = fresh({win("month", 100, now + 50 * hour),
                                       win("5h", 100, now + 5 * hour)});
        assert(candidate_exhausted_reset(two_windows, now) == now + 5 * hour);
    }

    // ── 03-F-13 guard: window_pressure ────────────────────────────────────
    // The invariant (remaining >= 1) lives in the assert; the bool answers
    // "this window supplies a pressure signal".  These cases pin both halves.
    {
        // kExhaustedPercent - 1 is the tightest positive case: remaining == 1,
        // exactly the value the assert checks, and seconds must be positive.
        UpstreamCandidate almost_spent;
        almost_spent.key_slot_id = 24;
        almost_spent.usage_ref = fresh(
            {win("month", kExhaustedPercent - 1, now + 30 * day)});
        WindowPressure pressure{};
        assert(window_pressure(almost_spent, UsageWindowKind::kMonthly, now,
                               &pressure));
        assert(pressure.remaining == 1);
        assert(pressure.seconds == 30 * day);

        // An exhausted window supplies no pressure at all.
        UpstreamCandidate spent;
        spent.key_slot_id = 25;
        spent.usage_ref = fresh({win("month", kExhaustedPercent,
                                     now + 30 * day)});
        WindowPressure rejected{};
        assert(!window_pressure(spent, UsageWindowKind::kMonthly, now,
                                &rejected));
    }

    // ── 04-C-01 guard: the hashed key keeps its scope separator ───────────
    // The digest is fed scope, a 0x1f separator and the session in three
    // incremental chunks; a separator-free implementation would give the same
    // key for ("ab","c") and ("a","bc").
    {
        SessionAffinity affinity;
        affinity.bind("ab", "c", 7);
        const std::vector<int> slots{7};
        assert(affinity.bound_index("ab", "c", slots) == 0);
        assert(!affinity.bound_index("a", "bc", slots).has_value());
        assert(!affinity.bound_index("abc", "", slots).has_value());
        assert(!affinity.bound_index("", "abc", slots).has_value());

        // 2000 distinct pairs must all resolve to their own binding: a hash
        // collision here would silently route a session to another key.
        SessionAffinity many;
        for (int i = 0; i < 2000; ++i)
            many.bind("scope-" + std::to_string(i),
                      "session-" + std::to_string(i), 100 + i % 50);
        int resolved = 0;
        for (int i = 0; i < 2000; ++i) {
            const std::vector<int> own{100 + i % 50};
            const auto bound = many.bound_index("scope-" + std::to_string(i),
                                                "session-" + std::to_string(i),
                                                own);
            if (bound && *bound == 0) ++resolved;
        }
        assert(resolved == 2000);
    }

    // Bounded FIFO concurrency grace wait: hands a freed slot atomically to
    // the oldest waiter without exceeding max_per_key, honors cancellation,
    // and sheds load immediately once the per-key waiter cap is reached.
    {
        AccountGate wait_gate;
        assert(wait_gate.try_acquire_eligible(501, 1) ==
               AccountGate::KeyAcquireResult::kAcquired);
        assert(wait_gate.try_acquire_eligible(501, 1) ==
               AccountGate::KeyAcquireResult::kConcurrencyFull);

        // Timed out while slot stays held.
        const int timed_out = wait_gate.wait_and_acquire_any(
            {{501, 1}}, std::chrono::milliseconds(60), [] { return false; });
        assert(timed_out == -1);
        assert(wait_gate.in_flight(501) == 1);

        // Cancelled while slot stays held.
        std::atomic<bool> cancel_flag{false};
        std::thread canceler([&] {
            std::this_thread::sleep_for(std::chrono::milliseconds(30));
            cancel_flag.store(true, std::memory_order_release);
        });
        const int cancelled = wait_gate.wait_and_acquire_any(
            {{501, 1}}, std::chrono::milliseconds(1000),
            [&] { return cancel_flag.load(std::memory_order_acquire); });
        canceler.join();
        assert(cancelled == -1);

        // Atomic handoff on release(): in_flight stays strictly <= 1.
        std::thread releaser([&] {
            std::this_thread::sleep_for(std::chrono::milliseconds(30));
            wait_gate.release(501);
        });
        const int handed = wait_gate.wait_and_acquire_any(
            {{501, 1}}, std::chrono::milliseconds(1000), [] { return false; });
        releaser.join();
        assert(handed == 501);
        assert(wait_gate.in_flight(501) == 1);

        // Per-key queue cap (4 for max_concurrency=1): 5th waiter is rejected
        // immediately instead of piling up worker threads.
        std::vector<std::thread> queued;
        for (int i = 0; i < 4; ++i) {
            queued.emplace_back([&] {
                const int got = wait_gate.wait_and_acquire_any(
                    {{501, 1}}, std::chrono::milliseconds(400),
                    [] { return false; });
                assert(got == -1);
            });
        }
        std::this_thread::sleep_for(std::chrono::milliseconds(50));
        const auto t_shed = std::chrono::steady_clock::now();
        const int shed = wait_gate.wait_and_acquire_any(
            {{501, 1}}, std::chrono::milliseconds(400), [] { return false; });
        const auto shed_ms = std::chrono::duration_cast<
            std::chrono::milliseconds>(
            std::chrono::steady_clock::now() - t_shed).count();
        assert(shed == -1 && shed_ms < 100);
        for (auto &t : queued) t.join();
        wait_gate.release(501);
        assert(wait_gate.in_flight(501) == 0);
    }

    std::cout << "session affinity tests passed\n";
}
