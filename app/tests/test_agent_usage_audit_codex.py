"""Codex adapter audit regressions: identity, project, replay boundary, discovery."""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from app.services.agent_usage.adapters import codex
from app.services.agent_usage.importer import import_once
from app.tests.support import AppDatabaseTestCase, sqlite_connection


_UNSET = object()


def session_meta(session_id: str, *, payload_timestamp=_UNSET,
                 outer_timestamp=_UNSET, **extra) -> dict:
    payload = {"id": session_id, **extra}
    record = {"type": "session_meta", "payload": payload}
    if payload_timestamp is not _UNSET:
        payload["timestamp"] = payload_timestamp
    if outer_timestamp is not _UNSET:
        record["timestamp"] = outer_timestamp
    return record


def token_record(at: str, input_tokens: int, output_tokens: int, *,
                 cached: int = 0, reasoning: int = 0,
                 cumulative: int | None = None,
                 reported_total: int | None = None,
                 model: str = "gpt-5.2") -> dict:
    total = input_tokens + output_tokens if reported_total is None else reported_total
    last = {
        "input_tokens": input_tokens,
        "cached_input_tokens": cached,
        "output_tokens": output_tokens,
        "reasoning_output_tokens": reasoning,
        "total_tokens": total,
    }
    cumulative_total = total if cumulative is None else cumulative
    return {
        "timestamp": at,
        "type": "event_msg",
        "payload": {
            "type": "token_count",
            "info": {
                "model": model,
                "last_token_usage": last,
                "total_token_usage": {
                    "input_tokens": input_tokens,
                    "cached_input_tokens": cached,
                    "output_tokens": output_tokens,
                    "reasoning_output_tokens": reasoning,
                    "total_tokens": cumulative_total,
                },
            },
        },
    }


def restamp(record: dict, at: str) -> dict:
    copied = json.loads(json.dumps(record))
    copied["timestamp"] = at
    return copied


def task_started(at: str, started_at: int | None = None, *,
                 kind: str = "task_started") -> dict:
    payload = {"type": kind}
    if started_at is not None:
        payload["started_at"] = started_at
    return {"timestamp": at, "type": "event_msg", "payload": payload}


def epoch_seconds(iso: str) -> int:
    return int(datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp())


def write_records(home: Path, name: str, records: list[dict],
                  *parts: str) -> Path:
    directory = home.joinpath(*(parts or ("sessions", "2026", "08", "13")))
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_text(
        "\n".join(json.dumps(record) for record in records) + "\n",
        encoding="utf-8",
    )
    return path


def source_for(sources, path: Path):
    for item in sources:
        if item.path == path:
            return item
    raise AssertionError(f"source not discovered: {path}")


