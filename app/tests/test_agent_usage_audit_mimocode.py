"""MiMoCode 适配器审计修复回归：时间回退与缺失 modelID 跳过。"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from app.services.agent_usage.adapters import mimocode
from app.services.agent_usage.importer import import_once
from app.tests.support import AppDatabaseTestCase, sqlite_connection


def _write_db(path: Path, rows, directory: str = "/work/mimo-demo") -> None:
    with sqlite_connection(path) as connection:
        connection.execute(
            "CREATE TABLE session (id TEXT PRIMARY KEY, directory TEXT)")
        connection.execute(
            "CREATE TABLE message (session_id TEXT, time_created TEXT, data TEXT)")
        connection.execute(
            "INSERT INTO session VALUES ('s1', ?)", (directory,))
        for session_id, created, data in rows:
            payload = data if isinstance(data, str) else json.dumps(data)
            connection.execute(
                "INSERT INTO message VALUES (?, ?, ?)",
                (session_id, created, payload))


def _assistant(model: str | None = None, *, time=..., **extra) -> dict:
    data = {
        "role": "assistant",
        "tokens": {"input": 10, "output": 5,
                   "cache": {"read": 0, "write": 0}},
    }
    if model is not None:
        data["modelID"] = model
    if time is not ...:
        data["time"] = time
    data.update(extra)
    return data


class MimocodeAdapterAuditTest(unittest.TestCase):
    def test_data_time_missing_null_or_empty_falls_back_to_column(self) -> None:
        cases = [
            ({}, "2026-09-20T15:00:01Z"),
            ({"time": None}, "2026-09-20T15:00:02Z"),
            ({"time": {}}, "2026-09-20T15:00:03Z"),
            ({"time": {"created": None}}, "2026-09-20T15:00:04Z"),
            ({"time": {"created": ""}}, "2026-09-20T15:00:05Z"),
            ({"time": {"created": "   "}}, "2026-09-20T15:00:06Z"),
            ({"time": {"created": "not-a-date"}}, "2026-09-20T15:00:07Z"),
            ({"time": {"created": 0}}, "2026-09-20T15:00:08Z"),
        ]
        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / "mimocode.db"
            rows = []
            for index, (time_part, column_created) in enumerate(cases, 1):
                row = _assistant("mimo-model", **time_part)
                rows.append(("s1", column_created, row))
            _write_db(db, rows)

            items = mimocode.discover({"config": {"data_root": str(db)}})
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0].path, db)
            parsed = mimocode.parse(items[0])
            self.assertFalse(parsed.skipped)
            self.assertEqual(len(parsed.events), len(cases))
            self.assertEqual(
                [event.requested_at for event in parsed.events],
                [column_created for _, column_created in cases],
            )
            self.assertEqual(
                [event.model for event in parsed.events],
                ["mimo-model"] * len(cases),
            )

    def test_data_time_created_wins_over_column(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / "mimocode.db"
            _write_db(db, [(
                "s1", "2026-09-20T15:00:00Z",
                _assistant("mimo-model", time={"created": "2026-09-20T16:00:00Z"}),
            )])

            items = mimocode.discover({"config": {"data_root": str(db)}})
            parsed = mimocode.parse(items[0])
            self.assertEqual(len(parsed.events), 1)
            self.assertEqual(parsed.events[0].requested_at, "2026-09-20T16:00:00Z")

    def test_assistant_without_model_id_is_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / "mimocode.db"
            rows = [
                ("s1", "2026-09-20T15:00:00Z", _assistant(None)),
                ("s1", "2026-09-20T15:00:01Z",
                 {**_assistant(None), "modelID": None}),
                ("s1", "2026-09-20T15:00:02Z", _assistant("")),
                ("s1", "2026-09-20T15:00:03Z", _assistant("   ")),
                ("s1", "2026-09-20T15:00:04Z",
                 {**_assistant(None), "modelID": ["not-a-string"]}),
                ("s1", "2026-09-20T15:00:05Z", _assistant("mimo-model")),
            ]
            _write_db(db, rows)

            items = mimocode.discover({"config": {"data_root": str(db)}})
            parsed = mimocode.parse(items[0])
            self.assertFalse(parsed.skipped)
            self.assertEqual(len(parsed.events), 1)
            self.assertEqual(parsed.events[0].model, "mimo-model")
            self.assertNotIn("unknown", [event.model for event in parsed.events])

    def test_null_or_string_token_fields_do_not_abort_parse(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / "mimocode.db"
            _write_db(db, [(
                "s1", "2026-09-20T15:00:00Z", {
                    "role": "assistant", "modelID": "mimo-model",
                    "time": {"created": "2026-09-20T15:00:00Z"},
                    "tokens": {"input": "10", "output": None,
                               "cache": {"read": None, "write": 5}},
                },
            )])

            items = mimocode.discover({"config": {"data_root": str(db)}})
            parsed = mimocode.parse(items[0])
            self.assertEqual(len(parsed.events), 1)
            event = parsed.events[0]
            self.assertEqual((event.prompt_tokens, event.completion_tokens,
                              event.total_tokens), (15, 0, 15))


class MimocodeImportTest(AppDatabaseTestCase):
    def test_import_once_persists_fallback_time_and_skips_missing_model(self) -> None:
        from app.db.proxy_db import ProxyDatabase

        database = ProxyDatabase(str(self.proxy_path))
        db = self.root / "mimocode.db"
        _write_db(db, [
            ("s1", "2026-09-20T15:00:00Z", {
                "role": "assistant", "modelID": "mimo-model",
                "time": {},
                "tokens": {"input": 100, "output": 10, "reasoning": 2,
                           "cache": {"read": 20, "write": 5}},
            }),
            ("s1", "2026-09-20T15:01:00Z", _assistant(None)),
            ("s1", "2026-09-20T15:02:00Z", {
                "role": "assistant", "modelID": "mimo-model-2",
                "time": {"created": "2026-09-20T16:00:00Z"},
                "tokens": {"input": 1, "output": 2},
            }),
        ])
        software_id = database.create_agent_software({
            "name": "mimo-agent", "agent_kind": "mimocode",
            "config": {"data_root": str(db)},
        })

        self.assertEqual(import_once(database), 2)
        with sqlite_connection(self.proxy_path) as connection:
            rows = connection.execute(
                "SELECT model,prompt_tokens,completion_tokens,"
                "cache_read_tokens,total_tokens,requested_at,agent_software_id "
                "FROM request_log WHERE agent_software_id=? "
                "ORDER BY requested_at",
                (software_id,),
            ).fetchall()
        self.assertEqual([tuple(row) for row in rows], [
            ("mimo-model", 125, 12, 20, 137,
             "2026-09-20T15:00:00Z", software_id),
            ("mimo-model-2", 1, 2, 0, 3,
             "2026-09-20T16:00:00Z", software_id),
        ])

        # 第二次导入幂等：不新增行，也不引入 unknown 模型行。
        self.assertEqual(import_once(database), 0)
        with sqlite_connection(self.proxy_path) as connection:
            count = connection.execute(
                "SELECT count(*) FROM request_log WHERE agent_software_id=?",
                (software_id,),
            ).fetchone()[0]
            unknown = connection.execute(
                "SELECT count(*) FROM request_log WHERE model='unknown'",
            ).fetchone()[0]
        self.assertEqual(count, 2)
        self.assertEqual(unknown, 0)


if __name__ == "__main__":
    unittest.main()
