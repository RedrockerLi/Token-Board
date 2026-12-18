"""CodeArts Agent 跨库去重回归测试（U15）。

对齐 ref/vibe-usage/src/parsers/codearts-agent.js：发现多个数据库后合并读取，
按 ``(sessionId, messageId)`` 去重并保留 token footprint 最大的副本，事件身份
不依赖数据库路径，复制或重定位后的相同调用不会重复计数。
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from app.services.agent_usage.adapters import codearts_agent
from app.services.agent_usage.ir import UsageSource
from app.tests.support import AppDatabaseTestCase, sqlite_connection


CREATED_MS = 1789525600000
CREATED_UTC = "2026-09-16T02:26:40Z"


def _message(
    message_id: str,
    session_id: str,
    *,
    role: str = "assistant",
    created: int = CREATED_MS,
    model: str = "GLM-5.2",
    root: str = "/work/codearts-proj",
    tokens: dict | None = None,
) -> tuple:
    data = {
        "role": role,
        "modelID": model,
        "time": {"created": created},
        "path": {"root": root},
        "tokens": tokens or {},
    }
    return (
        message_id,
        session_id,
        created,
        created,
        json.dumps(data),
    )


def _write_db(path: Path, *, sessions=None, messages=()) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    try:
        conn.execute(
            "CREATE TABLE session ("
            "id TEXT PRIMARY KEY, parent_id TEXT, directory TEXT NOT NULL)"
        )
        conn.execute(
            "CREATE TABLE message ("
            "id TEXT PRIMARY KEY, session_id TEXT NOT NULL, "
            "time_created INTEGER NOT NULL, time_updated INTEGER NOT NULL, "
            "data TEXT NOT NULL)"
        )
        conn.executemany(
            "INSERT INTO session VALUES (?,?,?)",
            sessions if sessions is not None else [("s1", None, "/work/codearts-proj")],
        )
        conn.executemany(
            "INSERT INTO message VALUES (?,?,?,?,?)", messages,
        )
        conn.commit()
    finally:
        conn.close()
    return path


class CodeArtsAgentDedupTest(unittest.TestCase):
    def test_discover_merges_roots_into_one_source_and_dedups_paths(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            db_a = _write_db(base / "a" / "opencode.db")
            db_b = _write_db(base / "b" / "codearts-data" / "opencode.db")
            alias = base / "alias"
            os.symlink(base / "a", alias)

            value = os.pathsep.join(
                [str(base / "b"), str(base / "a"), str(alias), str(base / "a")]
            )
            with patch.dict(os.environ, {"VIBE_USAGE_CODEARTS_AGENT_DIRS": value}):
                items = codearts_agent.discover({"config": {}})

        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].path, db_b.resolve())
        self.assertEqual(
            tuple(Path(value) for value in items[0].context["stores"]),
            (db_b.resolve(), db_a.resolve()),
        )

    def test_parse_dedups_copies_in_any_order_and_keeps_richest_footprint(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            poor_tokens = {
                "input": 10, "output": 2,
                "cache": {"read": 1, "write": 1}, "reasoning": 1,
            }
            rich_tokens = {
                "input": 80, "output": 25,
                "cache": {"read": 20, "write": 15}, "reasoning": 5,
            }
            db_a = _write_db(base / "a" / "opencode.db", messages=[
                _message("m-dup", "s1", tokens=poor_tokens),
                _message("m-rich", "s1", tokens={
                    "input": 20, "output": 5,
                    "cache": {"read": 5, "write": 5}, "reasoning": 5,
                }),
                _message("m-a-only", "s1", tokens={"input": 7, "output": 3}),
            ])
            db_b = _write_db(base / "b" / "opencode.db", messages=[
                _message("m-dup", "s1", tokens=poor_tokens),
                _message("m-rich", "s1", tokens=rich_tokens),
                _message("m-b-only", "s1", tokens={"input": 9, "output": 4}),
            ])

            def parsed_for(root_order: list[Path]):
                env = os.pathsep.join(str(root) for root in root_order)
                with patch.dict(os.environ, {"VIBE_USAGE_CODEARTS_AGENT_DIRS": env}):
                    item = codearts_agent.discover({"config": {}})[0]
                    return codearts_agent.parse(item)

            first = parsed_for([db_a.parent, db_b.parent])
            second = parsed_for([db_b.parent, db_a.parent])

        for parsed in (first, second):
            self.assertFalse(parsed.skipped)
            self.assertEqual(len(parsed.events), 4)
        by_id_first = {event.event_id: event for event in first.events}
        by_id_second = {event.event_id: event for event in second.events}
        self.assertEqual(set(by_id_first), set(by_id_second))
        self.assertEqual(set(by_id_first), {
            "codearts-agent:session:s1:m-dup",
            "codearts-agent:session:s1:m-rich",
            "codearts-agent:session:s1:m-a-only",
            "codearts-agent:session:s1:m-b-only",
        })
        rich = by_id_first["codearts-agent:session:s1:m-rich"]
        self.assertEqual(
            (rich.model, rich.prompt_tokens, rich.completion_tokens,
             rich.cache_read_tokens, rich.total_tokens,
             rich.requested_at, rich.project, rich.session_id),
            ("GLM-5.2", 115, 30, 20, 145, CREATED_UTC,
             "codearts-proj", "s1"),
        )
        # 顺序反转时胜出副本仍是 rich：token 与时间戳都来自最大的副本。
        self.assertEqual(
            (by_id_second[rich.event_id].prompt_tokens,
             by_id_second[rich.event_id].completion_tokens,
             by_id_second[rich.event_id].cache_read_tokens,
             by_id_second[rich.event_id].total_tokens),
            (115, 30, 20, 145),
        )

    def test_equal_footprint_tie_is_order_independent(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            tokens = {"input": 10, "output": 2}
            db_a = _write_db(base / "a" / "opencode.db", messages=[
                _message("m1", "s1", model="", tokens=tokens),
            ])
            db_b = _write_db(base / "b" / "opencode.db", messages=[
                _message("m1", "s1", model="GLM-5.2", tokens=tokens),
            ])

            def model_for(root_order: list[Path]) -> str:
                env = os.pathsep.join(str(root) for root in root_order)
                with patch.dict(os.environ, {"VIBE_USAGE_CODEARTS_AGENT_DIRS": env}):
                    item = codearts_agent.discover({"config": {}})[0]
                    parsed = codearts_agent.parse(item)
                self.assertEqual(len(parsed.events), 1)
                return parsed.events[0].model

            self.assertEqual(model_for([db_a.parent, db_b.parent]), "GLM-5.2")
            self.assertEqual(model_for([db_b.parent, db_a.parent]), "GLM-5.2")

    def test_parse_dedup_key_includes_session_id(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            db_a = _write_db(base / "a" / "opencode.db", messages=[
                _message("m-same", "s1", tokens={"input": 10, "output": 2}),
            ])
            db_b = _write_db(base / "b" / "opencode.db", messages=[
                _message("m-same", "s2", tokens={"input": 20, "output": 4}),
            ])
            env = os.pathsep.join([str(db_a.parent), str(db_b.parent)])
            with patch.dict(os.environ, {"VIBE_USAGE_CODEARTS_AGENT_DIRS": env}):
                item = codearts_agent.discover({"config": {}})[0]
                parsed = codearts_agent.parse(item)

        self.assertFalse(parsed.skipped)
        self.assertEqual(
            {event.event_id for event in parsed.events},
            {"codearts-agent:session:s1:m-same",
             "codearts-agent:session:s2:m-same"},
        )

    def test_event_identity_is_independent_of_database_path(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            original = _write_db(base / "original" / "opencode.db", messages=[
                _message("m1", "s1", tokens={"input": 10, "output": 2}),
            ])
            relocated = base / "relocated" / "opencode.db"
            relocated.parent.mkdir(parents=True)
            shutil.copy2(original, relocated)

            first = codearts_agent.parse(UsageSource(path=original))
            second = codearts_agent.parse(UsageSource(path=relocated))

        self.assertEqual(len(first.events), 1)
        self.assertEqual(len(second.events), 1)
        self.assertEqual(first.events[0].event_id, second.events[0].event_id)

    def test_parse_preserves_schema_guard_and_read_error_handling(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            # 结构不兼容：缺少 message 表,读取异常转成 skipped + warning。
            broken_schema = base / "schema" / "opencode.db"
            broken_schema.parent.mkdir(parents=True)
            conn = sqlite3.connect(broken_schema)
            conn.execute("CREATE TABLE session (id TEXT PRIMARY KEY)")
            conn.commit()
            conn.close()
            parsed = codearts_agent.parse(UsageSource(path=broken_schema))
            self.assertTrue(parsed.skipped)
            self.assertEqual(parsed.events, ())
            self.assertEqual(len(parsed.warnings), 1)
            self.assertIn(str(broken_schema), parsed.warnings[0])
            self.assertIn("cannot read", parsed.warnings[0])

            # 多库中一个损坏时整批抑制,不返回部分结果。
            good = _write_db(base / "good" / "opencode.db", messages=[
                _message("m1", "s1", tokens={"input": 10, "output": 2}),
            ])
            corrupt = base / "corrupt" / "opencode.db"
            corrupt.parent.mkdir(parents=True)
            corrupt.write_bytes(b"not a sqlite database")
            env = os.pathsep.join([str(good.parent), str(corrupt.parent)])
            with patch.dict(os.environ, {"VIBE_USAGE_CODEARTS_AGENT_DIRS": env}):
                item = codearts_agent.discover({"config": {}})[0]
                parsed = codearts_agent.parse(item)
            self.assertTrue(parsed.skipped)
            self.assertEqual(parsed.events, ())
            self.assertTrue(any(str(corrupt) in warning
                                for warning in parsed.warnings))

            # 单一缺失文件仍是正常的“未安装”空结果。
            missing = codearts_agent.parse(
                UsageSource(path=base / "missing" / "opencode.db"))
            self.assertFalse(missing.skipped)
            self.assertEqual(missing.events, ())

    def test_stop_event_marks_batch_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            db = _write_db(Path(directory) / "opencode.db", messages=[
                _message("m1", "s1", tokens={"input": 10, "output": 2}),
            ])
            stop = threading.Event()
            stop.set()
            parsed = codearts_agent.parse(UsageSource(path=db), stop_event=stop)

        self.assertTrue(parsed.skipped)
        self.assertEqual(parsed.events, ())


class CodeArtsAgentImportTestCase(AppDatabaseTestCase):
    def test_import_once_dedups_copies_and_stays_idempotent(self) -> None:
        from app.db.proxy_db import ProxyDatabase
        from app.services.agent_usage.importer import import_once

        root = self.root / "codearts"
        poor = _write_db(root / "poor" / "opencode.db", messages=[
            _message("m-1", "s1", tokens={
                "input": 10, "output": 2,
                "cache": {"read": 1, "write": 1}, "reasoning": 1,
            }),
        ])
        rich = _write_db(root / "rich" / "opencode.db", messages=[
            _message("m-1", "s1", tokens={
                "input": 80, "output": 25,
                "cache": {"read": 20, "write": 15}, "reasoning": 5,
            }),
        ])
        database = ProxyDatabase(str(self.proxy_path))
        software_id = database.create_agent_software({
            "name": "codearts-agent", "agent_kind": "codearts-agent",
        })

        def rows():
            with sqlite_connection(self.proxy_path) as connection:
                return [tuple(row) for row in connection.execute(
                    "SELECT agent_software_id,model,prompt_tokens,"
                    "completion_tokens,cache_read_tokens,total_tokens,"
                    "requested_at FROM request_log ORDER BY id"
                ).fetchall()]

        first_env = os.pathsep.join([str(poor.parent), str(rich.parent)])
        with patch.dict(os.environ, {
                "VIBE_USAGE_CODEARTS_AGENT_DIRS": first_env}):
            self.assertEqual(import_once(database), 1)
            self.assertEqual(rows(), [(
                software_id, "GLM-5.2", 115, 30, 20, 145, CREATED_UTC,
            )])
            # 二次导入幂等：同一份数据库与副本都不重复计数。
            self.assertEqual(import_once(database), 0)
            self.assertEqual(len(rows()), 1)

            # 重定位到新路径后，相同调用的事件身份不变，不会再次入库。
            relocated = root / "relocated" / "opencode.db"
            relocated.parent.mkdir(parents=True)
            shutil.copy2(rich, relocated)
            with patch.dict(os.environ, {
                    "VIBE_USAGE_CODEARTS_AGENT_DIRS": str(relocated.parent)}):
                self.assertEqual(import_once(database), 0)
                self.assertEqual(rows(), [(
                    software_id, "GLM-5.2", 115, 30, 20, 145, CREATED_UTC,
                )])


if __name__ == "__main__":
    unittest.main()
