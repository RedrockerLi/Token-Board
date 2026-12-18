"""OpenCode 适配器跳过条件的审计回归测试。

对齐 ref/vibe-usage/src/parsers/opencode.js：assistant 行在缺少模型名
（``!row.modelID``），或 ``input`` 与 ``output`` 两个计费桶同时为空
（``!tokens.input && !tokens.output``，例如仅 cache/reasoning 的元数据行）
时不产事件；正常行与既有 cache-write 口径保持不变。
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from app.services.agent_usage.adapters import opencode
from app.services.agent_usage.importer import import_once
from app.tests.support import AppDatabaseTestCase, sqlite_connection


CREATED_MS = 1782720000000
CREATED_ISO = "2026-06-29T08:00:00Z"


def _message(row_id: str, payload: dict, session_id: str = "session-1") -> tuple:
    return (row_id, session_id, json.dumps(payload))


class OpencodeSkipConditionTest(unittest.TestCase):
    def _discover_and_parse(self, root: Path):
        items = opencode.discover({"config": {"data_root": str(root)}})
        self.assertEqual(len(items), 1)
        return opencode.parse(items[0])

    def test_parse_skips_modeless_and_cache_only_rows(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "opencode.db"
            with sqlite_connection(path) as connection:
                connection.execute(
                    "CREATE TABLE message (id TEXT PRIMARY KEY, "
                    "session_id TEXT, data TEXT)")
                rows = [
                    # 缺少 modelID:即使有 cache/reasoning 也不产事件。
                    _message("msg-no-model-cache", {
                        "role": "assistant", "time": {"created": CREATED_MS},
                        "tokens": {"cache": {"read": 100, "write": 20},
                                   "reasoning": 7},
                        "path": {"root": "/work/project"},
                    }),
                    # 有 modelID 但 input/output 均为空:仅 cache/reasoning。
                    _message("msg-cache-only", {
                        "role": "assistant", "time": {"created": CREATED_MS},
                        "modelID": "opencode-model",
                        "tokens": {"input": 0, "output": 0,
                                   "reasoning": 5,
                                   "cache": {"read": 50, "write": 10}},
                        "path": {"root": "/work/project"},
                    }),
                    # 缺少 modelID 但 token 正常:仍跳过。
                    _message("msg-no-model", {
                        "role": "assistant", "time": {"created": CREATED_MS},
                        "tokens": {"input": 10, "output": 2},
                        "path": {"root": "/work/project"},
                    }),
                    # 非 assistant 行:正常跳过。
                    _message("msg-user", {
                        "role": "user", "time": {"created": CREATED_MS},
                        "modelID": "opencode-model",
                        "tokens": {"input": 10, "output": 2},
                        "path": {"root": "/work/project"},
                    }),
                    # 正常 assistant 行:保留并维持 cache-write 折入 input。
                    _message("msg-normal", {
                        "role": "assistant", "time": {"created": CREATED_MS},
                        "modelID": "opencode-model",
                        "tokens": {"input": 10, "output": 2, "reasoning": 1,
                                   "cache": {"read": 5, "write": 4}},
                        "path": {"root": "/work/project"},
                    }),
                    # input 为 0、output > 0:两个桶并非同时为空,保留。
                    _message("msg-output-only", {
                        "role": "assistant",
                        "time": {"created": CREATED_MS + 1000},
                        "modelID": "opencode-model",
                        "tokens": {"input": 0, "output": 3},
                        "path": {"root": "/work/project"},
                    }),
                ]
                connection.executemany(
                    "INSERT INTO message VALUES(?,?,?)", rows)

            parsed = self._discover_and_parse(path)
            self.assertFalse(parsed.skipped)
            by_id = {event.event_id: event for event in parsed.events}
            self.assertEqual(set(by_id), {
                "opencode:session:session-1:msg-normal",
                "opencode:session:session-1:msg-output-only",
            })
            normal = by_id["opencode:session:session-1:msg-normal"]
            # prompt = net input 10 + cache.write 4 + cache.read 5。
            self.assertEqual(
                (normal.model, normal.prompt_tokens,
                 normal.completion_tokens, normal.cache_read_tokens,
                 normal.total_tokens, normal.requested_at, normal.project),
                ("opencode-model", 19, 3, 5, 22, CREATED_ISO, "project"))
            output_only = by_id["opencode:session:session-1:msg-output-only"]
            self.assertEqual(
                (output_only.prompt_tokens, output_only.completion_tokens,
                 output_only.cache_read_tokens, output_only.total_tokens),
                (0, 3, 0, 3))

    def test_ineligible_duplicate_cannot_override_billable_copy(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            primary = root / "primary.db"
            extra_modeless = root / "extra-modeless.db"
            extra_cache_only = root / "extra-cache-only.db"

            def write_db(path: Path, rows: list[tuple[str, dict]]) -> None:
                with sqlite_connection(path) as connection:
                    connection.execute(
                        "CREATE TABLE message (id TEXT PRIMARY KEY, "
                        "session_id TEXT, data TEXT)")
                    connection.executemany(
                        "INSERT INTO message VALUES(?,?,?)",
                        [_message(row_id, payload) for row_id, payload in rows])

            def valid_payload(tokens: dict) -> dict:
                return {
                    "role": "assistant", "time": {"created": CREATED_MS},
                    "modelID": "opencode-model", "tokens": tokens,
                    "path": {"root": "/work/project"},
                }

            write_db(primary, [
                ("msg-1", valid_payload({"input": 10, "output": 2})),
                ("msg-2", valid_payload({"input": 4, "output": 1})),
            ])
            # 同一消息的副本缺少模型名,且 token 总量更大。
            write_db(extra_modeless, [
                ("msg-1", {
                    "role": "assistant", "time": {"created": CREATED_MS},
                    "tokens": {"cache": {"read": 500}},
                    "path": {"root": "/work/project"},
                }),
            ])
            # 同一消息的副本只有 cache/write,且 token 总量更大。
            write_db(extra_cache_only, [
                ("msg-2", valid_payload({
                    "input": 0, "output": 0,
                    "cache": {"read": 500, "write": 500},
                })),
            ])

            items = opencode.discover({"config": {
                "data_root": str(primary),
                "extra_roots": [
                    str(extra_modeless), str(extra_cache_only)],
            }})
            self.assertEqual(len(items), 1)
            parsed = opencode.parse(items[0])
            self.assertFalse(parsed.skipped)
            by_id = {event.event_id: event for event in parsed.events}
            self.assertEqual(set(by_id), {
                "opencode:session:session-1:msg-1",
                "opencode:session:session-1:msg-2",
            })
            self.assertEqual(by_id["opencode:session:session-1:msg-1"].prompt_tokens, 10)
            self.assertEqual(by_id["opencode:session:session-1:msg-2"].prompt_tokens, 4)

    def test_v2_projection_applies_same_skip_condition(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "opencode"
            root.mkdir()
            with sqlite_connection(root / "opencode.db") as connection:
                connection.execute(
                    "CREATE TABLE session_v2 (id TEXT PRIMARY KEY, "
                    "directory TEXT)")
                connection.execute(
                    "CREATE TABLE session_message (id TEXT PRIMARY KEY, "
                    "session_id TEXT, type TEXT, time_created INTEGER, "
                    "data TEXT)")
                connection.execute("INSERT INTO session_v2 VALUES(?,?)",
                                   ("ses_v2", "/work/v2-project"))
                connection.executemany(
                    "INSERT INTO session_message VALUES(?,?,?,?,?)",
                    [
                        ("msg-modeless", "ses_v2", "assistant", CREATED_MS,
                         json.dumps({
                             "type": "assistant",
                             "time": {"created": CREATED_MS},
                             "tokens": {"cache": {"read": 80}},
                         })),
                        ("msg-cache-only", "ses_v2", "assistant", CREATED_MS,
                         json.dumps({
                             "type": "assistant",
                             "time": {"created": CREATED_MS},
                             "model": {"id": "claude-opus-4-6"},
                             "tokens": {"input": 0, "output": 0,
                                        "cache": {"read": 60}},
                         })),
                        ("msg-normal", "ses_v2", "assistant", CREATED_MS,
                         json.dumps({
                             "type": "assistant",
                             "time": {"created": CREATED_MS},
                             "model": {"id": "claude-opus-4-6"},
                             "tokens": {"input": 10, "output": 3,
                                        "reasoning": 1,
                                        "cache": {"read": 2, "write": 4}},
                         })),
                    ])

            parsed = self._discover_and_parse(root)
            self.assertEqual(len(parsed.events), 1)
            event = parsed.events[0]
            self.assertEqual(
                (event.model, event.prompt_tokens, event.completion_tokens,
                 event.cache_read_tokens, event.total_tokens,
                 event.project, event.session_id),
                ("claude-opus-4-6", 16, 4, 2, 20, "v2-project", "ses_v2"))

    def test_json_fallback_applies_same_skip_condition(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "opencode"
            directory_path = root / "storage" / "message" / "ses_json"
            directory_path.mkdir(parents=True)
            (directory_path / "msg-1.json").write_text(json.dumps({
                "id": "msg-modeless",
                "role": "assistant",
                "time": {"created": CREATED_MS},
                "tokens": {"cache": {"read": 40}},
            }), encoding="utf-8")
            (directory_path / "msg-2.json").write_text(json.dumps({
                "id": "msg-cache-only",
                "role": "assistant",
                "time": {"created": CREATED_MS},
                "modelID": "opencode-model",
                "tokens": {"input": 0, "output": 0, "reasoning": 9,
                           "cache": {"read": 30, "write": 2}},
            }), encoding="utf-8")
            (directory_path / "msg-3.json").write_text(json.dumps({
                "id": "msg-normal",
                "role": "assistant",
                "time": {"created": CREATED_MS},
                "modelID": "opencode-model",
                "tokens": {"input": 7, "output": 1,
                           "cache": {"read": 3, "write": 2}},
                "path": {"root": "/work/json-project"},
            }), encoding="utf-8")

            parsed = self._discover_and_parse(root)
            self.assertEqual(len(parsed.events), 1)
            event = parsed.events[0]
            self.assertEqual(
                (event.model, event.prompt_tokens, event.completion_tokens,
                 event.cache_read_tokens, event.total_tokens, event.project),
                ("opencode-model", 12, 1, 3, 13, "json-project"))


class OpencodeImportAuditTest(AppDatabaseTestCase):
    def test_import_skips_empty_rows_and_is_idempotent(self) -> None:
        from app.db.proxy_db import ProxyDatabase

        database = ProxyDatabase(str(self.proxy_path))
        root = self.root / "opencode"
        root.mkdir()
        with sqlite_connection(root / "opencode.db") as connection:
            connection.execute(
                "CREATE TABLE message (id TEXT PRIMARY KEY, "
                "session_id TEXT, data TEXT)")
            connection.executemany(
                "INSERT INTO message VALUES(?,?,?)",
                [
                    _message("msg-modeless", {
                        "role": "assistant", "time": {"created": CREATED_MS},
                        "tokens": {"cache": {"read": 120}},
                        "path": {"root": "/work/project"},
                    }),
                    _message("msg-cache-only", {
                        "role": "assistant", "time": {"created": CREATED_MS},
                        "modelID": "opencode-model",
                        "tokens": {"input": 0, "output": 0,
                                   "reasoning": 11,
                                   "cache": {"read": 90, "write": 30}},
                        "path": {"root": "/work/project"},
                    }),
                    _message("msg-normal", {
                        "role": "assistant", "time": {"created": CREATED_MS},
                        "modelID": "opencode-model",
                        "tokens": {"input": 10, "output": 2, "reasoning": 1,
                                   "cache": {"read": 5, "write": 4}},
                        "path": {"root": "/work/project"},
                    }),
                ])
        software_id = database.create_agent_software({
            "name": "opencode-agent", "agent_kind": "opencode",
            "config": {"data_root": str(root)},
        })

        self.assertEqual(import_once(database), 1)
        with sqlite_connection(self.proxy_path) as connection:
            rows = connection.execute(
                "SELECT event_id, model, prompt_tokens, completion_tokens, "
                "cache_read_tokens, total_tokens, requested_at "
                "FROM request_log WHERE agent_software_id=?",
                (software_id,),
            ).fetchall()
        self.assertEqual([tuple(row) for row in rows], [(
            "opencode:session:session-1:msg-normal", "opencode-model",
            19, 3, 5, 22, CREATED_ISO)])

        # 第二次导入幂等:不重复计数。
        self.assertEqual(import_once(ProxyDatabase(str(self.proxy_path))), 0)
        with sqlite_connection(self.proxy_path) as connection:
            count = connection.execute(
                "SELECT count(*) FROM request_log WHERE agent_software_id=?",
                (software_id,),
            ).fetchone()[0]
        self.assertEqual(count, 1)


if __name__ == "__main__":
    unittest.main()
