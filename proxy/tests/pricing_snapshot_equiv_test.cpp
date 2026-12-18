// V1 pricing authority gate.
//
// The runtime no longer contains a second C++ pricing algorithm.  This test
// therefore seeds the current V1 pricing tables and verifies that a pending
// UsageEvent is rated by SQLite's V1 trigger, including model matching,
// cache/slot pricing and FX selection at the usage instant (requested_at).
// Keeping this test at the
// C++ boundary ensures Database::open() and the production schema agree while
// leaving one authoritative implementation of the billing formula.
//
// Usage: pricing_sql_authority_test <prepared_db>

#include "store/db.h"

#include <assert.h>
#include <math.h>

#include <cstdio>
#include <cstdlib>
#include <string>
#include <tuple>
#include <unistd.h>
#include <vector>

#include "sqlite3.h"

namespace {

struct Case {
    const char *label;
    const char *model;
    int prompt;
    int cache;
    int completion;
    long long ts;  // unix seconds (UTC)
};

// ts choices pin the minute-of-day and the date the trigger derives.  All
// cases are in 2026 so the seeded rates are valid for the requested time.
const long long kDay = 86400;
const long long kAug6_08 = 1786003200;              // 2026-08-06 08:00 UTC
const long long kAug5_08 = kAug6_08 - kDay;         // 2026-08-05 08:00 UTC
const long long kAug1_08 = kAug6_08 - 5 * kDay;     // 2026-08-01 08:00 UTC
const long long kAug6_00_30 = kAug6_08 - 7 * 3600 - 30 * 60;
const long long kAug6_10_00 = kAug6_08 + 2 * 3600;
const long long kAug6_10_30 = kAug6_10_00 + 30 * 60;
const long long kAug6_12_00 = kAug6_08 + 4 * 3600;
const long long kAug6_1230 = kAug6_08 + 4 * 3600 + 30 * 60;  // 12:30 UTC

const Case CASES[] = {
    {"exact",              "gpt-4o",      1000,    200,     500,     kAug6_10_30},
    {"wildcard-only",      "gpt-x9",      100,     0,       50,      kAug6_10_30},
    {"cache-with-price",   "gpt-x9",      100,     40,      50,      kAug6_10_30},
    {"slot-mid",           "slot-model",  100,     0,       100,     kAug6_10_30},
    {"slot-boundary-start","slot-model",  100,     0,       100,     kAug6_10_00},
    {"slot-boundary-end",  "slot-model",  100,     0,       100,     kAug6_12_00},
    {"cross-midnight-in",  "slot-model",  100,     0,       100,     kAug6_00_30},
    {"usd-fx-sameday",     "usd-model",   1000,    0,       0,       kAug6_08},
    {"usd-fx-older",       "usd-model",   1000,    0,       0,       kAug5_08},
    {"usd-no-fx",          "usd-model",   1000,    0,       0,       kAug1_08},
    // Only a later GBP rate exists: an event does not borrow a rate stamped
    // after its own usage instant, so it stays pending awaiting FX.
    {"fx-after-requested", "gbp-model",   1000,    0,       0,       kAug1_08},
    {"cny-fx-ignored",     "slot-model",  100,     0,       100,     kAug6_1230},
    {"zero-tokens",        "gpt-4o",      0,       0,       0,       kAug6_10_30},
    {"million-scale",      "high-token",  1234567, 987654,  12345678, kAug6_10_30},
    {"no-match",           "no-such-model", 1000,  0,       500,     kAug6_10_30},
    {"negative-uncached",  "gpt-4o",      100,     200,     50,      kAug6_10_30},
};

bool exec_sql(sqlite3 *db, const std::string &sql) {
    char *err = nullptr;
    if (sqlite3_exec(db, sql.c_str(), nullptr, nullptr, &err) != SQLITE_OK) {
        fprintf(stderr, "sqlite error: %s\n%s\n", err ? err : "?", sql.c_str());
        if (err) sqlite3_free(err);
        return false;
    }
    return true;
}

}  // namespace

