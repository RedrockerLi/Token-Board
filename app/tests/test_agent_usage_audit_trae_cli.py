"""Trae CLI 2.x rollout and legacy trace adapter audit tests.

Covers root resolution (TRAE_HOME / TRAECLI_HOME / legacy cache / explicit
overrides), durable ``token_usage_record`` and display ``token_count``
reconciliation, copied fork accounting with original time buckets and withheld
warnings, legacy ``traces.jsonl`` merge/error handling, malformed lines and
U+2028, and an end-to-end idempotent import into ``request_log``.
"""

from __future__ import annotations

import json
import os
import stat
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from app.services.agent_usage import importer
from app.services.agent_usage.adapters import trae_cli
from app.services.agent_usage.common import source
from app.tests.support import AppDatabaseTestCase, sqlite_connection


def _epoch(iso: str) -> int:
    return int(datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp())


def _write_jsonl(path: Path, records: list[dict]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "\n".join(json.dumps(record, ensure_ascii=False) for record in records)
        + "\n", encoding="utf-8")
    return path


def _meta(identity: str, *, forked_from: str | None = None,
          cwd: str = "/work/demo", timestamp: str | None = None,
          session_id: str | None = None) -> dict:
    payload: dict = {
        "id": identity,
        "session_id": session_id or identity,
        "cwd": cwd,
    }
    if forked_from is not None:
        payload["forked_from_id"] = forked_from
    if timestamp is not None:
        payload["timestamp"] = timestamp
    record: dict = {"type": "session_meta", "payload": payload}
    if timestamp is not None:
        record["timestamp"] = timestamp
    return record


def _task(kind: str, original_time: str, turn_id: str = "turn") -> dict:
    key = "started_at" if kind == "task_started" else "completed_at"
    return {
        "type": "event_msg",
        "payload": {"type": kind, "turn_id": turn_id, key: _epoch(original_time)},
    }


def _native(timestamp: str, thread_id: str, *, turn: str = "turn",
            response: str = "response", model: str = "native-model",
            input_tokens: int = 100, cached: int = 0,
            output_tokens: int = 10, reasoning: int = 0,
            total: int | None = None, session_id: str | None = None) -> dict:
    if total is None:
        total = input_tokens + output_tokens
    return {
        "timestamp": timestamp,
        "type": "token_usage_record",
        "payload": {
            "thread_id": thread_id,
            "session_id": session_id or thread_id,
            "turn_id": turn,
            "response_id": response,
            "model_identity": {"model": model},
            "usage": {
                "input_tokens": input_tokens,
                "cached_input_tokens": cached,
                "cache_creation_input_tokens": 0,
                "output_tokens": output_tokens,
                "reasoning_output_tokens": reasoning,
                "total_tokens": input_tokens + output_tokens,
            },
            "thread_token_usage": {"total_tokens": total},
        },
    }


def _display(timestamp: str, *, model: str = "display-model",
             input_tokens: int = 100, cached: int = 0,
             output_tokens: int = 10, reasoning: int = 0,
             total: int | None = None, thread_id: str | None = None,
             sampled_at: int | None = None,
             sample_thread_id: str | None = None) -> dict:
    if total is None:
        total = input_tokens + output_tokens
    context: dict = {"model": model}
    if sampled_at is not None:
        context["contextUsage"] = {
            "threadId": sample_thread_id,
            "sampledAt": sampled_at,
        }
    payload: dict = {
        "type": "token_count",
        "info": {
            "last_token_usage": {
                "input_tokens": input_tokens,
                "cached_input_tokens": cached,
                "output_tokens": output_tokens,
                "reasoning_output_tokens": reasoning,
                "total_tokens": input_tokens + output_tokens,
            },
            "total_token_usage": {"total_tokens": total},
        },
        "context": context,
    }
    if thread_id is not None:
        payload["thread_id"] = thread_id
    return {"timestamp": timestamp, "type": "event_msg", "payload": payload}


