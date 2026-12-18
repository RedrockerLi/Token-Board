"""U10: Gemini CLI discovery scope and null-tokens fallback.

The adapter must only read session files under
``<tmp>/<project_hash>/chats/`` (with upstream depth/naming rules) and must
select the ``tokens`` summary branch only when that field is a dict; a null or
malformed ``tokens`` value falls back to ``usageMetadata`` instead of zeroing
every bucket.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

from app.services.agent_usage.adapters import gemini_cli
from app.services.agent_usage.importer import import_once
from app.tests.support import AppDatabaseTestCase, sqlite_connection


def _write(path: Path, content) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, str):
        path.write_text(content, encoding="utf-8")
    else:
        path.write_text(json.dumps(content), encoding="utf-8")
    return path


def _chats_root(directory: str) -> Path:
    return Path(directory) / "tmp"


def _write_session(root: Path, project: str, name: str, data) -> Path:
    return _write(root / project / "chats" / name, data)


def _jsonl(*records: dict) -> str:
    return "\n".join(json.dumps(record) for record in records) + "\n"


class GeminiCliDiscoveryTest(unittest.TestCase):
    def test_only_project_chats_session_files_are_discovered(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = _chats_root(directory)
            expected = {
                _write_session(root, "project-a",
                               "session-2026-11-20T10-00-abc.jsonl", "{}"),
                _write_session(root, "project-a",
                               "session-legacy.json", {}),
                # Subagent sessions nest inside chats/ and need not use the
                # top-level session- prefix.
                _write_session(root, "project-a",
                               "parent-id/sub-id.jsonl", "{}"),
                # A migrated session keeps the old .json beside the live
                # .jsonl; only the .jsonl is imported.
                _write_session(root, "project-b",
                               "session-migrated.jsonl", "{}"),
            }
            # Files outside project chats/ are not session files.
            _write_session(root, "project-b", "session-migrated.json", {})
            _write(root / "loose.json", {})
            _write(root / "project-a" / "logs.json", {})
            _write(root / "project-a" / "other" / "session-outside.json", {})
            _write(root / "project-a" / "chats" / "notes.json", {})
            _write(root / "project-a" / "chats" / "a" / "b" / "c"
                   / "session-too-deep.json", {})
            _write(root / "project-without-chats" / "session-no-chats.json",
                   {})

            items = gemini_cli.discover({"config": {"data_root": str(root)}})
            self.assertEqual({item.path for item in items}, expected)


class GeminiCliTokensTest(unittest.TestCase):
    def _parse_document(self, *messages: dict):
        with tempfile.TemporaryDirectory() as directory:
            root = _chats_root(directory)
            path = _write_session(root, "project-hash", "session-parse.json", {
                "directories": ["/work/gemini-demo"],
                "messages": list(messages),
            })
            items = gemini_cli.discover({"config": {"data_root": str(root)}})
            item = next(item for item in items if item.path == path)
            return gemini_cli.parse(item)

    def test_tokens_null_falls_back_to_usage_metadata(self) -> None:
        parsed = self._parse_document({
            "type": "gemini",
            "model": "gemini-2.5-pro",
            "timestamp": "2026-11-20T10:00:01Z",
            "tokens": None,
            "usageMetadata": {
                "promptTokenCount": 100,
                "cachedContentTokenCount": 20,
                "candidatesTokenCount": 12,
                "thoughtsTokenCount": 2,
            },
        })
        self.assertFalse(parsed.skipped, parsed.warnings)
        self.assertEqual(len(parsed.events), 1)
        event = parsed.events[0]
        self.assertEqual(
            (event.model, event.prompt_tokens, event.completion_tokens,
             event.cache_read_tokens, event.total_tokens),
            ("gemini-2.5-pro", 100, 12, 20, 112))
        self.assertEqual(event.project, "gemini-demo")
        self.assertEqual(event.session_id, "session-parse")

    def test_non_dict_tokens_falls_back_to_usage_metadata(self) -> None:
        parsed = self._parse_document(
            {
                "type": "gemini",
                "model": "gemini-string",
                "timestamp": "2026-11-20T10:00:01Z",
                "tokens": "not-a-dict",
                "usageMetadata": {
                    "promptTokenCount": 20,
                    "candidatesTokenCount": 4,
                },
            },
            {
                "type": "gemini",
                "model": "gemini-list",
                "timestamp": "2026-11-20T10:00:02Z",
                "tokens": [],
                "usageMetadata": {
                    "promptTokenCount": 30,
                    "cachedContentTokenCount": 10,
                    "candidatesTokenCount": 5,
                    "thoughtsTokenCount": 1,
                },
            },
            {
                "type": "gemini",
                "model": "gemini-zero",
                "timestamp": "2026-11-20T10:00:03Z",
                "tokens": 0,
                "usageMetadata": {
                    "promptTokenCount": 40,
                    "candidatesTokenCount": 6,
                },
            },
        )
        self.assertEqual(len(parsed.events), 3)
        rows = [
            (event.model, event.prompt_tokens, event.completion_tokens,
             event.cache_read_tokens, event.total_tokens)
            for event in parsed.events
        ]
        self.assertEqual(rows, [
            ("gemini-string", 20, 4, 0, 24),
            ("gemini-list", 30, 5, 10, 35),
            ("gemini-zero", 40, 6, 0, 46),
        ])

    def test_dict_tokens_keep_tokens_summary_branch(self) -> None:
        parsed = self._parse_document({
            "type": "gemini",
            "model": "gemini-2.5-flash",
            "timestamp": "2026-11-20T10:00:01Z",
            "tokens": {
                "input": 100,
                "output": 40,
                "cached": 30,
                "thoughts": 5,
            },
            # Even if a legacy usageMetadata block is also present, the dict
            # tokens summary is the authoritative branch.
            "usageMetadata": {
                "promptTokenCount": 999,
                "candidatesTokenCount": 999,
            },
        })
        self.assertEqual(len(parsed.events), 1)
        event = parsed.events[0]
        self.assertEqual(
            (event.model, event.prompt_tokens, event.completion_tokens,
             event.cache_read_tokens, event.total_tokens),
            ("gemini-2.5-flash", 100, 40, 30, 140))


class GeminiCliImportAuditTest(AppDatabaseTestCase):
    def test_fixture_imports_rows_and_is_idempotent(self) -> None:
        root = self.root / "gemini-tmp"
        session = _write_session(
            root,
            "project-hash",
            "session-2026-11-20T10-00-fixture.jsonl",
            _jsonl(
                {"sessionId": "fixture-session",
                 "directories": ["/work/gemini-e2e"]},
                {"type": "user", "timestamp": "2026-11-20T10:00:00Z",
                 "content": "hello"},
                {"type": "gemini", "model": "gemini-2.5-pro",
                 "timestamp": "2026-11-20T10:00:01Z",
                 "tokens": None,
                 "usageMetadata": {
                     "promptTokenCount": 100,
                     "cachedContentTokenCount": 20,
                     "candidatesTokenCount": 12,
                     "thoughtsTokenCount": 2,
                 }},
                {"type": "gemini", "model": "gemini-2.5-flash",
                 "timestamp": "2026-11-20T10:01:00Z",
                 "tokens": {
                     "input": 100, "output": 40,
                     "cached": 30, "thoughts": 5,
                 }},
            ),
        )
        # Logs outside chats/ are not sessions and must not produce rows.
        _write(root / "project-hash" / "logs.json", {
            "messages": [{
                "type": "gemini", "model": "decoy-model",
                "timestamp": "2026-11-20T10:02:00Z",
                "usageMetadata": {"promptTokenCount": 999},
            }],
        })
        self.assertTrue(session.is_file())

        database = self.proxy_database()
        software_id = database.create_agent_software({
            "name": "gemini-cli-agent",
            "agent_kind": "gemini-cli",
            "config": {"data_root": str(root)},
        })

        self.assertEqual(import_once(database), 2)
        with sqlite_connection(self.proxy_path) as connection:
            rows = connection.execute(
                "SELECT model,prompt_tokens,completion_tokens,"
                "cache_read_tokens,total_tokens,requested_at,"
                "agent_software_id "
                "FROM request_log WHERE agent_software_id=? "
                "ORDER BY requested_at",
                (software_id,),
            ).fetchall()
        self.assertEqual([tuple(row) for row in rows], [
            ("gemini-2.5-pro", 100, 12, 20, 112,
             "2026-11-20T10:00:01Z", software_id),
            ("gemini-2.5-flash", 100, 40, 30, 140,
             "2026-11-20T10:01:00Z", software_id),
        ])

        # Second import is a no-op even when the file is re-parsed: touching
        # the mtime bypasses the stat cursor and permanent receipts keep both
        # rows unique.
        stat = session.stat()
        os.utime(session, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))
        self.assertEqual(import_once(database), 0)
        with sqlite_connection(self.proxy_path) as connection:
            count = connection.execute(
                "SELECT count(*) FROM request_log "
                "WHERE event_id LIKE 'gemini-cli:%'").fetchone()[0]
        self.assertEqual(count, 2)


if __name__ == "__main__":
    unittest.main()
