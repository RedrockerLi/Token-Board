"""Grok agent usage adapter audit regressions.

Covers project extraction fallbacks and multi-home copy selection matching
ref/vibe-usage's ``grok.js`` parser, plus an end-to-end import fixture.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.services.agent_usage.adapters import grok
from app.services.agent_usage.importer import import_once
from app.tests.support import AppDatabaseTestCase, sqlite_connection


def _turn(
    timestamp: str = "2026-08-13T01:00:00Z",
    *,
    input_tokens: int = 100,
    cached_read_tokens: int = 40,
    output_tokens: int = 20,
    reasoning_tokens: int = 5,
    api_duration_ms: int = 5000,
) -> str:
    return json.dumps({
        "timestamp": timestamp,
        "params": {"update": {
            "sessionUpdate": "turn_completed",
            "usage": {
                "inputTokens": input_tokens,
                "cachedReadTokens": cached_read_tokens,
                "outputTokens": output_tokens,
                "reasoningTokens": reasoning_tokens,
                "apiDurationMs": api_duration_ms,
            },
        }},
    })


def _write_session(
    root: Path,
    *,
    group: str = "work-project",
    session_id: str = "grok-session",
    summary: dict | None = None,
    updates: str | None = None,
    events: str | None = None,
    ledger: dict | None = None,
    group_cwd: str | None = None,
) -> Path:
    group_path = root / "sessions" / group
    group_path.mkdir(parents=True, exist_ok=True)
    if group_cwd is not None:
        (group_path / ".cwd").write_text(group_cwd, encoding="utf-8")
    session = group_path / session_id
    session.mkdir(parents=True, exist_ok=True)
    if summary is not None:
        (session / "summary.json").write_text(
            json.dumps(summary), encoding="utf-8")
    if updates is not None:
        (session / "updates.jsonl").write_text(updates, encoding="utf-8")
    if events is not None:
        (session / "events.jsonl").write_text(events, encoding="utf-8")
    if ledger is not None:
        (session / "usage.json").write_text(
            json.dumps(ledger), encoding="utf-8")
    return session


GROK_ENV_ISOLATION = {
    "VIBE_USAGE_GROK_SESSIONS": "",
    "VIBE_USAGE_GROK_EXTRA_ROOTS": "",
    "GROK_EXTRA_ROOTS": "",
}


def _discover(data_root: Path, extra: Path | None = None) -> list:
    config = {"data_root": str(data_root)}
    if extra is not None:
        config["extra_roots"] = {"grok": [str(extra)]}
    with patch.dict(os.environ, GROK_ENV_ISOLATION, clear=False):
        return grok.discover({"config": config})


class GrokProjectFallbackTestCase(unittest.TestCase):
    def test_summary_info_cwd_wins_over_git_root_dir_and_group(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _write_session(
                root,
                summary={
                    "info": {"cwd": "/work/info-project"},
                    "git_root_dir": "/work/git-project",
                    "current_model_id": "grok-model",
                },
                updates=_turn() + "\n",
                group_cwd="/work/group-project",
            )

            items = _discover(root)
            self.assertEqual(len(items), 1)
            parsed = grok.parse(items[0])
            self.assertEqual(parsed.events[0].project, "info-project")

    def test_summary_git_root_dir_fallback_when_info_cwd_is_missing(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _write_session(
                root, group="no-info-group", session_id="no-info",
                summary={
                    "git_root_dir": "/work/git-project",
                    "current_model_id": "grok-model",
                },
                updates=_turn() + "\n", group_cwd="/work/group-project",
            )
            _write_session(
                root, group="blank-info-group", session_id="blank-info",
                summary={
                    "info": {"cwd": ""},
                    "git_root_dir": "/work/git-project",
                    "current_model_id": "grok-model",
                },
                updates=_turn() + "\n", group_cwd="/work/group-project",
            )
            _write_session(
                root, group="invalid-info-group", session_id="invalid-info",
                summary={
                    "info": "unexpected-shape",
                    "git_root_dir": "/work/git-project",
                    "current_model_id": "grok-model",
                },
                updates=_turn() + "\n", group_cwd="/work/group-project",
            )

            items = _discover(root)
            self.assertEqual(len(items), 3)
            by_session = {
                item.context["session_id"]: grok.parse(item).events[0].project
                for item in items
            }
            self.assertEqual(by_session, {
                "no-info": "git-project",
                "blank-info": "git-project",
                "invalid-info": "git-project",
            })

    def test_group_cwd_and_decoded_group_name_are_final_fallbacks(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _write_session(
                root, group="cwd-group", session_id="from-group-cwd",
                summary={"current_model_id": "grok-model"},
                updates=_turn() + "\n", group_cwd="C:\\work\\group-cwd\n",
            )
            _write_session(
                root, group="%2Fwork%2Fdecoded-project",
                session_id="from-decoded-group",
                summary={"current_model_id": "grok-model"},
                updates=_turn() + "\n",
            )
            _write_session(
                root, group="plain-group", session_id="from-plain-group",
                summary={"current_model_id": "grok-model"},
                updates=_turn() + "\n",
            )

            items = _discover(root)
            self.assertEqual(len(items), 3)
            by_session = {
                item.context["session_id"]: grok.parse(item).events[0].project
                for item in items
            }
            self.assertEqual(by_session, {
                "from-group-cwd": "group-cwd",
                "from-decoded-group": "decoded-project",
                "from-plain-group": "plain-group",
            })


class GrokCopySelectionTestCase(unittest.TestCase):
    def test_events_size_beats_ledger_size_across_two_homes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home_a = root / "home-a"
            home_b = root / "home-b"
            _write_session(
                home_a, session_id="shared-session",
                summary={
                    "info": {"cwd": "/work/copy-a"},
                    "current_model_id": "grok-model",
                },
                updates=_turn("2026-08-13T01:00:00Z") + "\n",
                events=json.dumps({"type": "turn_started"}) + "\n",
                ledger={"turns": [], "padding": "x" * 4096},
            )
            _write_session(
                home_b, session_id="shared-session",
                summary={
                    "info": {"cwd": "/work/copy-b"},
                    "current_model_id": "grok-model",
                },
                updates=_turn("2026-08-13T02:00:00Z") + "\n",
                events=json.dumps({
                    "type": "turn_started",
                    "ts": "2026-08-13T02:00:00Z",
                    "padding": "y" * 512,
                }) + "\n",
            )

            for primary, extra in ((home_a, home_b), (home_b, home_a)):
                items = _discover(primary, extra)
                self.assertEqual(len(items), 1)
                self.assertEqual(
                    items[0].path,
                    home_b / "sessions" / "work-project"
                    / "shared-session" / "updates.jsonl",
                )
                event = grok.parse(items[0]).events[0]
                self.assertEqual(event.project, "copy-b")
                self.assertEqual(event.requested_at, "2026-08-13T02:00:00Z")

            alone_a = grok.parse(_discover(home_a)[0]).events[0]
            alone_b = grok.parse(_discover(home_b)[0]).events[0]
            selected = grok.parse(_discover(home_a, home_b)[0]).events[0]
            self.assertEqual(selected.event_id, alone_a.event_id)
            self.assertEqual(selected.event_id, alone_b.event_id)

    def test_summary_size_is_tiebreak_after_equal_events_and_ignores_ledger(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home_a = root / "home-a"
            home_b = root / "home-b"
            shared_updates = _turn() + "\n"
            shared_events = json.dumps({"type": "turn_started"}) + "\n"
            _write_session(
                home_a, session_id="shared-session",
                summary={
                    "info": {"cwd": "/work/copy-a"},
                    "current_model_id": "grok-model",
                },
                updates=shared_updates, events=shared_events,
                ledger={"turns": [], "padding": "x" * 4096},
            )
            _write_session(
                home_b, session_id="shared-session",
                summary={
                    "info": {"cwd": "/work/copy-b"},
                    "current_model_id": "grok-model",
                    "padding": "y" * 256,
                },
                updates=shared_updates, events=shared_events,
            )

            items = _discover(home_a, home_b)
            self.assertEqual(len(items), 1)
            parsed = grok.parse(items[0])
            self.assertEqual(parsed.events[0].project, "copy-b")


class GrokImportTestCase(AppDatabaseTestCase):
    def test_fixture_imports_into_request_log_and_is_idempotent(self) -> None:
        from app.db.proxy_db import ProxyDatabase

        database = ProxyDatabase(str(self.proxy_path))
        root = self.root / "grok-home"
        _write_session(
            root, group="work-project", session_id="session-import",
            summary={
                "git_root_dir": "/work/git-project",
                "current_model_id": "grok-model",
            },
            updates=_turn(
                input_tokens=100,
                cached_read_tokens=40,
                output_tokens=250,
                reasoning_tokens=5,
                api_duration_ms=5000,
            ) + "\n",
        )
        software_id = database.create_agent_software({
            "name": "grok-agent",
            "agent_kind": "grok",
            "config": {"data_root": str(root)},
        })

        with patch.dict(os.environ, GROK_ENV_ISOLATION, clear=False):
            self.assertEqual(import_once(database), 1)
        with sqlite_connection(self.proxy_path) as connection:
            rows = connection.execute(
                "SELECT event_id,model,prompt_tokens,completion_tokens,"
                "cache_read_tokens,total_tokens,requested_at,duration_ms,"
                "output_tps,agent_software_id FROM request_log "
                "WHERE agent_software_id=? ORDER BY id",
                (software_id,),
            ).fetchall()
        self.assertEqual([tuple(row) for row in rows], [(
            "grok:session:session-import:1", "grok-model",
            100, 250, 40, 350, "2026-08-13T01:00:00Z", 5000, 50.0,
            software_id,
        )])

        with patch.dict(os.environ, GROK_ENV_ISOLATION, clear=False):
            self.assertEqual(import_once(database), 0)
        with sqlite_connection(self.proxy_path) as connection:
            count = connection.execute(
                "SELECT count(*) FROM request_log WHERE agent_software_id=?",
                (software_id,),
            ).fetchone()[0]
        self.assertEqual(count, 1)
