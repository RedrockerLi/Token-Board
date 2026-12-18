"""SQLite WAL safety for the agent usage parse cache (audit U01).

A SQLite transaction reaches the WAL before it becomes visible to a concurrent
reader.  A cached parse keyed only by file stats can therefore freeze the old
rows; a non-empty ``-wal`` or ``-journal`` sidecar must disable the cache for
that SQLite source.  Non-SQLite sources keep their normal stat cache.
"""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

from app.services.agent_usage import importer, parse_cache
from app.services.agent_usage.importer import import_once
from app.services.agent_usage.ir import ParseBatch, UsageEvent, UsageSource
from app.services.agent_usage.skeleton import AdapterSpec
from app.tests.support import AppDatabaseTestCase, sqlite_connection


def _sidecar(path: Path, suffix: str) -> Path:
    return Path(str(path) + suffix)


class SourceFingerprintSqliteTest(unittest.TestCase):
    def setUp(self) -> None:
        self._directory = tempfile.TemporaryDirectory()
        self.root = Path(self._directory.name)

    def tearDown(self) -> None:
        self._directory.cleanup()

    def _create_sqlite(self, name: str = "state.db") -> Path:
        path = self.root / name
        with sqlite_connection(path) as connection:
            connection.execute("CREATE TABLE usage (id INTEGER PRIMARY KEY)")
        return path

    def test_nonempty_wal_or_journal_disables_fingerprint(self) -> None:
        path = self._create_sqlite()
        self.assertIsNotNone(parse_cache.source_fingerprint(path))

        wal = _sidecar(path, "-wal")
        wal.write_bytes(b"sqlite-wal-frames")
        self.assertIsNone(parse_cache.source_fingerprint(path),
                          "non-empty -wal must disable the parse cache")

        # An empty -wal (checkpointed/idle store) and a non-empty -shm do not
        # hide committed rows, so caching remains allowed.
        wal.write_bytes(b"")
        self.assertIsNotNone(parse_cache.source_fingerprint(path))
        shm = _sidecar(path, "-shm")
        shm.write_bytes(b"wal-index")
        self.assertIsNotNone(parse_cache.source_fingerprint(path))
        shm.unlink()
        wal.unlink()

        journal = _sidecar(path, "-journal")
        journal.write_bytes(b"rollback-journal-header")
        self.assertIsNone(parse_cache.source_fingerprint(path),
                          "non-empty -journal must disable the parse cache")

    def test_sqlite_magic_is_detected_without_a_sqlite_suffix(self) -> None:
        path = self.root / "store"
        path.write_bytes(b"SQLite format 3\x00" + b"\x00" * 100)
        self.assertIsNotNone(parse_cache.source_fingerprint(path))
        _sidecar(path, "-wal").write_bytes(b"frames")
        self.assertIsNone(parse_cache.source_fingerprint(path))

    def test_non_sqlite_source_ignores_sidecar_names(self) -> None:
        path = self.root / "session.jsonl"
        path.write_text("{}\n", encoding="utf-8")
        _sidecar(path, "-wal").write_bytes(b"not-a-sqlite-wal")
        _sidecar(path, "-journal").write_bytes(b"not-a-sqlite-journal")
        self.assertIsNotNone(
            parse_cache.source_fingerprint(path),
            "a non-SQLite source must keep its stat cache")

    @unittest.skipUnless(hasattr(os, "symlink"), "symlinks are unavailable")
    def test_symlinked_sqlite_reads_target_sidecars(self) -> None:
        target = self._create_sqlite("real.db")
        link = self.root / "link.db"
        link.symlink_to(target)
        self.assertIsNotNone(parse_cache.source_fingerprint(link))
        _sidecar(target, "-wal").write_bytes(b"target-wal-frames")
        self.assertIsNone(
            parse_cache.source_fingerprint(link),
            "sidecars live beside the symlink target, not beside the link")


