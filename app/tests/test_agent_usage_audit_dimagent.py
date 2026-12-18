"""DimAgent adapter audit tests: Rust stores, fork classification and XDG.

Covers the reference ``dimagent.js`` / ``dimagent-rust.js`` / ``tools.js``
contract: the Rust ``timeline_events`` store, mixed legacy+Rust imports, the
UUID-only legacy fork classification, and the XDG legacy root.
"""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app.services.agent_usage.adapters import dimagent
from app.services.agent_usage.importer import import_once
from app.tests.support import AppDatabaseTestCase, sqlite_connection

T0 = datetime(2026, 11, 1, tzinfo=timezone.utc)
T0_ISO = "2026-11-01T00:00:00Z"
T0_MS = int(T0.timestamp() * 1000)
LEGACY_T = "2026-07-01T00:10:00Z"

DIM_ENV_KEYS = (
    "VIBE_USAGE_DIMAGENT_DB",
    "VIBE_USAGE_DIMAGENT_RUST_DBS",
    "DIMCODE_HOME",
    "XDG_CONFIG_HOME",
)


def _at(minutes: int, seconds: int = 0) -> str:
    moment = T0 + timedelta(minutes=minutes, seconds=seconds)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


@contextmanager
def clean_dim_env(**values):
    keys = DIM_ENV_KEYS + tuple(values)
    previous = {key: os.environ.get(key) for key in keys}
    try:
        for key in DIM_ENV_KEYS:
            os.environ.pop(key, None)
        for key, value in values.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = str(value)
        yield
    finally:
        for key, old in previous.items():
            if old is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = old


def usage_json(*, prompt: int, completion: int, cache_read: int = 0,
               cache_write: int = 0, reasoning: int = 0) -> str:
    return json.dumps({
        "promptTokens": prompt,
        "completionTokens": completion,
        "totalTokens": prompt + completion,
        "cacheReadTokens": cache_read,
        "cacheWriteTokens": cache_write,
        "reasoningTokens": reasoning,
    })


