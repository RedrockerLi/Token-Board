"""Qwen Code adapter audit regressions: uuid validation order and global dedup."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from app.services.agent_usage.adapters import qwen_code
from app.services.agent_usage.importer import import_once
from app.tests.support import AppDatabaseTestCase, sqlite_connection


def _usage(prompt: int, cached: int, candidates: int, thoughts: int = 0) -> dict:
    return {
        "promptTokenCount": prompt,
        "cachedContentTokenCount": cached,
        "candidatesTokenCount": candidates,
        "thoughtsTokenCount": thoughts,
    }


def _assistant(uuid: str, *, timestamp="2026-09-20T15:00:00Z",
               model: str = "qwen3-coder", usage=None) -> dict:
    row = {
        "type": "assistant", "uuid": uuid, "timestamp": timestamp,
        "model": model, "cwd": "/work/qwen-demo",
    }
    if usage is not None:
        row["usageMetadata"] = usage
    return row


def _write_chat(root: Path, project: str, name: str, lines: list[dict]) -> Path:
    path = root / project / "chats" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "\n".join(json.dumps(line) for line in lines) + "\n", encoding="utf-8")
    return path


class QwenCodeParseTest(unittest.TestCase):
    def test_unusable_duplicate_does_not_suppress_the_valid_copy(self) -> None:
        cases = {
            "invalid-timestamp": {
                "type": "assistant", "uuid": "dup-1",
                "timestamp": "not-a-timestamp", "model": "stale-model",
                "cwd": "/work/qwen-demo",
                "usageMetadata": _usage(900, 0, 90),
            },
            "missing-timestamp": {
                "type": "assistant", "uuid": "dup-1",
                "model": "stale-model", "cwd": "/work/qwen-demo",
                "usageMetadata": _usage(900, 0, 90),
            },
            "missing-usage": {
                "type": "assistant", "uuid": "dup-1",
                "timestamp": "2026-09-20T15:00:00Z", "model": "stale-model",
                "cwd": "/work/qwen-demo",
            },
            "usage-without-token-counts": {
                "type": "assistant", "uuid": "dup-1",
                "timestamp": "2026-09-20T15:00:00Z", "model": "stale-model",
                "cwd": "/work/qwen-demo",
                "usageMetadata": {"cachedContentTokenCount": 20},
            },
            "zero-prompt-and-candidates": {
                "type": "assistant", "uuid": "dup-1",
                "timestamp": "2026-09-20T15:00:00Z", "model": "stale-model",
                "cwd": "/work/qwen-demo",
                "usageMetadata": _usage(0, 20, 0),
            },
            "overflowing-timestamp": {
                "type": "assistant", "uuid": "dup-1", "timestamp": 10 ** 400,
                "model": "stale-model", "cwd": "/work/qwen-demo",
                "usageMetadata": _usage(900, 0, 90),
            },
            "non-numeric-token-count": {
                "type": "assistant", "uuid": "dup-1",
                "timestamp": "2026-09-20T15:00:00Z", "model": "stale-model",
                "cwd": "/work/qwen-demo",
                "usageMetadata": {
                    "promptTokenCount": 10, "candidatesTokenCount": 5,
                    "cachedContentTokenCount": "not-a-number",
                },
            },
            "overflowing-token-count": {
                "type": "assistant", "uuid": "dup-1",
                "timestamp": "2026-09-20T15:00:00Z", "model": "stale-model",
                "cwd": "/work/qwen-demo",
                "usageMetadata": {
                    "promptTokenCount": 10 ** 400,
                    "candidatesTokenCount": 5,
                },
            },
        }
        for label, bad_row in cases.items():
            with self.subTest(label=label), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                good_row = _assistant("dup-1", usage=_usage(100, 20, 12, 2))
                _write_chat(root, "proj", "session.jsonl", [bad_row, good_row])
                items = qwen_code.discover({"config": {"data_root": str(root)}})
                parsed = qwen_code.parse(items[0])

                self.assertEqual(len(parsed.events), 1)
                event = parsed.events[0]
                self.assertEqual(
                    (event.model, event.prompt_tokens,
                     event.completion_tokens, event.cache_read_tokens,
                     event.total_tokens),
                    ("qwen3-coder", 100, 12, 20, 112))

    def test_repeated_valid_uuid_keeps_only_the_first_valid_copy(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = _assistant("dup-1", usage=_usage(100, 20, 12, 2))
            second = _assistant("dup-1", model="second-model",
                                usage=_usage(900, 0, 90))
            _write_chat(root, "proj", "session.jsonl", [first, second])
            items = qwen_code.discover({"config": {"data_root": str(root)}})
            parsed = qwen_code.parse(items[0])

        self.assertEqual(len(parsed.events), 1)
        event = parsed.events[0]
        self.assertEqual((event.model, event.total_tokens),
                         ("qwen3-coder", 112))

    def test_malformed_uuid_is_ignored_without_aborting_the_parse(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            row = _assistant("ignored", usage=_usage(100, 20, 12, 2))
            row["uuid"] = {"id": 1}
            _write_chat(root, "proj", "session.jsonl", [row])
            items = qwen_code.discover({"config": {"data_root": str(root)}})
            parsed = qwen_code.parse(items[0])

        self.assertEqual(len(parsed.events), 1)
        self.assertEqual(parsed.events[0].total_tokens, 112)

    def test_same_uuid_in_different_files_has_one_stable_message_identity(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _write_chat(root, "proj", "session-a.jsonl", [
                _assistant("shared-msg", usage=_usage(100, 20, 12, 2)),
            ])
            _write_chat(root, "proj", "session-b.jsonl", [
                _assistant("shared-msg", usage=_usage(50, 5, 6)),
            ])
            items = qwen_code.discover({"config": {"data_root": str(root)}})
            self.assertEqual(len(items), 2)
            parsed = [qwen_code.parse(item) for item in items]

        events = [batch.events[0] for batch in parsed]
        self.assertEqual(
            {event.event_id for event in events},
            {"qwen-code:message:shared-msg:shared-msg"})


class QwenCodeImportTest(AppDatabaseTestCase):
    def _create_software(self, root: Path) -> int:
        return self.proxy_database().create_agent_software({
            "name": "qwen-code-agent", "agent_kind": "qwen-code",
            "config": {"data_root": str(root)},
        })

    def _run_import(self) -> int:
        return import_once(self.proxy_database())

    def test_import_once_keeps_valid_copy_and_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _write_chat(root, "qwen-demo", "session.jsonl", [
                _assistant("msg-1", timestamp="not-a-timestamp",
                           model="stale-model", usage=_usage(900, 0, 90)),
                _assistant("msg-1", model="stale-model"),
                _assistant("msg-1", usage=_usage(100, 20, 12, 2)),
            ])
            software_id = self._create_software(root)

            self.assertEqual(self._run_import(), 1)
            with sqlite_connection(self.proxy_path) as connection:
                rows = connection.execute(
                    "SELECT model,prompt_tokens,completion_tokens,"
                    "cache_read_tokens,total_tokens,requested_at,event_id "
                    "FROM request_log WHERE agent_software_id=?",
                    (software_id,),
                ).fetchall()
            self.assertEqual(len(rows), 1)
            self.assertEqual(tuple(rows[0]), (
                "qwen3-coder", 100, 12, 20, 112,
                "2026-09-20T15:00:00Z",
                "qwen-code:message:msg-1:msg-1",
            ))

            self.assertEqual(self._run_import(), 0)
            with sqlite_connection(self.proxy_path) as connection:
                count = connection.execute(
                    "SELECT count(*) FROM request_log WHERE agent_software_id=?",
                    (software_id,),
                ).fetchone()[0]
            self.assertEqual(count, 1)

    def test_same_uuid_in_two_files_is_counted_once(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _write_chat(root, "qwen-demo", "session-a.jsonl", [
                _assistant("shared-msg", usage=_usage(100, 20, 12, 2)),
            ])
            _write_chat(root, "qwen-demo", "session-b.jsonl", [
                _assistant("shared-msg", usage=_usage(50, 5, 6)),
            ])
            software_id = self._create_software(root)

            self.assertEqual(self._run_import(), 1)
            with sqlite_connection(self.proxy_path) as connection:
                rows = connection.execute(
                    "SELECT model,prompt_tokens,completion_tokens,"
                    "cache_read_tokens,total_tokens "
                    "FROM request_log WHERE agent_software_id=?",
                    (software_id,),
                ).fetchall()
            # One message identity counted once, never the sum of both copies.
            self.assertEqual(len(rows), 1)
            self.assertIn(
                tuple(rows[0]),
                {("qwen3-coder", 100, 12, 20, 112),
                 ("qwen3-coder", 50, 6, 5, 56)})

            self.assertEqual(self._run_import(), 0)
            with sqlite_connection(self.proxy_path) as connection:
                count = connection.execute(
                    "SELECT count(*) FROM request_log WHERE agent_software_id=?",
                    (software_id,),
                ).fetchone()[0]
            self.assertEqual(count, 1)


if __name__ == "__main__":
    unittest.main()