class CodexSessionMetaProjectTests(unittest.TestCase):
    def test_first_canonical_meta_owns_identity_and_project(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            child = write_records(home, "rollout-child.jsonl", [
                session_meta(
                    "child-1", payload_timestamp="2026-08-13T01:00:00Z",
                    outer_timestamp="2026-08-13T01:00:00Z",
                    cwd="/work/child-project",
                    git={"repository_url": "https://github.com/acme/child-repo.git"},
                ),
                token_record("2026-08-13T01:00:01Z", 10, 1, cumulative=11),
                # Real Codex fork layout: the copied parent header follows the
                # child's canonical header and must not redefine the session.
                session_meta(
                    "parent-1", payload_timestamp="2026-08-13T00:00:00Z",
                    outer_timestamp="2026-08-13T01:00:02Z",
                    cwd="/work/parent-project",
                    git={"repository_url": "https://github.com/acme/parent-repo.git"},
                ),
                token_record("2026-08-13T01:00:03Z", 20, 2, cumulative=33),
            ])

            sources = codex.discover({"config": {"data_root": str(home)}})
            item = source_for(sources, child)
            self.assertEqual(item.context["session_id"], "child-1")
            parsed = codex.parse(item)

        self.assertEqual(len(parsed.events), 2)
        for event in parsed.events:
            self.assertEqual(event.session_id, "child-1")
            self.assertTrue(event.event_id.startswith("codex:session:child-1:"))
            self.assertEqual(event.project, "acme/child-repo")

    def test_project_prefers_git_repository_url(self) -> None:
        cases = {
            "https://github.com/org/repo.git": "org/repo",
            "https://gitlab.example.com/org/repo": "org/repo",
            "git@github.com:org/repo.git": "org/repo",
            "ssh://git@github.com/org/repo.git": "org/repo",
        }
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            for index, (url, expected) in enumerate(cases.items()):
                with self.subTest(url=url):
                    name = f"rollout-{index}.jsonl"
                    write_records(home, name, [
                        session_meta(
                            f"session-{index}",
                            payload_timestamp="2026-08-13T01:00:00Z",
                            cwd="/work/ignored-cwd",
                            git={"repository_url": url},
                        ),
                        token_record("2026-08-13T01:00:01Z", 10, 1,
                                     cumulative=11),
                    ])
                    path = home / "sessions" / "2026" / "08" / "13" / name
                    item = source_for(
                        codex.discover({"config": {"data_root": str(home)}}),
                        path,
                    )
                    events = codex.parse(item).events
                    self.assertEqual(events[0].project, expected)

    def test_project_falls_back_to_cwd_basename(self) -> None:
        cases = {
            "/Users/x/my-project": "my-project",
            "C:\\workspace\\demo": "demo",
            "": "unknown",
        }
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            for index, (cwd, expected) in enumerate(cases.items()):
                with self.subTest(cwd=cwd):
                    name = f"rollout-{index}.jsonl"
                    extra = {"cwd": cwd} if cwd else {}
                    write_records(home, name, [
                        session_meta(
                            f"cwd-session-{index}",
                            payload_timestamp="2026-08-13T01:00:00Z",
                            **extra,
                        ),
                        token_record("2026-08-13T01:00:01Z", 10, 1,
                                     cumulative=11),
                    ])
                    path = home / "sessions" / "2026" / "08" / "13" / name
                    item = source_for(
                        codex.discover({"config": {"data_root": str(home)}}),
                        path,
                    )
                    events = codex.parse(item).events
                    self.assertEqual(events[0].project, expected)


class CodexReplayBoundaryTests(unittest.TestCase):
    def _skips_and_parse(self, home: Path, target: Path):
        sources = codex.discover({"config": {"data_root": str(home)}})
        skips = codex.replay_skips(sources)
        item = source_for(sources, target)
        parsed = codex.parse(item, skip_token_count=skips.get(str(target), 0))
        return skips, parsed

    def test_missing_child_start_time_uses_empty_parent_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            first = token_record("2026-07-10T08:01:00Z", 10, 1, cumulative=11)
            second = token_record("2026-07-10T08:02:00Z", 20, 2, cumulative=33)
            parent = write_records(home, "rollout-parent.jsonl", [
                session_meta("parent-1",
                             payload_timestamp="2026-07-10T08:00:00Z",
                             outer_timestamp="2026-07-10T08:00:00Z"),
                first,
                second,
            ])
            child = write_records(home, "rollout-child.jsonl", [
                # No payload or outer timestamp: child start time is unknown.
                session_meta("child-1", forked_from_id="parent-1"),
                restamp(first, "2026-07-10T08:30:00Z"),
                restamp(second, "2026-07-10T08:30:00Z"),
                token_record("2026-07-10T08:31:00Z", 5, 3, cumulative=41),
            ])

            sources = codex.discover({"config": {"data_root": str(home)}})
            skips = codex.replay_skips(sources)
            self.assertEqual(skips.get(str(child), 0), 0)
            self.assertNotIn(str(parent), skips)
            child_events = codex.parse(source_for(sources, child)).events
            parent_events = codex.parse(source_for(sources, parent)).events

        self.assertEqual([event.prompt_tokens for event in child_events],
                         [10, 20, 5])
        self.assertEqual([event.prompt_tokens for event in parent_events],
                         [10, 20])

    def test_first_task_boundary_is_the_fallback_not_latest_boundary(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            child = write_records(home, "rollout-sub.jsonl", [
                session_meta("sub-1",
                             payload_timestamp="2026-07-10T08:00:00Z",
                             outer_timestamp="2026-07-10T08:00:00Z",
                             thread_source="subagent",
                             parent_thread_id="missing-parent"),
                task_started("2026-07-10T08:00:01Z", kind="task_started"),
                token_record("2026-07-10T08:00:02Z", 10, 1, cumulative=11),
                task_started("2026-07-10T08:01:00Z", kind="task_started"),
                token_record("2026-07-10T08:02:00Z", 20, 2, cumulative=33),
                task_started("2026-07-10T08:03:00Z", kind="task_started"),
                token_record("2026-07-10T08:04:00Z", 30, 3, cumulative=66),
            ])

            skips, parsed = self._skips_and_parse(home, child)

        self.assertEqual(skips.get(str(child), 0), 0)
        self.assertEqual([event.prompt_tokens for event in parsed.events],
                         [10, 20, 30])

    def test_single_meta_subagent_fallback_applies_with_parent_present(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            parent_token = token_record(
                "2026-07-10T08:01:00Z", 100, 10, cumulative=110)
            write_records(home, "rollout-parent.jsonl", [
                session_meta("parent-1",
                             payload_timestamp="2026-07-10T08:00:00Z",
                             outer_timestamp="2026-07-10T08:00:00Z"),
                parent_token,
            ])
            child = write_records(home, "rollout-sub.jsonl", [
                session_meta("sub-1",
                             payload_timestamp="2026-07-10T08:10:00Z",
                             outer_timestamp="2026-07-10T08:10:00Z",
                             thread_source="subagent",
                             parent_thread_id="parent-1"),
                token_record("2026-07-10T08:10:01Z", 10, 1, cumulative=11),
                task_started("2026-07-10T08:10:02Z", kind="task_started"),
                token_record("2026-07-10T08:10:01Z", 20, 2, cumulative=33),
            ])

            skips, parsed = self._skips_and_parse(home, child)

        self.assertEqual(skips.get(str(child), 0), 1)
        self.assertEqual([event.prompt_tokens for event in parsed.events], [20])

    def test_forked_from_id_disables_first_task_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            child = write_records(home, "rollout-sub.jsonl", [
                session_meta("sub-1",
                             payload_timestamp="2026-07-10T08:10:00Z",
                             outer_timestamp="2026-07-10T08:10:00Z",
                             forked_from_id="missing-parent",
                             parent_thread_id="missing-parent",
                             thread_source="subagent"),
                token_record("2026-07-10T08:10:01Z", 10, 1, cumulative=11),
                task_started("2026-07-10T08:10:02Z", kind="task_started"),
                token_record("2026-07-10T08:10:03Z", 20, 2, cumulative=33),
            ])

            skips, parsed = self._skips_and_parse(home, child)

        self.assertEqual(skips.get(str(child), 0), 0)
        self.assertEqual([event.prompt_tokens for event in parsed.events],
                         [10, 20])

    def test_own_task_boundary_uses_last_matching_boundary(self) -> None:
        spawn = "2026-07-10T08:30:00Z"
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            child = write_records(home, "rollout-sub.jsonl", [
                session_meta("sub-1", payload_timestamp=spawn,
                             outer_timestamp=spawn,
                             thread_source="subagent",
                             parent_thread_id="missing-parent"),
                task_started(
                    "2026-07-10T08:00:00Z",
                    epoch_seconds("2026-07-10T08:00:00Z")),
                token_record("2026-07-10T08:00:01Z", 10, 1, cumulative=11),
                task_started(
                    "2026-07-10T08:00:02Z",
                    epoch_seconds("2026-07-10T08:30:01Z")),
                token_record("2026-07-10T08:00:03Z", 20, 2, cumulative=33),
                task_started(
                    "2026-07-10T08:00:04Z",
                    epoch_seconds("2026-07-10T08:30:02Z")),
                token_record("2026-07-10T08:00:05Z", 30, 3, cumulative=66),
            ])

            skips, parsed = self._skips_and_parse(home, child)

        self.assertEqual(skips.get(str(child), 0), 2)
        self.assertEqual([event.prompt_tokens for event in parsed.events], [30])

    def test_matched_task_boundary_uses_child_start_floor_second(self) -> None:
        spawn = "2026-07-10T08:10:10.800Z"
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            first = token_record(
                "2026-07-10T08:05:00Z", 10, 1, cumulative=11)
            second = token_record(
                "2026-07-10T08:10:00Z", 20, 2, cumulative=33)
            write_records(home, "rollout-parent.jsonl", [
                session_meta("parent-1",
                             payload_timestamp="2026-07-10T08:00:00Z",
                             outer_timestamp="2026-07-10T08:00:00Z"),
                first,
                second,
            ])
            child = write_records(home, "rollout-child.jsonl", [
                session_meta("child-1", payload_timestamp=spawn,
                             outer_timestamp=spawn,
                             forked_from_id="parent-1",
                             parent_thread_id="parent-1",
                             thread_source="subagent"),
                restamp(first, spawn),
                restamp(second, spawn),
                # This copied boundary starts in the child's spawn second
                # (seconds precision) and must match the replay prefix.
                task_started(
                    "2026-07-10T08:10:11Z",
                    epoch_seconds("2026-07-10T08:10:10Z")),
                token_record("2026-07-10T08:10:12Z", 30, 3, cumulative=66),
                token_record("2026-07-10T08:10:13Z", 40, 4, cumulative=110),
                token_record("2026-07-10T08:10:14Z", 50, 5, cumulative=165),
                # A later boundary inside the 5s window has a larger raw
                # token count; the matched boundary still wins.
                task_started(
                    "2026-07-10T08:10:13Z",
                    epoch_seconds("2026-07-10T08:10:13Z")),
            ])

            skips, parsed = self._skips_and_parse(home, child)

        self.assertEqual(skips.get(str(child), 0), 2)
        self.assertEqual([event.prompt_tokens for event in parsed.events],
                         [30, 40, 50])

    def test_double_meta_subagent_skips_copied_parent_tasks_and_tokens(self) -> None:
        parent_start = "2026-07-10T08:00:00.000Z"
        spawn = "2026-07-10T08:10:10.800Z"
        own_start = "2026-07-10T08:10:13.000Z"
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            first = token_record(
                "2026-07-10T08:01:00Z", 100, 10, cumulative=110)
            second = token_record(
                "2026-07-10T08:09:00Z", 200, 20, cumulative=330)
            parent = write_records(home, "rollout-parent.jsonl", [
                session_meta("parent-1",
                             payload_timestamp=parent_start,
                             outer_timestamp=parent_start,
                             cwd="/Users/x/parent-project"),
                task_started(parent_start, epoch_seconds(parent_start)),
                first,
                second,
                task_started(
                    "2026-07-10T08:10:10.100Z", epoch_seconds(spawn)),
                token_record("2026-07-10T08:11:00Z", 300, 30, cumulative=660),
            ])
            child = write_records(home, "rollout-child.jsonl", [
                session_meta(
                    "child-1", payload_timestamp=spawn,
                    outer_timestamp=spawn,
                    cwd="/Users/x/child-project",
                    forked_from_id="parent-1",
                    parent_thread_id="parent-1",
                    thread_source="subagent",
                    source={"subagent": {"thread_spawn": {
                        "parent_thread_id": "parent-1"}}},
                ),
                # Copied parent metadata, timestamped at the parent's start.
                session_meta(
                    "parent-1", payload_timestamp=parent_start,
                    outer_timestamp=spawn,
                    cwd="/Users/x/parent-project",
                    thread_source="user",
                ),
                task_started(spawn, epoch_seconds(parent_start)),
                restamp(first, spawn),
                restamp(second, spawn),
                task_started(spawn, epoch_seconds(spawn)),
                task_started(own_start, epoch_seconds(own_start),
                             kind="turn_started"),
                token_record("2026-07-10T08:10:20Z", 5, 3, cumulative=338),
            ])

            sources = codex.discover({"config": {"data_root": str(home)}})
            skips = codex.replay_skips(sources)
            child_events = codex.parse(
                source_for(sources, child),
                skip_token_count=skips.get(str(child), 0),
            ).events
            parent_events = codex.parse(source_for(sources, parent)).events

        self.assertEqual(skips.get(str(child), 0), 2)
        self.assertEqual(
            [(event.prompt_tokens, event.completion_tokens)
             for event in parent_events],
            [(100, 10), (200, 20), (300, 30)])
        self.assertEqual(
            [(event.prompt_tokens, event.completion_tokens)
             for event in child_events],
            [(5, 3)])
        event = child_events[0]
        self.assertEqual(event.session_id, "child-1")
        self.assertEqual(event.project, "child-project")
        self.assertTrue(event.event_id.startswith("codex:session:child-1:"))

    def test_in_progress_subagent_partial_replay_snapshot_is_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            tokens = [
                token_record("2026-07-10T08:05:00Z", 10, 1, cumulative=11),
                token_record("2026-07-10T08:10:00Z", 20, 2, cumulative=33),
                token_record("2026-07-10T08:15:00Z", 30, 3, cumulative=66),
            ]
            write_records(home, "rollout-parent.jsonl", [
                session_meta("parent-1",
                             payload_timestamp="2026-07-10T08:00:00Z",
                             outer_timestamp="2026-07-10T08:00:00Z"),
                *tokens,
            ])
            spawn = "2026-07-10T08:30:00Z"
            child = write_records(home, "rollout-child.jsonl", [
                session_meta("child-1", payload_timestamp=spawn,
                             outer_timestamp=spawn,
                             parent_thread_id="parent-1",
                             thread_source="subagent"),
                restamp(tokens[0], spawn),
                restamp(tokens[1], spawn),
            ])

            skips, parsed = self._skips_and_parse(home, child)

        self.assertEqual(skips.get(str(child), 0), 2)
        self.assertEqual(parsed.events, ())


class CodexDiscoveryTests(unittest.TestCase):
    def test_plain_sibling_suppresses_compressed_rollout(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            plain = write_records(home, "rollout-plain.jsonl", [
                session_meta("plain-1",
                             payload_timestamp="2026-08-13T01:00:00Z"),
                token_record("2026-08-13T01:00:01Z", 10, 1, cumulative=11),
            ])
            # Codex keeps both forms briefly while compressing or restoring.
            # The compressed sibling must not be discovered beside plain JSONL.
            plain.with_name("rollout-plain.jsonl.zst").write_bytes(b"not needed")
            lone = home / "sessions" / "2026" / "08" / "14" / "rollout-lone.jsonl.zst"
            lone.parent.mkdir(parents=True)
            lone.write_bytes(b"not decodable")

            sources = codex.discover({"config": {"data_root": str(home)}})

        paths = {item.path for item in sources}
        self.assertEqual(paths, {plain, lone})

    def test_invalid_codex_extra_home_skips_with_warning(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            primary = write_records(home, "rollout-primary.jsonl", [
                session_meta("primary-1",
                             payload_timestamp="2026-08-13T01:00:00Z"),
                token_record("2026-08-13T01:00:01Z", 10, 1, cumulative=11),
            ])
            missing = home / "missing-extra-home"
            empty = home / "empty-extra-home"
            empty.mkdir()

            for extra in (missing, empty):
                with self.subTest(extra=extra.name):
                    sources = codex.discover({"config": {
                        "data_root": str(home),
                        "codex_extra_home": str(extra),
                    }})
                    self.assertEqual(len(sources), 1)
                    # No silent fallback to the valid primary home.
                    self.assertNotEqual(sources[0].path, primary)
                    warnings = tuple(
                        sources[0].context.get("discovery_warnings") or ())
                    self.assertEqual(len(warnings), 1)
                    self.assertIn("额外 Codex Home", warnings[0])
                    self.assertIn(str(extra), warnings[0])
                    parsed = codex.parse(sources[0])
                    self.assertTrue(parsed.skipped)
                    self.assertEqual(parsed.events, ())
                    self.assertEqual(parsed.warnings, warnings)

    def test_valid_codex_extra_home_is_still_scanned(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            primary_home = root / "primary"
            extra_home = root / "extra"
            primary = write_records(primary_home, "rollout-primary.jsonl", [
                session_meta("primary-1",
                             payload_timestamp="2026-08-13T01:00:00Z"),
                token_record("2026-08-13T01:00:01Z", 10, 1, cumulative=11),
            ])
            extra = write_records(extra_home, "rollout-extra.jsonl", [
                session_meta("extra-1",
                             payload_timestamp="2026-08-13T01:00:00Z"),
                token_record("2026-08-13T01:01:00Z", 20, 2, cumulative=22),
            ])

            sources = codex.discover({"config": {
                "data_root": str(primary_home),
                "codex_extra_home": str(extra_home),
            }})

        self.assertEqual({item.path for item in sources}, {primary, extra})


class CodexImportEndToEndTests(AppDatabaseTestCase):
    def test_import_once_fork_replay_rows_and_idempotence(self) -> None:
        from app.db.proxy_db import ProxyDatabase

        database = ProxyDatabase(str(self.proxy_path))
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            first = token_record(
                "2026-08-13T01:01:00Z", 10, 1, cumulative=11)
            second = token_record(
                "2026-08-13T01:02:00Z", 20, 2, cached=4, cumulative=33)
            write_records(home, "rollout-parent.jsonl", [
                session_meta("parent-1",
                             payload_timestamp="2026-08-13T01:00:00Z",
                             outer_timestamp="2026-08-13T01:00:00Z",
                             cwd="/work/parent"),
                first,
                second,
            ])
            write_records(home, "rollout-child.jsonl", [
                session_meta(
                    "child-1",
                    payload_timestamp="2026-08-13T01:30:00Z",
                    outer_timestamp="2026-08-13T01:30:00Z",
                    cwd="/work/child",
                    git={"repository_url": "https://github.com/acme/child-repo.git"},
                    forked_from_id="parent-1",
                ),
                # Copied parent header and replayed tokens.
                session_meta(
                    "parent-1",
                    payload_timestamp="2026-08-13T01:00:00Z",
                    outer_timestamp="2026-08-13T01:30:01Z",
                    cwd="/work/parent",
                ),
                restamp(first, "2026-08-13T01:30:00Z"),
                restamp(second, "2026-08-13T01:30:00Z"),
                token_record(
                    "2026-08-13T01:31:00Z", 5, 4, cached=1, reasoning=1,
                    cumulative=42),
            ])
            database.create_agent_software({
                "name": "codex-agent",
                "agent_kind": "codex",
                "config": {"data_root": str(home)},
            })

            self.assertEqual(import_once(database), 3)
            with sqlite_connection(self.proxy_path) as connection:
                rows = [tuple(row) for row in connection.execute(
                    "SELECT event_id,model,prompt_tokens,completion_tokens,"
                    "cache_read_tokens,total_tokens,requested_at "
                    "FROM request_log WHERE event_id LIKE 'codex:%' "
                    "ORDER BY requested_at")]
            self.assertEqual(rows, [
                ("codex:session:parent-1:2", "gpt-5.2", 10, 1, 0, 11,
                 "2026-08-13T01:01:00Z"),
                ("codex:session:parent-1:3", "gpt-5.2", 20, 2, 4, 22,
                 "2026-08-13T01:02:00Z"),
                ("codex:session:child-1:5", "gpt-5.2", 5, 4, 1, 9,
                 "2026-08-13T01:31:00Z"),
            ])

            # A second pass re-reads the sources but receipts make it a no-op.
            self.assertEqual(import_once(database), 0)
            with sqlite_connection(self.proxy_path) as connection:
                again = [tuple(row) for row in connection.execute(
                    "SELECT event_id,model,prompt_tokens,completion_tokens,"
                    "cache_read_tokens,total_tokens,requested_at "
                    "FROM request_log WHERE event_id LIKE 'codex:%' "
                    "ORDER BY requested_at")]
        self.assertEqual(again, rows)


if __name__ == "__main__":
    unittest.main()
