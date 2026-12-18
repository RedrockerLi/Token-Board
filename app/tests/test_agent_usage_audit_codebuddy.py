"""CodeBuddy 适配器审计：stepSeq 去重、rawUsage/usage 形态、模型前缀、跨文件去重。

对应 U06：
* 同一 messageId 的多个 providerData.stepSeq 是独立请求；无 messageId 时退回记录 id。
* 读取 providerData.rawUsage / providerData.usage，接受 assistant message 与
  function_call 记录；cache-write 折入 prompt，cache-read 单列，输出不重复加 thinking。
* 模型名剥离 custom-*: 前缀，路由档位仍做 codebuddy-* 命名空间化。
* 跨文件重复调用使用不依赖路径的稳定 call 身份，并保留 usage score 最高的副本。
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from app.services.agent_usage.adapters import codebuddy
from app.services.agent_usage.importer import import_once
from app.services.agent_usage.ir import UsageSource
from app.tests.support import AppDatabaseTestCase, sqlite_connection


def _write_jsonl(path: Path, records: list[dict]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "\n".join(json.dumps(record) for record in records) + "\n",
        encoding="utf-8",
    )
    return path


def _parse_root(root: Path):
    items = codebuddy.discover({"config": {"data_root": str(root)}})
    return [event for item in items for event in codebuddy.parse(item).events]


class CodeBuddyAuditTest(unittest.TestCase):
    def test_same_message_id_keeps_each_step_and_record_id_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            session = root / "projects" / "encoded" / "session-1.jsonl"
            _write_jsonl(session, [
                {
                    "id": "c1", "sessionId": "s1", "timestamp": 1791900000000,
                    "type": "function_call", "callId": "call-1", "name": "Bash",
                    "arguments": "{}", "cwd": "/work/demo-project",
                    "providerData": {
                        "messageId": "m1", "stepSeq": 1,
                        "model": "hy4-preview", "requestModelId": "hy4-preview",
                        "rawUsage": {
                            "prompt_tokens": 1200, "completion_tokens": 40,
                            "prompt_cache_hit_tokens": 1000,
                            "prompt_cache_miss_tokens": 200,
                            "completion_thinking_tokens": 3,
                        },
                    },
                },
                {
                    "id": "c2", "sessionId": "s1", "timestamp": 1791900001000,
                    "type": "function_call", "callId": "call-2", "name": "Read",
                    "arguments": "{}",
                    "providerData": {
                        "messageId": "m1", "stepSeq": 2,
                        "model": "hy4-preview",
                        "rawUsage": {"prompt_tokens": 300, "completion_tokens": 5},
                    },
                },
                {
                    # No messageId anywhere: the record id is the stable fallback.
                    "id": "rec-only", "sessionId": "s1",
                    "timestamp": 1791900002000, "type": "message",
                    "role": "assistant", "content": [],
                    "providerData": {
                        "model": "glm-5.3",
                        "usage": {"inputTokens": 500, "outputTokens": 7,
                                  "inputTokensDetails": [{"cached_tokens": 400}]},
                    },
                },
            ])

            events = _parse_root(root)

        by_id = {event.event_id: event for event in events}
        self.assertEqual(set(by_id), {
            "codebuddy:call:m1:1",
            "codebuddy:call:m1:2",
            "codebuddy:call:rec-only",
        })
        first = by_id["codebuddy:call:m1:1"]
        self.assertEqual(
            (first.model, first.prompt_tokens, first.completion_tokens,
             first.cache_read_tokens, first.total_tokens, first.project),
            ("hy4-preview", 1200, 40, 1000, 1240, "demo-project"),
        )
        self.assertEqual(first.requested_at, "2026-10-13T14:00:00Z")
        second = by_id["codebuddy:call:m1:2"]
        self.assertEqual(
            (second.prompt_tokens, second.completion_tokens,
             second.cache_read_tokens, second.total_tokens),
            (300, 5, 0, 305),
        )
        fallback = by_id["codebuddy:call:rec-only"]
        self.assertEqual(
            (fallback.model, fallback.prompt_tokens, fallback.completion_tokens,
             fallback.cache_read_tokens, fallback.total_tokens),
            ("glm-5.3", 500, 7, 400, 507),
        )

    def test_raw_usage_function_call_and_provider_usage_message_shapes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            session = root / "projects" / "encoded" / "session-1.jsonl"
            _write_jsonl(session, [
                {
                    "id": "fc1", "sessionId": "s1", "timestamp": 1791900000000,
                    "type": "function_call", "callId": "call-1", "name": "Bash",
                    "arguments": "{}",
                    "providerData": {
                        "messageId": "m-fc", "stepSeq": 1,
                        "model": "custom-local:deepseek-flash",
                        "rawUsage": {
                            "prompt_tokens": 1000, "completion_tokens": 50,
                            "prompt_cache_hit_tokens": 600,
                            "prompt_cache_write_tokens": 100,
                            "completion_thinking_tokens": 20,
                            # Extra aliases all resolve to the same max buckets.
                            "cache_read_input_tokens": 500,
                            "cache_creation_input_tokens": 80,
                            "completion_tokens_details": {"reasoning_tokens": 15},
                            "prompt_tokens_details": {"cached_tokens": 300},
                        },
                    },
                },
                {
                    "id": "msg1", "sessionId": "s1", "timestamp": 1791900001000,
                    "type": "message", "role": "assistant", "content": [],
                    "providerData": {
                        "messageId": "m-msg", "stepSeq": 1,
                        "model": "glm-5.3",
                        "usage": {
                            "requests": 1, "inputTokens": 500,
                            "outputTokens": 7,
                            "inputTokensDetails": [{"cached_tokens": 400}],
                            "outputTokensDetails": [{"reasoning_tokens": 5}],
                        },
                    },
                },
                {
                    # Non-usage records in the same assistant turn stay ignored.
                    "id": "r1", "sessionId": "s1", "type": "reasoning",
                    "providerData": {"messageId": "m-msg", "stepSeq": 1},
                },
                {
                    "id": "fr1", "sessionId": "s1", "type": "function_call_result",
                    "callId": "call-1", "status": "completed",
                },
            ])

            events = _parse_root(root)

        by_id = {event.event_id: event for event in events}
        self.assertEqual(set(by_id), {
            "codebuddy:call:m-fc:1",
            "codebuddy:call:m-msg:1",
        })
        raw_event = by_id["codebuddy:call:m-fc:1"]
        # prompt = fresh 300 + cache-write 100 + cache-read 600 = 1000;
        # completion_thinking_tokens is already inside completion_tokens.
        self.assertEqual(
            (raw_event.model, raw_event.prompt_tokens, raw_event.completion_tokens,
             raw_event.cache_read_tokens, raw_event.total_tokens),
            ("deepseek-flash", 1000, 50, 600, 1050),
        )
        usage_event = by_id["codebuddy:call:m-msg:1"]
        self.assertEqual(
            (usage_event.model, usage_event.prompt_tokens,
             usage_event.completion_tokens, usage_event.cache_read_tokens,
             usage_event.total_tokens),
            ("glm-5.3", 500, 7, 400, 507),
        )

    def test_custom_model_prefix_is_stripped_and_tiers_stay_namespaced(self) -> None:
        self.assertEqual(
            codebuddy.normalize_model("custom-local:deepseek-flash"),
            "deepseek-flash",
        )
        self.assertEqual(codebuddy.normalize_model("custom-org:my-model"), "my-model")
        self.assertEqual(codebuddy.normalize_model("custom-local:auto"), "codebuddy-auto")
        self.assertEqual(codebuddy.normalize_model("auto"), "codebuddy-auto")
        self.assertEqual(
            codebuddy.normalize_model("custom-local:"), "custom-local:")
        self.assertEqual(
            codebuddy.normalize_model("claude-sonnet-4-6"), "claude-sonnet-4-6")

    def test_cross_file_duplicate_call_keeps_highest_usage_in_either_file_order(self) -> None:
        call_high = {
            "id": "high", "sessionId": "s1", "timestamp": 1791900000000,
            "type": "function_call", "callId": "call-high", "name": "Bash",
            "arguments": "{}",
            "providerData": {
                "messageId": "m-dup", "stepSeq": 1, "model": "hy4-preview",
                "rawUsage": {
                    "prompt_tokens": 1200, "completion_tokens": 40,
                    "prompt_cache_hit_tokens": 1000,
                },
            },
        }
        call_low = {
            "id": "low", "sessionId": "s1", "timestamp": 1791900000000,
            "type": "function_call", "callId": "call-low", "name": "Bash",
            "arguments": "{}",
            "providerData": {
                "messageId": "m-dup", "stepSeq": 1, "model": "hy4-preview",
                "rawUsage": {"prompt_tokens": 300, "completion_tokens": 5},
            },
        }
        event_ids = set()
        for high_first in (True, False):
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                project = root / "projects" / "encoded"
                _write_jsonl(project / "a.jsonl", [call_high if high_first else call_low])
                _write_jsonl(project / "b.jsonl", [call_low if high_first else call_high])

                items = codebuddy.discover({"config": {"data_root": str(root)}})
                self.assertEqual(len(items), 1)
                events = codebuddy.parse(items[0]).events

            self.assertEqual(len(events), 1)
            event = events[0]
            event_ids.add(event.event_id)
            self.assertNotIn(str(root), event.event_id)
            self.assertEqual(
                (event.prompt_tokens, event.completion_tokens,
                 event.cache_read_tokens, event.total_tokens),
                (1200, 40, 1000, 1240),
            )
        self.assertEqual(event_ids, {"codebuddy:call:m-dup:1"})


class CodeBuddyImportTest(AppDatabaseTestCase):
    def test_import_once_writes_deduped_rows_and_is_idempotent(self) -> None:
        from app.db.proxy_db import ProxyDatabase

        database = ProxyDatabase(str(self.proxy_path))
        root = self.root / "codebuddy"
        project = root / "projects" / "encoded"

        def call(message: str, step: int, raw: dict, timestamp: int) -> dict:
            return {
                "id": f"{message}-{step}-{timestamp}", "sessionId": "s1",
                "timestamp": timestamp, "type": "function_call",
                "callId": "call", "name": "Bash", "arguments": "{}",
                "cwd": "/work/demo-project",
                "providerData": {
                    "messageId": message, "stepSeq": step,
                    "model": "custom-local:deepseek-flash",
                    "requestModelId": "custom-local:deepseek-flash",
                    "rawUsage": raw,
                },
            }

        def assistant(message: str, step: int, usage: dict, timestamp: int) -> dict:
            return {
                "id": f"{message}-{step}-{timestamp}", "sessionId": "s1",
                "timestamp": timestamp, "type": "message", "role": "assistant",
                "content": [], "cwd": "/work/demo-project",
                "providerData": {
                    "messageId": message, "stepSeq": step,
                    "model": "glm-5.3", "usage": usage,
                },
            }

        high_raw = {
            "prompt_tokens": 1200, "completion_tokens": 40,
            "prompt_cache_hit_tokens": 1000, "prompt_cache_write_tokens": 50,
            "completion_thinking_tokens": 5,
        }
        low_raw = {"prompt_tokens": 300, "completion_tokens": 5}
        low_usage = {"inputTokens": 100, "outputTokens": 2}
        high_usage = {
            "inputTokens": 500, "outputTokens": 7,
            "inputTokensDetails": [{"cached_tokens": 400}],
        }
        # The higher copy for m1 is in a.jsonl, the higher copy for m2 is in
        # z.jsonl; both call identities must keep the highest score regardless
        # of which file is parsed last.
        _write_jsonl(project / "a.jsonl", [
            call("m1", 1, high_raw, 1791900000000),
            assistant("m2", 1, low_usage, 1791900000000),
        ])
        _write_jsonl(project / "z.jsonl", [
            call("m1", 1, low_raw, 1791900000000),
            assistant("m2", 1, high_usage, 1791900001000),
        ])
        software_id = database.create_agent_software({
            "name": "codebuddy-agent", "agent_kind": "codebuddy",
            "config": {"data_root": str(root)},
        })

        self.assertEqual(import_once(database), 2)
        query = (
            "SELECT event_id,model,prompt_tokens,completion_tokens,"
            "cache_read_tokens,total_tokens,requested_at "
            "FROM request_log WHERE agent_software_id=? ORDER BY event_id"
        )
        with sqlite_connection(self.proxy_path) as connection:
            rows = [tuple(row) for row in connection.execute(query, (software_id,))]
        self.assertEqual(rows, [
            ("codebuddy:call:m1:1", "deepseek-flash", 1200, 40, 1000, 1240,
             "2026-10-13T14:00:00Z"),
            ("codebuddy:call:m2:1", "glm-5.3", 500, 7, 400, 507,
             "2026-10-13T14:00:01Z"),
        ])

        # 再次导入幂等:不新增行,也不把高用量副本覆盖成低用量副本
        self.assertEqual(import_once(database), 0)
        with sqlite_connection(self.proxy_path) as connection:
            again = [tuple(row) for row in connection.execute(query, (software_id,))]
        self.assertEqual(again, rows)


if __name__ == "__main__":
    unittest.main()
