"""U14 Kiro 审计修复回归测试。

覆盖与 ref/vibe-usage/src/parsers/kiro.js 对齐的七项行为：
1. 图片字段不按文本长度计 token，并按 PNG 尺寸估算图片 token（无尺寸 1600）；
2. archive 默认根为 ~/.kiro_sessions，保留 KIRO_SESSIONS_DIR 等覆盖；
3. archive 与 SQLite 合并为统一来源并按 conversation_id + 最新 updated_at 去重；
4. 平台路径（macOS/Windows CLI DB、Windows User、XDG_CONFIG_HOME、
   KIRO_BASE_PATH 与 legacy dev_data 基路径）；
5. legacy 模型名归一化；
6. KIRO_CLI_SYSTEM_OVERHEAD_TOKENS 计入 native cached_input_tokens；
7. extractConversationTimes 使用首/末 turn 时间而非 min/max。
"""

from __future__ import annotations

import base64
import json
import os
import struct
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from app.services.agent_usage.adapters import kiro
from app.services.agent_usage.importer import import_once
from app.tests.support import AppDatabaseTestCase, sqlite_connection


def _png(width: int, height: int) -> bytes:
    return (b"\x89PNG\r\n\x1a\n"
            b"\x00\x00\x00\x0dIHDR"
            + struct.pack(">II", width, height)
            + b"\x08\x02\x00\x00\x00")


def _base64_png(width: int, height: int) -> str:
    return base64.b64encode(_png(width, height)).decode("ascii")


def _turn(ts: int, text: str, *, model: str = "claude-sonnet-4.5",
          chunks: int = 1, images: list | None = None) -> dict:
    user: dict = {"text": text}
    if images is not None:
        user["images"] = images
    return {
        "user": user,
        "assistant": {"text": ""},
        "request_metadata": {
            "request_start_timestamp_ms": ts,
            "model_id": model,
            "time_between_chunks": list(range(chunks)),
        },
    }


def _archive(conversation_id: str, *, cwd: str, updated_at: int,
             turns: list[dict]) -> dict:
    return {
        "conversation_id": conversation_id,
        "cwd": cwd,
        "created_at": turns[0]["request_metadata"]["request_start_timestamp_ms"]
        if turns else updated_at,
        "updated_at": updated_at,
        "value": {
            "conversation_id": conversation_id,
            "cwd": cwd,
            "history": turns,
        },
    }


