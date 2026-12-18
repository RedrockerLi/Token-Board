"""Qoder / Qoder CN adapter audit tests (U13).

Covered fixes:
* The IDE SQLite store may hold new rows in its ``-wal`` sidecar while the main
  ``local.db`` stat stays unchanged: adapters must re-scan (``ALWAYS_SCAN``) so
  a second import sees the new rows.
* An unreadable transcript must return ``skipped=True`` with a warning instead
  of an empty successful batch that lets the cursor advance.
* ``file://`` project URIs are URL-parsed and percent-decoded before taking the
  basename.
* Transcript records without ``cwd`` fall back to project ``unknown``.
"""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from app.services.agent_usage.adapters import qoder, qoder_cn
from app.services.agent_usage.common import timestamp
from app.services.agent_usage.importer import import_once
from app.services.agent_usage.ir import UsageSource
from app.services.agent_usage.registry import get_adapter_spec
from app.tests.support import AppDatabaseTestCase, sqlite_connection


def _create_ide_schema(conn: sqlite3.Connection, *, wal: bool = False) -> None:
    if wal:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA wal_autocheckpoint=0")
    conn.execute(
        "CREATE TABLE chat_message ("
        "id TEXT PRIMARY KEY, session_id TEXT, request_id TEXT, role TEXT, "
        "token_info TEXT, model_info TEXT, gmt_create INTEGER)"
    )
    conn.execute(
        "CREATE TABLE chat_session ("
        "session_id TEXT PRIMARY KEY, user_id TEXT, session_title TEXT, "
        "project_uri TEXT, project_name TEXT, preferred_model_info TEXT)"
    )


def _add_session(
    conn: sqlite3.Connection,
    session_id: str = "s1",
    project_uri: str = "file:///work/my-qoder-app",
    project_name: str = "my-qoder-app",
) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO chat_session VALUES (?,?,?,?,?,?)",
        (session_id, "u1", "Title", project_uri, project_name, ""),
    )


def _add_message(
    conn: sqlite3.Connection,
    row_id: str = "m1",
    *,
    session_id: str = "s1",
    prompt_tokens: int = 1000,
    cached_tokens: int = 200,
    completion_tokens: int = 50,
    model_key: str = "auto",
    created: int = 1788454780945,
    role: str = "assistant",
) -> None:
    token_info = json.dumps({
        "prompt_tokens": prompt_tokens,
        "cached_tokens": cached_tokens,
        "completion_tokens": completion_tokens,
    })
    model_info = json.dumps({"model_key": model_key})
    conn.execute(
        "INSERT INTO chat_message VALUES (?,?,?,?,?,?,?)",
        (row_id, session_id, f"r-{row_id}", role, token_info, model_info, created),
    )


def _transcript_line(
    *,
    message_id: str,
    session_id: str = "s-cli",
    timestamp: str = "2026-09-03T16:45:00Z",
    model: str = "auto",
    usage: dict | None = None,
    cwd: object = ...,
) -> str:
    record = {
        "type": "assistant",
        "sessionId": session_id,
        "timestamp": timestamp,
        "message": {
            "id": message_id,
            "model": model,
            "usage": usage if usage is not None else {
                "input_tokens": 500,
                "cache_creation_input_tokens": 100,
                "cache_read_input_tokens": 200,
                "output_tokens": 50,
            },
        },
    }
    if cwd is not ...:
        record["cwd"] = cwd
    return json.dumps(record)


def _transcript_source(path: Path, edition: str = "qoder") -> UsageSource:
    return UsageSource(
        path=path,
        key=f"{edition}:cli",
        context={"edition": edition, "source_type": "transcript"},
    )


