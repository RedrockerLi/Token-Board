"""Claude Code 适配器审计修复测试(U05)。

覆盖:
* api-request 行与首个 assistant block 的 requestRef 共同决定请求起点,
  重试/挂起首请求不会把 duration_ms 拉爆;thinkingDurationMs 推导首字时间;
* 晚出现的 cwd 按最终 session project 归属作用于同文件先前记录;
* 跨文件相同 call 身份(UUID / message+request ID)副本按最高 usage score
  取舍,与解析顺序无关;
* 匿名记录 fallback 身份带文件/会话身份,不同文件同 line_no 不碰撞;
* import_once → request_log 端到端行值与二次导入幂等。
"""

from __future__ import annotations

import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from app.db.proxy_db import ProxyDatabase
from app.services.agent_usage import registry
from app.services.agent_usage.adapters import claude_code
from app.services.agent_usage.importer import import_once
from app.tests.support import AppDatabaseTestCase, sqlite_connection


def _write_session(root: Path, project: str, session: str,
                   lines: list[dict]) -> Path:
    path = root / "projects" / project / f"{session}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "\n".join(json.dumps(line) for line in lines) + "\n",
        encoding="utf-8")
    return path


def _chain(kind: str, uuid: str, parent: str | None, ts: str,
           **extra) -> dict:
    return {"parentUuid": parent, "type": kind, "uuid": uuid,
            "timestamp": ts, **extra}


def _assistant(msg_id: str | None, uuid: str, parent: str | None,
               ts: str, usage: dict, *, index: int | None = 0,
               stop_reason: str | None = "end_turn",
               content: list | None = None, **extra) -> dict:
    message = {"model": "claude-opus-4-8", "usage": usage,
               "stop_reason": stop_reason}
    if msg_id is not None:
        message["id"] = msg_id
    if content is not None:
        message["content"] = content
    line = {"parentUuid": parent, "type": "assistant", "uuid": uuid,
            "message": message, "timestamp": ts, **extra}
    if index is not None:
        line["apiBlockIndex"] = index
    return line