def _trace_span(category: str, *, start_us: int,
                input_tokens: int = 100, output_tokens: int = 10,
                cache_read: int = 20, reasoning: int = 2,
                model: str = "trace-model", trace_id: str = "trace-1") -> dict:
    return {
        "traceID": trace_id,
        "startTime": start_us,
        "tags": [
            {"key": "span.category", "value": category},
            {"key": "model.name", "value": model},
            {"key": "usage.input_tokens", "value": input_tokens},
            {"key": "usage.output_tokens", "value": output_tokens},
            {"key": "usage.cache_read_tokens", "value": cache_read},
            {"key": "usage.reasoning_tokens", "value": reasoning},
        ],
    }


class TraeCliDiscoveryTest(unittest.TestCase):
    CLEAR_ENV = {
        "VIBE_USAGE_TRAE_CLI_SESSIONS": "",
        "TRAE_HOME": "",
        "TRAECLI_HOME": "",
        "XDG_CACHE_HOME": "",
        "LOCALAPPDATA": "",
    }

    def _env(self, root: Path, **values: str) -> dict:
        env = dict(self.CLEAR_ENV)
        env["HOME"] = str(root / "home")
        env.update(values)
        return env

    def test_resolves_shared_and_cli_roots_and_archived_sessions(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            shared = root / "shared-trae"
            live = shared / "cli" / "sessions" / "2026" / "12" / "08"
            archive = shared / "cli" / "archived_sessions"
            _write_jsonl(live / "rollout-live.jsonl", [
                _meta("live", cwd="/work/live"),
                _native("2026-12-08T01:00:00Z", "live", model="live-model"),
            ])
            _write_jsonl(archive / "rollout-archived.jsonl", [
                _meta("archived", cwd="/work/archived"),
                _native("2026-12-08T01:10:00Z", "archived",
                        model="archived-model"),
            ])
            with mock.patch.dict(os.environ, self._env(
                    root, TRAE_HOME=str(shared)), clear=False):
                items = trae_cli.discover({})
                self.assertEqual(len(items), 1)
                parsed = trae_cli.parse(items[0])
            self.assertFalse(parsed.skipped, parsed.warnings)
            self.assertEqual(
                sorted(event.model for event in parsed.events),
                ["archived-model", "live-model"])

    def test_traecli_home_overrides_shared_home(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cli_home = root / "explicit-cli"
            _write_jsonl(
                cli_home / "sessions" / "2026" / "12" / "08"
                / "rollout-explicit.jsonl",
                [_meta("explicit", cwd="/work/explicit"),
                 _native("2026-12-08T02:00:00Z", "explicit",
                         model="explicit-model")])
            with mock.patch.dict(os.environ, self._env(
                    root,
                    TRAE_HOME=str(root / "ignored-shared"),
                    TRAECLI_HOME=str(cli_home)), clear=False):
                items = trae_cli.discover({})
                parsed = trae_cli.parse(items[0])
            self.assertEqual([event.model for event in parsed.events],
                             ["explicit-model"])

    def test_legacy_cache_root_and_override_variable(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            xdg = root / "xdg"
            legacy = xdg / "trae-cli" / "sessions" / "legacy-session"
            _write_jsonl(legacy / "traces.jsonl", [
                _trace_span("model.stream.eino",
                            start_us=1799916000000000, model="legacy-model"),
            ])
            (legacy / "session.json").write_text(json.dumps({
                "metadata": {"cwd": "/work/legacy", "model_name": "fallback"},
            }), encoding="utf-8")
            with mock.patch.dict(os.environ, self._env(
                    root, XDG_CACHE_HOME=str(xdg)), clear=False):
                items = trae_cli.discover({})
                parsed = trae_cli.parse(items[0])
            self.assertEqual([(e.model, e.project, e.session_id)
                              for e in parsed.events],
                             [("legacy-model", "legacy", "legacy-session")])

            override = root / "override"
            _write_jsonl(override / "rollout-only.jsonl", [
                _meta("override", cwd="/work/override"),
                _native("2026-12-08T03:00:00Z", "override",
                        model="override-model"),
            ])
            with mock.patch.dict(os.environ, self._env(
                    root, VIBE_USAGE_TRAE_CLI_SESSIONS=str(override)),
                    clear=False):
                items = trae_cli.discover({})
                parsed = trae_cli.parse(items[0])
            self.assertEqual([event.model for event in parsed.events],
                             ["override-model"])

            configured = root / "configured"
            _write_jsonl(configured / "rollout-cfg.jsonl", [
                _meta("cfg", cwd="/work/configured"),
                _native("2026-12-08T04:00:00Z", "cfg", model="cfg-model"),
            ])
            with mock.patch.dict(os.environ, self._env(
                    root, VIBE_USAGE_TRAE_CLI_SESSIONS=str(override)),
                    clear=False):
                items = trae_cli.discover({
                    "config": {"data_root": str(configured)}})
                parsed = trae_cli.parse(items[0])
            self.assertEqual([event.model for event in parsed.events],
                             ["cfg-model"])

    def test_platform_legacy_paths(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home = root / "home"
            darwin = home / "Library" / "Caches" / "trae-cli" / "sessions" / "s1"
            _write_jsonl(darwin / "traces.jsonl", [
                _trace_span("model.stream.eino",
                            start_us=1799916000000000, model="darwin-model"),
            ])
            with mock.patch.dict(os.environ, self._env(root), clear=False), \
                    mock.patch.object(trae_cli.sys, "platform", "darwin"):
                items = trae_cli.discover({})
                parsed = trae_cli.parse(items[0])
            self.assertEqual([event.model for event in parsed.events],
                             ["darwin-model"])

            local = root / "localappdata"
            win = local / "trae-cli" / "cache" / "sessions" / "s2"
            _write_jsonl(win / "traces.jsonl", [
                _trace_span("model.stream.eino",
                            start_us=1799916000000000, model="win-model"),
            ])
            with mock.patch.dict(os.environ, self._env(
                    root, LOCALAPPDATA=str(local)), clear=False), \
                    mock.patch.object(trae_cli.sys, "platform", "win32"):
                items = trae_cli.discover({})
                parsed = trae_cli.parse(items[0])
            self.assertEqual([event.model for event in parsed.events],
                             ["win-model"])


class TraeCliRolloutTest(unittest.TestCase):
    def _parse_root(self, root: Path):
        items = trae_cli.discover({"config": {"data_root": str(root)}})
        self.assertEqual(len(items), 1)
        return trae_cli.parse(items[0])

    def test_rollout_only_session_merges_native_and_suppresses_display_mirror(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            day = root / "2026" / "12" / "08"
            _write_jsonl(day / "rollout-only.jsonl", [
                _meta("main", cwd="C:\\workspace\\demo",
                      timestamp="2026-12-08T00:00:00Z"),
                _task("task_started", "2026-12-08T00:00:50Z"),
                _native("2026-12-08T00:01:00Z", "main",
                        input_tokens=100, cached=70, output_tokens=15,
                        reasoning=6, total=115),
                _display("2026-12-08T00:01:01Z", total=115,
                         input_tokens=100, cached=70, output_tokens=15,
                         reasoning=6),
                _task("task_complete", "2026-12-08T00:01:02Z"),
            ])
            parsed = self._parse_root(root)
        self.assertFalse(parsed.skipped, parsed.warnings)
        self.assertEqual(parsed.warnings, ())
        self.assertEqual(len(parsed.events), 1)
        event = parsed.events[0]
        self.assertEqual(
            (event.model, event.prompt_tokens, event.completion_tokens,
             event.cache_read_tokens, event.total_tokens,
             event.project, event.session_id, event.requested_at),
            ("native-model", 100, 15, 70, 115, "demo", "main",
             "2026-12-08T00:01:00Z"))

    def test_display_only_rollout_counts_each_call_once(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _write_jsonl(root / "rollout-early.jsonl", [
                _meta("early", cwd="/work/early"),
                _display("invalid", total=115, input_tokens=100, cached=70,
                         output_tokens=15, reasoning=6),
                _display("2026-12-08T01:05:00Z", total=115,
                         input_tokens=100, cached=70, output_tokens=15,
                         reasoning=6),
                _display("2026-12-08T01:05:01Z", total=115,
                         input_tokens=100, cached=70, output_tokens=15,
                         reasoning=6),
                _display("2026-12-08T01:07:00Z", total=185,
                         input_tokens=60, cached=10, output_tokens=10,
                         reasoning=3),
            ])
            parsed = self._parse_root(root)
        self.assertFalse(parsed.skipped, parsed.warnings)
        self.assertEqual(
            [(e.prompt_tokens, e.completion_tokens, e.cache_read_tokens,
              e.total_tokens, e.model, e.project, e.requested_at)
             for e in sorted(parsed.events, key=lambda e: e.requested_at)],
            [
                (100, 15, 70, 115, "display-model", "early",
                 "2026-12-08T01:05:00Z"),
                (60, 10, 10, 70, "display-model", "early",
                 "2026-12-08T01:07:00Z"),
            ])

    def test_copied_native_fork_retains_original_time_after_parent_disappears(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            parent_path = _write_jsonl(root / "rollout-parent.jsonl", [
                _meta("parent", cwd="/work/parent",
                      timestamp="2026-12-08T02:39:17.228Z"),
                _task("task_started", "2026-12-08T02:39:17Z", "turn-a"),
                _native("2026-12-08T02:39:17.480Z", "parent", turn="turn-a",
                        response="resp-1", input_tokens=100, cached=10,
                        output_tokens=10, reasoning=1, total=110),
                _display("2026-12-08T02:39:17.485Z", total=110,
                         input_tokens=100, cached=10, output_tokens=10,
                         reasoning=1, sampled_at=_epoch("2026-12-08T02:39:17Z"),
                         sample_thread_id="parent"),
                _task("task_complete", "2026-12-08T02:39:17Z", "turn-a"),
            ])
            _write_jsonl(root / "rollout-fork.jsonl", [
                _meta("fork", forked_from="parent", cwd="/work/child",
                      timestamp="2026-12-09T02:39:19.110Z"),
                _meta("parent", cwd="/work/parent",
                      timestamp="2026-12-08T02:39:17.228Z"),
                _task("task_started", "2026-12-08T02:39:17Z", "turn-a"),
                _native("2026-12-09T02:39:19.238Z", "parent", turn="turn-a",
                        response="resp-1", input_tokens=100, cached=10,
                        output_tokens=10, reasoning=1, total=110),
                _task("task_complete", "2026-12-08T02:39:17Z", "turn-a"),
                {"type": "event_msg",
                 "payload": {"type": "thread_settings_applied",
                             "thread_id": "fork"}},
                _task("task_started", "2026-12-09T02:39:20Z", "turn-b"),
                _native("2026-12-09T02:39:20.500Z", "fork", turn="turn-b",
                        response="resp-2", input_tokens=200, cached=20,
                        output_tokens=20, reasoning=2, total=220),
                _task("task_complete", "2026-12-09T02:39:20Z", "turn-b"),
            ])
            with_parent = self._parse_root(root)
            self.assertFalse(with_parent.warnings)
            self.assertEqual(len(with_parent.events), 2)
            first = sorted(with_parent.events,
                           key=lambda e: e.requested_at)[0]
            self.assertEqual(
                (first.model, first.project, first.session_id,
                 first.prompt_tokens, first.completion_tokens,
                 first.cache_read_tokens, first.total_tokens,
                 first.requested_at),
                ("native-model", "parent", "parent", 100, 10, 10, 110,
                 "2026-12-08T02:39:17Z"))

            parent_path.unlink()
            after_removal = self._parse_root(root)
            self.assertFalse(after_removal.warnings)
            self.assertEqual(len(after_removal.events), 2)
            self.assertEqual(
                sorted((e.event_id, e.model, e.project, e.requested_at,
                        e.prompt_tokens, e.completion_tokens,
                        e.cache_read_tokens, e.total_tokens)
                       for e in after_removal.events),
                sorted((e.event_id, e.model, e.project, e.requested_at,
                        e.prompt_tokens, e.completion_tokens,
                        e.cache_read_tokens, e.total_tokens)
                       for e in with_parent.events))

    def test_copied_display_fork_uses_sampled_at_and_counts_once(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            parent_path = _write_jsonl(root / "rollout-parent.jsonl", [
                _meta("parent", cwd="/work/origin",
                      timestamp="2026-12-08T00:21:00Z"),
                _task("task_started", "2026-12-08T00:21:00Z"),
                _display("2026-12-08T00:42:00Z", total=110,
                         input_tokens=100, cached=10, output_tokens=10,
                         reasoning=1, model="display-model",
                         sampled_at=_epoch("2026-12-08T00:42:00Z"),
                         sample_thread_id="parent"),
                _task("task_complete", "2026-12-08T00:44:00Z"),
            ])
            _write_jsonl(root / "rollout-fork.jsonl", [
                _meta("fork", forked_from="parent", cwd="/work/fork",
                      timestamp="2026-12-09T02:00:00Z"),
                _meta("parent", cwd="/work/origin",
                      timestamp="2026-12-08T00:21:00Z"),
                _task("task_started", "2026-12-08T00:21:00Z"),
                _display("2026-12-09T02:00:01Z", total=110,
                         input_tokens=100, cached=10, output_tokens=10,
                         reasoning=1, model="display-model",
                         sampled_at=_epoch("2026-12-08T00:42:00Z"),
                         sample_thread_id="parent"),
                _task("task_complete", "2026-12-08T00:44:00Z"),
                {"type": "event_msg",
                 "payload": {"type": "thread_settings_applied",
                             "thread_id": "fork"}},
                _task("task_started", "2026-12-09T02:00:02Z", "turn-b"),
                _display("2026-12-09T02:00:03Z", total=220,
                         input_tokens=200, output_tokens=20,
                         model="display-model"),
                _task("task_complete", "2026-12-09T02:00:04Z", "turn-b"),
            ])
            with_parent = self._parse_root(root)
            self.assertEqual(with_parent.warnings, ())
            self.assertEqual(len(with_parent.events), 2)
            self.assertEqual(
                sorted((e.project, e.requested_at, e.total_tokens)
                       for e in with_parent.events),
                [("fork", "2026-12-09T02:00:03Z", 220),
                 ("origin", "2026-12-08T00:42:00Z", 110)])

            parent_path.unlink()
            without_parent = self._parse_root(root)
            self.assertEqual(without_parent.warnings, ())
            self.assertEqual(
                sorted((e.event_id, e.project, e.requested_at, e.total_tokens)
                       for e in without_parent.events),
                sorted((e.event_id, e.project, e.requested_at, e.total_tokens)
                       for e in with_parent.events))

    def test_copied_fork_withheld_when_original_bucket_crosses_half_hour(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _write_jsonl(root / "rollout-fork.jsonl", [
                _meta("fork", forked_from="missing", cwd="/work/fork",
                      timestamp="2026-12-09T02:00:00Z"),
                _meta("missing", cwd="/work/origin",
                      timestamp="2026-12-08T00:20:00Z"),
                _task("task_started", "2026-12-08T00:29:59Z"),
                _native("2026-12-09T02:00:01Z", "missing",
                        input_tokens=100, output_tokens=10, total=110),
                _display("2026-12-09T02:00:01Z", total=110,
                         input_tokens=100, output_tokens=10),
                _task("task_complete", "2026-12-08T00:30:00Z"),
                {"type": "event_msg",
                 "payload": {"type": "thread_settings_applied",
                             "thread_id": "fork"}},
                _native("2026-12-09T02:01:00Z", "fork", turn="turn-b",
                        response="resp-2", input_tokens=200,
                        output_tokens=20, total=220),
            ])
            parsed = self._parse_root(root)
        self.assertFalse(parsed.skipped)
        self.assertEqual(len(parsed.events), 1)
        self.assertEqual(parsed.events[0].total_tokens, 220)
        self.assertEqual(
            parsed.warnings,
            ("trae-cli: original time bucket unavailable for 1 copied usage records",))

    def test_same_millisecond_display_replays_remain_distinct(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _write_jsonl(root / "rollout-fork.jsonl", [
                _meta("fork", forked_from="missing", cwd="/work/fork"),
                _meta("missing", cwd="/work/origin"),
                _task("task_started", "2026-12-08T00:00:00Z"),
                _display("2026-12-08T01:00:00.123100Z", total=110,
                         input_tokens=100, output_tokens=10),
                _display("2026-12-08T01:00:00.123200Z", total=0,
                         input_tokens=0, output_tokens=0),
                _display("2026-12-08T01:00:00.123300Z", total=110,
                         input_tokens=100, output_tokens=10),
                _task("task_complete", "2026-12-08T00:00:01Z"),
            ])
            parsed = self._parse_root(root)
        self.assertFalse(parsed.skipped, parsed.warnings)
        self.assertEqual(len(parsed.events), 2)
        self.assertEqual(sum(e.total_tokens for e in parsed.events), 220)
        self.assertEqual(len({e.event_id for e in parsed.events}), 2)

    def test_u2028_and_malformed_lines_do_not_break_rollout(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "rollout-u2028.jsonl"
            model = "model\u2028name"
            lines = [
                '{"type":"session_meta","payload":'
                '{"id":"u","cwd":"/work/u","title":"a\u2028b"}}',
                '{"type":',
                json.dumps({"type": "turn_context",
                            "payload": {"model": model}},
                           ensure_ascii=False),
                json.dumps(_native("2026-12-08T05:00:00Z", "u", model=model),
                           ensure_ascii=False),
                "not json",
            ]
            path.write_text("\n".join(lines) + "\n", encoding="utf-8")
            parsed = self._parse_root(root)
        self.assertFalse(parsed.skipped, parsed.warnings)
        self.assertEqual(len(parsed.events), 1)
        self.assertEqual(parsed.events[0].model, model)
        self.assertEqual(parsed.events[0].prompt_tokens, 100)


class TraeCliLegacyTraceTest(unittest.TestCase):
    def _parse_root(self, root: Path):
        items = trae_cli.discover({"config": {"data_root": str(root)}})
        self.assertEqual(len(items), 1)
        return trae_cli.parse(items[0])

    def test_legacy_trace_selects_primary_and_failover_spans_and_merges_rollout(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            session = root / "session-legacy"
            session.mkdir()
            (session / "session.json").write_text(json.dumps({
                "metadata": {"cwd": "/work/trae-demo", "model_name": "fallback"},
            }), encoding="utf-8")
            traces_path = session / "traces.jsonl"
            lines = [
                json.dumps(_trace_span(
                    "model.stream.eino", start_us=1789916400000000,
                    input_tokens=100, output_tokens=10, cache_read=20,
                    reasoning=2, model="trace-model")),
                json.dumps(_trace_span(
                    "model.real_call", start_us=1789916400000100,
                    input_tokens=100, output_tokens=10, cache_read=20,
                    reasoning=0, model="trace-model")),
                json.dumps(_trace_span(
                    "model.call", start_us=1789916400000200,
                    input_tokens=100, output_tokens=10, cache_read=20,
                    reasoning=0, model="trace-model")),
                json.dumps(_trace_span(
                    "model.generate", start_us=1789916401000000,
                    input_tokens=80, output_tokens=7, cache_read=0,
                    reasoning=0, model="failover\u2028model"),
                    ensure_ascii=False),
                '{"startTime": "not-a-timestamp"}',
                "{broken",
            ]
            traces_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
            _write_jsonl(root / "2026" / "12" / "08" / "rollout-merge.jsonl", [
                _meta("rollout", cwd="/work/rollout-project"),
                _native("2026-12-08T06:00:00Z", "rollout",
                        model="rollout-model"),
            ])
            parsed = self._parse_root(root)
        self.assertFalse(parsed.skipped, parsed.warnings)
        self.assertEqual(len(parsed.events), 3)
        legacy = [e for e in parsed.events if e.model != "rollout-model"]
        rollout = [e for e in parsed.events if e.model == "rollout-model"]
        self.assertEqual(len(legacy), 2)
        self.assertEqual(len(rollout), 1)
        primary = [e for e in legacy if e.model == "trace-model"][0]
        self.assertEqual(
            (primary.prompt_tokens, primary.completion_tokens,
             primary.cache_read_tokens, primary.total_tokens,
             primary.project, primary.session_id),
            (120, 12, 20, 132, "trae-demo", "session-legacy"))
        self.assertTrue(primary.event_id.startswith(
            f"trae-cli:{traces_path}:"))
        failover = [e for e in legacy if e.model != "trace-model"][0]
        self.assertEqual(failover.model, "failover\u2028model")
        self.assertEqual(failover.total_tokens, 87)

    def test_trace_read_error_is_skipped_with_warning(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            session = root / "session-broken"
            session.mkdir()
            traces = session / "traces.jsonl"
            traces.write_text(json.dumps(_trace_span(
                "model.stream.eino", start_us=1789916400000000)) + "\n",
                encoding="utf-8")
            item = trae_cli.discover({"config": {"data_root": str(root)}})[0]
            if os.getuid() == 0:
                self.skipTest("root can read a chmod 0 file")
            traces.chmod(0)
            try:
                parsed = trae_cli.parse(item)
            finally:
                traces.chmod(stat.S_IRUSR | stat.S_IWUSR)
        self.assertTrue(parsed.skipped)
        self.assertEqual(parsed.events, ())
        self.assertEqual(parsed.warnings, (trae_cli.READ_FAILED_WARNING,))
        self.assertIn("could not read", parsed.warnings[0])

    def test_direct_trace_source_read_error_is_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            session = Path(directory) / "session-missing"
            session.mkdir()
            item = source(session / "traces.jsonl", session_path=session,
                          session_id=session.name)
            parsed = trae_cli.parse(item)
        self.assertTrue(parsed.skipped)
        self.assertEqual(parsed.events, ())
        self.assertTrue(parsed.warnings)

    def test_legacy_span_categories_and_fallback_layers(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            session = root / "session-fallback"
            session.mkdir()
            _write_jsonl(session / "traces.jsonl", [
                _trace_span("model.real_call", start_us=1789916400000000,
                            model="fallback-model"),
                _trace_span("model.call", start_us=1789916400000000,
                            model="fallback-model"),
            ])
            parsed = self._parse_root(root)
        self.assertEqual(len(parsed.events), 1)
        self.assertEqual(parsed.events[0].model, "fallback-model")


class TraeCliImportTest(AppDatabaseTestCase):
    def _rows(self) -> list[tuple]:
        with sqlite_connection(self.proxy_path) as connection:
            return connection.execute(
                "SELECT event_id,model,prompt_tokens,completion_tokens,"
                "cache_read_tokens,total_tokens,requested_at "
                "FROM request_log WHERE event_id LIKE 'trae-cli:%' "
                "ORDER BY requested_at").fetchall()

    def test_rollout_import_is_idempotent_and_counts_fork_once(self) -> None:
        root = self.root / "trae"
        _write_jsonl(root / "sessions" / "2026" / "12" / "08"
                     / "rollout-parent.jsonl", [
            _meta("parent", cwd="/work/demo",
                  timestamp="2026-12-08T00:00:00Z"),
            _task("task_started", "2026-12-08T00:00:50Z"),
            _native("2026-12-08T00:01:00Z", "parent",
                    input_tokens=100, cached=70, output_tokens=15,
                    reasoning=6, total=115),
            _display("2026-12-08T00:01:01Z", total=115,
                     input_tokens=100, cached=70, output_tokens=15,
                     reasoning=6),
            _task("task_complete", "2026-12-08T00:01:02Z"),
        ])
        _write_jsonl(root / "sessions" / "2026" / "12" / "09"
                     / "rollout-fork.jsonl", [
            _meta("fork", forked_from="parent", cwd="/work/demo",
                  timestamp="2026-12-09T00:00:00Z"),
            _meta("parent", cwd="/work/demo",
                  timestamp="2026-12-08T00:00:00Z"),
            _task("task_started", "2026-12-08T00:00:50Z"),
            _native("2026-12-09T00:00:01Z", "parent",
                    input_tokens=100, cached=70, output_tokens=15,
                    reasoning=6, total=115),
            _display("2026-12-09T00:00:01Z", total=115,
                     input_tokens=100, cached=70, output_tokens=15,
                     reasoning=6),
            _task("task_complete", "2026-12-08T00:01:02Z"),
        ])
        database = self.proxy_database()
        software_id = database.create_agent_software({
            "name": "trae-agent", "agent_kind": "trae-cli",
            "config": {"data_root": str(root / "sessions")},
        })
        self.assertEqual(importer.import_once(database), 1)
        rows = self._rows()
        self.assertEqual(len(rows), 1)
        event_id, model, prompt, completion, cache, total, at = rows[0]
        self.assertEqual(
            (model, prompt, completion, cache, total, at),
            ("native-model", 100, 15, 70, 115, "2026-12-08T00:01:00Z"))
        self.assertTrue(event_id.startswith("trae-cli:"))

        # Re-import inserts nothing and keeps the same row.
        self.assertEqual(importer.import_once(database), 0)
        self.assertEqual(self._rows(), rows)


if __name__ == "__main__":
    unittest.main()