class QoderParseAuditTest(unittest.TestCase):
    def setUp(self) -> None:
        self._temporary = tempfile.TemporaryDirectory()
        self.root = Path(self._temporary.name)

    def tearDown(self) -> None:
        self._temporary.cleanup()

    def test_ide_db_wal_rows_are_discovered_after_unchanged_main_stat(self) -> None:
        db_path = self.root / "local.db"
        conn = sqlite3.connect(db_path)
        try:
            _create_ide_schema(conn, wal=True)
            _add_session(conn)
            _add_message(conn, "m1", prompt_tokens=1000, cached_tokens=200,
                         completion_tokens=40, created=1788454780945)
            conn.commit()

            main_before = db_path.stat()
            item = UsageSource(
                path=db_path, key="qoder:ide",
                context={"edition": "qoder", "source_type": "ide_db"},
            )
            first = qoder.parse(item)
            self.assertFalse(first.skipped, first.warnings)
            self.assertEqual(
                [event.event_id.rsplit(":", 1)[-1] for event in first.events],
                ["m1"],
            )

            _add_message(conn, "m2", prompt_tokens=2000, cached_tokens=300,
                         completion_tokens=60, model_key="performance",
                         created=1788454800000)
            conn.commit()
            main_after = db_path.stat()
            # The new row lives only in the WAL: the importer cursor's main-db
            # stat comparison alone would skip the second parse.
            self.assertEqual(
                (main_before.st_size, main_before.st_mtime_ns, main_before.st_ino),
                (main_after.st_size, main_after.st_mtime_ns, main_after.st_ino),
            )
            self.assertGreater(Path(f"{db_path}-wal").stat().st_size, 0)

            second = qoder.parse(item)
            self.assertFalse(second.skipped, second.warnings)
            by_row = {
                event.event_id.rsplit(":", 1)[-1]: event
                for event in second.events
            }
            self.assertEqual(set(by_row), {"m1", "m2"})
            self.assertEqual(by_row["m2"].model, "qoder-performance")
            self.assertEqual(by_row["m2"].prompt_tokens, 2000)
            self.assertEqual(by_row["m2"].cache_read_tokens, 300)
            self.assertEqual(by_row["m2"].completion_tokens, 60)
        finally:
            conn.close()

    def test_discover_lists_transcripts_and_ide_db_for_both_editions(self) -> None:
        projects = self.root / "projects"
        transcript = projects / "-work-app" / "session.jsonl"
        transcript.parent.mkdir(parents=True)
        transcript.write_text(_transcript_line(message_id="m1") + "\n", encoding="utf-8")
        db_path = self.root / "local.db"
        conn = sqlite3.connect(db_path)
        try:
            _create_ide_schema(conn)
            conn.commit()
        finally:
            conn.close()

        with mock.patch.dict(os.environ, {"QODER_DB_PATH": str(db_path)}):
            sources = qoder.discover({"config": {"data_root": str(projects)}})
        self.assertEqual(
            [(source.path, source.context["source_type"]) for source in sources],
            [(transcript, "transcript"), (db_path, "ide_db")],
        )
        self.assertEqual(sources[0].context["edition"], "qoder")

        cn_projects = self.root / "cn-projects"
        cn_transcript = cn_projects / "-work-cn" / "session.jsonl"
        cn_transcript.parent.mkdir(parents=True)
        cn_transcript.write_text(_transcript_line(message_id="m1") + "\n", encoding="utf-8")
        cn_db = self.root / "cn-local.db"
        cn_db.write_bytes(b"")
        with mock.patch.dict(os.environ, {"QODERCN_DB_PATH": str(cn_db)}):
            cn_sources = qoder_cn.discover({"config": {"data_root": str(cn_projects)}})
        self.assertEqual(
            [(source.path, source.context["source_type"], source.context["edition"])
             for source in cn_sources],
            [(cn_transcript, "transcript", "qoder-cn"),
             (cn_db, "ide_db", "qoder-cn")],
        )

    def test_adapter_specs_always_scan_and_cache_parses(self) -> None:
        for kind in ("qoder", "qoder-cn"):
            with self.subTest(kind=kind):
                spec = get_adapter_spec(kind)
                self.assertIsNotNone(spec)
                self.assertTrue(spec.always_scan)
                self.assertTrue(spec.parse_cache)

    def test_unreadable_transcript_is_skipped_with_warning(self) -> None:
        path = self.root / "session.jsonl"
        path.write_text(_transcript_line(message_id="m1") + "\n", encoding="utf-8")

        original_open = Path.open

        def deny_transcript(target, *args, **kwargs):
            if target == path:
                raise PermissionError(13, "Permission denied", str(target))
            return original_open(target, *args, **kwargs)

        with mock.patch.object(Path, "open", deny_transcript):
            parsed = qoder.parse(_transcript_source(path))
        self.assertTrue(parsed.skipped)
        self.assertEqual(parsed.events, ())
        self.assertEqual(len(parsed.warnings), 1)
        self.assertIn(str(path), parsed.warnings[0])
        self.assertIn("cannot read", parsed.warnings[0])

        # A directory named like a transcript is another read error the shared
        # iter_jsonl helper would have swallowed into an empty success.
        directory_like = self.root / "broken.jsonl"
        directory_like.mkdir()
        directory_result = qoder.parse(_transcript_source(directory_like))
        self.assertTrue(directory_result.skipped)
        self.assertEqual(directory_result.events, ())
        self.assertIn(str(directory_like), directory_result.warnings[0])

    def test_ide_project_uri_is_url_decoded_and_project_name_falls_back(self) -> None:
        db_path = self.root / "local.db"
        conn = sqlite3.connect(db_path)
        try:
            _create_ide_schema(conn)
            _add_session(conn, "spaces", "file:///work/My%20Project/", "ignored")
            _add_session(conn, "unicode", "file:///work/%E4%B8%AD%E6%96%87%E9%A1%B9%E7%9B%AE", "ignored")
            _add_session(conn, "sentinel", "", ".")
            _add_session(conn, "named", "", "Display Name")
            for row_id, session_id, created in (
                ("m-spaces", "spaces", 1788454780945),
                ("m-unicode", "unicode", 1788454781000),
                ("m-sentinel", "sentinel", 1788454782000),
                ("m-named", "named", 1788454783000),
            ):
                _add_message(conn, row_id, session_id=session_id, created=created)
            conn.commit()
        finally:
            conn.close()

        parsed = qoder.parse(UsageSource(
            path=db_path, key="qoder:ide",
            context={"edition": "qoder", "source_type": "ide_db"},
        ))
        self.assertFalse(parsed.skipped, parsed.warnings)
        by_session = {event.session_id: event for event in parsed.events}
        self.assertEqual(by_session["spaces"].project, "My Project")
        self.assertEqual(by_session["unicode"].project, "中文项目")
        self.assertEqual(by_session["sentinel"].project, "unknown")
        self.assertEqual(by_session["named"].project, "Display Name")

    def test_transcript_missing_cwd_falls_back_to_unknown_not_path_slug(self) -> None:
        slug_dir = self.root / "projects" / "-work-fabricated-slug"
        slug_dir.mkdir(parents=True)
        path = slug_dir / "session.jsonl"
        lines = [
            _transcript_line(message_id="no-cwd", session_id="s-missing"),
            _transcript_line(message_id="empty-cwd", session_id="s-empty", cwd=""),
            _transcript_line(message_id="with-cwd", session_id="s-real",
                             cwd="/work/real-project"),
        ]
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")

        parsed = qoder.parse(_transcript_source(path))
        self.assertFalse(parsed.skipped, parsed.warnings)
        by_session = {event.session_id: event for event in parsed.events}
        self.assertEqual(by_session["s-missing"].project, "unknown")
        self.assertEqual(by_session["s-empty"].project, "unknown")
        self.assertEqual(by_session["s-real"].project, "real-project")
        self.assertEqual(by_session["s-real"].model, "qoder-auto")

        # Qoder CN shares the same transcript parser.
        cn_parsed = qoder_cn.parse(_transcript_source(path, edition="qoder-cn"))
        self.assertFalse(cn_parsed.skipped, cn_parsed.warnings)
        self.assertEqual(
            {event.session_id: event.project for event in cn_parsed.events},
            {"s-missing": "unknown", "s-empty": "unknown", "s-real": "real-project"},
        )


