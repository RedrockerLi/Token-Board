"""ZCode cache-write 口径与 cache-only 跳过的审计回归测试。

ZCode 的 ``tokens.input`` 是 Anthropic 式口径,已包含 ``cache.read``;
``cache.write`` 不额外折入 prompt。上游 ``parsers/zcode.js`` 在
``!tokens.input && !tokens.output`` 时跳过该行,避免只有缓存读写的行被
当作有效请求写入。
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from app.services.agent_usage.adapters import zcode
from app.services.agent_usage.importer import import_once
from app.tests.support import AppDatabaseTestCase, sqlite_connection


def _create_message_db(path: Path, rows: list[dict], *,
                       session_directory: str = "/work/zcode-demo") -> None:
    with sqlite_connection(path) as connection:
        connection.execute(
            "CREATE TABLE session (id TEXT PRIMARY KEY, directory TEXT)")
        connection.execute(
            "CREATE TABLE message ("
            "session_id TEXT, time_created TEXT, data TEXT)")
        connection.execute(
            "INSERT INTO session VALUES (?,?)",
            ("z1", session_directory))
        for row in rows:
            connection.execute(
                "INSERT INTO message VALUES (?,?,?)",
                (row.get("session_id", "z1"),
                 row.get("time_created", "2026-09-20T15:00:00Z"),
                 json.dumps(row["data"])))


class ZcodeAdapterAuditTestCase(unittest.TestCase):
    def test_discover_and_parse_normalize_input_and_cache_write(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            db = root / "db.sqlite"
            _create_message_db(db, [{
                "data": {
                    "role": "assistant",
                    "modelId": "zcode-model",
                    "tokens": {
                        "input": 1000, "output": 100,
                        "cache": {"read": 400, "write": 20},
                    },
                    "path": {"root": "/work/zcode-demo"},
                },
            }])

            items = zcode.discover({"config": {"data_root": str(root)}})
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0].path, db)
            self.assertEqual(items[0].state_key, str(db))

            parsed = zcode.parse(items[0])
            self.assertFalse(parsed.skipped)
            self.assertEqual(parsed.record_count, 1)
            self.assertEqual(len(parsed.events), 1)
            event = parsed.events[0]
            self.assertEqual(event.model, "zcode-model")
            # input 含 cache.read:1000 - 400 = 600 独立输入;cache.write=20
            # 不并入 input,也不入账。prompt = 600 + 400 = 1000。
            self.assertEqual(event.prompt_tokens, 1000)
            self.assertEqual(event.cache_read_tokens, 400)
            self.assertEqual(event.completion_tokens, 100)
            self.assertEqual(event.total_tokens, 1100)
            self.assertEqual(event.requested_at, "2026-09-20T15:00:00Z")
            self.assertEqual(event.project, "zcode-demo")
            self.assertEqual(event.session_id, "z1")
            self.assertEqual(event.event_id, f"zcode:{db}:1")

    def test_cache_only_rows_are_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            db = root / "db.sqlite"
            _create_message_db(db, [
                {"data": {"role": "user", "tokens": {"input": 10}}},
                {"data": {
                    "role": "assistant", "modelId": "zcode-model",
                    "tokens": {"input": 0, "output": 0,
                               "cache": {"read": 50, "write": 10}},
                }},
                {"data": {
                    "role": "assistant", "modelId": "zcode-model",
                    "tokens": {"cache": {"read": 30}},
                }},
                {"data": {
                    "role": "assistant", "modelId": "zcode-model",
                    "tokens": {"input": 0, "output": 0,
                               "cache": {"read": 5, "write": 100}},
                }},
                # 仅缺输入但有输出:仍应入账,验证跳过条件不是“缺任一字段”。
                {"data": {
                    "role": "assistant", "modelId": "zcode-output-only",
                    "tokens": {"input": 0, "output": 10},
                }},
            ])

            items = zcode.discover({"config": {"data_root": str(db)}})
            self.assertEqual(len(items), 1)
            parsed = zcode.parse(items[0])
            self.assertFalse(parsed.skipped)
            self.assertEqual(parsed.record_count, 5)
            self.assertEqual(len(parsed.events), 1)
            event = parsed.events[0]
            self.assertEqual(event.model, "zcode-output-only")
            self.assertEqual(event.prompt_tokens, 0)
            self.assertEqual(event.completion_tokens, 10)
            self.assertEqual(event.cache_read_tokens, 0)
            self.assertEqual(event.total_tokens, 10)
            self.assertEqual(event.event_id, f"zcode:{db}:5")


class ZcodeImportAuditTestCase(AppDatabaseTestCase):
    def test_import_once_writes_normalized_row_and_is_idempotent(self) -> None:
        root = self.root / "zcode"
        root.mkdir()
        db = root / "db.sqlite"
        _create_message_db(db, [
            {"data": {"role": "user"}},
            {"data": {
                "role": "assistant",
                "modelId": "zcode-model",
                "tokens": {
                    "input": 1000, "output": 100,
                    "cache": {"read": 400, "write": 20},
                },
                "path": {"root": "/work/zcode-import"},
            }},
            {"data": {
                "role": "assistant",
                "modelId": "zcode-model",
                "tokens": {"input": 0, "output": 0,
                           "cache": {"read": 500, "write": 10}},
            }},
        ], session_directory="/work/zcode-import")

        database = self.proxy_database()
        software_id = database.create_agent_software({
            "name": "zcode-agent",
            "agent_kind": "zcode",
            "config": {"data_root": str(root)},
        })

        self.assertEqual(import_once(database), 1)
        with sqlite_connection(self.proxy_path) as connection:
            rows = connection.execute(
                "SELECT event_id,source_kind,model,prompt_tokens,"
                "completion_tokens,cache_read_tokens,total_tokens,requested_at "
                "FROM request_log WHERE agent_software_id=?",
                (software_id,)).fetchall()
            receipts = connection.execute(
                "SELECT count(*) FROM agent_usage_receipts "
                "WHERE software_id=?", (software_id,)).fetchone()[0]
        self.assertEqual(len(rows), 1)
        self.assertEqual(tuple(rows[0]), (
            f"zcode:{db}:2", "import", "zcode-model",
            1000, 100, 400, 1100, "2026-09-20T15:00:00Z",
        ))
        self.assertEqual(receipts, 1)

        # 第二次导入保持幂等:不新增 request_log 行或收据。
        self.assertEqual(import_once(database), 0)
        with sqlite_connection(self.proxy_path) as connection:
            count = connection.execute(
                "SELECT count(*) FROM request_log WHERE agent_software_id=?",
                (software_id,)).fetchone()[0]
            receipt_count = connection.execute(
                "SELECT count(*) FROM agent_usage_receipts "
                "WHERE software_id=?", (software_id,)).fetchone()[0]
        self.assertEqual((count, receipt_count), (1, 1))


if __name__ == "__main__":
    unittest.main()
