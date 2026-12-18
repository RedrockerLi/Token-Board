"""Audit regressions for the Kiki / Kimi Code shared wire reader.

Covers copied-home fingerprint + occurrence dedup, Kiki extra homes and
session-store overlap guards, missing ``session_index.jsonl`` project
fallback, protocol 1.5 ``step.end`` usage, and an end-to-end import pass.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from app.services.agent_usage.adapters import kiki, kimi_code
from app.services.agent_usage.importer import import_once
from app.services.agent_usage.ir import UsageSource
from app.tests.support import AppDatabaseTestCase, sqlite_connection

START = 1782720000000


def _usage(model: str, offset: int, **overrides) -> dict:
    usage = {"inputOther": 10, "output": 2,
             "inputCacheRead": 4, "inputCacheCreation": 3}
    usage.update(overrides.pop("usage", {}))
    record = {"type": "usage.record", "time": START + offset,
              "model": model, "usageScope": "turn", "usage": usage}
    record.update(overrides)
    return record


def _prompt(offset: int = 0) -> dict:
    return {"type": "turn.prompt", "origin": {"kind": "user"},
            "time": START + offset, "content": "prompt"}


def _write_wire(home: Path, session: str, records: list[dict], *,
                agent: str = "main", bucket: str = "wd_fallback_abcd",
                project: str | None = "project") -> tuple[Path, Path]:
    session_dir = home / "sessions" / bucket / session
    wire = session_dir / "agents" / agent / "wire.jsonl"
    wire.parent.mkdir(parents=True, exist_ok=True)
    wire.write_text(
        "".join(json.dumps(record) + "\n" for record in records),
        encoding="utf-8",
    )
    if project is not None:
        index = home / "session_index.jsonl"
        with index.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({
                "sessionDir": str(session_dir),
                "workDir": f"/work/{project}",
            }) + "\n")
    return wire, session_dir


def _isolated_kimi_env(directory: str) -> dict:
    other = Path(directory) / "isolated-kimi-code"
    other.mkdir(exist_ok=True)
    return {
        "VIBE_USAGE_KIMI_CODE_DIR": str(other),
        "KIMI_CODE_HOME": str(other),
        "VIBE_USAGE_KIMI_DIR": str(other),
        "KIMI_USAGE_LEGACY_ROOT": str(other),
        "KIMI_CODE_EXTRA_ROOTS": "",
        "VIBE_USAGE_KIMI_CODE_EXTRA_ROOTS": "",
    }


def _parse_all(adapter, software: dict) -> tuple[list, list]:
    sources = adapter.discover(software)
    events = []
    for item in sources:
        parsed = adapter.parse(item)
        events.extend(parsed.events)
    return sources, events


class KikiKimiCopiedWireTest(unittest.TestCase):
    def test_kiki_copied_home_dedups_shared_records_and_keeps_attribution(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            primary = root / "primary"
            copy = root / "copied"
            shared = _usage("axon/gpt-6.1-sol", 1000)
            fresh = _usage("axon/gpt-6.1-sol", 2000, usage={
                "inputOther": 20, "output": 5,
                "inputCacheRead": 0, "inputCacheCreation": 0})
            _write_wire(primary, "session_shared", [_prompt(), shared, shared],
                        project="primary-proj")
            _write_wire(copy, "session_shared", [_prompt(), shared, shared, fresh],
                        project="copied-proj")
            _write_wire(primary, "session_shared", [shared],
                        agent="child", project="primary-proj")
            _write_wire(copy, "session_shared", [shared],
                        agent="child", project="copied-proj")

            env = _isolated_kimi_env(directory)
            env["VIBE_USAGE_KIKI_DIR"] = str(primary)
            with mock.patch.dict(os.environ, env):
                sources = kiki.discover({"config": {
                    "extra_roots": {"kiki": [str(copy)]},
                }})
                events = [event for item in sources
                          for event in kiki.parse(item).events]

        self.assertEqual(len(events), 4)
        self.assertEqual(len({event.event_id for event in events}), 4)
        # 2 repeated real calls in the shared main wire + 1 new delta in the
        # copied main wire + 1 child call; the copied shared copies are dropped.
        self.assertEqual(sum(event.prompt_tokens for event in events),
                         17 * 3 + 20)
        self.assertEqual(sum(event.completion_tokens for event in events),
                         2 * 3 + 5)
        self.assertTrue(all(event.project == "primary-proj" for event in events))
        for event in events:
            self.assertNotIn(str(root), event.event_id)
            self.assertNotIn("sessions", event.event_id)

    def test_kimi_copied_extra_home_dedups_with_primary_attribution(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            primary = root / "primary"
            copy = root / "copied"
            legacy = root / "legacy"
            shared = _usage("kimi-k2", 1000)
            fresh = _usage("kimi-k2", 2000, usage={
                "inputOther": 7, "output": 1,
                "inputCacheRead": 0, "inputCacheCreation": 0})
            _write_wire(primary, "session_shared", [shared],
                        project="primary-proj")
            _write_wire(copy, "session_shared", [shared, fresh],
                        project="copied-proj")
            with mock.patch.dict(os.environ, {
                    "KIMI_USAGE_LEGACY_ROOT": str(legacy),
                    "VIBE_USAGE_KIMI_DIR": str(legacy),
                    "KIMI_CODE_EXTRA_ROOTS": "",
                    "VIBE_USAGE_KIMI_CODE_EXTRA_ROOTS": ""}):
                sources = kimi_code.discover({"config": {
                    "data_root": str(primary),
                    "extra_roots": {"kimi-code": [str(copy)]},
                }})
                events = [event for item in sources
                          for event in kimi_code.parse(item).events]

        self.assertEqual(len(events), 2)
        self.assertEqual(len({event.event_id for event in events}), 2)
        self.assertEqual(events[0].project, "primary-proj")
        self.assertEqual(events[1].project, "primary-proj")
        self.assertEqual(sum(event.prompt_tokens for event in events), 17 + 7)
        for event in events:
            self.assertNotIn(str(primary), event.event_id)
            self.assertNotIn(str(copy), event.event_id)


class KikiRootsTest(unittest.TestCase):
    def test_extra_kiki_home_is_additive_and_keeps_index_projects(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            primary = root / "primary"
            extra = root / "extra"
            _write_wire(primary, "session_primary", [
                _usage("axon/gpt-6.1-sol", 1000, usage={
                    "inputOther": 10, "output": 2,
                    "inputCacheRead": 0, "inputCacheCreation": 0}),
            ], project="alpha")
            _write_wire(extra, "session_extra", [
                _usage("axon/gpt-6.1-sol", 6000, usage={
                    "inputOther": 25, "output": 5,
                    "inputCacheRead": 3, "inputCacheCreation": 0}),
            ], project="beta")
            env = _isolated_kimi_env(directory)
            for extra_config in (
                    {"extra_roots": {"kiki": [str(extra)]}},
                    {"extra_roots": [str(extra)]}):
                with self.subTest(extra_config=extra_config), \
                        mock.patch.dict(os.environ, env):
                    _, events = _parse_all(kiki, {"config": {
                        "data_root": str(primary), **extra_config,
                    }})
                self.assertEqual(len(events), 2)
                by_project = {event.project: event for event in events}
                self.assertEqual(by_project["alpha"].prompt_tokens, 10)
                self.assertEqual(by_project["beta"].prompt_tokens, 28)
                self.assertEqual(by_project["beta"].cache_read_tokens, 3)

    def test_missing_or_invalid_extra_kiki_home_skips_with_warning(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            primary = root / "primary"
            _write_wire(primary, "session_primary", [
                _usage("axon/gpt-6.1-sol", 1000)])
            missing = root / "missing"
            empty = root / "empty-home"
            empty.mkdir()
            bad_index = root / "bad-index"
            _write_wire(bad_index, "session_bad", [
                _usage("axon/gpt-6.1-sol", 1000)])
            (bad_index / "session_index.jsonl").unlink()
            (bad_index / "session_index.jsonl").mkdir()

            env = _isolated_kimi_env(directory)
            env["VIBE_USAGE_KIKI_DIR"] = str(primary)
            for extra, phrase in ((missing, "额外根目录不可用"),
                                  (empty, "额外根目录不可用"),
                                  (bad_index, "额外根目录读取失败")):
                with self.subTest(extra=extra.name), \
                        mock.patch.dict(os.environ, env):
                    sources = kiki.discover({"config": {
                        "extra_roots": {"kiki": [str(extra)]},
                    }})
                    self.assertEqual(len(sources), 1)
                    parsed = kiki.parse(sources[0])
                self.assertTrue(parsed.skipped)
                self.assertEqual(parsed.events, ())
                self.assertTrue(parsed.warnings)
                self.assertIn(phrase, parsed.warnings[0])

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0,
                     "root bypasses chmod permission checks")
    def test_unreadable_extra_kiki_sessions_skips_with_read_failure(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            primary = root / "primary"
            _write_wire(primary, "session_primary", [
                _usage("axon/gpt-6.1-sol", 1000)])
            extra = root / "locked-extra"
            (extra / "sessions").mkdir(parents=True)
            os.chmod(extra / "sessions", 0)
            env = _isolated_kimi_env(directory)
            env["VIBE_USAGE_KIKI_DIR"] = str(primary)
            try:
                with mock.patch.dict(os.environ, env):
                    sources = kiki.discover({"config": {
                        "extra_roots": {"kiki": [str(extra)]},
                    }})
                    self.assertEqual(len(sources), 1)
                    parsed = kiki.parse(sources[0])
            finally:
                os.chmod(extra / "sessions", 0o755)
        self.assertTrue(parsed.skipped)
        self.assertEqual(parsed.events, ())
        self.assertIn("额外根目录读取失败", parsed.warnings[0])

    def test_realpath_overlap_dedups_home_and_linked_sessions(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            primary = root / "primary"
            _write_wire(primary, "session_dup", [
                _usage("axon/gpt-6.1-sol", 1000, usage={
                    "inputOther": 11, "output": 3,
                    "inputCacheRead": 0, "inputCacheCreation": 0}),
            ], project="proj-one")
            alias = root / "alias-home"
            alias.symlink_to(primary, target_is_directory=True)
            linked = root / "linked-sessions-home"
            linked.mkdir()
            (linked / "sessions").symlink_to(
                primary / "sessions", target_is_directory=True)

            env = _isolated_kimi_env(directory)
            env["VIBE_USAGE_KIKI_DIR"] = str(primary)
            with mock.patch.dict(os.environ, env):
                _, events = _parse_all(kiki, {"config": {
                    "extra_roots": {"kiki": [
                        str(primary), str(alias), str(linked)],
                    },
                }})
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].prompt_tokens, 11)
        self.assertEqual(events[0].completion_tokens, 3)

    def test_sessions_symlink_to_kimi_code_home_is_excluded(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            kimi_root = root / "kimi-code"
            _write_wire(kimi_root, "session_kimi", [
                _usage("kimi-k2", 1000)])
            linked = root / "kiki-linked"
            linked.mkdir()
            (linked / "sessions").symlink_to(
                kimi_root / "sessions", target_is_directory=True)
            absent_default = root / "no-default"

            env = _isolated_kimi_env(directory)
            env["VIBE_USAGE_KIMI_CODE_DIR"] = str(kimi_root)
            env["KIMI_CODE_HOME"] = str(kimi_root)
            env["VIBE_USAGE_KIKI_DIR"] = str(absent_default)
            for extra in (kimi_root, linked):
                with self.subTest(extra=extra.name), \
                        mock.patch.dict(os.environ, env):
                    sources = kiki.discover({"config": {
                        "extra_roots": {"kiki": [str(extra)]},
                    }})
                    events = [event for item in sources
                              for event in kiki.parse(item).events]
                self.assertEqual(sources, [])
                self.assertEqual(events, [])

    def test_kiki_home_named_sessions_uses_inner_sessions_dir(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            named_home = root / "parent" / "sessions"
            _write_wire(named_home, "session_named", [
                _usage("axon/gpt-6.1-sol", 1000, usage={
                    "inputOther": 19, "output": 3,
                    "inputCacheRead": 0, "inputCacheCreation": 0}),
            ], project="named-proj")
            env = _isolated_kimi_env(directory)
            env["VIBE_USAGE_KIKI_DIR"] = str(named_home)
            with mock.patch.dict(os.environ, env):
                _, events = _parse_all(kiki, {})
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].project, "named-proj")
        self.assertEqual(events[0].prompt_tokens, 19)


class MissingIndexProjectTest(unittest.TestCase):
    def test_kimi_missing_index_uses_bucket_slug_without_wd_hash(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "kimi"
            wire, session_dir = _write_wire(
                root, "session-1",
                [_usage("kimi-model", 1000)],
                bucket="wd_my_project_deadbeef", project=None)
            self.assertFalse((root / "session_index.jsonl").exists())
            legacy = Path(directory) / "legacy"
            with mock.patch.dict(os.environ, {
                    "KIMI_USAGE_LEGACY_ROOT": str(legacy),
                    "VIBE_USAGE_KIMI_DIR": str(legacy),
                    "KIMI_CODE_EXTRA_ROOTS": "",
                    "VIBE_USAGE_KIMI_CODE_EXTRA_ROOTS": ""}):
                items = kimi_code.discover({"config": {"data_root": str(root)}})
                self.assertEqual([item.path for item in items], [wire])
                parsed = kimi_code.parse(items[0])
                # Also exercise parse fallback when discover metadata is absent.
                manual = kimi_code.parse(UsageSource(path=wire, context={
                    "layout": "current",
                    "root": str(root),
                    "session_dir": str(session_dir),
                }))
        self.assertFalse(parsed.skipped)
        self.assertEqual(parsed.events[0].project, "my_project")
        self.assertFalse(manual.skipped)
        self.assertEqual(manual.events[0].project, "my_project")

    def test_kiki_missing_index_also_strips_bucket_prefix(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home = root / "kiki"
            _write_wire(home, "session-1", [_usage("axon/model-x", 1000)],
                        bucket="wd_kiki_project_cafe1234", project=None)
            env = _isolated_kimi_env(directory)
            env["VIBE_USAGE_KIKI_DIR"] = str(home)
            with mock.patch.dict(os.environ, env):
                _, events = _parse_all(kiki, {})
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].project, "kiki_project")
        self.assertEqual(events[0].model, "model-x")


class StepEndWireTest(unittest.TestCase):
    def test_kimi_step_end_usage_pairs_model_and_filters_other_agents(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "kimi"
            usage = {"inputOther": 10, "output": 20,
                     "inputCacheRead": 30, "inputCacheCreation": 5}
            foreign_usage = {"inputOther": 99, "output": 99,
                             "inputCacheRead": 0, "inputCacheCreation": 0}
            records = [
                {"type": "context.append_loop_event", "agentId": "main",
                 "time": START - 10,
                 "event": {"type": "step.begin", "uuid": "one",
                           "turnId": "0", "step": 1}},
                _usage("kimi-code/kimi-k2", 900, agentId="main",
                       usage=usage),
                {"type": "agent.turn.started", "agentId": "agent-0",
                 "time": START + 950},
                _usage("foreign-model", 950, agentId="agent-0",
                       usage=foreign_usage),
                {"type": "context.append_loop_event", "agentId": "agent-0",
                 "time": START + 960,
                 "event": {"type": "step.end", "uuid": "foreign",
                           "usage": foreign_usage, "messageId": "foreign"}},
                {"type": "context.append_loop_event", "agentId": "main",
                 "time": START + 1000,
                 "event": {"type": "step.end", "uuid": "one",
                           "turnId": "0", "step": 1, "usage": usage,
                           "messageId": "one"}},
            ]
            wire, session_dir = _write_wire(root, "session-1", records,
                                            bucket="wd_proj_abc",
                                            project="step-proj")
            legacy = Path(directory) / "legacy"
            with mock.patch.dict(os.environ, {
                    "KIMI_USAGE_LEGACY_ROOT": str(legacy),
                    "VIBE_USAGE_KIMI_DIR": str(legacy),
                    "KIMI_CODE_EXTRA_ROOTS": "",
                    "VIBE_USAGE_KIMI_CODE_EXTRA_ROOTS": ""}):
                items = kimi_code.discover({"config": {"data_root": str(root)}})
                first = kimi_code.parse(items[0])
                second = kimi_code.parse(items[0])
        self.assertEqual(len(items), 1)
        self.assertFalse(first.skipped, first.warnings)
        self.assertEqual(len(first.events), 1)
        event = first.events[0]
        self.assertEqual(event.model, "kimi-code/kimi-k2")
        self.assertEqual((event.prompt_tokens, event.completion_tokens,
                          event.cache_read_tokens, event.total_tokens),
                         (45, 20, 30, 65))
        self.assertEqual(event.project, "step-proj")
        self.assertEqual(event.session_id, str(session_dir))
        self.assertEqual(event.requested_at, "2026-06-29T08:00:01Z")
        self.assertEqual([item.event_id for item in second.events],
                         [event.event_id])

    def test_kiki_step_end_normalizes_model_and_discards_abandoned_record(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home = root / "kiki"
            usage = {"inputOther": 12, "output": 4,
                     "inputCacheRead": 0, "inputCacheCreation": 0}
            records = [
                {"type": "context.append_loop_event", "agentId": "main",
                 "time": START - 10,
                 "event": {"type": "step.begin", "uuid": "old"}},
                _usage("axon/old-model", 900, agentId="main", usage=usage),
                {"type": "agent.switched", "agentId": "main",
                 "time": START + 1500},
                _usage("axon/new-model", 1900, agentId="main", usage=usage),
                {"type": "context.append_loop_event", "agentId": "main",
                 "time": START + 2000,
                 "event": {"type": "step.end", "uuid": "new",
                           "turnId": "1", "step": 1, "usage": usage,
                           "messageId": "new"}},
                {"type": "context.append_loop_event", "agentId": "main",
                 "time": START + 3000,
                 "event": {"type": "step.end", "uuid": "unknown",
                           "turnId": "1", "step": 2,
                           "usage": {"inputOther": 5, "output": 1},
                           "messageId": "unknown"}},
            ]
            _write_wire(home, "session-1", records, project="kiki-step")
            env = _isolated_kimi_env(directory)
            env["VIBE_USAGE_KIKI_DIR"] = str(home)
            with mock.patch.dict(os.environ, env):
                _, events = _parse_all(kiki, {})
        self.assertEqual(len(events), 2)
        by_model = {event.model: event for event in events}
        self.assertEqual(sorted(by_model), ["new-model", "unknown"])
        self.assertEqual(by_model["new-model"].prompt_tokens, 12)
        self.assertEqual(by_model["new-model"].completion_tokens, 4)
        self.assertEqual(by_model["new-model"].project, "kiki-step")
        self.assertEqual(by_model["unknown"].prompt_tokens, 5)
        self.assertEqual(by_model["unknown"].completion_tokens, 1)


class KikiKimiImportTest(AppDatabaseTestCase):
    def test_kiki_copied_home_import_once_rows_and_idempotence(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            primary = root / "primary"
            copy = root / "copy"
            empty_kimi = root / "empty-kimi"
            empty_kimi.mkdir()
            shared = _usage("axon/gpt-6.1-sol", 0, usage={
                "inputOther": 100, "inputCacheCreation": 10,
                "inputCacheRead": 20, "output": 5})
            second = _usage("axon/gpt-6.1-sol", 60000, usage={
                "inputOther": 3, "inputCacheCreation": 0,
                "inputCacheRead": 0, "output": 2})
            fresh = _usage("axon/gpt-6.1-sol", 120000, usage={
                "inputOther": 7, "inputCacheCreation": 0,
                "inputCacheRead": 0, "output": 1})
            _write_wire(primary, "session_import",
                        [_prompt(), shared, second], project="primary-proj")
            _write_wire(copy, "session_import",
                        [_prompt(), shared, second, fresh],
                        project="copied-proj")
            database = self.proxy_database()
            software_id = database.create_agent_software({
                "name": "kiki-agent",
                "agent_kind": "kiki",
                "config": {
                    "data_root": str(primary),
                    "extra_roots": {"kiki": [str(copy)]},
                },
            })
            env = {
                "VIBE_USAGE_KIMI_CODE_DIR": str(empty_kimi),
                "KIMI_CODE_HOME": str(empty_kimi),
                "VIBE_USAGE_KIMI_DIR": str(empty_kimi),
                "KIMI_USAGE_LEGACY_ROOT": str(empty_kimi),
                "KIMI_CODE_EXTRA_ROOTS": "",
                "VIBE_USAGE_KIMI_CODE_EXTRA_ROOTS": "",
            }
            with mock.patch.dict(os.environ, env):
                self.assertEqual(import_once(database), 3)
                with sqlite_connection(self.proxy_path) as connection:
                    rows = connection.execute(
                        "SELECT model,prompt_tokens,completion_tokens,"
                        "cache_read_tokens,total_tokens,requested_at "
                        "FROM request_log WHERE agent_software_id=? "
                        "ORDER BY requested_at", (software_id,),
                    ).fetchall()
                self.assertEqual([tuple(row) for row in rows], [
                    ("gpt-6.1-sol", 130, 5, 20, 135,
                     "2026-06-29T08:00:00Z"),
                    ("gpt-6.1-sol", 3, 2, 0, 5,
                     "2026-06-29T08:01:00Z"),
                    ("gpt-6.1-sol", 7, 1, 0, 8,
                     "2026-06-29T08:02:00Z"),
                ])
                # Second import is idempotent.
                self.assertEqual(import_once(database), 0)
                with sqlite_connection(self.proxy_path) as connection:
                    self.assertEqual(connection.execute(
                        "SELECT count(*) FROM request_log "
                        "WHERE agent_software_id=?", (software_id,),
                    ).fetchone()[0], 3)

                # A new delta appended to the copied home is still discovered
                # and imported once.
                _write_wire(copy, "session_import", [
                    _prompt(), shared, second, fresh,
                    _usage("axon/gpt-6.1-sol", 180000, usage={
                        "inputOther": 9, "inputCacheCreation": 0,
                        "inputCacheRead": 0, "output": 4}),
                ], project="copied-proj")
                self.assertEqual(import_once(database), 1)
                self.assertEqual(import_once(database), 0)
                with sqlite_connection(self.proxy_path) as connection:
                    self.assertEqual(connection.execute(
                        "SELECT count(*) FROM request_log "
                        "WHERE agent_software_id=?", (software_id,),
                    ).fetchone()[0], 4)


if __name__ == "__main__":
    unittest.main()
