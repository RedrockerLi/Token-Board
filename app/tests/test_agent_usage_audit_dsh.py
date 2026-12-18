"""U04 audit tests for the DSH adapter.

Covers two fixes:

* ``compaction/summary`` records issue their own model request and carry
  usage next to ``data.compactionId``; records without a non-empty id or
  usable usage are skipped, and the event identity stays stable across a
  copied fork so the request is counted once.
* Session logs are split on LF (or CRLF), never with ``str.splitlines()``:
  Python's splitlines also breaks on U+2028/U+2029, which are valid raw
  characters inside JSON strings, and would cut a record in half.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from app.services.agent_usage.adapters import dsh
from app.services.agent_usage.importer import import_once
from app.tests.support import AppDatabaseTestCase, sqlite_connection

_OMIT = object()

COMPACTION_USAGE = {
    "inputTokens": 30,
    "outputTokens": 400,
    "cacheReadTokens": 4000,
    "cacheWriteTokens": 7,
    "reasoningTokens": 120,
    "totalTokens": 4437,
}


def _lines(records: list[dict], *, separator: str = "\n") -> str:
    return separator.join(
        json.dumps(record, ensure_ascii=False) for record in records
    ) + separator


def _header(session_id: str = "session-test", *, version: int = 4,
            **extra) -> dict:
    header = {"type": "session", "version": version, "id": session_id,
              "cwd": "/work/proj"}
    if version >= 2:
        header["isSeeded"] = False
    header.update(extra)
    return header


def _user(seq: int = 1, message_id: str = "u-1",
          time: str = "2026-08-24T01:00:00Z") -> dict:
    return {
        "seq": seq, "type": "user/message", "time": time,
        "data": {"id": message_id, "source": {"kind": "user"}},
    }


def _assistant(seq: int = 2, message_id: str = "a-1",
               time: str = "2026-08-24T01:00:01Z",
               model: str = "dsh-model", usage: dict | None = None,
               **extra) -> dict:
    record = {
        "seq": seq, "type": "assistant/message", "time": time,
        "data": {
            "message": {"id": message_id, "source": {"model": model}},
            "usage": usage or {"inputTokens": 10, "outputTokens": 5},
        },
    }
    record.update(extra)
    return record


def _compaction(*, compaction_id=_OMIT, time=_OMIT, model=_OMIT, usage=_OMIT,
                seq: int = 3) -> dict:
    data = {"summary": [{"type": "text", "text": "summary"}]}
    if compaction_id is not _OMIT:
        data["compactionId"] = compaction_id
    if model is not _OMIT:
        data["model"] = model
    if usage is not _OMIT:
        data["usage"] = usage
    record = {"seq": seq, "type": "compaction/summary", "data": data}
    if time is not _OMIT:
        record["time"] = time
    return record


def _parse_records(directory: str, records: list[dict], *,
                   name: str = "session.v4.jsonl",
                   separator: str = "\n"):
    path = Path(directory) / name
    path.write_text(_lines(records, separator=separator), encoding="utf-8")
    source = dsh.discover({"config": {"data_root": str(path)}})[0]
    return dsh.parse(source)


class DshCompactionParseTest(unittest.TestCase):
    def test_compaction_emits_usage_split_and_session_independent_id(self) -> None:
        records = [
            _header(),
            _user(),
            _compaction(compaction_id="c-1", time="2026-08-24T01:00:05Z",
                        model="deepseek-flash", usage=COMPACTION_USAGE),
        ]
        with tempfile.TemporaryDirectory() as directory:
            parsed = _parse_records(directory, records)
        self.assertFalse(parsed.skipped, parsed.warnings)
        self.assertEqual(len(parsed.events), 1)
        event = parsed.events[0]
        self.assertEqual(event.event_id, "dsh:compaction:compaction:c-1")
        self.assertEqual(event.model, "deepseek-flash")
        # prompt = input(30) + cache_write(7) + cache_read(4000);
        # completion = output(400) = visible(280) + reasoning(120).
        self.assertEqual(event.prompt_tokens, 4037)
        self.assertEqual(event.completion_tokens, 400)
        self.assertEqual(event.cache_read_tokens, 4000)
        self.assertEqual(event.total_tokens, 4437)
        self.assertEqual(event.requested_at, "2026-08-24T01:00:05Z")
        self.assertEqual(event.duration_ms, 0)
        self.assertEqual(event.session_id, "session-test")
        self.assertEqual(event.project, "proj")

    def test_compaction_model_defaults_to_unknown(self) -> None:
        records = [
            _header(),
            _user(),
            _compaction(compaction_id="c-2", time="2026-08-24T01:00:05Z",
                        usage={"inputTokens": 1, "outputTokens": 2}),
        ]
        with tempfile.TemporaryDirectory() as directory:
            parsed = _parse_records(directory, records)
        self.assertFalse(parsed.skipped, parsed.warnings)
        self.assertEqual(len(parsed.events), 1)
        self.assertEqual(parsed.events[0].model, "unknown")

    def test_compaction_skips_missing_id_missing_or_zero_usage_and_time(self) -> None:
        records = [
            _header(),
            _user(),
            # Pre-migration v0-style record without compactionId.
            _compaction(time="2026-08-24T01:00:05Z", model="m",
                        usage=COMPACTION_USAGE),
            _compaction(compaction_id="", time="2026-08-24T01:00:05Z",
                        usage=COMPACTION_USAGE),
            _compaction(compaction_id=None, time="2026-08-24T01:00:05Z",
                        usage=COMPACTION_USAGE),
            _compaction(compaction_id=123, time="2026-08-24T01:00:05Z",
                        usage=COMPACTION_USAGE),
            _compaction(compaction_id="no-usage", time="2026-08-24T01:00:05Z"),
            _compaction(compaction_id="zero-usage", time="2026-08-24T01:00:05Z",
                        usage={"inputTokens": 0, "outputTokens": 0,
                               "cacheReadTokens": 0, "cacheWriteTokens": 0}),
            _compaction(compaction_id="no-time", usage=COMPACTION_USAGE),
            _compaction(compaction_id="valid", time="2026-08-24T01:00:09Z",
                        model="m-ok", usage={"inputTokens": 1, "outputTokens": 2}),
        ]
        with tempfile.TemporaryDirectory() as directory:
            parsed = _parse_records(directory, records)
        self.assertFalse(parsed.skipped, parsed.warnings)
        self.assertEqual(
            [event.event_id for event in parsed.events],
            ["dsh:compaction:compaction:valid"],
        )
        self.assertEqual(parsed.events[0].model, "m-ok")

    def test_v0_compaction_without_id_is_skipped(self) -> None:
        records = [
            _header("v0-session", version=0),
            _user(),
            _compaction(time="2026-08-24T01:00:05Z", model="m",
                        usage=COMPACTION_USAGE),
        ]
        with tempfile.TemporaryDirectory() as directory:
            parsed = _parse_records(directory, records, name="session.jsonl")
        self.assertFalse(parsed.skipped, parsed.warnings)
        self.assertEqual(parsed.events, ())


class DshCompactionForkImportTest(AppDatabaseTestCase):
    @staticmethod
    def _write(root: Path, session_dir: str, records: list[dict]) -> Path:
        directory = root / "sessions" / "proj" / session_dir
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / "session.v4.jsonl"
        path.write_text(_lines(records), encoding="utf-8")
        return path

    def test_copied_fork_compaction_counts_once_and_import_is_idempotent(
            self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            parent_records = [
                _header("parent", cwd="/work/proj"),
                _user(1, "u-1"),
                _assistant(2, "a-1", model="chat-model",
                           usage={"inputTokens": 10, "outputTokens": 5}),
                _compaction(compaction_id="c-shared", seq=3,
                            time="2026-08-24T01:00:05Z",
                            model="compact-model", usage=COMPACTION_USAGE),
            ]
            fork_records = [
                _header("fork", isSeeded=True, parentSession="parent",
                        cwd="/work/proj"),
                # Copied parent prefix: replay_skips drops these messages.
                _user(1, "u-1"),
                _assistant(2, "a-1", model="chat-model",
                           usage={"inputTokens": 10, "outputTokens": 5}),
                # Inherited compaction sits below the inherited end-seed
                # boundary (seq 4), as in real seeded forks.
                _compaction(compaction_id="c-shared", seq=3,
                            time="2026-08-24T01:00:05Z",
                            model="compact-model", usage=COMPACTION_USAGE),
                {"seq": 4, "type": "session/end-seed",
                 "data": {"inherited": True}},
                _user(5, "u-2"),
                _assistant(6, "a-2", time="2026-08-24T01:05:00Z",
                           model="chat-model",
                           usage={"inputTokens": 20, "outputTokens": 6}),
                _compaction(compaction_id="c-new", seq=7,
                            time="2026-08-24T01:05:05Z",
                            model="compact-model",
                            usage={"inputTokens": 5, "outputTokens": 8,
                                   "reasoningTokens": 3}),
            ]
            self._write(root, "parent", parent_records)
            self._write(root, "fork", fork_records)

            database = self.proxy_database()
            software_id = database.create_agent_software({
                "name": "dsh-audit", "agent_kind": "dsh",
                "config": {"data_root": str(root)},
            })

            self.assertEqual(import_once(database), 4)

            query = (
                "SELECT event_id,model,prompt_tokens,completion_tokens,"
                "cache_read_tokens,total_tokens,duration_ms,requested_at "
                "FROM request_log WHERE agent_software_id=? ORDER BY event_id"
            )
            with sqlite_connection(self.proxy_path) as conn:
                rows = [tuple(row) for row in conn.execute(query, (software_id,))]

            self.assertEqual(rows, [
                ("dsh:compaction:compaction:c-new", "compact-model",
                 5, 8, 0, 13, 0, "2026-08-24T01:05:05Z"),
                ("dsh:compaction:compaction:c-shared", "compact-model",
                 4037, 400, 4000, 4437, 0, "2026-08-24T01:00:05Z"),
                ("dsh:session:fork:a-2", "chat-model",
                 20, 6, 0, 26, 0, "2026-08-24T01:05:00Z"),
                ("dsh:session:parent:a-1", "chat-model",
                 10, 5, 0, 15, 0, "2026-08-24T01:00:01Z"),
            ])

            # Second pass: both sources unchanged, no duplicate rows.
            self.assertEqual(import_once(database), 0)
            with sqlite_connection(self.proxy_path) as conn:
                count = conn.execute(
                    "SELECT count(*) FROM request_log "
                    "WHERE agent_software_id=?", (software_id,),
                ).fetchone()[0]
            self.assertEqual(count, 4)


class DshLineSplittingTest(unittest.TestCase):
    def test_raw_u2028_and_u2029_inside_json_strings_still_parse(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            directory_path = Path(directory) / "sessions" / "proj" / "dir-fallback"
            directory_path.mkdir(parents=True)
            path = directory_path / "session.v4.jsonl"
            assistant = _assistant(
                model="u-model",
                usage={"inputTokens": 11, "outputTokens": 7},
            )
            assistant["data"]["message"]["content"] = [
                {"type": "text", "text": "before\u2028middle\u2029after"}
            ]
            records = [
                _header("u2028-session", cwd="/work/pro\u2028ject"),
                _user(),
                assistant,
            ]
            text = _lines(records)
            # The raw separators must be present in the file, not escaped.
            self.assertIn("\u2028", text)
            self.assertIn("\u2029", text)
            path.write_text(text, encoding="utf-8")

            self.assertEqual(dsh._logical_session_key(path), "u2028-session")
            source = dsh.discover({"config": {"data_root": str(path)}})[0]
            parsed = dsh.parse(source)
        self.assertFalse(parsed.skipped, parsed.warnings)
        self.assertEqual(len(parsed.events), 1)
        event = parsed.events[0]
        self.assertEqual(event.model, "u-model")
        self.assertEqual(event.prompt_tokens, 11)
        self.assertEqual(event.completion_tokens, 7)
        self.assertEqual(event.total_tokens, 18)
        self.assertEqual(event.project, "pro\u2028ject")

    def test_discover_merges_copies_sharing_a_u2028_bearing_header(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            older = root / "sessions" / "proj-a" / "copy-a" / "session.v4.jsonl"
            newer = root / "sessions" / "proj-b" / "copy-b" / "session.v4.jsonl"
            older.parent.mkdir(parents=True)
            newer.parent.mkdir(parents=True)
            older.write_text(_lines([
                _header("shared-u2028", cwd="/work/pro\u2028ject"),
                _user(),
                _assistant(),
            ]), encoding="utf-8")
            newer.write_text(_lines([
                _header("shared-u2028", cwd="/work/pro\u2028ject"),
                _user(),
                _assistant(2, "a-1"),
                _assistant(3, "a-2", time="2026-08-24T01:00:02Z"),
            ]), encoding="utf-8")

            sources = dsh.discover({"config": {"data_root": str(root)}})

        # Matching header ids fold the two physical copies into one source,
        # and the larger/newer copy wins.
        self.assertEqual(len(sources), 1)
        self.assertEqual(sources[0].path, newer)

    def test_crlf_lines_are_split_on_line_feeds(self) -> None:
        records = [
            _header(),
            _user(),
            _assistant(usage={"inputTokens": 3, "outputTokens": 4}),
            _compaction(compaction_id="c-crlf", time="2026-08-24T01:00:05Z",
                        model="m-crlf", usage={"inputTokens": 5, "outputTokens": 6}),
        ]
        with tempfile.TemporaryDirectory() as directory:
            parsed = _parse_records(directory, records, separator="\r\n")
        self.assertFalse(parsed.skipped, parsed.warnings)
        self.assertEqual(
            [event.event_id for event in parsed.events],
            ["dsh:session:session-test:a-1",
             "dsh:compaction:compaction:c-crlf"],
        )


if __name__ == "__main__":
    unittest.main()
