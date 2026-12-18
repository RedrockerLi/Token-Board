"""Cola 复制会话去重与模型别名审计回归测试。

对齐 ref/vibe-usage/src/parsers/cola.js 与 pi-session-jsonl.js 的
``deduplicateCopiedSessions`` 行为: 复合记录键
(id, timestamp, parentId, role, model) 只计一次并保留最完整用量, 同一文件内
后续 session header 忽略, 归属保留最早 session/project, 模型支持 message/
obj 的 modelId 回退。
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from app.services.agent_usage.adapters import cola
from app.services.agent_usage.ir import UsageSource
from app.services.agent_usage.importer import import_once
from app.tests.support import AppDatabaseTestCase, sqlite_connection

ORIGINAL_TIME = "2026-09-10T01:00:00.000Z"
COPY_TIME = "2026-09-10T03:00:00.000Z"


def _history() -> list[dict]:
    return [
        {
            "type": "message", "id": "1234abcd", "parentId": None,
            "timestamp": "2026-09-10T01:00:01.000Z",
            "message": {"role": "user", "content": [{"type": "text", "text": "private prompt"}]},
        },
        {
            "type": "message", "id": "5678abcd", "parentId": "1234abcd",
            "timestamp": "2026-09-10T01:00:02.000Z",
            "message": {
                "role": "assistant", "model": "claude-haiku-4-5-20251001",
                "content": [{"type": "text", "text": "private answer"}],
                "usage": {"input": 100, "output": 20, "cacheRead": 30,
                          "cacheWrite": 10, "reasoning": 4},
            },
        },
    ]


def _new_messages() -> list[dict]:
    return [
        {
            "type": "message", "id": "new-0", "parentId": "5678abcd",
            "timestamp": "2026-09-10T03:00:01.000Z",
            "message": {"role": "user", "content": [{"type": "text", "text": "next"}]},
        },
        {
            "type": "message", "id": "new-1", "parentId": "new-0",
            "timestamp": "2026-09-10T03:00:02.000Z",
            "message": {
                "role": "assistant", "model": "claude-haiku-4-5-20251001",
                "content": [{"type": "text", "text": "delta"}],
                "usage": {"input": 100, "output": 20, "cacheRead": 30,
                          "cacheWrite": 10, "reasoning": 4},
            },
        },
    ]


class _ColaStore:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.sessions = root / "sessions"

    def write(self, scope: str, *, session_id: str = "original",
              timestamp: str = ORIGINAL_TIME, cwd: str | None = "/work/project",
              messages: list[dict] | None = None) -> Path:
        directory = self.sessions / scope
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / "session.jsonl"
        header = {"type": "session", "version": 3, "id": session_id,
                  "timestamp": timestamp}
        if cwd is not None:
            header["cwd"] = cwd
        lines = [header, *(_history() if messages is None else messages)]
        path.write_text(
            "\n".join(json.dumps(line) for line in lines) + "\n",
            encoding="utf-8",
        )
        return path

    def discover(self):
        return cola.discover({"config": {"data_root": str(self.root)}})

    def parse(self):
        sources = self.discover()
        events = []
        counts = 0
        for item in sources:
            parsed = cola.parse(item)
            self.assert_false(parsed.skipped, parsed.warnings)
            events.extend(parsed.events)
            counts += parsed.record_count
        return events, counts

    def assert_false(self, value, message=None):
        if value:
            raise AssertionError(message or value)


class ColaDedupTest(unittest.TestCase):
    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory()
        self.store = _ColaStore(Path(self._temp.name))

    def tearDown(self) -> None:
        self._temp.cleanup()

    def test_copied_session_counts_once_and_keeps_earliest_project(self) -> None:
        # The newer copy is visited first to test traversal independence.
        self.store.write("a-copy", session_id="copy", timestamp=COPY_TIME,
                         cwd="/work/copied-project")
        self.store.write("z-original", session_id="original")

        sources = self.store.discover()
        self.assertEqual(len(sources), 1)
        parsed = cola.parse(sources[0])
        self.assertFalse(parsed.skipped, parsed.warnings)
        events = parsed.events
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertEqual(event.total_tokens, 160)
        self.assertEqual((event.prompt_tokens, event.completion_tokens,
                          event.cache_read_tokens),
                         (140, 20, 30))
        self.assertEqual(event.project, "project")
        self.assertEqual(event.session_id, "original")
        self.assertTrue(event.event_id.startswith("cola:record:"))
        self.assertIn("5678abcd", event.event_id)

    def test_counts_new_delta_after_copied_history(self) -> None:
        self.store.write("original")
        self.store.write("copy", session_id="copy", timestamp=COPY_TIME,
                         messages=[*_history(), *_new_messages()])

        events, _ = self.store.parse()
        self.assertEqual(len(events), 2)
        self.assertEqual(sum(event.total_tokens for event in events), 320)
        event_ids = {event.event_id for event in events}
        self.assertEqual(len(event_ids), 2)
        self.assertEqual({event.session_id for event in events},
                         {"original", "copy"})
        self.assertTrue(any("5678abcd" in event_id for event_id in event_ids))
        self.assertTrue(any("new-1" in event_id for event_id in event_ids))

    def test_retains_only_remaining_copy_with_stable_identity(self) -> None:
        original = self.store.write("original", session_id="original")
        copy = self.store.write("copy", session_id="copy", timestamp=COPY_TIME)
        both, _ = self.store.parse()
        self.assertEqual(len(both), 1)
        self.assertEqual(both[0].session_id, "original")

        original.unlink()
        remaining, _ = self.store.parse()
        self.assertEqual(len(remaining), 1)
        self.assertEqual(remaining[0].total_tokens, 160)
        self.assertEqual(remaining[0].session_id, "copy")
        # Ownership flipping to the surviving copy must not change identity,
        # otherwise the importer stores a duplicate row.
        self.assertEqual(remaining[0].event_id, both[0].event_id)
        self.assertTrue(copy.is_file())

    def test_richer_copy_usage_keeps_original_project_ownership(self) -> None:
        self.store.write("original")
        messages = _history()
        messages[1]["message"]["usage"]["input"] = 200
        self.store.write("copy", session_id="copy", timestamp=COPY_TIME,
                         cwd="/work/copy", messages=messages)

        events, _ = self.store.parse()
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertEqual((event.prompt_tokens, event.total_tokens), (240, 260))
        self.assertEqual(event.project, "project")
        self.assertEqual(event.session_id, "original")
        self.assertTrue(event.event_id.startswith("cola:record:"))

    def test_short_message_id_collisions_are_not_merged(self) -> None:
        for dimension in ("timestamp", "parentId", "model"):
            with self.subTest(dimension=dimension):
                with tempfile.TemporaryDirectory() as directory:
                    store = _ColaStore(Path(directory))
                    store.write("first")
                    messages = _history()
                    if dimension == "model":
                        messages[1]["message"]["model"] = "gpt-5.6-luna"
                    elif dimension == "timestamp":
                        messages[1]["timestamp"] = "2026-09-10T01:00:03.000Z"
                    else:
                        messages[1]["parentId"] = "other-parent"
                    store.write("second", session_id="second", messages=messages)

                    events, _ = store.parse()
                    self.assertEqual(len(events), 2)
                    self.assertEqual(
                        sum(event.total_tokens for event in events), 320)

    def test_subsequent_session_header_in_same_file_is_ignored(self) -> None:
        path = self.store.write("first", session_id="first", cwd="/work/first")
        lines = [
            {"type": "session", "version": 3, "id": "first",
             "timestamp": ORIGINAL_TIME, "cwd": "/work/first"},
            _history()[1],
            {"type": "message", "id": "m2", "parentId": "5678abcd",
             "timestamp": "2026-09-10T01:05:00.000Z",
             "message": {"role": "assistant", "model": "claude-haiku-4-5-20251001",
                         "usage": {"input": 1, "output": 2}}},
            {"type": "session", "version": 3, "id": "second",
             "timestamp": COPY_TIME, "cwd": "/work/second"},
            {"type": "message", "id": "m3", "parentId": "m2",
             "timestamp": "2026-09-10T01:06:00.000Z",
             "message": {"role": "assistant", "model": "claude-haiku-4-5-20251001",
                         "usage": {"input": 3, "output": 4}}},
        ]
        path.write_text(
            "\n".join(json.dumps(line) for line in lines) + "\n",
            encoding="utf-8",
        )

        events, _ = self.store.parse()
        self.assertEqual(len(events), 3)
        self.assertEqual({event.session_id for event in events}, {"first"})
        self.assertEqual({event.project for event in events}, {"first"})
        self.assertEqual(len({event.event_id for event in events}), 3)

    def test_model_id_fallbacks(self) -> None:
        path = self.store.write("scope", session_id="s1", messages=[])
        lines = [
            {"type": "session", "version": 3, "id": "s1",
             "timestamp": ORIGINAL_TIME, "cwd": "/work/project"},
            {"type": "message", "id": "m1", "parentId": None,
             "timestamp": "2026-09-10T01:00:01.000Z",
             "message": {"role": "assistant", "modelId": "message-model-id",
                         "usage": {"input": 1, "output": 1}}},
            {"type": "message", "id": "m2", "parentId": "m1",
             "timestamp": "2026-09-10T01:00:02.000Z",
             "modelId": "object-model-id",
             "message": {"role": "assistant",
                         "usage": {"input": 2, "output": 2}}},
        ]
        path.write_text(
            "\n".join(json.dumps(line) for line in lines) + "\n",
            encoding="utf-8",
        )

        events, _ = self.store.parse()
        self.assertEqual({event.model for event in events},
                         {"message-model-id", "object-model-id"})

    def test_scope_slug_never_becomes_project(self) -> None:
        self.store.write("channel-person-123", cwd=None)
        events, _ = self.store.parse()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].project, "unknown")
        self.assertNotIn(
            "channel-person-123",
            json.dumps([events[0].session_id, events[0].project,
                        events[0].event_id]))

    def test_single_session_normal_path_unchanged(self) -> None:
        path = self.store.write("desktop-local", session_id="cola-s1",
                                cwd="/work/cola-demo", messages=[
                                    {
                                        "type": "message", "id": "m1",
                                        "parentId": None,
                                        "timestamp": "2026-09-10T01:00:01.000Z",
                                        "message": {
                                            "role": "assistant",
                                            "model": "claude-haiku-4-5-20251001",
                                            "usage": {"input": 100, "output": 20,
                                                      "cacheRead": 30,
                                                      "cacheWrite": 10,
                                                      "reasoning": 4},
                                        },
                                    },
                                ])
        self.assertTrue(path.is_file())
        item = UsageSource(
            path=path, key="cola:desktop-local:session.jsonl",
            context={"sessions_root": str(self.store.sessions)},
        )
        parsed = cola.parse(item)
        self.assertFalse(parsed.skipped, parsed.warnings)
        self.assertEqual(len(parsed.events), 1)
        event = parsed.events[0]
        self.assertEqual(event.model, "claude-haiku-4-5-20251001")
        self.assertEqual(event.project, "cola-demo")
        self.assertEqual(event.session_id, "cola-s1")
        self.assertEqual((event.prompt_tokens, event.completion_tokens,
                          event.cache_read_tokens, event.total_tokens),
                         (140, 20, 30, 160))
        self.assertTrue(event.event_id.startswith("cola:record:"))
        self.assertIn("m1", event.event_id)

    def test_same_session_distinct_records_with_short_id_collision_stay_distinct(self) -> None:
        path = self.store.write("scope", session_id="S1", messages=[])
        lines = [
            {"type": "session", "version": 3, "id": "S1",
             "timestamp": ORIGINAL_TIME, "cwd": "/work/project"},
            {"type": "message", "id": "X", "parentId": None,
             "timestamp": "2026-09-10T01:00:01.000Z",
             "message": {"role": "assistant", "model": "m",
                         "usage": {"input": 11, "output": 0}}},
            {"type": "message", "id": "X", "parentId": None,
             "timestamp": "2026-09-10T01:00:02.000Z",
             "message": {"role": "assistant", "model": "m",
                         "usage": {"input": 22, "output": 0}}},
        ]
        path.write_text(
            "\n".join(json.dumps(line) for line in lines) + "\n",
            encoding="utf-8",
        )
        events, _ = self.store.parse()
        self.assertEqual(len(events), 2)
        self.assertEqual(len({event.event_id for event in events}), 2)
        self.assertEqual(sum(event.prompt_tokens for event in events), 33)

    def test_oversized_header_timestamp_does_not_abort_store(self) -> None:
        path = self.store.write("scope", session_id="s1", messages=[])
        lines = [
            {"type": "session", "version": 3, "id": "s1",
             "timestamp": 10 ** 400, "cwd": "/work/project"},
            _history()[1],
        ]
        path.write_text(
            "\n".join(json.dumps(line) for line in lines) + "\n",
            encoding="utf-8",
        )
        events, _ = self.store.parse()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].total_tokens, 160)

    def test_missing_representative_file_still_parses_other_session_file(self) -> None:
        first = self.store.write("a-first", session_id="first")
        second = self.store.write("b-second", session_id="second")
        item = UsageSource(
            path=first, key=str(first),
            context={"sessions_root": str(self.store.sessions),
                     "session_files": (first, second)},
        )
        first.unlink()
        parsed = cola.parse(item)
        self.assertFalse(parsed.skipped, parsed.warnings)
        self.assertEqual(len(parsed.events), 1)
        self.assertEqual(parsed.events[0].session_id, "second")

    def test_malformed_lines_are_ignored(self) -> None:
        path = self.store.write("desktop-local", session_id="cola-s1")
        with path.open("a", encoding="utf-8") as stream:
            stream.write("null\n\"not a record\"\n{broken\n")
        events, _ = self.store.parse()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].total_tokens, 160)


class ColaImportTest(AppDatabaseTestCase):
    def _store(self) -> _ColaStore:
        return _ColaStore(self.root / "cola")

    def _rows(self):
        with sqlite_connection(self.proxy_path) as connection:
            return [tuple(row) for row in connection.execute(
                "SELECT event_id,model,prompt_tokens,completion_tokens,"
                "cache_read_tokens,total_tokens,requested_at "
                "FROM request_log WHERE event_id LIKE 'cola:%' "
                "ORDER BY requested_at"
            ).fetchall()]

    def test_import_once_deduplicates_copied_records_and_is_idempotent(self) -> None:
        store = self._store()
        store.write("z-original", session_id="original")
        messages = _history()
        messages[1]["message"]["usage"]["input"] = 200
        store.write("a-copy", session_id="copy", timestamp=COPY_TIME,
                    cwd="/work/copy", messages=[*messages, *_new_messages()])

        database = self.proxy_database()
        database.create_agent_software({
            "name": "cola-agent", "agent_kind": "cola",
            "config": {"data_root": str(store.root)},
        })

        self.assertEqual(import_once(database), 2)
        rows = self._rows()
        self.assertEqual(len(rows), 2)
        self.assertEqual(len({row[0] for row in rows}), 2)
        self.assertTrue(all(row[0].startswith("cola:record:") for row in rows))
        self.assertIn("5678abcd", rows[0][0])
        self.assertIn("new-1", rows[1][0])
        self.assertEqual([row[1:] for row in rows], [
            ("claude-haiku-4-5-20251001",
             240, 20, 30, 260, "2026-09-10T01:00:02Z"),
            ("claude-haiku-4-5-20251001",
             140, 20, 30, 160, "2026-09-10T03:00:02Z"),
        ])

        # 第二次导入幂等: 不重复计数。
        self.assertEqual(import_once(database), 0)
        self.assertEqual(len(self._rows()), 2)

    def test_copy_added_later_updates_shared_record_to_richer_usage(self) -> None:
        store = self._store()
        store.write("original", session_id="original")
        database = self.proxy_database()
        database.create_agent_software({
            "name": "cola-agent", "agent_kind": "cola",
            "config": {"data_root": str(store.root)},
        })
        self.assertEqual(import_once(database), 1)
        self.assertEqual(self._rows()[0][2:6], (140, 20, 30, 160))

        messages = _history()
        messages[1]["message"]["usage"]["input"] = 200
        store.write("copy", session_id="copy", timestamp=COPY_TIME,
                    cwd="/work/copy", messages=[*messages, *_new_messages()])

        self.assertEqual(import_once(database), 1)
        rows = self._rows()
        self.assertEqual([row[1:] for row in rows], [
            ("claude-haiku-4-5-20251001",
             240, 20, 30, 260, "2026-09-10T01:00:02Z"),
            ("claude-haiku-4-5-20251001",
             140, 20, 30, 160, "2026-09-10T03:00:02Z"),
        ])
        self.assertEqual(import_once(database), 0)


if __name__ == "__main__":
    unittest.main()
