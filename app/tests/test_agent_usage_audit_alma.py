"""Alma 包容式 token 去重叠口径与端到端导入测试。

Alma 的 usage_records 存的是 AI SDK 的合计值：input_tokens 已包含
cached_input_tokens 与 cache_write_input_tokens，output_tokens 已包含
reasoning_tokens。适配器需在每行上减去重叠计数，再交给统一 IR 口径：
prompt = sent_input + cache_read，completion = sent_output + reasoning。
"""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from app.services.agent_usage import importer
from app.services.agent_usage.adapters import alma
from app.tests.support import AppDatabaseTestCase, sqlite_connection


def _create_usage_db(path: Path) -> None:
    with sqlite_connection(path) as connection:
        connection.execute(
            "CREATE TABLE workspaces (id INTEGER PRIMARY KEY, name TEXT) WITHOUT ROWID")
        connection.execute(
            "CREATE TABLE chat_threads (id TEXT PRIMARY KEY, workspace_id INTEGER) "
            "WITHOUT ROWID")
        connection.execute("""CREATE TABLE usage_records (
            timestamp TEXT, model TEXT, input_tokens INTEGER,
            output_tokens INTEGER, cached_input_tokens INTEGER,
            reasoning_tokens INTEGER, cache_write_input_tokens INTEGER,
            thread_id TEXT
        )""")
        connection.execute("INSERT INTO workspaces VALUES (1, 'alma-demo')")
        connection.execute("INSERT INTO chat_threads VALUES ('thread-1', 1)")


def _insert_usage(connection: sqlite3.Connection, *values) -> None:
    connection.execute(
        "INSERT INTO usage_records VALUES (?,?,?,?,?,?,?,?)", values)


class AlmaInclusiveTokenAccountingTest(unittest.TestCase):
    def _parse(self, rows) -> list:
        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / "chat_threads.db"
            _create_usage_db(db)
            with sqlite_connection(db) as connection:
                for row in rows:
                    _insert_usage(connection, *row)
            items = alma.discover({"config": {"data_root": str(db)}})
            self.assertEqual(len(items), 1)
            parsed = alma.parse(items[0])
            self.assertFalse(parsed.skipped)
            return list(parsed.events)

    def test_inclusive_input_and_output_are_deoverlapped(self) -> None:
        events = self._parse([
            ("2026-09-20T15:00:00Z", "provider:alma-model",
             100, 50, 80, 20, 10, "thread-1"),
        ])
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertEqual(event.model, "alma-model")
        # sent input = max(cache_write=10, 100 - cached=80) = 20
        # prompt = sent input 20 + cache_read 80 = 100 (raw input not doubled)
        self.assertEqual(event.prompt_tokens, 100)
        # completion = (raw output 50 - reasoning 20) + reasoning 20 = 50
        self.assertEqual(event.completion_tokens, 50)
        self.assertEqual(event.cache_read_tokens, 80)
        self.assertEqual(event.total_tokens, 150)
        self.assertEqual(event.requested_at, "2026-09-20T15:00:00Z")

    def test_empty_and_malformed_rows_are_skipped(self) -> None:
        events = self._parse([
            # All zero/NULL: no billable tokens.
            ("2026-09-20T15:00:00Z", "alma-model", 0, 0, 0, 0, 0, "thread-1"),
            ("2026-09-20T15:00:00Z", None, None, None, None, None, None, None),
            # Malformed token values coerce to zero and drop the row.
            ("2026-09-20T15:00:00Z", "alma-model",
             "bad", "oops", "-5", "", "nan", "thread-1"),
            # Malformed timestamp drops the row.
            ("not-a-timestamp", "alma-model", 100, 50, 80, 20, 10, "thread-1"),
            # Valid row after malformed ones still parses.
            ("2026-09-20T15:01:00Z", "alma-model",
             100, 50, 80, 20, 10, "thread-1"),
        ])
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].prompt_tokens, 100)
        self.assertEqual(events[0].completion_tokens, 50)
        self.assertEqual(events[0].cache_read_tokens, 80)

    def test_subtraction_never_goes_negative_and_keeps_cache_buckets(self) -> None:
        events = self._parse([
            # cached > input and reasoning > output: sent buckets clamp to 0,
            # cache read and reasoning remain visible.
            ("2026-09-20T15:00:00Z", "alma-model",
             10, 4, 80, 9, 0, "thread-1"),
            # cache_write exceeds residual input: cache_write floor wins.
            ("2026-09-20T15:01:00Z", "alma-model",
             100, 50, 80, 20, 30, "thread-1"),
        ])
        self.assertEqual(len(events), 2)
        first, second = events
        self.assertEqual(first.prompt_tokens, 80)
        self.assertEqual(first.completion_tokens, 9)
        self.assertEqual(first.cache_read_tokens, 80)
        self.assertEqual(first.total_tokens, 89)
        self.assertEqual(second.prompt_tokens, 110)
        self.assertEqual(second.completion_tokens, 50)
        self.assertEqual(second.cache_read_tokens, 80)
        self.assertEqual(second.total_tokens, 160)


class AlmaImportEndToEndTest(AppDatabaseTestCase):
    def test_import_once_maps_deoverlapped_tokens_and_is_idempotent(self) -> None:
        database = self.proxy_database()
        db = self.root / "alma" / "chat_threads.db"
        db.parent.mkdir(parents=True)
        _create_usage_db(db)
        with sqlite_connection(db) as connection:
            _insert_usage(
                connection, "2026-09-20T15:00:00Z", "provider:alma-model",
                100, 50, 80, 20, 10, "thread-1")
        software_id = database.create_agent_software({
            "name": "alma-agent", "agent_kind": "alma",
            "config": {"data_root": str(db)},
        })

        self.assertEqual(importer.import_once(self.proxy_database()), 1)

        with sqlite_connection(self.proxy_path) as connection:
            row = connection.execute(
                "SELECT model,prompt_tokens,completion_tokens,"
                "cache_read_tokens,total_tokens,requested_at "
                "FROM request_log WHERE agent_software_id=?",
                (software_id,),
            ).fetchone()
        self.assertEqual(tuple(row), (
            "alma-model", 100, 50, 80, 150, "2026-09-20T15:00:00Z"))

        # Second import is idempotent and leaves the account row unchanged.
        self.assertEqual(importer.import_once(self.proxy_database()), 0)
        with sqlite_connection(self.proxy_path) as connection:
            again = connection.execute(
                "SELECT count(*),max(prompt_tokens),max(completion_tokens),"
                "max(cache_read_tokens),max(total_tokens) "
                "FROM request_log WHERE agent_software_id=?",
                (software_id,),
            ).fetchone()
        self.assertEqual(tuple(again), (1, 100, 50, 80, 150))


if __name__ == "__main__":
    unittest.main()
