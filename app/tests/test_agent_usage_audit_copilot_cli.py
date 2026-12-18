"""U12: Copilot CLI per-call ``session.usage_record`` adapter audit tests."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from app.services.agent_usage.adapters import copilot_cli
from app.services.agent_usage.importer import import_once
from app.tests.support import AppDatabaseTestCase, sqlite_connection


def _write_events(root: Path, events: list[dict], session: str = "session-1") -> Path:
    path = root / session / "events.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "\n".join(json.dumps(event) for event in events) + "\n",
        encoding="utf-8",
    )
    return path


def _usage_record(record_id: str | None, timestamp: str, usage: dict,
                  event_id: str | None = None) -> dict:
    event = {
        "type": "session.usage_record",
        "timestamp": timestamp,
        "data": {"usage": usage},
    }
    if record_id is not None:
        event["id"] = record_id
    if event_id is not None:
        event["id"] = event_id
    return event


class CopilotCliUsageRecordTest(unittest.TestCase):
    def test_two_usage_records_with_model_change_use_exact_token_details(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "session-state"
            _write_events(root, [
                {"type": "session.start", "timestamp": "2026-10-10T09:07:56Z",
                 "data": {"context": {"gitRoot": "/work/copilot-demo"}}},
                _usage_record("u1", "2026-10-10T09:08:03Z", {
                    "model": "gpt-5-mini",
                    "inputTokens": 25301, "outputTokens": 85,
                    "cacheReadTokens": 7680, "cacheWriteTokens": 0,
                    "copilotUsage": {"tokenDetails": [
                        {"tokenType": "input", "tokenCount": 17621},
                        {"tokenType": "cache_read", "tokenCount": 7680},
                        {"tokenType": "cache_write", "tokenCount": 0},
                        {"tokenType": "output", "tokenCount": 85},
                    ]},
                }),
                {"type": "session.model_change",
                 "data": {"newModel": "claude-sonnet-4.5"}},
                _usage_record("u2", "2026-10-10T09:10:00Z", {
                    "model": "stale-wire-model",
                    "inputTokens": 127, "outputTokens": 5,
                    "cacheReadTokens": 20, "cacheWriteTokens": 7,
                    "copilotUsage": {"tokenDetails": [
                        {"tokenType": "input", "tokenCount": 100},
                        {"tokenType": "cache_read", "tokenCount": 20},
                        {"tokenType": "cache_write", "tokenCount": 7},
                        {"tokenType": "output", "tokenCount": 5},
                    ]},
                }),
                # A shutdown summary in the same session must not be added on top.
                {"type": "session.shutdown", "timestamp": "2026-10-10T09:11:00Z",
                 "data": {"modelMetrics": {
                     "gpt-5-mini": {"usage": {
                         "inputTokens": 9999, "cacheReadTokens": 1,
                         "outputTokens": 99,
                     }},
                 }}},
            ])

            items = copilot_cli.discover({"config": {"data_root": str(root)}})
            self.assertEqual(len(items), 1)
            parsed = copilot_cli.parse(items[0])

            self.assertFalse(parsed.skipped)
            self.assertEqual(len(parsed.events), 2)
            first, second = parsed.events
            self.assertEqual(
                (first.model, first.prompt_tokens, first.completion_tokens,
                 first.cache_read_tokens, first.total_tokens,
                 first.requested_at, first.project, first.session_id),
                ("gpt-5-mini", 25301, 85, 7680, 25386,
                 "2026-10-10T09:08:03Z", "copilot-demo", "session-1"),
            )
            # prompt = fresh input 100 + cache write 7 + cache read 20.
            self.assertEqual(
                (second.model, second.prompt_tokens, second.completion_tokens,
                 second.cache_read_tokens, second.total_tokens,
                 second.requested_at, second.project, second.session_id),
                ("claude-sonnet-4.5", 127, 5, 20, 132,
                 "2026-10-10T09:10:00Z", "copilot-demo", "session-1"),
            )
            self.assertEqual(
                (first.event_id, second.event_id),
                ("copilot-cli:session:session-1:u1",
                 "copilot-cli:session:session-1:u2"),
            )
            # Reparsing the same source yields the same stable identities.
            reparsed = copilot_cli.parse(items[0])
            self.assertEqual(
                [event.event_id for event in reparsed.events],
                [first.event_id, second.event_id],
            )

    def test_record_identity_falls_back_to_accounting_sequence(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "session-state"
            _write_events(root, [
                _usage_record(None, "2026-10-10T09:08:03Z", {
                    "model": "gpt-5-mini",
                    "inputTokens": 3,
                    "copilotUsage": {"tokenDetails": [
                        {"tokenType": "input", "tokenCount": 3},
                        {"tokenType": "output", "tokenCount": 1},
                    ]},
                    "accounting": {"sequence": 7},
                }),
            ])

            items = copilot_cli.discover({"config": {"data_root": str(root)}})
            parsed = copilot_cli.parse(items[0])

            self.assertEqual(len(parsed.events), 1)
            self.assertEqual(parsed.events[0].event_id,
                             "copilot-cli:session:session-1:seq7")

    def test_usage_record_without_token_details_folds_cache_into_prompt(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "session-state"
            _write_events(root, [
                _usage_record("u1", "2026-10-10T09:08:03Z", {
                    "model": "gpt-5-mini",
                    # inputTokens is inclusive of cache read and cache write.
                    "inputTokens": 100, "outputTokens": 7,
                    "cacheReadTokens": 20, "cacheWriteTokens": 5,
                }),
            ])

            items = copilot_cli.discover({"config": {"data_root": str(root)}})
            parsed = copilot_cli.parse(items[0])

            self.assertEqual(len(parsed.events), 1)
            event = parsed.events[0]
            self.assertEqual(
                (event.model, event.prompt_tokens, event.completion_tokens,
                 event.cache_read_tokens, event.total_tokens),
                ("gpt-5-mini", 100, 7, 20, 107),
            )

    def test_shutdown_only_legacy_file_still_parses(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "session-state"
            _write_events(root, [
                {"type": "session.start", "timestamp": "2026-09-20T15:00:00Z",
                 "data": {"context": {"gitRoot": "/work/copilot-demo"}}},
                {"type": "session.shutdown", "timestamp": "2026-09-20T15:01:00Z",
                 "data": {"modelMetrics": {
                     "gpt-5-codex": {"usage": {
                         "inputTokens": 100, "cacheReadTokens": 20,
                         "cacheWriteTokens": 5, "outputTokens": 7,
                     }},
                 }}},
            ])

            items = copilot_cli.discover({"config": {"data_root": str(root)}})
            parsed = copilot_cli.parse(items[0])

            self.assertEqual(len(parsed.events), 1)
            event = parsed.events[0]
            self.assertEqual(
                (event.model, event.prompt_tokens, event.completion_tokens,
                 event.cache_read_tokens, event.total_tokens,
                 event.project, event.session_id),
                ("gpt-5-codex", 100, 7, 20, 107,
                 "copilot-demo", "session-1"),
            )
            self.assertEqual(
                event.event_id,
                f"copilot-cli:{items[0].state_key}:2:gpt-5-codex",
            )

    def test_empty_usage_record_is_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "session-state"
            _write_events(root, [
                _usage_record("zero", "2026-10-10T09:08:03Z", {"model": "m"}),
            ])

            items = copilot_cli.discover({"config": {"data_root": str(root)}})
            parsed = copilot_cli.parse(items[0])

            self.assertEqual(len(parsed.events), 0)


class CopilotCliImportTest(AppDatabaseTestCase):
    def test_import_once_writes_exact_rows_and_is_idempotent(self) -> None:
        root = Path(self._temporary.name) / "session-state"
        _write_events(root, [
            {"type": "session.start", "timestamp": "2026-10-10T09:07:56Z",
             "data": {"context": {"gitRoot": "/work/copilot-demo"}}},
            _usage_record("u1", "2026-10-10T09:08:03Z", {
                "model": "gpt-5-mini",
                "inputTokens": 25301, "outputTokens": 85,
                "cacheReadTokens": 7680, "cacheWriteTokens": 0,
                "copilotUsage": {"tokenDetails": [
                    {"tokenType": "input", "tokenCount": 17621},
                    {"tokenType": "cache_read", "tokenCount": 7680},
                    {"tokenType": "cache_write", "tokenCount": 0},
                    {"tokenType": "output", "tokenCount": 85},
                ]},
            }),
            {"type": "session.model_change",
             "data": {"newModel": "claude-sonnet-4.5"}},
            _usage_record("u2", "2026-10-10T09:10:00Z", {
                "model": "gpt-5-mini",
                "inputTokens": 127, "outputTokens": 5,
                "cacheReadTokens": 20, "cacheWriteTokens": 7,
                "copilotUsage": {"tokenDetails": [
                    {"tokenType": "input", "tokenCount": 100},
                    {"tokenType": "cache_read", "tokenCount": 20},
                    {"tokenType": "cache_write", "tokenCount": 7},
                    {"tokenType": "output", "tokenCount": 5},
                ]},
            }),
            {"type": "session.shutdown", "timestamp": "2026-10-10T09:11:00Z",
             "data": {"modelMetrics": {
                 "gpt-5-mini": {"usage": {
                     "inputTokens": 9999, "cacheReadTokens": 1,
                     "outputTokens": 99,
                 }},
             }}},
        ])

        database = self.proxy_database()
        database.create_agent_software({
            "name": "copilot-agent", "agent_kind": "copilot-cli",
            "config": {"data_root": str(root)},
        })

        self.assertEqual(import_once(database), 2)
        with sqlite_connection(self.proxy_path) as connection:
            rows = connection.execute(
                "SELECT event_id,model,prompt_tokens,completion_tokens,"
                "cache_read_tokens,total_tokens,requested_at,source_kind,status_code "
                "FROM request_log ORDER BY requested_at"
            ).fetchall()
        self.assertEqual(rows, [
            ("copilot-cli:session:session-1:u1", "gpt-5-mini",
             25301, 85, 7680, 25386, "2026-10-10T09:08:03Z", "import", 200),
            ("copilot-cli:session:session-1:u2", "claude-sonnet-4.5",
             127, 5, 20, 132, "2026-10-10T09:10:00Z", "import", 200),
        ])

        # Second run is idempotent: no duplicate rows.
        self.assertEqual(import_once(database), 0)
        with sqlite_connection(self.proxy_path) as connection:
            self.assertEqual(
                connection.execute(
                    "SELECT count(*) FROM request_log"
                ).fetchone()[0],
                2,
            )


if __name__ == "__main__":
    unittest.main()