def _create_v2_db(path: Path, rows: list[tuple[str, str, int, int, dict]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite_connection(path) as connection:
        connection.execute("""
            CREATE TABLE conversations_v2 (
                conversation_id TEXT,
                key TEXT,
                created_at INTEGER,
                updated_at INTEGER,
                value TEXT
            )
        """)
        for conversation_id, cwd, created_at, updated_at, value in rows:
            connection.execute(
                "INSERT INTO conversations_v2 VALUES(?,?,?,?,?)",
                (conversation_id, cwd, created_at, updated_at,
                 json.dumps(value)),
            )


class _KiroEnvMixin:
    def _isolated_env(self, home: Path, **extra: str):
        values = {
            "HOME": str(home),
            "XDG_CONFIG_HOME": "",
            "APPDATA": "",
            "KIRO_BASE_PATH": "",
            "KIRO_USER_PATH": "",
            "KIRO_SESSIONS_DIR": "",
            "KIRO_CLI_DB_PATH": "",
            "KIRO_CLI_SESSIONS_DIR": "",
            "VIBE_USAGE_KIRO_LEGACY_TOKENS": "",
            "KIRO_CLI_SYSTEM_OVERHEAD_TOKENS": "",
        }
        values.update(extra)
        return mock.patch.dict(os.environ, values)


class KiroImageAndArchiveTest(unittest.TestCase, _KiroEnvMixin):
    def test_image_tokens_use_png_dimensions_and_skip_base64_text(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home = root / "home"
            home.mkdir()
            archive = root / "sessions" / "conv-img.json"
            archive.parent.mkdir(parents=True)
            text = "a" * 40  # 10 text tokens
            images = [
                {"source": {"Bytes": _base64_png(1500, 750)}},       # 1500
                {"source": {"Bytes": base64.b64encode(b"not-png").decode()}},
                {"source": {"Bytes": list(_png(750, 750))}},        # 750
            ]
            archive.write_text(json.dumps(_archive(
                "conv-img", cwd="/work/images", updated_at=1782720000000,
                turns=[_turn(1782720000000, text, chunks=3, images=images)],
            )), encoding="utf-8")

            with self._isolated_env(home):
                # Base64 image payloads never contribute text characters.
                self.assertEqual(
                    kiro._leaf_chars({"text": text, "images": images}),
                    len(text))
                sources = kiro.discover({"config": {"data_root": str(root)}})
                self.assertEqual(len(sources), 1)
                parsed = kiro.parse(sources[0])

            self.assertFalse(parsed.skipped, parsed.warnings)
            self.assertEqual(len(parsed.events), 1)
            event = parsed.events[0]
            # input = 10 text + 1500 PNG + 1600 fallback + 750 PNG = 3860.
            # completion = len(time_between_chunks) = 3.
            self.assertEqual(
                (event.model, event.prompt_tokens, event.completion_tokens,
                 event.cache_read_tokens, event.total_tokens),
                ("claude-sonnet-4.5", 3860, 3, 0, 3863),
            )

    def test_archive_default_root_is_home_kiro_sessions(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home = root / "home"
            home.mkdir()
            sessions = home / ".kiro_sessions"
            sessions.mkdir()
            (sessions / "conv-default.json").write_text(json.dumps(_archive(
                "conv-default", cwd="/work/default", updated_at=1782720000000,
                turns=[_turn(1782720000000, "a" * 40, model="default-model")],
            )), encoding="utf-8")
            # Old-style ~/.kiro/sessions must not shadow the default archive root.
            legacy = home / ".kiro" / "sessions"
            legacy.mkdir(parents=True)
            (legacy / "conv-legacy.json").write_text(json.dumps(_archive(
                "conv-legacy", cwd="/work/legacy", updated_at=1782720000000,
                turns=[_turn(1782720000000, "b" * 40, model="legacy-model")],
            )), encoding="utf-8")

            with self._isolated_env(home):
                self.assertEqual(kiro._archive_dir(), sessions)
                sources = kiro.discover({})
                self.assertEqual(len(sources), 1)
                parsed = kiro.parse(sources[0])

            self.assertEqual([event.model for event in parsed.events],
                             ["default-model"])
            self.assertEqual(parsed.events[0].prompt_tokens, 10)

    def test_archive_and_sqlite_merge_and_keep_newest_updated_at(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home = root / "home"
            home.mkdir()
            sessions = root / "sessions"
            sessions.mkdir()
            (sessions / "conv-1.json").write_text(json.dumps(_archive(
                "conv-1", cwd="/work/one", updated_at=1000,
                turns=[_turn(1782720000000, "o" * 4, model="stale-archive")],
            )), encoding="utf-8")
            (sessions / "conv-3.json").write_text(json.dumps(_archive(
                "conv-3", cwd="/work/three", updated_at=3000,
                turns=[_turn(1782720000000, "c" * 12, model="new-archive")],
            )), encoding="utf-8")
            (sessions / "conv-5.json").write_text(json.dumps(_archive(
                "conv-5", cwd="/work/five", updated_at=5000,
                turns=[_turn(1782720000000, "e" * 4, model="tie-archive")],
            )), encoding="utf-8")
            _create_v2_db(root / "data.sqlite3", [
                ("conv-1", "/work/one", 1000, 2000, {
                    "conversation_id": "conv-1",
                    "history": [_turn(1782720000000, "a" * 40, chunks=2,
                                      model="fresh-db")],
                }),
                ("conv-2", "/work/two", 1000, 500, {
                    "conversation_id": "conv-2",
                    "history": [_turn(1782720000000, "b" * 8, model="db-only")],
                }),
                ("conv-3", "/work/three", 1000, 2500, {
                    "conversation_id": "conv-3",
                    "history": [_turn(1782720000000, "d" * 8, model="old-db")],
                }),
                ("conv-5", "/work/five", 1000, 5000, {
                    "conversation_id": "conv-5",
                    "history": [_turn(1782720000000, "e" * 8, model="tie-db")],
                }),
            ])

            with self._isolated_env(home):
                sources = kiro.discover({"config": {"data_root": str(root)}})
                self.assertEqual(len(sources), 1)
                parsed = kiro.parse(sources[0])

            self.assertFalse(parsed.skipped, parsed.warnings)
            by_session = {event.session_id: event for event in parsed.events}
            self.assertEqual(set(by_session),
                             {"conv-1", "conv-2", "conv-3", "conv-5"})
            self.assertEqual(len(parsed.events), 4)
            # Newer DB row beats the older archive copy.
            self.assertEqual((by_session["conv-1"].model,
                              by_session["conv-1"].prompt_tokens,
                              by_session["conv-1"].completion_tokens),
                             ("fresh-db", 10, 2))
            # Newer archive copy beats the older DB row.
            self.assertEqual((by_session["conv-3"].model,
                              by_session["conv-3"].prompt_tokens),
                             ("new-archive", 3))
            self.assertEqual((by_session["conv-2"].model,
                              by_session["conv-2"].prompt_tokens),
                             ("db-only", 2))
            # Equal updated_at: SQLite is merged after archives and wins ties.
            self.assertEqual((by_session["conv-5"].model,
                              by_session["conv-5"].prompt_tokens),
                             ("tie-db", 2))

    def test_conversation_times_use_first_and_last_turn(self) -> None:
        data = {"history": [
            {"request_metadata": {"request_start_timestamp_ms": 3000}},
            {"request_metadata": {"request_start_timestamp_ms": 1000}},
            {"request_metadata": {"request_start_timestamp_ms": 2000}},
        ]}
        self.assertEqual(kiro._conversation_times(data), (3000, 2000))
        self.assertEqual(
            kiro._conversation_times({"history": [
                {"request_metadata": {"request_start_timestamp_ms": 1234}},
                {"request_metadata": {}},
            ]}),
            (1234, 1234),
        )

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home = root / "home"
            home.mkdir()
            sessions = root / "sessions"
            sessions.mkdir()
            # First/last turns yield updated_at=2000, so this 2500 archive
            # copy must win; min/max would have produced 3000 and picked the DB.
            (sessions / "conv-times.json").write_text(json.dumps(_archive(
                "conv-times", cwd="/work/times", updated_at=2500,
                turns=[_turn(1782720000000, "x" * 8, model="archive-wins")],
            )), encoding="utf-8")
            db = root / "data.sqlite3"
            with sqlite_connection(db) as connection:
                connection.execute(
                    "CREATE TABLE conversations (key TEXT, value TEXT)")
                value = {
                    "conversation_id": "conv-times",
                    "history": [
                        _turn(3000, "a" * 40, model="db-out-of-order"),
                        _turn(1000, "b" * 40, model="db-out-of-order"),
                        _turn(2000, "c" * 40, model="db-out-of-order"),
                    ],
                }
                connection.execute(
                    "INSERT INTO conversations VALUES(?,?)",
                    ("/work/times", json.dumps(value)),
                )

            with self._isolated_env(home):
                sources = kiro.discover({"config": {"data_root": str(root)}})
                records = kiro._db_records(db)
                parsed = kiro.parse(sources[0])

            self.assertEqual((records[0]["created_at"],
                              records[0]["updated_at"]), (3000, 2000))
            self.assertEqual([event.model for event in parsed.events],
                             ["archive-wins"])


class KiroPlatformPathTest(unittest.TestCase, _KiroEnvMixin):
    def test_macos_cli_db_path(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home = root / "home"
            db = (home / "Library" / "Application Support" / "kiro-cli"
                  / "data.sqlite3")
            value = {
                "conversation_id": "conv-mac",
                "history": [_turn(1782720000000, "a" * 16, model="mac-model")],
            }
            _create_v2_db(db, [("conv-mac", "/work/mac", 1000, 1000, value)])

            with self._isolated_env(home), \
                    mock.patch.object(kiro.sys, "platform", "darwin"):
                self.assertEqual(kiro._cli_db(), db.resolve())
                sources = kiro.discover({})
                self.assertEqual(len(sources), 1)
                parsed = kiro.parse(sources[0])

            self.assertEqual([event.model for event in parsed.events],
                             ["mac-model"])

    def test_windows_cli_db_and_user_paths(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home = root / "home"
            home.mkdir()
            appdata = root / "AppData" / "Roaming"
            db = appdata / "kiro-cli" / "data.sqlite3"
            value = {
                "conversation_id": "conv-win",
                "history": [_turn(1782720000000, "a" * 16, model="win-model")],
            }
            _create_v2_db(db, [("conv-win", "/work/win", 1000, 1000, value)])

            with self._isolated_env(home, APPDATA=str(appdata)), \
                    mock.patch.object(kiro.sys, "platform", "win32"):
                self.assertEqual(kiro._cli_db(), db.resolve())
                self.assertEqual(
                    kiro._default_app_path(), appdata / "Kiro")
                parsed = kiro.parse(kiro.discover({})[0])
            self.assertEqual([event.model for event in parsed.events],
                             ["win-model"])

            # Windows User directory keeps credits discovery working.
            db.unlink()
            user_dir = appdata / "Kiro" / "User"
            user_dir.mkdir(parents=True)
            log_dir = (appdata / "Kiro" / "logs" / "20260824T120000"
                       / "window" / "ext" / "kiro.kiroAgent")
            log_dir.mkdir(parents=True)

            def line(at: str, current: float) -> str:
                return f"{at} [info] " + json.dumps({
                    "commandName": "GetUsageLimitsCommand",
                    "output": {"usageBreakdownList": [{
                        "resourceType": "CREDIT", "unit": "INVOCATIONS",
                        "currentUsage": current,
                        "nextDateReset": "2026-09-01T00:00:00Z",
                    }]},
                })

            (log_dir / "q-client.log").write_text("\n".join([
                line("2026-08-24 12:00:00.000", 10),
                line("2026-08-24 12:10:00.000", 17),
            ]) + "\n", encoding="utf-8")
            with self._isolated_env(home, APPDATA=str(appdata)), \
                    mock.patch.object(kiro.sys, "platform", "win32"):
                self.assertEqual(kiro._user_path(), user_dir.resolve())
                sources = kiro.discover({})
                self.assertEqual([item.context.get("kind") for item in sources],
                                 ["credits"])
                events = kiro.parse(sources[0]).events
            self.assertEqual([event.completion_tokens for event in events], [7])

    def test_xdg_config_home_user_and_logs(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home = root / "home"
            home.mkdir()
            xdg = root / "xdg"
            user_dir = xdg / "Kiro" / "User"
            user_dir.mkdir(parents=True)
            log_dir = (xdg / "Kiro" / "logs" / "20260824T120000"
                       / "window" / "ext" / "kiro.kiroAgent")
            log_dir.mkdir(parents=True)
            (log_dir / "q-client.log").write_text(
                "2026-08-24 12:00:00.000 [info] " + json.dumps({
                    "commandName": "GetUsageLimitsCommand",
                    "output": {"usageBreakdownList": [{
                        "resourceType": "CREDIT", "unit": "INVOCATIONS",
                        "currentUsage": 5,
                        "nextDateReset": "2026-09-01T00:00:00Z",
                    }]},
                }) + "\n"
                + "2026-08-24 12:05:00.000 [info] " + json.dumps({
                    "commandName": "GetUsageLimitsCommand",
                    "output": {"usageBreakdownList": [{
                        "resourceType": "CREDIT", "unit": "INVOCATIONS",
                        "currentUsage": 9,
                        "nextDateReset": "2026-09-01T00:00:00Z",
                    }]},
                }) + "\n",
                encoding="utf-8",
            )

            with self._isolated_env(home, XDG_CONFIG_HOME=str(xdg)), \
                    mock.patch.object(kiro.sys, "platform", "linux"):
                self.assertEqual(kiro._default_app_path(), xdg / "Kiro")
                self.assertEqual(kiro._user_path(), user_dir.resolve())
                sources = kiro.discover({})
                self.assertEqual(len(sources), 1)
                events = kiro.parse(sources[0]).events
            self.assertEqual([event.completion_tokens for event in events], [4])

    def test_kiro_base_path_derives_user_and_legacy_dev_data(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home = root / "home"
            home.mkdir()
            base = (root / "Kiro" / "User" / "globalStorage"
                    / "kiro.kiroagent")
            user_dir = root / "Kiro" / "User"
            dev_data = base / "dev_data"
            dev_data.mkdir(parents=True)
            db = dev_data / "devdata.sqlite"
            with sqlite_connection(db) as connection:
                connection.execute("""
                    CREATE TABLE tokens_generated (
                        id INTEGER PRIMARY KEY,
                        model TEXT,
                        tokens_prompt INTEGER,
                        tokens_generated INTEGER,
                        timestamp TEXT
                    )
                """)
                connection.execute(
                    "INSERT INTO tokens_generated VALUES(1,?,?,?,?)",
                    ("CLAUDE_SONNET_4_20250805_V1_0", 40, 8,
                     "2026-08-01T00:00:00Z"),
                )

            with self._isolated_env(root / "xdg-home", KIRO_BASE_PATH=str(base),
                                    VIBE_USAGE_KIRO_LEGACY_TOKENS="1"), \
                    mock.patch.object(kiro.sys, "platform", "linux"):
                self.assertEqual(kiro._user_path(), user_dir.resolve())
                self.assertEqual(kiro._base_path(), base.resolve())
                sources = kiro.discover({})
                self.assertEqual(len(sources), 1)
                self.assertEqual(sources[0].context.get("kind"),
                                 "legacy-tokens")
                parsed = kiro.parse(sources[0])

            self.assertEqual(len(parsed.events), 1)
            event = parsed.events[0]
            self.assertEqual(event.model, "claude-sonnet-4")
            self.assertEqual((event.prompt_tokens, event.completion_tokens),
                             (40, 8))

    def test_default_legacy_dev_data_under_platform_base(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home = root / "home"
            home.mkdir()
            xdg = root / "xdg"
            base = (xdg / "Kiro" / "User" / "globalStorage"
                    / "kiro.kiroagent")
            dev_data = base / "dev_data"
            dev_data.mkdir(parents=True)
            jsonl = dev_data / "tokens_generated.jsonl"
            jsonl.write_text("\n".join([
                json.dumps({"model": "agent", "promptTokens": 12,
                            "generatedTokens": 4}),
                json.dumps({"model": "GPT_5_CODEX_V2", "promptTokens": 8,
                            "generatedTokens": 2}),
            ]) + "\n", encoding="utf-8")

            with self._isolated_env(home, XDG_CONFIG_HOME=str(xdg),
                                    VIBE_USAGE_KIRO_LEGACY_TOKENS="1"), \
                    mock.patch.object(kiro.sys, "platform", "linux"):
                sources = kiro.discover({})
                self.assertEqual(len(sources), 1)
                self.assertEqual(sources[0].path, jsonl)
                parsed = kiro.parse(sources[0])

            self.assertEqual([event.model for event in parsed.events],
                             ["kiro-token-estimate", "gpt-5-codex"])
            self.assertEqual(
                [(event.prompt_tokens, event.completion_tokens)
                 for event in parsed.events],
                [(12, 4), (8, 2)])


class KiroLegacyModelTest(unittest.TestCase, _KiroEnvMixin):
    def test_legacy_model_names_are_normalized(self) -> None:
        cases = [
            ("CLAUDE_SONNET_4_20250805_V1_0", "claude-sonnet-4"),
            ("CLAUDE_SONNET_4_V2", "claude-sonnet-4"),
            ("gpt-5", "gpt-5"),
            ("Kiro_Model", "kiro-model"),
            ("agent", "kiro-token-estimate"),
            ("", "kiro-token-estimate"),
        ]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home = root / "home"
            home.mkdir()
            dev_data = root / "dev_data"
            dev_data.mkdir()
            jsonl = dev_data / "tokens_generated.jsonl"
            jsonl.write_text("\n".join(
                json.dumps({"model": raw, "promptTokens": 4 + index,
                            "generatedTokens": 1})
                for index, (raw, _) in enumerate(cases)
            ) + "\n", encoding="utf-8")

            with self._isolated_env(home, VIBE_USAGE_KIRO_LEGACY_TOKENS="1"):
                sources = kiro.discover({"config": {"data_root": str(root)}})
                parsed = kiro.parse(sources[0])

            self.assertEqual([event.model for event in parsed.events],
                             [expected for _, expected in cases])
            self.assertEqual([event.prompt_tokens for event in parsed.events],
                             [4 + index for index in range(len(cases))])


class KiroNativeOverheadTest(unittest.TestCase, _KiroEnvMixin):
    def test_cli_system_overhead_adds_to_cached_input_tokens(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home = root / "home"
            home.mkdir()
            cli_dir = root / "sessions" / "cli"
            cli_dir.mkdir(parents=True)
            (cli_dir / "sess.json").write_text(
                json.dumps({"cwd": "/work/native"}), encoding="utf-8")
            records = [
                {"kind": "Prompt", "data": {
                    "content": [{"kind": "text", "data": "a" * 40}],
                    "meta": {"timestamp": 1782720000},
                }},
                {"kind": "AssistantMessage", "data": {"content": [
                    {"kind": "thinking", "data": {
                        "text": "T" * 20, "signature": "S" * 400,
                        "modelId": "native-model",
                    }},
                    {"kind": "text", "data": "O" * 24},
                ]}},
                {"kind": "Prompt", "data": {
                    "content": [{"kind": "text", "data": "b" * 4}],
                    "meta": {"timestamp": 1782720000},
                }},
                {"kind": "AssistantMessage", "data": {"content": [
                    {"kind": "text", "data": "Z" * 8},
                ]}},
            ]
            (cli_dir / "sess.jsonl").write_text(
                "\n".join(json.dumps(record) for record in records) + "\n",
                encoding="utf-8")

            with self._isolated_env(
                    home, KIRO_CLI_SYSTEM_OVERHEAD_TOKENS="20000"):
                source = kiro.discover(
                    {"config": {"data_root": str(root)}})[0]
                parsed = kiro.parse(source)
            self.assertFalse(parsed.skipped, parsed.warnings)
            self.assertEqual(len(parsed.events), 2)
            first, second = parsed.events
            # First request: fresh input 10, no prior context, plus 20000 overhead.
            self.assertEqual(
                (first.model, first.prompt_tokens, first.completion_tokens,
                 first.cache_read_tokens, first.total_tokens),
                ("native-model", 20010, 11, 20000, 20021),
            )
            # cumulative = input 10 + output 6 + reasoning 5 + signature 100 = 121
            self.assertEqual(
                (second.prompt_tokens, second.completion_tokens,
                 second.cache_read_tokens, second.total_tokens),
                (20122, 2, 20121, 20124),
            )
            with self._isolated_env(
                    home, KIRO_CLI_SYSTEM_OVERHEAD_TOKENS="invalid"):
                self.assertEqual(kiro._cli_system_overhead_tokens(), 0)
            with self._isolated_env(
                    home, KIRO_CLI_SYSTEM_OVERHEAD_TOKENS="-5"):
                self.assertEqual(kiro._cli_system_overhead_tokens(), 0)


class KiroImportTestCase(AppDatabaseTestCase):
    def test_kiro_fixture_imports_rows_idempotently(self) -> None:
        from app.db.proxy_db import ProxyDatabase

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home = root / "home"
            home.mkdir()
            sessions = root / "sessions"
            sessions.mkdir()
            turns = [
                {
                    "user": {"text": "a" * 40},
                    "assistant": {"text": "x" * 16},
                    "request_metadata": {
                        "request_start_timestamp_ms": 1782720000000,
                        "model_id": "claude-sonnet-4.5",
                        "time_between_chunks": [1, 2, 3],
                    },
                },
                {
                    "user": {
                        "text": "b" * 8,
                        "images": [{
                            "source": {"Bytes": _base64_png(750, 750)},
                        }],
                    },
                    "assistant": {"text": "c" * 16},
                    "request_metadata": {
                        "request_start_timestamp_ms": 1782721800000,
                        "model_id": "claude-sonnet-4.5",
                        "time_between_chunks": [1],
                    },
                },
            ]
            (sessions / "conv-e2e.json").write_text(json.dumps(_archive(
                "conv-e2e", cwd="/work/e2e", updated_at=1782721800000,
                turns=turns,
            )), encoding="utf-8")

            with mock.patch.dict(os.environ, {
                "HOME": str(home),
                "XDG_CONFIG_HOME": "",
                "APPDATA": "",
                "KIRO_BASE_PATH": "",
                "KIRO_USER_PATH": "",
                "KIRO_SESSIONS_DIR": "",
                "KIRO_CLI_DB_PATH": "",
                "KIRO_CLI_SESSIONS_DIR": "",
                "VIBE_USAGE_KIRO_LEGACY_TOKENS": "",
                "KIRO_CLI_SYSTEM_OVERHEAD_TOKENS": "",
            }):
                database = ProxyDatabase(str(self.proxy_path))
                database.create_agent_software({
                    "name": "kiro-agent", "agent_kind": "kiro",
                    "config": {"data_root": str(root)},
                })
                self.assertEqual(import_once(database), 2)
                with sqlite_connection(self.proxy_path) as connection:
                    rows = [tuple(row) for row in connection.execute(
                        "SELECT model,prompt_tokens,completion_tokens,"
                        "cache_read_tokens,total_tokens,requested_at "
                        "FROM request_log WHERE event_id LIKE 'kiro:%' "
                        "ORDER BY requested_at"
                    )]
                self.assertEqual(rows, [
                    ("claude-sonnet-4.5", 10, 3, 0, 13,
                     "2026-06-29T08:00:00Z"),
                    ("claude-sonnet-4.5", 770, 1, 14, 771,
                     "2026-06-29T08:30:00Z"),
                ])

                # 二次导入幂等：不新增行、不改已有值。
                self.assertEqual(import_once(database), 0)
                with sqlite_connection(self.proxy_path) as connection:
                    count = connection.execute(
                        "SELECT count(*) FROM request_log "
                        "WHERE event_id LIKE 'kiro:%'").fetchone()[0]
                    again = [tuple(row) for row in connection.execute(
                        "SELECT model,prompt_tokens,completion_tokens,"
                        "cache_read_tokens,total_tokens,requested_at "
                        "FROM request_log WHERE event_id LIKE 'kiro:%' "
                        "ORDER BY requested_at"
                    )]
                self.assertEqual(count, 2)
                self.assertEqual(again, rows)


if __name__ == "__main__":
    unittest.main()