def write_legacy_db(path: Path, sessions: dict[str, str], rows: list[tuple]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    try:
        conn.execute("CREATE TABLE sessions (sessionId TEXT PRIMARY KEY, cwd TEXT NOT NULL)")
        conn.execute("""CREATE TABLE usage_ledger (
            ledgerId TEXT PRIMARY KEY, sessionId TEXT NOT NULL, runId TEXT,
            providerId TEXT NOT NULL, modelId TEXT NOT NULL, usage TEXT NOT NULL,
            cost REAL, createdAt TEXT NOT NULL
        )""")
        conn.execute("""CREATE TABLE messages (
            messageId TEXT PRIMARY KEY, sessionId TEXT NOT NULL,
            role TEXT NOT NULL, createdAt TEXT NOT NULL
        )""")
        for session_id, cwd in sessions.items():
            conn.execute("INSERT INTO sessions VALUES (?, ?)", (session_id, cwd))
        for row in rows:
            conn.execute(
                "INSERT INTO usage_ledger VALUES (?, ?, ?, ?, ?, ?, ?, ?)", row,
            )
        conn.commit()
    finally:
        conn.close()


def legacy_row(ledger_id, model, *, session="main", run=None, provider="dim",
               usage=None, cost=None, created=LEGACY_T) -> tuple:
    if usage is None:
        usage = usage_json(prompt=100, completion=20, cache_read=40)
    return (ledger_id, session, run, provider, model, usage, cost, created)


class RustStore:
    """Synthetic Rust Dim store shaped like upstream store formats 52/23."""

    def __init__(self, *, leader: bool = True, catalog: bool = True):
        self.leader = leader
        self.catalog = catalog
        self.sessions = []
        self.events = []
        self._sequence: dict[tuple[str, str], int] = {}

    def session(self, session_id, *, cwd="/work/demo-app", model="config-model",
                created_at=T0_MS, leader_id=None, config=None):
        self.sessions.append({
            "id": session_id, "cwd": cwd, "model": model,
            "createdAt": created_at, "leaderId": leader_id, "config": config,
        })
        return self

    def push(self, session_id, branch_id, kind, data, *, event_id=None,
             at=T0_ISO, tags=None):
        key = (session_id, branch_id)
        sequence = self._sequence.get(key, 0) + 1
        self._sequence[key] = sequence
        if event_id is None:
            event_id = f"{session_id}-{branch_id}-{sequence}"
        type_, name = kind.split("/", 1)
        event = {
            "id": event_id, "sequence": sequence, "create_at": at,
            "type": type_, "name": name, "data": data,
        }
        if tags:
            event["tags"] = tags
        body = json.dumps({
            "encoding": "event",
            "record": {
                "event": event, "refs": None, "trace": None,
                "batch_end": sequence,
            },
        }, separators=(",", ":"))
        self.events.append({
            "sessionId": session_id, "branchId": branch_id,
            "sequence": sequence, "kind": kind, "eventId": event_id,
            "body": body,
        })
        return event_id

    def call(self, session_id, minutes, request_id, usage, *, branch_id="main",
             model="gpt-test", usage_id=None, config=None):
        request = {"providerId": "dim", "modelId": model, "messages": []}
        if config is not None:
            request["config"] = config
        self.push(session_id, branch_id, "model/call", {
            "turn_id": "turn", "request_id": request_id, "request": request,
        }, at=_at(minutes))
        return self.push(session_id, branch_id, "model/usage", {
            "turn_id": "turn", "request_id": request_id, "usage": usage,
        }, event_id=usage_id, at=_at(minutes, 1))

    def write(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        if self.leader:
            sessions_sql = """CREATE TABLE agent_sessions (
                session_id TEXT NOT NULL PRIMARY KEY, config TEXT NOT NULL,
                created_at_ms INTEGER NOT NULL, leader_session_id TEXT,
                origin TEXT NOT NULL DEFAULT 'unknown')"""
        else:
            sessions_sql = """CREATE TABLE agent_sessions (
                session_id TEXT NOT NULL PRIMARY KEY, config TEXT NOT NULL,
                created_at_ms INTEGER NOT NULL)"""
        conn = sqlite3.connect(path)
        try:
            conn.execute(sessions_sql)
            if self.catalog:
                conn.execute("""CREATE TABLE session_catalog (
                    session_id TEXT NOT NULL PRIMARY KEY,
                    updated_at_ms INTEGER NOT NULL, preview TEXT,
                    cwd TEXT NOT NULL)""")
            conn.execute("""CREATE TABLE timeline_branches (
                session_id TEXT NOT NULL, branch_id TEXT NOT NULL,
                info TEXT NOT NULL, sequence INTEGER NOT NULL,
                PRIMARY KEY (session_id, branch_id))""")
            conn.execute("""CREATE TABLE timeline_events (
                session_id TEXT NOT NULL, branch_id TEXT NOT NULL,
                sequence INTEGER NOT NULL, last_sequence INTEGER NOT NULL,
                kind TEXT NOT NULL, body TEXT NOT NULL, event_id TEXT,
                PRIMARY KEY (session_id, branch_id, sequence))""")
            for session in self.sessions:
                model = {
                    "providerId": "dim", "modelId": session["model"],
                }
                if session["config"] is not None:
                    model["config"] = session["config"]
                config = json.dumps({"cwd": session["cwd"], "model": model})
                if self.leader:
                    conn.execute(
                        "INSERT INTO agent_sessions VALUES (?, ?, ?, ?, 'client')",
                        (session["id"], config, session["createdAt"],
                         session["leaderId"]),
                    )
                else:
                    conn.execute(
                        "INSERT INTO agent_sessions VALUES (?, ?, ?)",
                        (session["id"], config, session["createdAt"]),
                    )
                if self.catalog:
                    conn.execute(
                        "INSERT INTO session_catalog VALUES (?, ?, NULL, ?)",
                        (session["id"], session["createdAt"], session["cwd"]),
                    )
            for event in self.events:
                conn.execute(
                    "INSERT INTO timeline_events VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (event["sessionId"], event["branchId"], event["sequence"],
                     event["sequence"], event["kind"], event["body"],
                     event["eventId"]),
                )
            conn.commit()
        finally:
            conn.close()


class DimAgentAuditTest(unittest.TestCase):
    def test_rust_only_store_parses_usage_and_deduplicates_forks(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = RustStore()
            store.session("main", cwd="/work/demo-app", created_at=T0_MS)
            store.session("fork", cwd="/work/fork-app", created_at=T0_MS + 3_600_000)

            main_usage = {
                "promptTokens": 1000, "completionTokens": 300,
                "totalTokens": 1300, "cacheReadTokens": 600,
                "cacheWriteTokens": 100, "reasoningTokens": 50,
            }
            store.call("main", 1, "r1", main_usage, model="claude-test",
                       usage_id="usage-r1")
            # Fork copy: same event id and body under a later session.
            store.push("fork", "main", "model/usage", {
                "turn_id": "turn", "request_id": "r1", "usage": main_usage,
            }, event_id="usage-r1", at=_at(1, 1))
            store.call("fork", 71, "r4", {
                "promptTokens": 10, "completionTokens": 5,
                "totalTokens": 15,
            }, model="gpt-test")
            # Priced service tier on a child branch, and bare auto namespace.
            store.call("main", 2, "r2", {
                "promptTokens": 50, "completionTokens": 5,
                "totalTokens": 55,
            }, branch_id="branch-a", model="auto",
                config={"providerOptions": {"openai": {"serviceTier": "priority"}}})
            # Compaction usage is attributed through its request model.
            store.push("main", "main", "context/compaction", {
                "turn_id": "turn", "request_id": "r3", "status": "completed",
                "diagnostics": {
                    "modelCallCount": 1,
                    "modelUsage": {
                        "promptTokens": 5000, "completionTokens": 400,
                        "totalTokens": 5400, "cacheReadTokens": 0,
                        "cacheWriteTokens": 0,
                    },
                },
            }, at=_at(3))
            store.push("main", "main", "model/call", {
                "turn_id": "turn", "request_id": "r3",
                "request": {
                    "providerId": "dim", "modelId": "claude-test", "messages": [],
                },
            }, at=_at(3))
            # Imported legacy history carries the migration tag and no usage.
            store.push("main", "main", "model/usage", {
                "turn_id": "turn", "request_id": "r9",
                "usage": {"promptTokens": 999, "completionTokens": 9},
            }, event_id="usage-migrated", at=_at(4),
                tags=["migration:legacy-import"])

            db_path = root / "dimcode.sqlite"
            store.write(db_path)
            with clean_dim_env(
                VIBE_USAGE_DIMAGENT_DB=root / "absent.sqlite",
                VIBE_USAGE_DIMAGENT_RUST_DBS=str(db_path),
            ):
                items = dimagent.discover({})
                self.assertEqual(len(items), 1)
                parsed = dimagent.parse(items[0])

            self.assertFalse(parsed.skipped)
            self.assertEqual(parsed.warnings, ())
            self.assertEqual(len(parsed.events), 4)
            self.assertEqual(len({event.event_id for event in parsed.events}), 4)

            by_key = {
                (event.model, event.requested_at): event for event in parsed.events
            }
            claude_one = by_key[("claude-test", _at(1, 1))]
            self.assertEqual(
                (claude_one.prompt_tokens, claude_one.completion_tokens,
                 claude_one.cache_read_tokens, claude_one.total_tokens,
                 claude_one.project),
                (1000, 300, 600, 1300, "demo-app"),
            )
            compaction = by_key[("claude-test", _at(3))]
            self.assertEqual(
                (compaction.prompt_tokens, compaction.completion_tokens,
                 compaction.cache_read_tokens, compaction.total_tokens,
                 compaction.project),
                (5000, 400, 0, 5400, "demo-app"),
            )
            fork_own = by_key[("gpt-test", _at(71, 1))]
            self.assertEqual(
                (fork_own.prompt_tokens, fork_own.completion_tokens,
                 fork_own.total_tokens, fork_own.project),
                (10, 5, 15, "fork-app"),
            )
            tiered = by_key[("dimagent-auto-priority", _at(2, 1))]
            self.assertEqual(
                (tiered.prompt_tokens, tiered.completion_tokens,
                 tiered.total_tokens, tiered.project),
                (50, 5, 55, "demo-app"),
            )
            self.assertNotIn("migration:legacy-import",
                             {event.model for event in parsed.events})

    def test_mixed_legacy_and_rust_stores_merge(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            legacy = root / "legacy.sqlite"
            write_legacy_db(legacy, {"legacy": "/work/legacy-app"}, [
                legacy_row("usage_run-1", "legacy-model", session="legacy", run="run-1"),
            ])
            rust = root / "rust.sqlite"
            store = RustStore().session("rust-session", cwd="/work/rust-app")
            store.call("rust-session", 1, "r1", {
                "promptTokens": 50, "completionTokens": 5, "totalTokens": 55,
            }, model="rust-model", usage_id="rust-usage-1")
            store.write(rust)

            with clean_dim_env(
                VIBE_USAGE_DIMAGENT_DB=str(legacy),
                VIBE_USAGE_DIMAGENT_RUST_DBS=str(rust),
            ):
                items = dimagent.discover({})
                self.assertEqual(len(items), 1)
                parsed = dimagent.parse(items[0])

            self.assertFalse(parsed.skipped)
            self.assertEqual(parsed.warnings, ())
            observed = sorted(
                (event.model, event.prompt_tokens, event.completion_tokens,
                 event.cache_read_tokens, event.total_tokens, event.project,
                 event.requested_at)
                for event in parsed.events
            )
            self.assertEqual(observed, [
                ("legacy-model", 100, 20, 40, 120, "legacy-app", LEGACY_T),
                ("rust-model", 50, 5, 0, 55, "rust-app", _at(1, 1)),
            ])

    def test_non_uuid_ledger_ids_are_not_treated_as_forks(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            legacy = root / "dimcode.sqlite"
            duplicate_usage = usage_json(prompt=30, completion=5)
            orphan_usage = usage_json(prompt=50, completion=10, cache_read=20)
            write_legacy_db(
                legacy,
                {"main": "/work/dim-demo", "fork": "/work/dim-demo", "fork-2": "/work/dim-demo"},
                [
                    legacy_row("ledger_1700000000000_1", "normal-model",
                               usage=duplicate_usage, created="2026-07-01T00:20:00Z"),
                    legacy_row("ledger_1700000000000_2", "normal-model",
                               usage=duplicate_usage, created="2026-07-01T00:20:00Z"),
                    legacy_row("usage_run-1", "cloned-model", run="run-1",
                               usage=usage_json(prompt=100, completion=20, cache_read=40),
                               created="2026-07-01T00:10:00Z"),
                    legacy_row("ledger_11111111-2222-4333-8444-555555555555",
                               "cloned-model", session="fork", run="run-1",
                               usage=usage_json(prompt=100, completion=20, cache_read=40),
                               created="2026-07-01T00:10:00Z"),
                    legacy_row("ledger_aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee",
                               "orphan-model", session="fork", usage=orphan_usage,
                               created="2026-07-01T00:25:00Z"),
                    legacy_row("ledger_bbbbbbbb-cccc-4ddd-8eee-ffffffffffff",
                               "orphan-model", session="fork-2", usage=orphan_usage,
                               created="2026-07-01T00:25:00Z"),
                ],
            )
            with clean_dim_env(VIBE_USAGE_DIMAGENT_DB=str(legacy)):
                items = dimagent.discover({})
                self.assertEqual(len(items), 1)
                parsed = dimagent.parse(items[0])

            self.assertFalse(parsed.skipped)
            models = sorted(event.model for event in parsed.events)
            self.assertEqual(
                models,
                ["cloned-model", "normal-model", "normal-model", "orphan-model"],
            )
            self.assertEqual(len({event.event_id for event in parsed.events}), 4)
            self.assertEqual(
                sum(event.prompt_tokens for event in parsed.events
                    if event.model == "normal-model"),
                60,
            )
            self.assertEqual(
                sum(event.cache_read_tokens for event in parsed.events
                    if event.model == "orphan-model"),
                20,
            )

    def test_legacy_db_override_skips_rust_auto_discovery(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home = root / "home"
            legacy = root / "legacy.sqlite"
            write_legacy_db(legacy, {"legacy": "/work/legacy-app"}, [
                legacy_row("usage_run-1", "legacy-model", session="legacy", run="run-1"),
            ])
            rust = home / ".dimcode-alpha" / "rust" / "dimcode.sqlite"
            store = RustStore().session("rust-session", cwd="/work/rust-app")
            store.call("rust-session", 1, "r1", {
                "promptTokens": 50, "completionTokens": 5, "totalTokens": 55,
            }, model="rust-model", usage_id="rust-usage-1")
            store.write(rust)

            with clean_dim_env(HOME=str(home), VIBE_USAGE_DIMAGENT_DB=str(legacy)):
                items = dimagent.discover({})
                self.assertEqual(len(items), 1)
                self.assertEqual(items[0].context.get("rust_paths"), [])
                parsed = dimagent.parse(items[0])

            self.assertFalse(parsed.skipped)
            self.assertEqual([event.model for event in parsed.events], ["legacy-model"])

    def test_legacy_default_root_prefers_xdg_config_home(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home = root / "home"
            xdg = root / "xdg"
            write_legacy_db(xdg / ".dimcode" / "v2" / "dimcode.sqlite",
                            {"main": "/work/xdg-app"}, [
                legacy_row("usage_xdg", "xdg-model", created=LEGACY_T),
            ])
            write_legacy_db(home / ".dimcode" / "v2" / "dimcode.sqlite",
                            {"main": "/work/home-app"}, [
                legacy_row("usage_home", "home-model", created=LEGACY_T),
            ])

            with clean_dim_env(HOME=str(home), XDG_CONFIG_HOME=str(xdg)):
                items = dimagent.discover({})
                self.assertEqual(len(items), 1)
                self.assertEqual(
                    Path(items[0].path),
                    xdg / ".dimcode" / "v2" / "dimcode.sqlite",
                )
                parsed = dimagent.parse(items[0])
            self.assertEqual([event.model for event in parsed.events], ["xdg-model"])

            with clean_dim_env(HOME=str(home)):
                items = dimagent.discover({})
                self.assertEqual(len(items), 1)
                self.assertEqual(
                    Path(items[0].path),
                    home / ".dimcode" / "v2" / "dimcode.sqlite",
                )
                parsed = dimagent.parse(items[0])
            self.assertEqual([event.model for event in parsed.events], ["home-model"])

    def test_rust_home_discovery_reads_every_home_and_dedups_copies(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home = root / "home"
            explicit = root / "custom-home"
            shared = RustStore().session("shared", cwd="/work/shared-app")
            shared.call("shared", 1, "r1", {
                "promptTokens": 50, "completionTokens": 5, "totalTokens": 55,
            }, model="shared-model", usage_id="shared-usage")
            for path in (
                explicit / "rust" / "dimcode.sqlite",
                home / ".dimcode-alpha" / "rust" / "dimcode.sqlite",
                home / ".dimcode" / "rust" / "dimcode.sqlite",
            ):
                shared.write(path)
            other = RustStore().session("other", cwd="/work/other-app")
            other.call("other", 2, "r2", {
                "promptTokens": 20, "completionTokens": 2, "totalTokens": 22,
            }, model="dim-model", usage_id="other-usage")
            other.write(home / ".dim" / "rust" / "dimcode.sqlite")

            with clean_dim_env(HOME=str(home), DIMCODE_HOME=str(explicit)):
                items = dimagent.discover({})
                self.assertEqual(len(items), 1)
                self.assertEqual(len(items[0].context.get("rust_paths", [])), 4)
                parsed = dimagent.parse(items[0])

            self.assertFalse(parsed.skipped)
            self.assertEqual(parsed.warnings, ())
            observed = sorted(
                (event.model, event.prompt_tokens, event.project)
                for event in parsed.events
            )
            self.assertEqual(observed, [
                ("dim-model", 20, "other-app"),
                ("shared-model", 50, "shared-app"),
            ])

    def test_broken_rust_store_warns_and_keeps_healthy_store(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            healthy = root / "healthy.sqlite"
            store = RustStore().session("s1", cwd="/work/healthy-app")
            store.call("s1", 1, "r1", {
                "promptTokens": 50, "completionTokens": 5, "totalTokens": 55,
            }, model="healthy-model", usage_id="healthy-usage")
            store.write(healthy)
            broken = root / "broken.sqlite"
            broken.write_text("not a sqlite database at all", encoding="utf-8")
            foreign = root / "foreign.sqlite"
            conn = sqlite3.connect(foreign)
            try:
                conn.execute("CREATE TABLE something_else (id INTEGER)")
                conn.commit()
            finally:
                conn.close()

            with clean_dim_env(
                VIBE_USAGE_DIMAGENT_DB=root / "absent.sqlite",
                VIBE_USAGE_DIMAGENT_RUST_DBS=os.pathsep.join(
                    [str(broken), str(foreign), str(healthy)]),
            ):
                items = dimagent.discover({})
                self.assertEqual(len(items), 1)
                parsed = dimagent.parse(items[0])

            self.assertTrue(parsed.skipped)
            self.assertEqual(len(parsed.warnings), 2)
            self.assertTrue(parsed.warnings[0].startswith(
                f"DimAgent: 无法读取 {broken}: "))
            self.assertIn("不认识的表结构", parsed.warnings[1])
            self.assertEqual([event.model for event in parsed.events], ["healthy-model"])


class DimAgentImportTestCase(AppDatabaseTestCase):
    def test_import_once_mixed_dimagent_rows_and_idempotent(self) -> None:
        from app.db.proxy_db import ProxyDatabase

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            legacy = root / "legacy.sqlite"
            write_legacy_db(legacy, {"legacy": "/work/legacy-app"}, [
                legacy_row("usage_run-1", "legacy-model", session="legacy", run="run-1"),
                legacy_row("ledger_11111111-2222-4333-8444-555555555555",
                           "legacy-model", session="fork", run="run-1"),
            ])
            rust = root / "rust.sqlite"
            store = RustStore().session("rust-session", cwd="/work/rust-app")
            store.call("rust-session", 1, "r1", {
                "promptTokens": 50, "completionTokens": 5, "totalTokens": 55,
            }, model="rust-model", usage_id="rust-usage-1")
            store.write(rust)

            database = ProxyDatabase(str(self.proxy_path))
            software_id = database.create_agent_software({
                "name": "dim-agent", "agent_kind": "dimagent", "config": {},
            })
            with clean_dim_env(
                VIBE_USAGE_DIMAGENT_DB=str(legacy),
                VIBE_USAGE_DIMAGENT_RUST_DBS=str(rust),
            ):
                self.assertEqual(import_once(database), 2)
                with sqlite_connection(self.proxy_path) as conn:
                    rows = conn.execute(
                        "SELECT agent_software_id, model, prompt_tokens, "
                        "completion_tokens, cache_read_tokens, total_tokens, "
                        "requested_at FROM request_log "
                        "WHERE source_kind='import' ORDER BY requested_at"
                    ).fetchall()
                self.assertEqual([tuple(row) for row in rows], [
                    (software_id, "legacy-model", 100, 20, 40, 120, LEGACY_T),
                    (software_id, "rust-model", 50, 5, 0, 55, _at(1, 1)),
                ])

                # Second import is idempotent: permanent receipts skip both.
                self.assertEqual(import_once(database), 0)
                with sqlite_connection(self.proxy_path) as conn:
                    count = conn.execute(
                        "SELECT count(*) FROM request_log WHERE source_kind='import'"
                    ).fetchone()[0]
                self.assertEqual(count, 2)


if __name__ == "__main__":
    unittest.main()
