"""Audit tests for the Cursor usage adapter (U25).

All HTTP is mocked locally through ``cursor.urlopen`` so the tests never touch
the network.  They cover token decoding (BLOB / UTF-16 / NUL), encrypted-token
skips, rolling date ranges and backfill blocks, the events fallback for empty
or unusable CSV exports, Billing V2 row mapping, and an end-to-end
``import_once`` pass with idempotent re-import.
"""

from __future__ import annotations

import base64
import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlparse

from app.services.agent_usage.adapters import cursor
from app.services.agent_usage.importer import import_once
from app.services.agent_usage.ir import UsageSource
from app.tests.support import AppDatabaseTestCase, sqlite_connection


NOW = int(datetime(2026, 12, 18, 12, 15, 0, tzinfo=timezone.utc).timestamp() * 1000)
RECENT_START = cursor._round_half_hour(NOW - cursor.RECENT_MS)


def _jwt(sub: str) -> str:
    payload = base64.urlsafe_b64encode(
        json.dumps({"sub": sub}).encode("utf-8")
    ).decode("ascii").rstrip("=")
    return f"header.{payload}.sig"


def _iso(ms: int) -> str:
    return cursor._iso_from_ms(ms)


def _state_db(directory: str, value) -> Path:
    path = Path(directory) / "state.vscdb"
    connection = sqlite3.connect(path)
    try:
        connection.execute("CREATE TABLE ItemTable (key TEXT PRIMARY KEY, value BLOB)")
        connection.execute(
            "INSERT INTO ItemTable VALUES ('cursorAuth/accessToken', ?)",
            (value,),
        )
        connection.commit()
    finally:
        connection.close()
    return path


class MockResponse:
    def __init__(self, body: bytes | str) -> None:
        self._body = body.encode("utf-8") if isinstance(body, str) else body

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def read(self) -> bytes:
        return self._body


class MockHttp:
    """Patchable urlopen replacement that records requests."""

    def __init__(self, handler) -> None:
        self.handler = handler
        self.requests = []

    def __call__(self, request, timeout=None):
        self.requests.append((request, timeout))
        result = self.handler(request)
        if isinstance(result, BaseException):
            raise result
        return MockResponse(result)

    def by_endpoint(self, suffix: str):
        return [
            request for request, _ in self.requests
            if urlparse(request.full_url).path.endswith(suffix)
        ]