class QoderImportAuditTest(AppDatabaseTestCase):
    def _software(self, database, kind: str, projects_root: Path) -> int:
        return database.create_agent_software({
            "name": f"{kind}-agent",
            "agent_kind": kind,
            "config": {"data_root": str(projects_root)},
        })

    def test_import_once_discovers_wal_rows_and_is_idempotent(self) -> None:
        from app.db.proxy_db import ProxyDatabase

        db_path = self.root / "qoder-local.db"
        projects_root = self.root / "qoder-projects"
        conn = sqlite3.connect(db_path)
        try:
            _create_ide_schema(conn, wal=True)
            _add_session(conn, "s1", "file:///work/My%20Project", "ignored")
            _add_message(conn, "m1", session_id="s1", prompt_tokens=1000,
                         cached_tokens=250, completion_tokens=40,
                         model_key="auto", created=1788454780945)
            conn.commit()

            database = ProxyDatabase(str(self.proxy_path))
            self._software(database, "qoder", projects_root)
            with mock.patch.dict(os.environ, {"QODER_DB_PATH": str(db_path)}):
                self.assertEqual(import_once(database), 1)
                self.assertEqual(import_once(database), 0)

                main_before = db_path.stat()
                _add_message(conn, "m2", session_id="s1", prompt_tokens=2000,
                             cached_tokens=300, completion_tokens=60,
                             model_key="performance", created=1788454800000)
                conn.commit()
                main_after = db_path.stat()
                self.assertEqual(
                    (main_before.st_size, main_before.st_mtime_ns, main_before.st_ino),
                    (main_after.st_size, main_after.st_mtime_ns, main_after.st_ino),
                )
                self.assertGreater(Path(f"{db_path}-wal").stat().st_size, 0)

                self.assertEqual(import_once(database), 1)
                self.assertEqual(import_once(database), 0)
        finally:
            conn.close()

        with sqlite_connection(self.proxy_path) as check:
            rows = check.execute(
                "SELECT model,prompt_tokens,completion_tokens,"
                "cache_read_tokens,total_tokens,requested_at "
                "FROM request_log WHERE event_id LIKE 'qoder:%' "
                "ORDER BY prompt_tokens"
            ).fetchall()
        self.assertEqual(
            [tuple(row) for row in rows],
            [
                ("qoder-auto", 1000, 40, 250, 1040,
                 timestamp(1788454780945)),
                ("qoder-performance", 2000, 60, 300, 2060,
                 timestamp(1788454800000)),
            ],
        )

    def test_unreadable_transcript_skips_without_advancing_cursor(self) -> None:
        from app.db.proxy_db import ProxyDatabase

        projects_root = self.root / "qoder-projects"
        transcript = projects_root / "-work-app" / "session.jsonl"
        transcript.parent.mkdir(parents=True)
        transcript.write_text(
            _transcript_line(message_id="m1", cwd="/work/app") + "\n",
            encoding="utf-8",
        )

        database = ProxyDatabase(str(self.proxy_path))
        software_id = self._software(database, "qoder", projects_root)
        original_open = Path.open

        def deny_transcript(target, *args, **kwargs):
            if target == transcript:
                raise PermissionError(13, "Permission denied", str(target))
            return original_open(target, *args, **kwargs)

        env = {"QODER_DB_PATH": str(self.root / "missing-qoder.db")}
        with mock.patch.dict(os.environ, env):
            with mock.patch.object(Path, "open", deny_transcript):
                self.assertEqual(import_once(database), 0)
            with sqlite_connection(self.proxy_path) as check:
                cursor, last_error = check.execute(
                    "SELECT cursor_json,last_error FROM agent_software_runtime "
                    "WHERE software_id=?",
                    (software_id,),
                ).fetchone()
            self.assertEqual(json.loads(cursor), {})
            self.assertIn(str(transcript), last_error)
            self.assertIn("cannot read", last_error)

            # Once the transcript is readable again, the source was never
            # marked complete and imports normally.
            self.assertEqual(import_once(database), 1)
            with sqlite_connection(self.proxy_path) as check:
                row = check.execute(
                    "SELECT model,prompt_tokens,completion_tokens,"
                    "cache_read_tokens,total_tokens "
                    "FROM request_log WHERE event_id LIKE 'qoder:%'"
                ).fetchone()
                cursor, last_error = check.execute(
                    "SELECT cursor_json,last_error FROM agent_software_runtime "
                    "WHERE software_id=?",
                    (software_id,),
                ).fetchone()
            self.assertEqual(tuple(row), ("qoder-auto", 800, 50, 200, 850))
            self.assertTrue(json.loads(cursor))
            self.assertIsNone(last_error)