class _CacheSourceAdapter:
    KIND = "codex"

    def __init__(self, path: Path) -> None:
        self.path = path
        self.parse_calls = 0

    def parse(self, item: UsageSource, stop_event=None, **_kwargs) -> ParseBatch:
        self.parse_calls += 1
        marker = item.path.read_text(encoding="utf-8").strip()
        event = UsageEvent(
            model="cache-model", prompt_tokens=10, completion_tokens=5,
            cache_read_tokens=2, total_tokens=15,
            requested_at="2026-08-13T01:00:00Z",
            event_id=f"cache-wal:{marker}")
        return ParseBatch.from_events([event], 1)

    def spec(self) -> AdapterSpec:
        def discover(software, stop_event=None):
            return [UsageSource(path=self.path, key=str(self.path))]

        return AdapterSpec(kind=self.KIND, discover=discover,
                           parse=self.parse, always_scan=True,
                           parse_cache=True)


class ParseCacheSidecarImportTest(AppDatabaseTestCase):
    def setUp(self) -> None:
        super().setUp()
        parse_cache.reset()
        self._sources = tempfile.TemporaryDirectory()
        self.root_sources = Path(self._sources.name)
        self._software_id = self.proxy_database().create_agent_software({
            "name": "parse-cache-wal-agent", "agent_kind": "codex",
            "config": {},
        })

    def tearDown(self) -> None:
        parse_cache.reset()
        self._sources.cleanup()
        super().tearDown()

    def _import(self, adapter: _CacheSourceAdapter) -> int:
        original = (importer.get_adapter, importer.get_adapter_spec)
        importer.get_adapter = lambda kind: adapter
        importer.get_adapter_spec = lambda kind: adapter.spec()
        try:
            return importer._import_software(
                self.proxy_database(),
                {"id": self._software_id, "agent_kind": "codex"},
                None)
        finally:
            importer.get_adapter, importer.get_adapter_spec = original

    def test_nonempty_wal_does_not_store_or_replay(self) -> None:
        source_path = self.root_sources / "state.db"
        source_path.write_text("first\n", encoding="utf-8")
        wal = _sidecar(source_path, "-wal")
        wal.write_bytes(b"pending-transaction")
        adapter = _CacheSourceAdapter(source_path)

        self.assertEqual(self._import(adapter), 1)
        self.assertEqual(self._import(adapter), 0)
        self.assertEqual(adapter.parse_calls, 2,
                         "a non-empty WAL must force a fresh parse every pass")
        stats = parse_cache.stats()
        self.assertEqual(stats["stores"], 0)
        self.assertEqual(stats["hits"], 0)

        # Once the WAL is gone the store is readable under a stable stat again.
        wal.unlink()
        self.assertEqual(self._import(adapter), 0)
        self.assertEqual(self._import(adapter), 0)
        self.assertEqual(adapter.parse_calls, 3)
        stats = parse_cache.stats()
        self.assertEqual(stats["stores"], 1)
        self.assertEqual(stats["hits"], 1)

    def test_source_without_wal_still_hits_cache(self) -> None:
        source_path = self.root_sources / "state.db"
        source_path.write_text("first\n", encoding="utf-8")
        adapter = _CacheSourceAdapter(source_path)

        self.assertEqual(self._import(adapter), 1)
        self.assertEqual(self._import(adapter), 0)
        self.assertEqual(adapter.parse_calls, 1)
        stats = parse_cache.stats()
        self.assertEqual(stats["stores"], 1)
        self.assertEqual(stats["hits"], 1)

    def test_non_sqlite_source_with_sidecars_still_hits_cache(self) -> None:
        source_path = self.root_sources / "session.jsonl"
        source_path.write_text("first\n", encoding="utf-8")
        _sidecar(source_path, "-wal").write_bytes(b"unrelated-sidecar")
        adapter = _CacheSourceAdapter(source_path)

        self.assertEqual(self._import(adapter), 1)
        self.assertEqual(self._import(adapter), 0)
        self.assertEqual(adapter.parse_calls, 1)
        stats = parse_cache.stats()
        self.assertEqual(stats["stores"], 1)
        self.assertEqual(stats["hits"], 1)


