"""U02 Amp 适配器健壮性:null/畸形 token 字段与畸形记录。

上游 amp.js 对 token 字段用 ``|| 0`` 防护,对缺失的嵌套对象用可选链;
这里覆盖本仓库适配器在同样的畸形输入下不抛异常、正常记录口径不变,
以及真实导入路径的行值与二次导入幂等。
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from app.services.agent_usage.adapters import amp
from app.services.agent_usage.importer import import_once
from app.tests.support import AppDatabaseTestCase, sqlite_connection


class AmpMalformedParseTest(unittest.TestCase):
    @staticmethod
    def _event_rows(parsed) -> list[tuple]:
        return [
            (event.model, event.prompt_tokens, event.completion_tokens,
             event.cache_read_tokens, event.total_tokens, event.requested_at)
            for event in parsed.events
        ]

    def _parse_thread(self, thread: dict, name: str = "T-1.json"):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / name).write_text(json.dumps(thread), encoding="utf-8")
            items = amp.discover({"config": {"data_root": str(root)}})
            self.assertEqual(len(items), 1)
            return amp.parse(items[0])

    def test_ledger_null_and_malformed_tokens_do_not_raise(self) -> None:
        parsed = self._parse_thread({
            "id": "amp-thread-robust",
            "messages": [
                {"usage": {"cacheCreationInputTokens": 5,
                           "cacheReadInputTokens": 20}},
                {"usage": {"cacheCreationInputTokens": "oops",
                           "cacheReadInputTokens": "10"}},
                {"usage": {"cacheCreationInputTokens": None,
                           "cacheReadInputTokens": None}},
                "not-a-message",
            ],
            "usageLedger": {"events": [
                {"toMessageId": 0, "model": "amp-normal",
                 "timestamp": "2026-09-20T15:00:00Z",
                 "tokens": {"input": 100, "output": 8}},
                # input 为 null:按 0 处理;目标消息的畸形 cache 创建值归 0,
                # 字符串 cache read 计数保留
                {"toMessageId": 1, "model": "amp-null",
                 "timestamp": "2026-09-20T15:01:00Z",
                 "tokens": {"input": None, "output": 7}},
                # 字符串数字可解析;布尔 toMessageId 不是整数索引(上游
                # Number.isInteger(true/false) 均为 false)
                {"toMessageId": False, "model": "amp-bool",
                 "timestamp": "2026-09-20T15:02:00Z",
                 "tokens": {"input": "40", "output": None}},
                # 整数值浮点索引与上游 Number.isInteger(1.0) 一致
                {"toMessageId": 1.0, "model": "amp-float",
                 "timestamp": "2026-09-20T15:03:00Z",
                 "tokens": {"input": None, "output": 1}},
                # 目标消息不是对象:usage 视为空
                {"toMessageId": 3, "model": "amp-bad-target",
                 "timestamp": "2026-09-20T15:04:00Z",
                 "tokens": {"input": 3, "output": 1}},
                # tokens 非对象:退化为 0,只保留目标消息上的 cache 字段
                {"toMessageId": 1, "timestamp": "2026-09-20T15:05:00Z",
                 "tokens": "broken"},
                # 畸形记录/越界 toMessageId/坏时间戳/超大整数时间戳:
                # 逐条跳过,不抛异常
                None,
                "garbage",
                {"toMessageId": 99, "timestamp": "not-a-timestamp",
                 "tokens": {"input": 5, "output": 1}},
                {"toMessageId": 0, "timestamp": 10 ** 400,
                 "tokens": {"input": 5, "output": 1}},
            ]},
        })
        self.assertFalse(parsed.skipped)
        self.assertEqual(parsed.record_count, 10)
        self.assertEqual(self._event_rows(parsed), [
            ("amp-normal", 125, 8, 20, 133, "2026-09-20T15:00:00Z"),
            ("amp-null", 10, 7, 10, 17, "2026-09-20T15:01:00Z"),
            ("amp-bool", 40, 0, 0, 40, "2026-09-20T15:02:00Z"),
            ("amp-float", 10, 1, 10, 11, "2026-09-20T15:03:00Z"),
            ("amp-bad-target", 3, 1, 0, 4, "2026-09-20T15:04:00Z"),
            ("unknown", 10, 0, 10, 10, "2026-09-20T15:05:00Z"),
        ])

    def test_message_usage_null_and_malformed_tokens_do_not_raise(self) -> None:
        parsed = self._parse_thread({
            "id": "amp-thread-messages",
            "created": "2026-09-20T16:00:00Z",
            "messages": [
                # 无 ledger:走 messages 分支。缺时间戳回退 thread.created。
                {"timestamp": None, "usage": {
                    "model": "amp-msg-normal", "inputTokens": 30,
                    "outputTokens": 4, "cacheCreationInputTokens": 5,
                    "cacheReadInputTokens": 10}},
                {"usage": {
                    "model": "amp-msg-malformed", "inputTokens": "15",
                    "outputTokens": None, "cacheCreationInputTokens": None,
                    "cacheReadInputTokens": "bad"}},
                {"usage": {
                    "model": "amp-msg-null", "inputTokens": None,
                    "outputTokens": 9, "cacheCreationInputTokens": None,
                    "cacheReadInputTokens": None}},
                # usage 非对象/消息非对象/全零 usage 均跳过
                "not-a-message",
                {"usage": "broken"},
                {"usage": {"inputTokens": None, "outputTokens": 0}},
            ],
            # 畸形 ledger 非列表:回退 messages 分支
            "usageLedger": {"events": "not-a-list"},
        })
        self.assertFalse(parsed.skipped)
        self.assertEqual(parsed.record_count, 6)
        self.assertEqual(self._event_rows(parsed), [
            ("amp-msg-normal", 45, 4, 10, 49, "2026-09-20T16:00:00Z"),
            ("amp-msg-malformed", 15, 0, 0, 15, "2026-09-20T16:00:00Z"),
            ("amp-msg-null", 0, 9, 0, 9, "2026-09-20T16:00:00Z"),
        ])

    def test_discover_and_parse_skip_non_thread_files_and_bad_shapes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "T-empty.json").write_text(json.dumps({
                "id": "amp-empty", "messages": None,
                "usageLedger": {"events": None},
            }), encoding="utf-8")
            (root / "T-broken.json").write_text("{not json", encoding="utf-8")
            (root / "notes.json").write_text("{}", encoding="utf-8")
            (root / "T-notes.txt").write_text("not json", encoding="utf-8")
            nested = root / "nested"
            nested.mkdir()
            (nested / "T-broken.json").write_text("{not json", encoding="utf-8")

            items = amp.discover({"config": {"data_root": str(root)}})
            self.assertEqual(
                sorted(str(item.path.relative_to(root)) for item in items),
                ["T-broken.json", "T-empty.json", "nested/T-broken.json"])
            for item in items:
                parsed = amp.parse(item)
                self.assertFalse(parsed.skipped)
                self.assertEqual(parsed.events, ())
                self.assertEqual(parsed.record_count, 0)


class AmpMalformedImportTest(AppDatabaseTestCase):
    def test_import_malformed_ledger_rows_and_is_idempotent(self) -> None:
        database = self.proxy_database()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "threads"
            root.mkdir()
            (root / "T-import.json").write_text(json.dumps({
                "id": "amp-import-thread",
                "messages": [
                    {"usage": {"cacheCreationInputTokens": 5,
                               "cacheReadInputTokens": 20}},
                    {"usage": {"cacheCreationInputTokens": "bad",
                               "cacheReadInputTokens": None}},
                ],
                "usageLedger": {"events": [
                    {"toMessageId": 0, "model": "amp-model",
                     "timestamp": "2026-09-20T15:00:00Z",
                     "tokens": {"input": 100, "output": 8}},
                    {"toMessageId": 1, "model": "amp-null-model",
                     "timestamp": "2026-09-20T15:01:00Z",
                     "tokens": {"input": None, "output": 7}},
                    None,
                    {"toMessageId": 1, "timestamp": "2026-09-20T15:02:00Z",
                     "tokens": None},
                ]},
            }), encoding="utf-8")
            database.create_agent_software({
                "name": "amp-agent", "agent_kind": "amp",
                "config": {"data_root": str(root)},
            })

            self.assertEqual(import_once(database), 2)
            with sqlite_connection(self.proxy_path) as connection:
                rows = connection.execute(
                    "SELECT model,prompt_tokens,completion_tokens,"
                    "cache_read_tokens,total_tokens,requested_at "
                    "FROM request_log WHERE event_id LIKE 'amp:%' "
                    "ORDER BY requested_at").fetchall()
            self.assertEqual([tuple(row) for row in rows], [
                ("amp-model", 125, 8, 20, 133, "2026-09-20T15:00:00Z"),
                ("amp-null-model", 0, 7, 0, 7, "2026-09-20T15:01:00Z"),
            ])

            # 二次导入幂等:不新增行
            self.assertEqual(import_once(database), 0)
            with sqlite_connection(self.proxy_path) as connection:
                self.assertEqual(connection.execute(
                    "SELECT count(*) FROM request_log "
                    "WHERE event_id LIKE 'amp:%'").fetchone()[0], 2)


if __name__ == "__main__":
    unittest.main()