class CursorTokenDecodeTest(unittest.TestCase):
    def test_decode_token_value_handles_utf16_blob_nul_and_buffer(self) -> None:
        token = _jwt("auth0|user-123")
        self.assertEqual(
            cursor.decode_token_value(token.encode("utf-16-le")), token)
        self.assertEqual(cursor.decode_token_value(b"plain-token"), "plain-token")
        self.assertEqual(cursor.decode_token_value("t\x00o\x00k\x00e\x00n"), "token")
        self.assertEqual(
            cursor.decode_token_value({
                "type": "Buffer",
                "data": list(token.encode("utf-16-le")),
            }),
            token,
        )
        self.assertIsNone(cursor.decode_token_value(b""))
        self.assertIsNone(cursor.decode_token_value(None))

    def test_blob_token_in_sqlite_is_read_and_sent(self) -> None:
        token = _jwt("auth0|user-123")
        csv_body = (
            "Date,Model,Input (w/ Cache Write),Input (w/o Cache Write),"
            "Cache Read,Output Tokens\n"
            "2026-12-18T11:00:00Z,cursor-model,10,5,3,7\n"
        )
        with tempfile.TemporaryDirectory() as directory:
            db = _state_db(directory, sqlite3.Binary(token.encode("utf-16-le")))
            self.assertEqual(cursor._token(db), token)
            http = MockHttp(lambda request: csv_body)
            with patch.object(cursor, "urlopen", http), \
                    patch.object(cursor, "_now_ms", lambda: NOW), \
                    patch.object(cursor, "BACKFILL_BUDGET_MS", 0):
                result = cursor.parse(UsageSource(path=db))
        self.assertEqual(len(result.events), 1)
        self.assertEqual(result.events[0].model, "cursor-model")
        self.assertEqual(
            (result.events[0].prompt_tokens, result.events[0].completion_tokens,
             result.events[0].cache_read_tokens, result.events[0].total_tokens),
            (18, 7, 3, 25),
        )
        request = http.requests[0][0]
        cookie = request.get_header("Cookie")
        self.assertIn(f"WorkosCursorSessionToken=auth0|user-123%3A%3A{token}", cookie)

    def test_text_nul_token_column_is_decoded(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            db = _state_db(directory, "t\x00o\x00k\x00e\x00n")
            self.assertEqual(cursor._token(db), "token")


class CursorEncryptedTokenTest(unittest.TestCase):
    def setUp(self) -> None:
        cursor.reset_state()

    def tearDown(self) -> None:
        cursor.reset_state()

    def test_encrypted_token_skips_without_request_or_runtime_error(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            db = _state_db(
                directory,
                "cursor-safe-storage:v1:YWJjZGVmZ2hpamtsbW5vcA==",
            )
            called = []

            def fail_request(*_args, **_kwargs):
                called.append(True)
                raise AssertionError("encrypted token must not send a request")

            with patch.object(cursor, "urlopen", fail_request):
                result = cursor.parse(UsageSource(path=db))
        self.assertTrue(result.skipped)
        self.assertEqual(result.events, ())
        self.assertEqual(called, [])
        self.assertTrue(any(
            "cursor-safe-storage" in warning and "加密" in warning
            for warning in result.warnings
        ))


class CursorExportFlowTest(unittest.TestCase):
    def setUp(self) -> None:
        cursor.reset_state()

    def tearDown(self) -> None:
        cursor.reset_state()

    def test_csv_request_uses_recent_date_range(self) -> None:
        csv_body = (
            "Date,Model,Input (w/ Cache Write),Output Tokens\n"
            "2026-12-18T11:00:00Z,cursor-recent,10,4\n"
        )
        with tempfile.TemporaryDirectory() as directory:
            db = _state_db(directory, "token")
            http = MockHttp(lambda request: csv_body)
            with patch.object(cursor, "urlopen", http), \
                    patch.object(cursor, "_now_ms", lambda: NOW), \
                    patch.object(cursor, "BACKFILL_BUDGET_MS", 0):
                result = cursor.parse(UsageSource(path=db))
        self.assertFalse(result.skipped)
        self.assertEqual(len(result.events), 1)
        requests = http.by_endpoint("/api/dashboard/export-usage-events-csv")
        self.assertEqual(len(requests), 1)
        query = parse_qs(urlparse(requests[0].full_url).query)
        self.assertEqual(query["startDate"], [str(RECENT_START)])
        self.assertEqual(query["endDate"], [str(NOW)])
        self.assertEqual(query["strategy"], ["tokens"])

    def test_backfill_requests_weekly_blocks_then_subsequent_sync_is_recent_only(self) -> None:
        csv_body = (
            "Date,Model,Input (w/ Cache Write),Output Tokens\n"
            "2026-12-16T11:00:00Z,cursor-model,10,4\n"
        )
        floor = RECENT_START - 10 * cursor.DAY_MS
        with tempfile.TemporaryDirectory() as directory:
            db = _state_db(directory, "token")
            http = MockHttp(lambda request: csv_body)
            with patch.object(cursor, "urlopen", http), \
                    patch.object(cursor, "_now_ms", lambda: NOW), \
                    patch.object(cursor, "BACKFILL_BUDGET_MS", 10 ** 9), \
                    patch.object(cursor, "BACKFILL_FLOOR", floor):
                first = cursor.parse(UsageSource(path=db))
                first_csv = http.by_endpoint("/api/dashboard/export-usage-events-csv")
                self.assertEqual(len(first_csv), 3)
                ranges = []
                for request in first_csv:
                    query = parse_qs(urlparse(request.full_url).query)
                    ranges.append((int(query["startDate"][0]), int(query["endDate"][0])))
                self.assertEqual(ranges[0], (RECENT_START, NOW))
                self.assertEqual(ranges[1], (RECENT_START - 7 * cursor.DAY_MS, RECENT_START - 1))
                self.assertEqual(ranges[2], (floor, RECENT_START - 7 * cursor.DAY_MS - 1))
                self.assertLessEqual(ranges[0][1] - ranges[0][0], 7 * cursor.DAY_MS + cursor.HALF_HOUR_MS)
                for start, end in ranges[1:]:
                    self.assertLessEqual(end - start + 1, 7 * cursor.DAY_MS)
                self.assertEqual(len(first.events), 1)

                http.requests.clear()
                second = cursor.parse(UsageSource(path=db))
                second_csv = http.by_endpoint("/api/dashboard/export-usage-events-csv")
                self.assertEqual(len(second_csv), 1)
                query = parse_qs(urlparse(second_csv[0].full_url).query)
                self.assertEqual(query["startDate"], [str(RECENT_START)])
                self.assertEqual(query["endDate"], [str(NOW)])
                self.assertEqual(len(second.events), 1)

    def test_header_only_csv_falls_back_to_dashboard_events(self) -> None:
        header_only = "Date,Model,Input (w/ Cache Write),Output Tokens\n"
        event_ms = NOW - 60_000
        events_body = json.dumps({
            "usageEventsDisplay": [{
                "usageEventId": "evt-1",
                "timestamp": str(event_ms),
                "model": "auto",
                "tokenUsage": {
                    "inputTokens": 10,
                    "cacheWriteTokens": 5,
                    "cacheReadTokens": 3,
                    "outputTokens": 7,
                },
            }],
            "totalUsageEventsCount": 1,
        })
        with tempfile.TemporaryDirectory() as directory:
            db = _state_db(directory, "token")
            http = MockHttp(
                lambda request: (
                    header_only
                    if urlparse(request.full_url).path.endswith(
                        "/api/dashboard/export-usage-events-csv")
                    else events_body
                )
            )
            with patch.object(cursor, "urlopen", http), \
                    patch.object(cursor, "_now_ms", lambda: NOW), \
                    patch.object(cursor, "BACKFILL_BUDGET_MS", 0):
                result = cursor.parse(UsageSource(path=db))
        self.assertTrue(result.skipped)
        self.assertEqual(len(result.events), 1)
        event = result.events[0]
        self.assertEqual(event.model, "auto")
        self.assertEqual(
            (event.prompt_tokens, event.completion_tokens,
             event.cache_read_tokens, event.total_tokens, event.requested_at),
            (18, 7,3, 25, "2026-12-18T12:14:00Z"),
        )
        self.assertTrue(any("CSV 导出不可用" in warning and "补回" in warning
                            for warning in result.warnings))
        event_requests = http.by_endpoint("/api/dashboard/get-filtered-usage-events")
        self.assertEqual(len(event_requests), 1)
        self.assertEqual(event_requests[0].get_method(), "POST")
        payload = json.loads(event_requests[0].data.decode("utf-8"))
        self.assertEqual(payload["page"], 1)
        self.assertEqual(payload["pageSize"], 1000)
        self.assertEqual(payload["startDate"], str(NOW - 7 * cursor.DAY_MS))
        self.assertEqual(payload["endDate"], str(NOW))

    def test_unusable_csv_header_sentinel_warns_and_keeps_state(self) -> None:
        bad_csv = (
            "Date,Input (w/ Cache Write),Output Tokens\n"
            "2026-12-18T11:00:00Z,10,20\n"
        )
        with tempfile.TemporaryDirectory() as directory:
            db = _state_db(directory, "token")
            http = MockHttp(lambda request: bad_csv)
            with patch.object(cursor, "urlopen", http), \
                    patch.object(cursor, "_now_ms", lambda: NOW), \
                    patch.object(cursor, "BACKFILL_BUDGET_MS", 0):
                result = cursor.parse(UsageSource(path=db))
        self.assertTrue(result.skipped)
        self.assertEqual(result.events, ())
        self.assertTrue(any("导出表头与预期不符" in warning for warning in result.warnings))

    def test_billing_v2_pages_rows_and_maps_tokens(self) -> None:
        token = _jwt("auth0|user-123")
        header_only = "Date,Model,Input (w/ Cache Write),Output Tokens\n"
        row1_time = _iso(NOW - 3 * cursor.HOUR_MS)
        row3_time = _iso(NOW - cursor.HOUR_MS)
        billing_requests = []

        def handler(request):
            parsed = urlparse(request.full_url)
            if parsed.path.endswith("/api/dashboard/export-usage-events-csv"):
                return header_only
            if parsed.path.endswith("/api/dashboard/v2/query-billing-items"):
                query = parse_qs(parsed.query)
                billing_requests.append((request, query))
                if query.get("cursor") != ["next+/="]:
                    return json.dumps({
                        "data": [
                            {
                                "billingItemId": "b1",
                                "eventTime": row1_time,
                                "product": "cursor",
                                "chargeCategory": "usage",
                                "displayExtras": {"model": "cursor-grok-4.6-medium"},
                                "usage": {
                                    "prompt-text-tokens": "100",
                                    "cache-write-text-tokens": "5",
                                    "cached-prompt-text-tokens": "20",
                                    "completion-text-tokens": "7",
                                },
                            },
                            {
                                "billingItemId": "b2",
                                "eventTime": row1_time,
                                "product": "other",
                                "chargeCategory": "usage",
                                "displayExtras": {"model": "ignored"},
                                "usage": {"prompt-text-tokens": 999},
                            },
                            {
                                "billingItemId": "b4",
                                "eventTime": row1_time,
                                "product": "cursor",
                                "chargeCategory": "usage",
                                "displayExtras": {},
                                "usage": {"prompt-text-tokens": 12, "completion-text-tokens": 1},
                            },
                        ],
                        "pagination": {"nextCursor": "next+/="},
                    })
                return json.dumps({
                    "data": [
                        {
                            "billingItemId": "b3",
                            "eventTime": row3_time,
                            "product": "cursor",
                            "chargeCategory": "usage",
                            "displayExtras": {"model": "cursor-grok-4.6-fast"},
                            "usage": {
                                "prompt-text-tokens": 10,
                                "completion-text-tokens": 2,
                            },
                        },
                        {
                            "billingItemId": "b1",
                            "eventTime": row1_time,
                            "product": "cursor",
                            "chargeCategory": "usage",
                            "displayExtras": {"model": "cursor-grok-4.6-medium"},
                            "usage": {"prompt-text-tokens": 100},
                        },
                        {
                            "billingItemId": "b5",
                            "eventTime": row3_time,
                            "product": "cursor",
                            "chargeCategory": "subscription",
                            "usage": {"prompt-text-tokens": 500},
                        },
                    ],
                    "pagination": {},
                })
            raise AssertionError(f"unexpected request {request.full_url}")

        with tempfile.TemporaryDirectory() as directory:
            db = _state_db(directory, token)
            http = MockHttp(handler)
            with patch.object(cursor, "urlopen", http), \
                    patch.object(cursor, "_now_ms", lambda: NOW), \
                    patch.object(cursor, "BACKFILL_BUDGET_MS", 0):
                result = cursor.parse(UsageSource(path=db))

        self.assertEqual(len(billing_requests), 2)
        first_request, first_query = billing_requests[0]
        self.assertEqual(first_query["scope"], ["user"])
        self.assertEqual(first_query["product"], ["cursor"])
        self.assertEqual(first_query["pageSize"], ["500"])
        self.assertEqual(first_query["startTime"], [_iso(RECENT_START)])
        self.assertEqual(first_query["endTime"], [_iso(NOW)])
        self.assertEqual(billing_requests[1][1]["cursor"], ["next+/="])
        headers = {key.lower(): value for key, value in first_request.header_items()}
        self.assertEqual(
            headers["cookie"],
            f"WorkosCursorSessionToken=user-123%3A%3A{token}",
        )
        self.assertEqual(headers["x-cursor-dashboard-surface"], "v2")
        self.assertIn("application/json", headers["accept"])

        by_model = {event.model: event for event in result.events}
        self.assertEqual(set(by_model), {"cursor-grok-4.6-medium", "cursor-grok-4.6-fast"})
        medium = by_model["cursor-grok-4.6-medium"]
        self.assertEqual(
            (medium.prompt_tokens, medium.completion_tokens,
             medium.cache_read_tokens, medium.total_tokens),
            (125, 7, 20, 132),
        )
        fast = by_model["cursor-grok-4.6-fast"]
        self.assertEqual(
            (fast.prompt_tokens, fast.completion_tokens,
             fast.cache_read_tokens, fast.total_tokens),
            (10, 2, 0, 12),
        )
        self.assertTrue(any("跳过 1 条" in warning for warning in result.warnings))

    def test_billing_v2_failure_falls_back_to_events(self) -> None:
        token = _jwt("auth0|user-123")
        header_only = "Date,Model,Input (w/ Cache Write),Output Tokens\n"
        events_body = json.dumps({
            "usageEventsDisplay": [{
                "timestamp": str(NOW - 120_000),
                "model": "default",
                "tokenUsage": {"outputTokens": 9},
            }],
        })

        def handler(request):
            parsed = urlparse(request.full_url)
            if parsed.path.endswith("/api/dashboard/export-usage-events-csv"):
                return header_only
            if parsed.path.endswith("/api/dashboard/v2/query-billing-items"):
                return "not-json"
            if parsed.path.endswith("/api/dashboard/get-filtered-usage-events"):
                return events_body
            raise AssertionError(request.full_url)

        with tempfile.TemporaryDirectory() as directory:
            db = _state_db(directory, token)
            http = MockHttp(handler)
            with patch.object(cursor, "urlopen", http), \
                    patch.object(cursor, "_now_ms", lambda: NOW), \
                    patch.object(cursor, "BACKFILL_BUDGET_MS", 0):
                result = cursor.parse(UsageSource(path=db))
        self.assertTrue(result.skipped)
        self.assertEqual([(event.model, event.completion_tokens)
                          for event in result.events], [("default", 9)])
        self.assertTrue(any("CSV 导出不可用" in warning for warning in result.warnings))

    def test_recent_csv_ignores_rows_outside_rolling_window(self) -> None:
        csv_body = (
            "Date,Model,Input (w/ Cache Write),Output Tokens\n"
            f"{_iso(NOW - 10 * cursor.DAY_MS)},old-model,10,4\n"
            f"{_iso(NOW - cursor.HOUR_MS)},recent-model,20,5\n"
        )
        with tempfile.TemporaryDirectory() as directory:
            db = _state_db(directory, "token")
            http = MockHttp(lambda request: csv_body)
            with patch.object(cursor, "urlopen", http), \
                    patch.object(cursor, "_now_ms", lambda: NOW), \
                    patch.object(cursor, "BACKFILL_BUDGET_MS", 0):
                result = cursor.parse(UsageSource(path=db))
        self.assertEqual([event.model for event in result.events], ["recent-model"])

    def test_pinned_billing_csv_probe_reuses_form_and_survives_rejection(self) -> None:
        token = _jwt("auth0|user-123")
        header_only = "Date,Model,Input (w/ Cache Write),Output Tokens\n"
        later = NOW + 2 * cursor.DAY_MS

        def billing_body(item_id: str, at_ms: int, model: str) -> str:
            return json.dumps({
                "data": [{
                    "billingItemId": item_id,
                    "eventTime": _iso(at_ms),
                    "product": "cursor",
                    "chargeCategory": "usage",
                    "displayExtras": {"model": model},
                    "usage": {"prompt-text-tokens": 10, "completion-text-tokens": 2},
                }],
                "pagination": {},
            })

        phase = {"pinned": False}
        csv_calls = []

        def handler(request):
            path = urlparse(request.full_url).path
            if path.endswith("/api/dashboard/export-usage-events-csv"):
                csv_calls.append(request)
                if not phase["pinned"]:
                    return header_only
                raise HTTPError(request.full_url, 401, "Unauthorized", {}, None)
            if path.endswith("/api/dashboard/v2/query-billing-items"):
                if not phase["pinned"]:
                    return billing_body("b1", NOW - 3 * cursor.HOUR_MS, "cursor-pinned")
                return billing_body(
                    "b2", later - cursor.HOUR_MS, "cursor-pinned-later")
            raise AssertionError(request.full_url)

        with tempfile.TemporaryDirectory() as directory:
            db = _state_db(directory, token)
            http = MockHttp(handler)
            with patch.object(cursor, "urlopen", http), \
                    patch.object(cursor, "_now_ms", lambda: NOW), \
                    patch.object(cursor, "BACKFILL_BUDGET_MS", 0):
                first = cursor.parse(UsageSource(path=db))
            self.assertEqual([event.model for event in first.events], ["cursor-pinned"])
            csv_calls.clear()
            phase["pinned"] = True
            with patch.object(cursor, "urlopen", http), \
                    patch.object(cursor, "_now_ms", lambda: later), \
                    patch.object(cursor, "BACKFILL_BUDGET_MS", 0):
                second = cursor.parse(UsageSource(path=db))
        self.assertEqual(len(csv_calls), 1)
        self.assertEqual(
            [event.model for event in second.events], ["cursor-pinned-later"])
        self.assertFalse(second.skipped)
        state = cursor._load_state(str(db))
        self.assertEqual(
            state["billingCsvChecks"]["auth0|user-123"]["form"], 1)


class CursorImportEndToEndTest(AppDatabaseTestCase):
    def setUp(self) -> None:
        super().setUp()
        cursor.reset_state()

    def tearDown(self) -> None:
        cursor.reset_state()
        super().tearDown()

    def test_import_once_writes_rows_and_second_import_is_idempotent(self) -> None:
        token = _jwt("auth0|user-123")
        csv_body = (
            "Date,Model,Input (w/ Cache Write),Input (w/o Cache Write),"
            "Cache Read,Output Tokens\n"
            "2026-12-18T11:00:00Z,cursor-model-a,10,5,3,7\n"
            "2026-12-18T11:05:00Z,cursor-model-b,20,0,0,2\n"
        )
        with tempfile.TemporaryDirectory() as directory:
            db = _state_db(directory, sqlite3.Binary(token.encode("utf-16-le")))
            software = self.proxy_database()
            software_id = software.create_agent_software({
                "name": "cursor-agent",
                "agent_kind": "cursor",
                "config": {"data_root": str(db)},
            })
            sources = cursor.discover({"config": {"data_root": str(db)}})
            self.assertEqual([item.path for item in sources], [db])

            http = MockHttp(lambda request: csv_body)
            with patch.object(cursor, "urlopen", http), \
                    patch.object(cursor, "_now_ms", lambda: NOW), \
                    patch.object(cursor, "BACKFILL_BUDGET_MS", 0):
                first = import_once(software)
                second = import_once(software)

            self.assertEqual(first, 2)
            self.assertEqual(second, 0)
            with sqlite_connection(self.proxy_path) as connection:
                rows = connection.execute(
                    "SELECT agent_software_id,model,prompt_tokens,completion_tokens,"
                    "cache_read_tokens,total_tokens,requested_at FROM request_log "
                    "WHERE event_id LIKE 'cursor:%' ORDER BY requested_at"
                ).fetchall()
                count = connection.execute(
                    "SELECT count(*) FROM request_log WHERE event_id LIKE 'cursor:%'"
                ).fetchone()[0]
            self.assertEqual(count, 2)
            self.assertEqual([tuple(row) for row in rows], [
                (software_id, "cursor-model-a", 18, 7, 3, 25, "2026-12-18T11:00:00Z"),
                (software_id, "cursor-model-b", 20, 2, 0, 22, "2026-12-18T11:05:00Z"),
            ])

    def test_encrypted_token_import_does_not_abort_the_pass(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            db = _state_db(directory, "cursor-safe-storage:v2:ZW5jcnlwdGVk")
            software = self.proxy_database()
            software_id = software.create_agent_software({
                "name": "cursor-agent",
                "agent_kind": "cursor",
                "config": {"data_root": str(db)},
            })
            with patch.object(
                cursor, "urlopen",
                side_effect=AssertionError("encrypted token must not send a request"),
            ):
                inserted = import_once(software)
            self.assertEqual(inserted, 0)
            with sqlite_connection(self.proxy_path) as connection:
                row = connection.execute(
                    "SELECT last_error FROM agent_software_runtime WHERE software_id=?",
                    (software_id,),
                ).fetchone()
            self.assertIsNotNone(row)
            self.assertIn("加密", row[0])


if __name__ == "__main__":
    unittest.main()
