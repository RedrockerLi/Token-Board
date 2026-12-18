"""WorkBuddy 副本取 richest 的审计回归测试。

对齐 ref/vibe-usage/src/parsers/workbuddy.js：同一记录 id 在多个文件/根源
出现时按 usage score 选最丰富副本，同分归属不依赖扫描顺序，事件 id 保持
``workbuddy:record:<id>``。
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.services.agent_usage.adapters import workbuddy
from app.services.agent_usage.importer import import_once
from app.services.agent_usage.ir import UsageSource
from app.tests.support import AppDatabaseTestCase, sqlite_connection

RECORD_ID = "shared-record"
HIGH_USAGE = {
    "inputTokens": 100,
    "outputTokens": 30,
    "input_details": [{"cached_tokens": 40}],
    "output_details": [{"reasoning_tokens": 10}],
}
LOW_USAGE = {"inputTokens": 10, "outputTokens": 2}


def _record(identifier: str, usage: dict, *, model: str = "wb-model",
            timestamp: str = "2026-08-24T01:00:00Z",
            cwd: str | None = None) -> dict:
    record = {
        "id": identifier,
        "sessionId": "session",
        "type": "message",
        "role": "assistant",
        "status": "completed",
        "timestamp": timestamp,
        "providerData": {"requestModelId": model, "usage": usage},
    }
    if cwd is not None:
        record["cwd"] = cwd
    return record


def _write(path: Path, records: list[dict]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "\n".join(json.dumps(record) for record in records) + "\n",
        encoding="utf-8",
    )
    return path


class WorkbuddyDedupTest(unittest.TestCase):
    def _parse_tree(self, root: Path) -> list:
        items = workbuddy.discover({"config": {"data_root": str(root)}})
        self.assertEqual(len(items), 1)
        self.assertTrue(items[0].context["files"])
        return list(workbuddy.parse(items[0]).events)

    def test_highest_score_copy_wins_regardless_of_path_order(self) -> None:
        for high_project, low_project in (
            ("alpha-project", "beta-project"),
            ("beta-project", "alpha-project"),
        ):
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                _write(root / "projects" / high_project / "session.jsonl", [
                    _record(RECORD_ID, HIGH_USAGE, model="wb-high"),
                ])
                _write(root / "projects" / low_project / "session.jsonl", [
                    _record(RECORD_ID, LOW_USAGE, model="wb-low"),
                ])

                events = self._parse_tree(root)
                self.assertEqual(len(events), 1)
                event = events[0]
                self.assertEqual(event.event_id, f"workbuddy:record:{RECORD_ID}")
                self.assertEqual(event.model, "wb-high")
                self.assertEqual(event.project, high_project)
                self.assertEqual((
                    event.prompt_tokens, event.completion_tokens,
                    event.cache_read_tokens, event.total_tokens,
                ), (100, 30, 40, 130))

    def test_highest_score_copy_wins_across_data_roots(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            first = Path(directory) / "first"
            second = Path(directory) / "second"
            _write(first / "projects" / "low-project" / "session.jsonl", [
                _record(RECORD_ID, LOW_USAGE, model="wb-low"),
            ])
            _write(second / "projects" / "high-project" / "session.jsonl", [
                _record(RECORD_ID, HIGH_USAGE, model="wb-high"),
            ])
            with patch.dict(os.environ, {
                    "VIBE_USAGE_WORKBUDDY_DIRS":
                        f"{first}{os.pathsep}{second}"}):
                items = workbuddy.discover({})
                self.assertEqual(len(items), 1)
                events = list(workbuddy.parse(items[0]).events)
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0].model, "wb-high")
            self.assertEqual(events[0].project, "high-project")
            self.assertEqual(events[0].prompt_tokens, 100)

    def test_equal_score_copy_keeps_a_stable_project(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            alpha = _write(root / "projects" / "alpha" / "session.jsonl", [
                _record(RECORD_ID, HIGH_USAGE, cwd="/work/alpha-project"),
            ])
            beta = _write(root / "projects" / "beta" / "session.jsonl", [
                _record(RECORD_ID, HIGH_USAGE, cwd="/work/beta-project"),
            ])
            self.assertEqual(alpha, workbuddy.discover(
                {"config": {"data_root": str(root)}})[0].context["files"][0]["path"])

            source = workbuddy.discover(
                {"config": {"data_root": str(root)}})[0]
            forward = list(workbuddy.parse(source).events)
            reordered = UsageSource(
                path=beta,
                key="reordered",
                context={"files": tuple(reversed(source.context["files"]))},
            )
            backward = list(workbuddy.parse(reordered).events)

            self.assertEqual(len(forward), 1)
            self.assertEqual(len(backward), 1)
            self.assertEqual(forward[0].event_id, f"workbuddy:record:{RECORD_ID}")
            self.assertEqual(backward[0].event_id, f"workbuddy:record:{RECORD_ID}")
            self.assertEqual(forward[0].project, "alpha-project")
            self.assertEqual(backward[0].project, forward[0].project)
            self.assertEqual(forward[0].prompt_tokens, backward[0].prompt_tokens)

    def test_discover_skips_non_projects_suffix_and_dedups_roots(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            project = _write(
                root / "projects" / "encoded" / "session.jsonl",
                [_record(RECORD_ID, LOW_USAGE)],
            )
            with patch.dict(os.environ, {
                    "VIBE_USAGE_WORKBUDDY_DIRS":
                        f"{root}{os.pathsep}{root / 'projects'}"}):
                items = workbuddy.discover({})
            self.assertEqual(len(items), 1)
            self.assertEqual(len(items[0].context["files"]), 1)
            self.assertEqual(items[0].context["files"][0]["path"], project)


class WorkbuddyImportAuditTest(AppDatabaseTestCase):
    def setUp(self) -> None:
        super().setUp()
        self._sessions = tempfile.TemporaryDirectory()

    def tearDown(self) -> None:
        self._sessions.cleanup()
        super().tearDown()

    def test_import_once_stores_the_richest_copy_and_stays_idempotent(self) -> None:
        from app.db.proxy_db import ProxyDatabase

        database = ProxyDatabase(str(self.proxy_path))
        root = Path(self._sessions.name) / "workbuddy"
        _write(root / "projects" / "alpha" / "session.jsonl", [
            _record(RECORD_ID, LOW_USAGE, model="wb-low",
                    timestamp="2026-08-24T02:00:00Z"),
        ])
        _write(root / "projects" / "beta" / "session.jsonl", [
            _record(RECORD_ID, HIGH_USAGE, model="wb-high",
                    timestamp="2026-08-24T01:00:00Z"),
        ])
        database.create_agent_software({
            "name": "workbuddy-agent",
            "agent_kind": "workbuddy",
            "config": {"data_root": str(root)},
        })

        self.assertEqual(import_once(database), 1)
        with sqlite_connection(self.proxy_path) as connection:
            rows = connection.execute(
                "SELECT event_id,model,prompt_tokens,completion_tokens,"
                "cache_read_tokens,total_tokens,requested_at "
                "FROM request_log WHERE agent_software_id IS NOT NULL"
            ).fetchall()
        self.assertEqual([tuple(row) for row in rows], [(
            f"workbuddy:record:{RECORD_ID}", "wb-high", 100, 30, 40, 130,
            "2026-08-24T01:00:00Z",
        )])

        self.assertEqual(import_once(database), 0)
        with sqlite_connection(self.proxy_path) as connection:
            rows_again = connection.execute(
                "SELECT event_id,model,prompt_tokens,completion_tokens,"
                "cache_read_tokens,total_tokens,requested_at "
                "FROM request_log WHERE agent_software_id IS NOT NULL"
            ).fetchall()
        self.assertEqual([tuple(row) for row in rows_again],
                         [tuple(row) for row in rows])


if __name__ == "__main__":
    unittest.main()