class ClaudeCodeTimingTest(unittest.TestCase):
    def test_retry_uses_later_api_request_and_derives_thinking_first_token(
            self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            lines = [
                _chain("user", "c1", None, "2026-06-07T13:00:00.000Z"),
                {"type": "api-request", "id": "req-1",
                 "timestamp": "2026-06-07T13:00:00.010Z"},
                {"type": "api-request", "id": "req-2",
                 "timestamp": "2026-06-07T13:15:00.000Z"},
                # 第一次请求挂住 15 分钟后原样重发:第一块是带 thinkingDurationMs
                # 的思考块,回复耗时和首字只算重发那次 5 秒。
                _assistant(
                    "msg_retry", "c2", "c1", "2026-06-07T13:15:04.000Z",
                    {"input_tokens": 10, "output_tokens": 900},
                    stop_reason=None, requestRef="req-2",
                    content=[{"type": "thinking", "thinking": ""}],
                    thinkingDurationMs=3_000),
                _assistant(
                    "msg_retry", "c3", "c2", "2026-06-07T13:15:05.000Z",
                    {"input_tokens": 10, "output_tokens": 900},
                    index=1, requestRef="req-2"),
                # 没重发:请求比链上起点晚几毫秒发出,起点取请求发出时刻。
                _chain("user", "c4", "c3", "2026-06-07T13:16:00.000Z"),
                {"type": "api-request", "id": "req-3",
                 "timestamp": "2026-06-07T13:16:00.020Z"},
                _assistant(
                    "msg_plain", "c5", "c4", "2026-06-07T13:16:04.000Z",
                    {"input_tokens": 10, "output_tokens": 900},
                    requestRef="req-3"),
                # requestRef 对不上,或指向比链上起点还早的请求:按链上起点算。
                _chain("user", "c6", "c5", "2026-06-07T13:17:00.000Z"),
                _assistant(
                    "msg_unknown_ref", "c7", "c6",
                    "2026-06-07T13:17:03.000Z",
                    {"input_tokens": 10, "output_tokens": 900},
                    requestRef="req-missing"),
                _chain("user", "c8", "c7", "2026-06-07T13:18:00.000Z"),
                _assistant(
                    "msg_stale_ref", "c9", "c8", "2026-06-07T13:18:06.000Z",
                    {"input_tokens": 10, "output_tokens": 900},
                    requestRef="req-1"),
                # 思考时长比整段还长:耗时照常估,首字推不出来。
                _chain("user", "d1", "c9", "2026-06-07T13:20:00.000Z"),
                _assistant(
                    "msg_bad_think", "d2", "d1",
                    "2026-06-07T13:20:02.000Z",
                    {"input_tokens": 10, "output_tokens": 900},
                    content=[{"type": "thinking", "thinking": ""}],
                    thinkingDurationMs=5_000),
            ]
            _write_session(root, "-work-project", "session-timing", lines)

            items = claude_code.discover({"config": {"data_root": str(root)}})
            self.assertEqual(len(items), 1)
            parsed = claude_code.parse(items[0])
            events = {event.event_id: event for event in parsed.events}
            durations = {key: event.duration_ms for key, event in events.items()}
            self.assertEqual(durations, {
                "claude-code:call:msg_retry": 5_000,
                "claude-code:call:msg_plain": 3_980,
                "claude-code:call:msg_unknown_ref": 3_000,
                "claude-code:call:msg_stale_ref": 6_000,
                "claude-code:call:msg_bad_think": 2_000,
            })
            self.assertEqual(
                events["claude-code:call:msg_retry"].metadata
                .get("first_token_ms"), 1_000)
            self.assertIsNone(
                events["claude-code:call:msg_plain"].metadata
                .get("first_token_ms"))
            self.assertIsNone(
                events["claude-code:call:msg_bad_think"].metadata
                .get("first_token_ms"))

    def test_api_request_alone_is_a_valid_start_when_chain_parent_is_missing(
            self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            lines = [
                {"type": "api-request", "id": "req-only",
                 "timestamp": "2026-06-07T14:00:00.000Z"},
                _assistant(
                    "msg-api-only", "a1", "missing-parent",
                    "2026-06-07T14:00:04.000Z",
                    {"input_tokens": 5, "output_tokens": 5},
                    requestRef="req-only"),
            ]
            _write_session(root, "-work-project", "session-api", lines)

            parsed = claude_code.parse(
                claude_code.discover(
                    {"config": {"data_root": str(root)}})[0])
            self.assertEqual(len(parsed.events), 1)
            self.assertEqual(parsed.events[0].duration_ms, 4_000)


class ClaudeCodeProjectTest(unittest.TestCase):
    def test_late_cwd_applies_to_earlier_records_and_first_cwd_wins(
            self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            usage = {"input_tokens": 10, "output_tokens": 5}
            lines = [
                # 这条记录时文件里还没出现 cwd。
                _assistant("msg-before", "p1", None,
                           "2026-06-07T15:00:00.000Z", usage, index=None),
                # 空白 cwd 不算数。
                {"type": "user", "uuid": "p2", "parentUuid": "p1",
                 "timestamp": "2026-06-07T15:00:01.000Z", "cwd": "   "},
                # 晚出现的 cwd 决定整个 session 的项目归属。
                {"type": "user", "uuid": "p3", "parentUuid": "p2",
                 "timestamp": "2026-06-07T15:00:02.000Z",
                 "cwd": "/work/start-project"},
                # 之后 cd 到子目录不会把同一 session 拆成另一个项目。
                _assistant("msg-after", "p4", "p3",
                           "2026-06-07T15:00:03.000Z", usage, index=None,
                           cwd="/work/start-project/packages/api"),
            ]
            _write_session(root, "-work-fallback", "session-project", lines)

            items = claude_code.discover({"config": {"data_root": str(root)}})
            parsed = claude_code.parse(items[0])
            projects = {event.event_id: event.project
                        for event in parsed.events}
            self.assertEqual(projects, {
                "claude-code:call:msg-before": "start-project",
                "claude-code:call:msg-after": "start-project",
            })

    def test_fallback_project_is_used_without_any_cwd(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _write_session(root, "-Users-dev-fallback", "session-fallback", [
                _assistant("msg-no-cwd", "f1", None,
                           "2026-06-07T15:00:00.000Z",
                           {"input_tokens": 3, "output_tokens": 2},
                           index=None),
            ])

            parsed = claude_code.parse(
                claude_code.discover(
                    {"config": {"data_root": str(root)}})[0])
            self.assertEqual(parsed.events[0].project, "fallback")


class ClaudeCodeCrossFileTest(unittest.TestCase):
    @staticmethod
    def _copy_lines(scale: int, timestamp: str) -> list[dict]:
        usage = {"input_tokens": 10 * scale,
                 "output_tokens": 5 * scale}
        return [
            # message.id only
            _assistant("msg-dup", "copy-1", None, timestamp, usage,
                       index=None),
            # message.id + requestId
            _assistant("msg-req", "copy-2", None, timestamp, usage,
                       index=None, requestId="req-dup"),
            # uuid only (no message.id / requestId)
            _assistant(None, "uuid-dup", None, timestamp, usage,
                       index=None),
        ]

    def _parsed_order(self, root: Path, order: list[str]) -> dict:
        items = claude_code.discover({"config": {"data_root": str(root)}})
        by_name = {Path(item.path).name: item for item in items}
        self.assertEqual(set(by_name), set(order))
        batches = {}
        for name in order:
            batches[name] = claude_code.parse(by_name[name])
        return batches

    def test_cross_file_duplicate_keeps_highest_score_in_both_orders(
            self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            low = self._copy_lines(1, "2026-06-07T16:00:00.000Z")
            high = self._copy_lines(20, "2026-06-07T16:00:00.000Z")
            _write_session(root, "-work-project", "session-low", low)
            _write_session(root, "-work-project", "session-high", high)

            high_ids = {
                "claude-code:call:msg-dup",
                "claude-code:call:msg-req\0req-dup",
                "claude-code:call:uuid-dup",
            }
            for order in (
                ["session-low.jsonl", "session-high.jsonl"],
                ["session-high.jsonl", "session-low.jsonl"],
            ):
                batches = self._parsed_order(root, order)
                merged = {}
                for name in order:
                    for event in batches[name].events:
                        merged[event.event_id] = event
                self.assertEqual(set(merged), high_ids)
                for event in merged.values():
                    self.assertEqual(
                        (event.prompt_tokens, event.completion_tokens),
                        (200, 100))

                if order[0] == "session-high.jsonl":
                    # 先解析了高副本:后解析的低副本被抑制,不产生覆盖事件。
                    self.assertEqual(
                        [name for name in order
                         if not batches[name].events],
                        ["session-low.jsonl"])

    def test_cross_file_lower_copy_cannot_override_complete_copy(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            complete = self._copy_lines(5, "2026-06-07T16:00:00.000Z")
            # 零 token 副本本来就被 make_event 丢弃;用非零但更低的副本
            # 才能真正测到跨文件取舍与抑制。
            lower = [{
                "type": "assistant",
                "uuid": "copy-zero",
                "timestamp": "2026-06-07T16:00:00.000Z",
                "message": {
                    "id": "msg-dup", "model": "claude-opus-4-8",
                    "usage": {"input_tokens": 1, "output_tokens": 1},
                },
            }, {
                "type": "assistant",
                "uuid": "copy-zero-zero",
                "timestamp": "2026-06-07T16:00:00.000Z",
                "message": {
                    "id": "msg-dup-zero", "model": "claude-opus-4-8",
                    "usage": {"input_tokens": 0, "output_tokens": 0},
                },
            }]
            _write_session(root, "-work-project", "session-complete",
                           complete)
            _write_session(root, "-work-project", "session-zero", lower)

            batches = self._parsed_order(
                root, ["session-complete.jsonl", "session-zero.jsonl"])
            events = {event.event_id: event
                      for batch in batches.values()
                      for event in batch.events}
            self.assertEqual(
                events["claude-code:call:msg-dup"].prompt_tokens, 50)
            self.assertNotIn("claude-code:call:msg-dup-zero", events)


class ClaudeCodeAnonymousTest(unittest.TestCase):
    def test_anonymous_records_at_same_line_do_not_collide_across_files(
            self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for session, input_tokens in (("session-a", 5), ("session-b", 7)):
                _write_session(root, "-work-project", session, [
                    {"type": "assistant", "timestamp":
                     "2026-06-07T17:00:00.000Z",
                     "message": {
                         "model": "claude-opus-4-8",
                         "usage": {"input_tokens": input_tokens,
                                   "output_tokens": 2},
                     }},
                ])

            items = claude_code.discover({"config": {"data_root": str(root)}})
            self.assertEqual(len(items), 2)
            events = [event for item in items
                      for event in claude_code.parse(item).events]
            ids = {event.event_id for event in events}
            self.assertEqual(ids, {
                "claude-code:call:session-a:1",
                "claude-code:call:session-b:1",
            })
            self.assertEqual(
                sorted((event.prompt_tokens, event.completion_tokens)
                       for event in events),
                [(5, 2), (7, 2)])


class ClaudeCodeImportAuditTest(AppDatabaseTestCase):
    def _import(self) -> int:
        return import_once(ProxyDatabase(str(self.proxy_path)))

    def _write_claude_root(self, name: str, sessions: dict[str, list[dict]]
                           ) -> Path:
        root = Path(self.root) / name
        for session, lines in sessions.items():
            _write_session(root, "-work-project", session, lines)
        return root

    def _create_software(self, root: Path) -> int:
        database = ProxyDatabase(str(self.proxy_path))
        return database.create_agent_software({
            "name": "claude-agent", "agent_kind": "claude-code",
            "config": {"data_root": str(root)},
        })

    def test_import_retry_timing_row_and_idempotence(self) -> None:
        root = self._write_claude_root("claude-import", {
            "session-import": [
                _chain("user", "u1", None, "2026-08-13T13:00:00.000Z"),
                {"type": "api-request", "id": "req-1",
                 "timestamp": "2026-08-13T13:00:10.000Z"},
                {"type": "api-request", "id": "req-2",
                 "timestamp": "2026-08-13T13:01:00.000Z"},
                _assistant(
                    "msg-import", "a1", "u1",
                    "2026-08-13T13:01:02.500Z",
                    {"input_tokens": 11,
                     "cache_read_input_tokens": 13,
                     "cache_creation_input_tokens": 17,
                     "output_tokens": 300},
                    requestRef="req-2"),
                # 晚出现的 cwd 决定同文件先前记录的 session project。
                {"type": "user", "uuid": "u2", "parentUuid": "a1",
                 "timestamp": "2026-08-13T13:01:03.000Z",
                 "cwd": "/work/late-project"},
            ],
        })
        software_id = self._create_software(root)

        self.assertEqual(self._import(), 1)
        with sqlite_connection(self.proxy_path) as connection:
            row = connection.execute(
                "SELECT event_id,model,prompt_tokens,completion_tokens,"
                "cache_read_tokens,total_tokens,requested_at,"
                "duration_ms,output_tps,agent_software_id "
                "FROM request_log WHERE agent_software_id=?",
                (software_id,)).fetchone()
        self.assertEqual(tuple(row[:6]), (
            "claude-code:call:msg-import", "claude-opus-4-8",
            41, 300, 13, 341))
        self.assertEqual(row[6], "2026-08-13T13:01:02Z")
        self.assertEqual(row[7], 2_500)
        self.assertAlmostEqual(row[8], 300 * 1000.0 / 2_500)
        self.assertEqual(row[9], software_id)

        # 二次导入幂等:同一 source 未变化,不重复插行、耗时不变。
        self.assertEqual(self._import(), 0)
        with sqlite_connection(self.proxy_path) as connection:
            again = connection.execute(
                "SELECT count(*),max(duration_ms),max(output_tps) "
                "FROM request_log WHERE agent_software_id=?",
                (software_id,)).fetchone()
        self.assertEqual(again, (1, 2_500, 120.0))

    def _run_cross_file_order(self, order: list[str]) -> None:
        low_lines = ClaudeCodeCrossFileTest._copy_lines(
            1, "2026-08-13T14:00:00.000Z")
        high_lines = ClaudeCodeCrossFileTest._copy_lines(
            20, "2026-08-13T14:00:00.000Z")
        root = self._write_claude_root("claude-order", {
            "session-low": low_lines,
            "session-high": high_lines,
        })
        software_id = self._create_software(root)

        original_discover = claude_code.discover
        seen_order = []

        def ordered_discover(software, stop_event=None):
            sources = original_discover(software, stop_event)
            by_name = {Path(item.path).name: item for item in sources}
            result = [by_name[name] for name in order]
            seen_order.extend(Path(item.path).name for item in result)
            return result

        spec = registry.ADAPTER_SPECS["claude-code"]
        patched_spec = replace(spec, discover=ordered_discover)
        with patch.dict(registry.ADAPTER_SPECS,
                        {"claude-code": patched_spec}):
            self.assertEqual(self._import(), 3)
        self.assertEqual(seen_order, order)

        with sqlite_connection(self.proxy_path) as connection:
            rows = connection.execute(
                "SELECT event_id,prompt_tokens,completion_tokens "
                "FROM request_log WHERE agent_software_id=? "
                "ORDER BY event_id", (software_id,)).fetchall()
        self.assertEqual(len(rows), 3)
        for _event_id, prompt, completion in rows:
            self.assertEqual((prompt, completion), (200, 100))

        self.assertEqual(self._import(), 0)
        with sqlite_connection(self.proxy_path) as connection:
            self.assertEqual(connection.execute(
                "SELECT count(*) FROM request_log "
                "WHERE agent_software_id=?",
                (software_id,)).fetchone()[0], 3)

    def test_import_cross_file_duplicate_low_then_high(self) -> None:
        self._run_cross_file_order(
            ["session-low.jsonl", "session-high.jsonl"])

    def test_import_cross_file_duplicate_high_then_low(self) -> None:
        self._run_cross_file_order(
            ["session-high.jsonl", "session-low.jsonl"])

    def test_later_low_copy_cannot_downgrade_already_imported_high_row(
            self) -> None:
        low_lines = ClaudeCodeCrossFileTest._copy_lines(
            1, "2026-08-13T15:00:00.000Z")
        high_lines = ClaudeCodeCrossFileTest._copy_lines(
            20, "2026-08-13T15:00:00.000Z")
        root = self._write_claude_root("claude-incremental", {
            "session-high": high_lines,
        })
        software_id = self._create_software(root)

        self.assertEqual(self._import(), 3)
        with sqlite_connection(self.proxy_path) as connection:
            rows = connection.execute(
                "SELECT prompt_tokens,completion_tokens FROM request_log "
                "WHERE agent_software_id=?", (software_id,)).fetchall()
        self.assertEqual(set(rows), {(200, 100)})

        # 低副本所在的会话文件后来才出现:收据更新路径不得把它写回低值。
        _write_session(root, "-work-project", "session-low", low_lines)
        self.assertEqual(self._import(), 0)
        with sqlite_connection(self.proxy_path) as connection:
            rows = connection.execute(
                "SELECT prompt_tokens,completion_tokens FROM request_log "
                "WHERE agent_software_id=?", (software_id,)).fetchall()
        self.assertEqual(set(rows), {(200, 100)})


if __name__ == "__main__":
    unittest.main()