class DevinWALImportTest(AppDatabaseTestCase):
    """End-to-end fixture: import_once reads a live WAL store into request_log."""

    def setUp(self) -> None:
        super().setUp()
        parse_cache.reset()
        self._sources = tempfile.TemporaryDirectory()
        self.db_path = Path(self._sources.name) / "sessions.db"

    def tearDown(self) -> None:
        parse_cache.reset()
        self._sources.cleanup()
        super().tearDown()

    def _open_wal_fixture(self) -> sqlite3.Connection:
        writer = sqlite3.connect(self.db_path)
        try:
            mode = writer.execute("PRAGMA journal_mode=WAL").fetchone()[0]
            if str(mode).lower() != "wal":
                writer.close()
                self.skipTest("SQLite WAL mode is unavailable in this environment")
            # Keep the committed pages in the WAL for the duration of the test.
            writer.execute("PRAGMA wal_autocheckpoint=0")
            writer.execute(
                "CREATE TABLE sessions ("
                "id TEXT PRIMARY KEY, working_directory TEXT NOT NULL, "
                "model TEXT NOT NULL)")
            writer.execute(
                "CREATE TABLE message_nodes ("
                "row_id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "session_id TEXT NOT NULL, node_id INTEGER NOT NULL, "
                "chat_message TEXT NOT NULL, created_at INTEGER NOT NULL)")
            writer.execute(
                "INSERT INTO sessions VALUES ('devin-s1', '/work/devin-project', "
                "'swe-2-high')")
            chat = {
                "message_id": "msg-1",
                "role": "assistant",
                "metadata": {
                    "created_at": "2026-09-18T10:00:00Z",
                    "generation_model": "claude-3-7-sonnet",
                    "metrics": {
                        "input_tokens": 120,
                        "output_tokens": 35,
                        "cache_read_tokens": 40,
                        "cache_creation_tokens": 10,
                    },
                },
            }
            writer.execute(
                "INSERT INTO message_nodes VALUES (1, 'devin-s1', 1, ?, 1789525600)",
                (json.dumps(chat),))
            writer.commit()
        except BaseException:
            writer.close()
            raise
        return writer

    def _request_rows(self) -> list[tuple]:
        with sqlite_connection(self.proxy_path) as connection:
            rows = connection.execute(
                "SELECT model,prompt_tokens,completion_tokens,"
                "cache_read_tokens,total_tokens,requested_at "
                "FROM request_log WHERE event_id LIKE 'devin:%' "
                "ORDER BY requested_at").fetchall()
        return [tuple(row) for row in rows]

    def test_wal_fixture_imports_rows_and_is_idempotent(self) -> None:
        writer = self._open_wal_fixture()
        try:
            wal = _sidecar(self.db_path, "-wal")
            self.assertGreater(wal.stat().st_size, 0,
                               "fixture must leave committed rows in the WAL")
            database = self.proxy_database()
            database.create_agent_software({
                "name": "devin-agent", "agent_kind": "devin",
                "config": {"data_root": str(self.db_path)},
            })

            self.assertEqual(import_once(database), 1)
            self.assertEqual(import_once(database), 0)

            expected = [(
                "claude-3-7-sonnet", 170, 35, 40, 205,
                "2026-09-18T10:00:00Z",
            )]
            self.assertEqual(self._request_rows(), expected)
            stats = parse_cache.stats()
            self.assertEqual(stats["stores"], 0,
                             "a live WAL must not populate the parse cache")
            self.assertEqual(stats["hits"], 0)
        finally:
            writer.close()

        wal = _sidecar(self.db_path, "-wal")
        if wal.exists() and wal.stat().st_size > 0:
            # Some VFS/checkpoint configurations retain the WAL after close;
            # truncate it so the second phase exercises the cacheable state.
            checkpoint = sqlite3.connect(self.db_path)
            try:
                checkpoint.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            finally:
                checkpoint.close()
        self.assertTrue(not wal.exists() or wal.stat().st_size == 0,
                        "the fixture must be left without a pending WAL")

        # Devin aggregates multiple stores, so its parse cache stays disabled;
        # the checkpointed database still imports idempotently.
        self.assertEqual(import_once(database), 0)
        self.assertEqual(import_once(database), 0)
        self.assertEqual(self._request_rows(), expected)
        stats = parse_cache.stats()
        self.assertEqual(stats["stores"], 0)
        self.assertEqual(stats["hits"], 0)


if __name__ == "__main__":
    unittest.main()