int main(int argc, char **argv) {
    assert(argc >= 2);
    const std::string db_path = argv[1];

    Database db;
    assert(db.open(db_path));
    db.close();

    // Seed pricing data (must COMMIT before either track reads it).
    sqlite3 *seed = nullptr;
    assert(sqlite3_open(db_path.c_str(), &seed) == SQLITE_OK);
    bool ok =
        exec_sql(seed, "INSERT INTO pricing_rules "
                       "(id, model_pattern, priority, input_price, "
                       "cache_read_price, output_price, currency) VALUES "
                       "(1,'gpt-4o',0,10,0,30,'CNY'),"
                       "(2,'gpt-*',10,1,0.5,2,'CNY'),"
                       "(3,'usd-model',0,3,0,6,'USD'),"
                       "(4,'slot-model',0,5,0,5,'CNY'),"
                       "(5,'high-token',0,0.001,0,0.002,'CNY'),"
                       "(6,'gbp-model',0,3,0,6,'GBP')") &&
        exec_sql(seed, "INSERT INTO pricing_slots "
                       "(id, pricing_rule_id, start_minute, end_minute, multiplier) VALUES "
                       "(1,4,0,1440,2.0)") &&
        exec_sql(seed, "INSERT INTO fx_rates "
                       "(base_currency,quote_currency,date,rate) VALUES "
                       // usd-no-fx asks whether a usable rate exists for its
                       // usage instant (2026-08-01); this older stamp keeps the
                       // case asking about 2026-08-01 instead of about the two
                       // later stamps.
                       "('USD','CNY','2026-07-30',7.0),"
                       "('USD','CNY','2026-08-05',7.1),"
                       "('USD','CNY','2026-08-06',7.2),"
                       // The only GBP rate lands after fx-after-requested's
                       // usage instant, so no rate is available to that event.
                       "('GBP','CNY','2026-08-10',9.0)");
    assert(ok);

    // Fire the V1 pending-event trigger.  The supplied event time is historical
    // on purpose: price selection (slot window and FX availability alike) reads
    // requested_at, so every case stays pinned to the instant it names rather
    // than to the moment the fixture happens to insert the row.
    auto rated = [&](const Case &c, int id) -> std::tuple<double, int> {
        char sql[768];
        snprintf(sql, sizeof(sql),
                 "INSERT INTO request_log "
                 "(event_id,model,prompt_tokens,cache_read_tokens,"
                 "completion_tokens,total_tokens,status_code,requested_at,"
                 "pricing_status) VALUES ('event-%d','%s',%d,%d,%d,%d,200,"
                 "datetime(%lld,'unixepoch'),'pending')",
                 id, c.model, c.prompt, c.cache, c.completion,
                 c.prompt + c.completion, c.ts);
        if (!exec_sql(seed, sql)) return {NAN, -1};
        sqlite3_stmt *st = nullptr;
        double cost = NAN;
        int status = -1;
        if (sqlite3_prepare_v2(seed,
                               "SELECT equivalent_cost,pricing_status FROM request_log "
                               "WHERE event_id=?1",
                               -1, &st, nullptr) == SQLITE_OK &&
            sqlite3_bind_text(st, 1, ("event-" + std::to_string(id)).c_str(),
                              -1, SQLITE_TRANSIENT) == SQLITE_OK &&
            sqlite3_step(st) == SQLITE_ROW) {
            cost = sqlite3_column_double(st, 0);
            const auto *text = sqlite3_column_text(st, 1);
            status = text && std::string(reinterpret_cast<const char *>(text)) ==
                               "rated"
                         ? 1
                         : (text && std::string(reinterpret_cast<const char *>(text)) ==
                                      "unrated"
                                ? 0
                                : (text && std::string(reinterpret_cast<const char *>(text)) ==
                                             "pending"
                                       ? 2
                                       : -1));
        }
        sqlite3_finalize(st);
        return {cost, status};
    };

    int n = 0;
    for (const auto &c : CASES) {
        const auto [cost, status] = rated(c, n + 1);
        assert(!isnan(cost));
        const std::string label(c.label);
        // Two distinct reasons for zero cost: no pricing rule matches the
        // model (unrated), or no rate is stamped on/before the usage instant
        // (pending).
        const int expected_status =
            label == "no-match" ? 0 : (label == "fx-after-requested" ? 2 : 1);
        const char *status_label =
            status == 1 ? "rated" : (status == 0 ? "unrated" : "pending");
        // Report the case before judging it: stdout is block-buffered, so the
        // abort that follows a failing assert would otherwise swallow the whole
        // table and the failure would not name the case that broke.
        printf("  %-22s equivalent_cost=%.12g status=%s\n",
               label.c_str(), cost, status_label);
        fflush(stdout);
        assert(status == expected_status);
        if (expected_status != 1) {
            assert(cost == 0.0);
        }
        ++n;
    }

    sqlite3_close(seed);
    printf("OK: V1 SQLite pricing authority across %d pricing cases\n", n);
    return 0;
}
