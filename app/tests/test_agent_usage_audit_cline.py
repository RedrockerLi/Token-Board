"""Cline 审计修复:SDK 稳定事件身份、根目录 data 展开与不可读目录跳过。"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.services.agent_usage.adapters import cline
from app.services.agent_usage.importer import import_once
from app.tests.support import AppDatabaseTestCase, sqlite_connection


def _write_json(path: Path, value) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")
    return path


def _user(message_id: str, ts: int) -> dict:
    return {"id": message_id, "role": "user", "ts": ts,
            "content": "PRIVATE PROMPT"}


def _assistant(message_id: str | None, ts: int, *, model: str = "cline-model",
               input_tokens: int = 100, cache_read_tokens: int = 30,
               output_tokens: int = 20) -> dict:
    message = {
        "role": "assistant",
        "ts": ts,
        "modelInfo": {"id": model},
        "metrics": {
            "inputTokens": input_tokens,
            "cacheReadTokens": cache_read_tokens,
            "outputTokens": output_tokens,
        },
    }
    if message_id is not None:
        message["id"] = message_id
    return message


def _write_sdk_session(sessions_root: Path, session_id: str, *, started_at: str,
                       messages: list[dict], workspace: str = "/work/project",
                       model: str = "cline-sdk") -> Path:
    session_dir = sessions_root / session_id
    session_dir.mkdir(parents=True, exist_ok=True)
    _write_json(session_dir / f"{session_id}.json", {
        "version": 1,
        "session_id": session_id,
        "started_at": started_at,
        "workspace_root": workspace,
        "model": model,
    })
    _write_json(session_dir / f"{session_id}.messages.json", {
        "version": 1,
        "sessionId": session_id,
        "agent": "lead",
        "messages": messages,
    })
    return session_dir


def _write_legacy_task(root: Path, task_id: str, *, tokens_in: int,
                       tokens_out: int) -> Path:
    _write_json(root / "state" / "taskHistory.json", [{
        "id": task_id,
        "ulid": task_id,
        "cwdOnTaskInitialization": "/work/legacy-project",
    }])
    recording = {
        "ts": 1789916400000,
        "type": "say",
        "say": "api_req_started",
        "text": json.dumps({
            "model": "cline-legacy",
            "tokensIn": tokens_in,
            "tokensOut": tokens_out,
            "cacheWrites": 2,
            "cacheReads": 3,
        }),
    }
    return _write_json(root / "tasks" / task_id / "ui_messages.json",
                       [recording])


class _ClineAuditCase(unittest.TestCase):
    def _clean_env(self, **extra: str) -> dict:
        environment = {
            "VIBE_USAGE_CLINE_DIRS": "",
            "CLINE_DIR": "",
            "CLINE_DATA_DIR": "",
            "CLINE_SESSION_DATA_DIR": "",
            "XDG_CONFIG_HOME": str(Path(self._directory) / "xdg"),
            "HOME": str(Path(self._directory) / "home"),
        }
        environment.update(extra)
        return environment


class ClineDiscoveryAuditTest(_ClineAuditCase):
    def setUp(self) -> None:
        self._temporary = tempfile.TemporaryDirectory()
        self._directory = self._temporary.name
        self.addCleanup(self._temporary.cleanup)

    def test_override_root_expands_data_for_legacy_history_and_sdk(self) -> None:
        root = Path(self._directory) / "override"
        legacy = _write_legacy_task(root / "data", "task-1",
                                    tokens_in=10, tokens_out=5)
        session = _write_sdk_session(
            root / "data" / "sessions", "session-1",
            started_at="2026-09-20T15:00:00Z",
            messages=[_assistant("assistant-1", 1789916401000)],
        )
        with patch.dict(os.environ, self._clean_env(
                VIBE_USAGE_CLINE_DIRS=str(root))):
            items = cline.discover({})
            by_key = {item.key: item for item in items}
            self.assertEqual(set(by_key), {"task:task-1", "cline-sdk"})
            legacy_parsed = cline.parse(by_key["task:task-1"])
            sdk_parsed = cline.parse(by_key["cline-sdk"])

        self.assertEqual(by_key["task:task-1"].path, legacy)
        self.assertEqual(
            (len(legacy_parsed.events), legacy_parsed.events[0].prompt_tokens,
             legacy_parsed.events[0].cache_read_tokens),
            (1, 15, 3))
        self.assertTrue(session.is_dir())
        self.assertEqual(len(sdk_parsed.events), 1)
        self.assertEqual(sdk_parsed.events[0].model, "cline-model")

    def test_configured_root_expands_data_for_legacy_history(self) -> None:
        root = Path(self._directory) / "configured"
        legacy = _write_legacy_task(root / "data", "task-config",
                                    tokens_in=7, tokens_out=4)
        with patch.dict(os.environ, self._clean_env()):
            items = cline.discover({"config": {"data_root": str(root)}})
            self.assertEqual([item.key for item in items], ["task:task-config"])
            parsed = cline.parse(items[0])

        self.assertEqual(items[0].path, legacy)
        self.assertEqual(
            (parsed.events[0].model, parsed.events[0].prompt_tokens,
             parsed.events[0].cache_read_tokens),
            ("cline-legacy", 12, 3))

    def test_duplicate_content_records_are_distinct_and_stable(self) -> None:
        root = Path(self._directory) / "duplicates"
        sessions = root / "data" / "sessions"
        first = _write_sdk_session(
            sessions, "session-dup", started_at="2026-09-20T15:00:00Z",
            messages=[
                _user("user-1", 1789916400000),
                _assistant("assistant-1", 1789916401000),
                _assistant("assistant-2", 1789916401000),
            ],
        )
        with patch.dict(os.environ, self._clean_env(
                VIBE_USAGE_CLINE_DIRS=str(root))):
            item = cline.discover({})[0]
            first_events = cline.parse(item).events
            second_events = cline.parse(item).events

            # 插入用户消息不改变既有两条同内容记录的 event_id。
            _write_json(first / "session-dup.messages.json", {
                "version": 1,
                "sessionId": "session-dup",
                "agent": "lead",
                "messages": [
                    _user("user-inserted", 1789916399000),
                    _user("user-1", 1789916400000),
                    _assistant("assistant-1", 1789916401000),
                    _assistant("assistant-2", 1789916401000),
                ],
            })
            item = cline.discover({})[0]
            after_insert = cline.parse(item).events

        first_ids = [event.event_id for event in first_events]
        self.assertEqual(len(first_ids), 2)
        self.assertEqual(len(set(first_ids)), 2)
        self.assertEqual(first_ids, [event.event_id for event in second_events])
        self.assertEqual(first_ids, [event.event_id for event in after_insert])

    def test_anonymous_record_identity_survives_inserted_user_message(self) -> None:
        root = Path(self._directory) / "anonymous"
        sessions = root / "data" / "sessions"
        session = _write_sdk_session(
            sessions, "session-anon", started_at="2026-09-20T15:00:00Z",
            messages=[
                _assistant(None, 1789916401000),
                _assistant(None, 1789916401000),
            ],
        )
        with patch.dict(os.environ, self._clean_env(
                VIBE_USAGE_CLINE_DIRS=str(root))):
            before = cline.parse(cline.discover({})[0]).events
            _write_json(session / "session-anon.messages.json", {
                "version": 1,
                "sessionId": "session-anon",
                "agent": "lead",
                "messages": [
                    _user("user-inserted", 1789916399000),
                    _assistant(None, 1789916401000),
                    # 指标补全不影响匿名记录身份。
                    _assistant(None, 1789916401000, output_tokens=25),
                ],
            })
            after = cline.parse(cline.discover({})[0]).events

        before_ids = [event.event_id for event in before]
        self.assertEqual(len(before_ids), 2)
        self.assertEqual(len(set(before_ids)), 2)
        self.assertEqual(before_ids, [event.event_id for event in after])
        self.assertEqual([event.completion_tokens for event in after], [20, 25])

    def test_unreadable_sdk_sessions_directory_is_fatal_skip(self) -> None:
        root = Path(self._directory) / "unreadable"
        sessions = root / "data" / "sessions"
        _write_sdk_session(
            sessions, "session-1", started_at="2026-09-20T15:00:00Z",
            messages=[_assistant("assistant-1", 1789916401000)],
        )
        original_iterdir = Path.iterdir

        def deny_sessions(directory: Path):
            if directory == sessions:
                raise PermissionError(13, "Permission denied", str(directory))
            return original_iterdir(directory)

        with patch.dict(os.environ, self._clean_env(
                VIBE_USAGE_CLINE_DIRS=str(root))), patch.object(
                    Path, "iterdir", deny_sessions):
            items = cline.discover({})
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0].key, "cline-sdk")
            self.assertTrue(items[0].context.get("discovery_warnings"))
            parsed = cline.parse(items[0])

        self.assertTrue(parsed.skipped)
        self.assertEqual(parsed.events, ())
        self.assertTrue(parsed.warnings)
        self.assertIn("无法读取会话目录", parsed.warnings[0])


class ClineImportAuditTest(AppDatabaseTestCase):
    def setUp(self) -> None:
        super().setUp()
        self._state_directory = tempfile.TemporaryDirectory()
        self.addCleanup(self._state_directory.cleanup)

    def _environment(self) -> dict:
        base = Path(self._state_directory.name)
        return {
            "VIBE_USAGE_CLINE_DIRS": "",
            "CLINE_DIR": "",
            "CLINE_DATA_DIR": "",
            "CLINE_SESSION_DATA_DIR": "",
            "HOME": str(base / "home"),
            "XDG_CONFIG_HOME": str(base / "xdg"),
        }

    def test_sdk_import_is_idempotent_across_inserted_user_and_earlier_session(
            self) -> None:
        from app.db.proxy_db import ProxyDatabase

        root = Path(self._state_directory.name) / "cline"
        sessions = root / "data" / "sessions"
        database = ProxyDatabase(str(self.proxy_path))
        software_id = database.create_agent_software({
            "name": "cline-sdk-audit",
            "agent_kind": "cline",
            "config": {"data_root": str(root)},
        })
        session_b = _write_sdk_session(
            sessions, "session-b", started_at="2026-09-20T15:00:00Z",
            messages=[
                _user("user-1", 1789916400000),
                _assistant("assistant-b1", 1789916401000),
            ],
        )

        with patch.dict(os.environ, self._environment()):
            self.assertEqual(import_once(database), 1)
            with sqlite_connection(self.proxy_path) as connection:
                rows_before = connection.execute(
                    "SELECT event_id,model,prompt_tokens,completion_tokens,"
                    "cache_read_tokens,total_tokens,requested_at "
                    "FROM request_log WHERE agent_software_id=? ORDER BY id",
                    (software_id,),
                ).fetchall()
            self.assertEqual(len(rows_before), 1)
            self.assertEqual(rows_before[0][1:], (
                "cline-model", 100, 20, 30, 120, "2026-09-20T15:00:01Z"))

            # 第二次导入幂等,不再增加行。
            self.assertEqual(import_once(database), 0)
            with sqlite_connection(self.proxy_path) as connection:
                rows_again = connection.execute(
                    "SELECT event_id,model,prompt_tokens,completion_tokens,"
                    "cache_read_tokens,total_tokens,requested_at "
                    "FROM request_log WHERE agent_software_id=? ORDER BY id",
                    (software_id,),
                ).fetchall()
            self.assertEqual(rows_again, rows_before)

            # 在既有助手消息前插入用户消息,并前置一个更早的会话。
            _write_json(session_b / "session-b.messages.json", {
                "version": 1,
                "sessionId": "session-b",
                "agent": "lead",
                "messages": [
                    _user("user-inserted", 1789916399000),
                    _user("user-1", 1789916400000),
                    _assistant("assistant-b1", 1789916401000),
                ],
            })
            _write_sdk_session(
                sessions, "session-a", started_at="2026-09-19T15:00:00Z",
                messages=[
                    _assistant("assistant-a1", 1789830000000,
                               input_tokens=50, cache_read_tokens=10,
                               output_tokens=5),
                ],
            )
            self.assertEqual(import_once(database), 1)
            with sqlite_connection(self.proxy_path) as connection:
                rows_after = connection.execute(
                    "SELECT event_id,model,prompt_tokens,completion_tokens,"
                    "cache_read_tokens,total_tokens,requested_at "
                    "FROM request_log WHERE agent_software_id=? ORDER BY id",
                    (software_id,),
                ).fetchall()

        self.assertEqual(len(rows_after), 2)
        by_event = {row[0]: row for row in rows_after}
        self.assertIn(rows_before[0][0], by_event)
        self.assertEqual(by_event[rows_before[0][0]], rows_before[0])
        new_rows = [row for row in rows_after
                    if row[0] != rows_before[0][0]]
        self.assertEqual(len(new_rows), 1)
        self.assertEqual(new_rows[0][1:], (
            "cline-model", 50, 5, 10, 55, "2026-09-19T15:00:00Z"))

    def test_unreadable_sdk_directory_keeps_cursor_and_reports_error(self) -> None:
        from app.db.proxy_db import ProxyDatabase

        root = Path(self._state_directory.name) / "unreadable"
        sessions = root / "data" / "sessions"
        _write_sdk_session(
            sessions, "session-1", started_at="2026-09-20T15:00:00Z",
            messages=[_assistant("assistant-1", 1789916401000)],
        )
        database = ProxyDatabase(str(self.proxy_path))
        software_id = database.create_agent_software({
            "name": "cline-sdk-unreadable",
            "agent_kind": "cline",
            "config": {"data_root": str(root)},
        })
        with patch.dict(os.environ, self._environment()):
            self.assertEqual(import_once(database), 1)
            with sqlite_connection(self.proxy_path) as connection:
                state_before = connection.execute(
                    "SELECT cursor_json,last_error "
                    "FROM agent_software_runtime WHERE software_id=?",
                    (software_id,),
                ).fetchone()
                rows_before = connection.execute(
                    "SELECT event_id FROM request_log "
                    "WHERE agent_software_id=? ORDER BY id",
                    (software_id,),
                ).fetchall()
            self.assertTrue(state_before[0])
            self.assertEqual(len(rows_before), 1)

            original_iterdir = Path.iterdir

            def deny_sessions(directory: Path):
                if directory == sessions:
                    raise PermissionError(
                        13, "Permission denied", str(directory))
                return original_iterdir(directory)

            with patch.object(Path, "iterdir", deny_sessions):
                self.assertEqual(import_once(database), 0)
            with sqlite_connection(self.proxy_path) as connection:
                state_after = connection.execute(
                    "SELECT cursor_json,last_error "
                    "FROM agent_software_runtime WHERE software_id=?",
                    (software_id,),
                ).fetchone()
                rows_after = connection.execute(
                    "SELECT event_id FROM request_log "
                    "WHERE agent_software_id=? ORDER BY id",
                    (software_id,),
                ).fetchall()

        self.assertEqual(state_after[0], state_before[0])
        self.assertIn("无法读取会话目录", state_after[1] or "")
        self.assertEqual(rows_after, rows_before)

    def test_override_data_directory_sdk_imports_through_import_once(self) -> None:
        from app.db.proxy_db import ProxyDatabase

        root = Path(self._state_directory.name) / "override-import"
        _write_sdk_session(
            root / "data" / "sessions", "session-1",
            started_at="2026-09-20T15:00:00Z",
            messages=[_assistant("assistant-1", 1789916401000)],
        )
        database = ProxyDatabase(str(self.proxy_path))
        software_id = database.create_agent_software({
            "name": "cline-sdk-override",
            "agent_kind": "cline",
            "config": {},
        })
        with patch.dict(os.environ, {
                **self._environment(),
                "VIBE_USAGE_CLINE_DIRS": str(root)}):
            self.assertEqual(import_once(database), 1)
            self.assertEqual(import_once(database), 0)
        with sqlite_connection(self.proxy_path) as connection:
            rows = connection.execute(
                "SELECT model,prompt_tokens,cache_read_tokens,"
                "completion_tokens,total_tokens FROM request_log "
                "WHERE agent_software_id=?",
                (software_id,),
            ).fetchall()
        self.assertEqual(rows, [("cline-model", 100, 30, 20, 120)])


if __name__ == "__main__":
    unittest.main()
