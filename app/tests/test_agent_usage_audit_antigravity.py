"""U23 Antigravity 审计: T3/Orca 自动发现、ACP 根、可选表与 .pb fallback。"""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from app.services.agent_usage import common
from app.services.agent_usage.adapters import antigravity
from app.services.agent_usage.importer import import_once
from app.tests.support import AppDatabaseTestCase, sqlite_connection


# ── protobuf fixtures(与适配器解码的线上格式一致) ──

def _pb_varint(value: int) -> bytes:
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def _pb_varint_field(number: int, value: int) -> bytes:
    return _pb_varint((number << 3) | 0) + _pb_varint(value)


def _pb_bytes_field(number: int, payload: bytes) -> bytes:
    return _pb_varint((number << 3) | 2) + _pb_varint(len(payload)) + payload


def _pb_string_field(number: int, text: str) -> bytes:
    return _pb_bytes_field(number, text.encode("utf-8"))


def _usage_blob(*, model_id=None, input=None, total_output=None,
                cache_creation=None, cache_read=None, thinking=None,
                visible=None, message_id=None, response_id=None,
                provider_message_id=None) -> bytes:
    parts = b""
    for number, value in ((1, model_id), (2, input), (3, total_output),
                          (4, cache_creation), (5, cache_read), (9, thinking),
                          (10, visible)):
        if value is not None:
            parts += _pb_varint_field(number, value)
    for number, value in ((7, message_id), (11, response_id),
                          (12, provider_message_id)):
        if value is not None:
            parts += _pb_string_field(number, value)
    return parts


def _gen_blob(*, seconds=None, response_model=None, display_name=None,
              retries=(), **usage_fields) -> bytes:
    usage = _usage_blob(**usage_fields)
    chat = b""
    if usage:
        chat += _pb_bytes_field(4, usage)
    for retry in retries:
        chat += _pb_bytes_field(17, _pb_bytes_field(2, retry))
    if seconds is not None:
        chat += _pb_bytes_field(
            9, _pb_bytes_field(4, _pb_varint_field(1, seconds)))
    if response_model is not None:
        chat += _pb_string_field(19, response_model)
    if display_name is not None:
        chat += _pb_string_field(21, display_name)
    return _pb_bytes_field(1, chat)


def _step_blob(*, source=None, seconds=None, completion_seconds=None,
               usage=None, model_name=None, model_id=None, retries=()) -> bytes:
    parts = b""
    if seconds is not None:
        parts += _pb_bytes_field(1, _pb_varint_field(1, seconds))
    if source is not None:
        parts += _pb_varint_field(3, source)
    if completion_seconds is not None:
        parts += _pb_bytes_field(8, _pb_varint_field(1, completion_seconds))
    if usage is not None:
        parts += _pb_bytes_field(9, usage)
    for retry in retries:
        parts += _pb_bytes_field(28, _pb_bytes_field(2, retry))
    if model_name is not None or model_id is not None:
        info = b""
        if model_id is not None:
            info += _pb_varint_field(1, model_id)
        if model_name is not None:
            info += _pb_string_field(12, model_name)
        parts += _pb_bytes_field(24, info)
    return parts


def _workspace_blob(uri: str) -> bytes:
    return _pb_bytes_field(1, _pb_string_field(1, uri))


def _write_db(path: Path, *, gen_rows=(), step_rows=(),
              tables=("gen_metadata", "steps"), trajectory=None,
              padding=0) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite_connection(path) as connection:
        if "gen_metadata" in tables:
            connection.execute(
                "CREATE TABLE gen_metadata (idx INTEGER, data BLOB)")
            for idx, blob in gen_rows:
                connection.execute(
                    "INSERT INTO gen_metadata VALUES (?,?)", (idx, blob))
        if "steps" in tables:
            connection.execute("CREATE TABLE steps (idx INTEGER, metadata BLOB)")
            for idx, blob in step_rows:
                connection.execute(
                    "INSERT INTO steps VALUES (?,?)", (idx, blob))
        if trajectory is not None:
            connection.execute(
                "CREATE TABLE trajectory_metadata_blob (data BLOB)")
            connection.execute(
                "INSERT INTO trajectory_metadata_blob VALUES (?)",
                (trajectory,))
        if padding:
            connection.execute("CREATE TABLE padding (data BLOB)")
            connection.execute(
                "INSERT INTO padding VALUES (?)", (b"x" * padding,))
    return path


def _step_usage_db(path: Path, *, response_id="RESP_1", input_tokens=900,
                   model_name="Gemini 3.8 Flash (High)") -> Path:
    usage = _usage_blob(
        input=input_tokens, total_output=120, cache_creation=700,
        cache_read=300, thinking=80, visible=40, response_id=response_id)
    return _write_db(
        path,
        tables=("steps",),
        step_rows=[(2, _step_blob(
            source=2, seconds=1783508703, usage=usage,
            model_name=model_name))],
    )


def _gen_usage_db(path: Path, *, response_id="RESP_GEN", input_tokens=120,
                  display_name="Gemini 3.8 Flash", padding=0) -> Path:
    return _write_db(
        path,
        gen_rows=[(1, _gen_blob(
            input=input_tokens, total_output=10, response_id=response_id,
            seconds=1783508703, display_name=display_name))],
        step_rows=[(1, _step_blob(source=4, seconds=1783508701))],
        padding=padding,
    )


def _legacy_trajectory(input_tokens: int = 40) -> dict:
    return {
        "metadata": {"workspaces": [
            {"repository": {"computedName": "pb-project"}}]},
        "generatorMetadata": [{
            "chatModel": {
                "responseModel": "gemini-3-pro-high",
                "chatStartMetadata": {"createdAt": "2026-09-07T06:30:02Z"},
                "retryInfos": [{"usage": {
                    "responseId": "response-pb",
                    "inputTokens": input_tokens,
                    "outputTokens": 5,
                }}],
            },
        }],
    }


ENV_KEYS = (
    "HOME",
    "ORCA_CONFIG_DIR",
    "XDG_CONFIG_HOME",
    "APPDATA",
    "VIBE_USAGE_ANTIGRAVITY_DIRS",
    "VIBE_USAGE_ANTIGRAVITY_EXTRA_ROOTS",
    "ANTIGRAVITY_EXTRA_ROOTS",
)


class AntigravityAuditEnvTestCase(unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        self._temp = tempfile.TemporaryDirectory()
        self.root = Path(self._temp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self._env_patch = mock.patch.dict(os.environ, {
            "HOME": str(self.home),
            "ORCA_CONFIG_DIR": "",
            "XDG_CONFIG_HOME": "",
            "APPDATA": "",
            "VIBE_USAGE_ANTIGRAVITY_DIRS": "",
            "VIBE_USAGE_ANTIGRAVITY_EXTRA_ROOTS": "",
            "ANTIGRAVITY_EXTRA_ROOTS": "",
        })
        self._env_patch.start()

    def tearDown(self) -> None:
        self._env_patch.stop()
        self._temp.cleanup()
        super().tearDown()


class AntigravityDiscoveryAuditTest(AntigravityAuditEnvTestCase):
    def test_t3_store_is_auto_discovered_and_parsed_non_strict(self) -> None:
        conversations = (
            self.home / ".t3" / "userdata" / "providers" / "antigravity"
            / "profile-a" / "app-data" / "conversations")
        db = _step_usage_db(conversations / "cascade-t3.db")
        common.reset_sqlite_read_failures()

        items = antigravity.discover({})
        self.assertEqual([item.path for item in items], [db])
        self.assertFalse(items[0].context.get("strict"))
        parsed = antigravity.parse(items[0])

        self.assertFalse(parsed.skipped)
        self.assertEqual(len(parsed.events), 1)
        event = parsed.events[0]
        self.assertEqual(
            (event.model, event.prompt_tokens, event.completion_tokens,
             event.cache_read_tokens, event.total_tokens),
            ("Gemini 3.8 Flash (High)", 1900, 120, 300, 2020))
        self.assertEqual(common.sqlite_read_failure_count(), 0)

    def test_orca_store_is_auto_discovered_via_config_override(self) -> None:
        orca = self.root / "orca-config"
        conversations = orca / "agy-sessions" / "session-a" / "conversations"
        db = _gen_usage_db(conversations / "cascade-orca.db", input_tokens=777)
        empty = orca / "agy-sessions" / "session-empty" / "conversations"
        empty.mkdir(parents=True)
        (orca / "agy-sessions" / "not-a-session.txt").write_text(
            "x", encoding="utf-8")
        with mock.patch.dict(os.environ, {"ORCA_CONFIG_DIR": str(orca)}):
            items = antigravity.discover({})
            self.assertEqual([item.path for item in items], [db])
            parsed = antigravity.parse(items[0])
        self.assertFalse(parsed.skipped)
        self.assertEqual(len(parsed.events), 1)
        self.assertEqual(parsed.events[0].prompt_tokens, 777)

    def test_orca_config_dir_platform_conventions(self) -> None:
        home = Path("/home/u")
        self.assertEqual(
            antigravity._orca_config_dir(home, {}, "linux"),
            Path("/home/u/.config/orca"))
        self.assertEqual(
            antigravity._orca_config_dir(
                home, {"XDG_CONFIG_HOME": "/home/u/xdg"}, "linux"),
            Path("/home/u/xdg/orca"))
        self.assertEqual(
            antigravity._orca_config_dir(home, {}, "darwin"),
            Path("/home/u/Library/Application Support/orca"))
        self.assertEqual(
            antigravity._orca_config_dir(
                Path("/winhome"), {"APPDATA": "/win-appdata"}, "win32"),
            Path("/win-appdata/orca"))
        self.assertEqual(
            antigravity._orca_config_dir(
                home, {"ORCA_CONFIG_DIR": "/tmp/orca"}, "linux"),
            Path("/tmp/orca"))

    def test_fixture_override_disables_auto_t3_and_orca(self) -> None:
        _gen_usage_db(
            self.home / ".t3" / "userdata" / "providers" / "antigravity"
            / "profile" / "app" / "conversations" / "t3.db")
        orca = self.root / "orca"
        _gen_usage_db(
            orca / "agy-sessions" / "s" / "conversations" / "orca.db")
        fixture = self.root / "fixture"
        fixture_db = _gen_usage_db(fixture / "fixture.db")
        with mock.patch.dict(os.environ, {
                "ORCA_CONFIG_DIR": str(orca),
                "VIBE_USAGE_ANTIGRAVITY_DIRS": str(fixture)}):
            items = antigravity.discover({})
        self.assertEqual([item.path for item in items], [fixture_db])

    def test_cascade_id_dedup_prefers_larger_copy(self) -> None:
        official = (
            self.home / ".gemini" / "antigravity" / "conversations"
            / "shared.db")
        t3 = (
            self.home / ".t3" / "userdata" / "providers" / "antigravity"
            / "profile" / "app" / "conversations" / "shared.db")
        _gen_usage_db(official, input_tokens=10)
        _gen_usage_db(t3, input_tokens=20, padding=8192)
        self.assertGreater(t3.stat().st_size, official.stat().st_size)

        items = antigravity.discover({})
        self.assertEqual([item.path for item in items], [t3])
        parsed = antigravity.parse(items[0])
        self.assertEqual(parsed.events[0].prompt_tokens, 20)

    def test_cascade_id_dedup_tie_keeps_default_store(self) -> None:
        official = (
            self.home / ".gemini" / "antigravity" / "conversations"
            / "tie.db")
        t3 = (
            self.home / ".t3" / "userdata" / "providers" / "antigravity"
            / "profile" / "app" / "conversations" / "tie.db")
        _gen_usage_db(official, input_tokens=30, display_name="Tie Model")
        t3.parent.mkdir(parents=True)
        t3.write_bytes(official.read_bytes())
        self.assertEqual(t3.stat().st_size, official.stat().st_size)

        items = antigravity.discover({})
        self.assertEqual([item.path for item in items], [official])
        parsed = antigravity.parse(items[0])
        self.assertEqual(parsed.events[0].prompt_tokens, 30)

    def test_extra_root_shapes_are_resolved_strict(self) -> None:
        legacy_root = self.root / "legacy-root"
        legacy_db = _gen_usage_db(
            legacy_root / ".gemini" / "antigravity" / "conversations"
            / "legacy.db")
        direct_root = self.root / "direct" / "conversations"
        direct_db = _gen_usage_db(direct_root / "direct.db")
        nested_root = self.root / "nested-root"
        nested_db = _gen_usage_db(
            nested_root / "conversations" / "nested.db")
        acp_root = self.root / "acp-root"
        acp_db = _gen_usage_db(
            acp_root / "hash-one" / "conversations" / "acp.db")
        empty_conv = acp_root / "hash-empty" / "conversations"
        empty_conv.mkdir(parents=True)
        (empty_conv / "db.sqlite").write_bytes(b"")
        (acp_root / "notes.txt").write_text("not a dir", encoding="utf-8")

        software = {"config": {"extra_roots": {"antigravity": [
            str(legacy_root), str(direct_root), str(nested_root),
            str(acp_root),
        ]}}}
        items = antigravity.discover(software)
        self.assertEqual(
            {item.path for item in items},
            {legacy_db, direct_db, nested_db, acp_db})
        self.assertTrue(all(item.context.get("strict") for item in items))
        self.assertEqual(
            sum(len(antigravity.parse(item).events) for item in items), 4)

    def test_missing_extra_root_returns_skip_warning_source(self) -> None:
        missing = self.root / "missing-root"
        software = {"config": {
            "extra_roots": {"antigravity": [str(missing)]}}}
        items = antigravity.discover(software)
        self.assertEqual(len(items), 1)
        parsed = antigravity.parse(items[0])
        self.assertTrue(parsed.skipped)
        self.assertEqual(parsed.events, ())
        self.assertIn("额外根目录不可用", parsed.warnings[0])

    def test_unreadable_extra_root_skips_with_warning(self) -> None:
        locked = self.root / "locked-root"
        _gen_usage_db(
            locked / ".gemini" / "antigravity" / "conversations" / "x.db")
        os.chmod(locked, 0)
        try:
            items = antigravity.discover({"config": {
                "extra_roots": {"antigravity": [str(locked)]}}})
            parsed = antigravity.parse(items[0])
        finally:
            os.chmod(locked, 0o700)
        self.assertTrue(parsed.skipped)
        self.assertIn("额外根目录读取失败", parsed.warnings[0])

    def test_non_strict_missing_optional_tables_are_consistent(self) -> None:
        fixture = self.root / "fixture"
        steps_only = _step_usage_db(fixture / "steps-only.db")
        gen_only = _gen_usage_db(fixture / "gen-only.db")
        no_usage_tables = _write_db(
            fixture / "empty.db", tables=(), trajectory=None)
        with mock.patch.dict(os.environ, {
                "VIBE_USAGE_ANTIGRAVITY_DIRS": str(fixture)}):
            items = antigravity.discover({})
            by_path = {item.path: item for item in items}
            self.assertEqual(
                set(by_path),
                {steps_only, gen_only, no_usage_tables})

            common.reset_sqlite_read_failures()
            parsed_steps = antigravity.parse(by_path[steps_only])
            self.assertEqual(common.sqlite_read_failure_count(), 0)
            parsed_gen = antigravity.parse(by_path[gen_only])
            self.assertEqual(common.sqlite_read_failure_count(), 0)
            parsed_empty = antigravity.parse(by_path[no_usage_tables])
            self.assertEqual(common.sqlite_read_failure_count(), 0)

        self.assertFalse(parsed_steps.skipped)
        self.assertEqual(len(parsed_steps.events), 1)
        self.assertFalse(parsed_gen.skipped)
        self.assertEqual(len(parsed_gen.events), 1)
        self.assertFalse(parsed_empty.skipped)
        self.assertEqual(parsed_empty.events, ())

    def test_strict_extra_root_validates_tables_but_allows_missing_trajectory(self) -> None:
        missing_gen = self.root / "missing-gen"
        _step_usage_db(missing_gen / "conversations" / "steps.db")
        missing_steps = self.root / "missing-steps"
        _write_db(
            missing_steps / "conversations" / "gen.db",
            gen_rows=[(1, _gen_blob(
                input=12, total_output=3, response_id="RESP_T",
                seconds=1783508703, display_name="Strict Gen"))],
            tables=("gen_metadata",))
        missing_trajectory = self.root / "missing-trajectory"
        ok_db = _gen_usage_db(
            missing_trajectory / "conversations" / "ok.db",
            response_id="RESP_OK")

        software = {"config": {"extra_roots": {"antigravity": [
            str(missing_gen), str(missing_steps), str(missing_trajectory),
        ]}}}
        items = antigravity.discover(software)
        by_name = {item.path.parent.parent.name: item for item in items}
        self.assertTrue(by_name["missing-gen"].context.get("strict"))
        self.assertTrue(by_name["missing-steps"].context.get("strict"))

        parsed_gen_missing = antigravity.parse(by_name["missing-gen"])
        self.assertTrue(parsed_gen_missing.skipped)
        self.assertEqual(parsed_gen_missing.events, ())
        parsed_steps_missing = antigravity.parse(by_name["missing-steps"])
        self.assertTrue(parsed_steps_missing.skipped)
        self.assertEqual(parsed_steps_missing.events, ())

        parsed_ok = antigravity.parse(by_name["missing-trajectory"])
        self.assertFalse(parsed_ok.skipped)
        self.assertEqual(len(parsed_ok.events), 1)
        self.assertEqual(parsed_ok.events[0].prompt_tokens, 120)
        self.assertIn(ok_db, {item.path for item in items})

    def test_pb_fallback_runs_when_db_has_no_usage(self) -> None:
        conversations = self.root / "pb-fixture"
        db = _write_db(
            conversations / "legacy-cascade.db",
            gen_rows=[(1, _gen_blob(
                seconds=1783508700, response_model="gemini-default"))],
            step_rows=[])
        pb = conversations / "legacy-cascade.pb"
        pb.write_bytes(b"opaque legacy fixture")
        calls = []

        def trajectory(stem):
            calls.append(stem)
            return _legacy_trajectory(40)

        with mock.patch.dict(os.environ, {
                "VIBE_USAGE_ANTIGRAVITY_DIRS": str(conversations)}), \
                mock.patch.object(antigravity, "_legacy_trajectory",
                                  side_effect=trajectory):
            items = antigravity.discover({})
            pb_items = [item for item in items if item.path == pb]
            self.assertEqual(len(pb_items), 1)
            parsed_pb = antigravity.parse(pb_items[0])
            parsed_db = antigravity.parse(
                next(item for item in items if item.path == db))

        self.assertEqual(calls, ["legacy-cascade"])
        self.assertFalse(parsed_pb.skipped)
        self.assertEqual(len(parsed_pb.events), 1)
        event = parsed_pb.events[0]
        self.assertEqual(
            (event.model, event.project, event.prompt_tokens,
             event.completion_tokens, event.session_id),
            ("gemini-3-pro", "pb-project", 40, 5, "legacy-cascade"))
        self.assertEqual(parsed_db.events, ())

    def test_pb_suppressed_only_when_db_produces_usage(self) -> None:
        conversations = self.root / "pb-suppressed"
        db = _gen_usage_db(
            conversations / "cascade.db", response_id="RESP_REAL",
            input_tokens=55)
        pb = conversations / "cascade.pb"
        pb.write_bytes(b"opaque legacy fixture")
        calls = []
        with mock.patch.dict(os.environ, {
                "VIBE_USAGE_ANTIGRAVITY_DIRS": str(conversations)}), \
                mock.patch.object(
                    antigravity, "_legacy_trajectory",
                    side_effect=lambda stem: calls.append(stem) or
                    _legacy_trajectory()):
            items = antigravity.discover({})
            self.assertEqual([item.path for item in items], [db])
            parsed = [antigravity.parse(item) for item in items]
        self.assertEqual(calls, [])
        self.assertEqual(sum(len(batch.events) for batch in parsed), 1)
        self.assertEqual(parsed[0].events[0].prompt_tokens, 55)

    def test_pb_suppressed_by_db_usage_in_t3_store(self) -> None:
        official = self.home / ".gemini" / "antigravity" / "conversations"
        pb = official / "cross-dir.pb"
        official.mkdir(parents=True)
        pb.write_bytes(b"opaque legacy fixture")
        t3_dir = (
            self.home / ".t3" / "userdata" / "providers" / "antigravity"
            / "profile" / "app" / "conversations")
        db = _gen_usage_db(t3_dir / "cross-dir.db", input_tokens=66)

        with mock.patch.object(
                antigravity, "_legacy_trajectory",
                side_effect=AssertionError("legacy path must not run")):
            items = antigravity.discover({})
            paths = {item.path for item in items}
            self.assertEqual(paths, {db})
            parsed = antigravity.parse(items[0])
        self.assertEqual(parsed.events[0].prompt_tokens, 66)


class AntigravityImportAuditTest(AppDatabaseTestCase):
    def test_t3_steps_only_import_is_idempotent(self) -> None:
        from app.db.proxy_db import ProxyDatabase

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home = root / "home"
            home.mkdir()
            t3 = (
                home / ".t3" / "userdata" / "providers" / "antigravity"
                / "profile" / "app" / "conversations")
            db_path = _step_usage_db(t3 / "cascade-import.db")
            env = {
                "HOME": str(home),
                "ORCA_CONFIG_DIR": "",
                "XDG_CONFIG_HOME": "",
                "APPDATA": "",
                "VIBE_USAGE_ANTIGRAVITY_DIRS": "",
                "VIBE_USAGE_ANTIGRAVITY_EXTRA_ROOTS": "",
                "ANTIGRAVITY_EXTRA_ROOTS": "",
            }
            database = ProxyDatabase(str(self.proxy_path))
            software_id = database.create_agent_software({
                "name": "antigravity-u23",
                "agent_kind": "antigravity",
                "config": {},
            })
            common.reset_sqlite_read_failures()
            with mock.patch.dict(os.environ, env):
                inserted = import_once(database)
                self.assertEqual(inserted, 1)
                self.assertEqual(common.sqlite_read_failure_count(), 0)

                with sqlite_connection(self.proxy_path) as connection:
                    rows = connection.execute(
                        "SELECT model,prompt_tokens,completion_tokens,"
                        "cache_read_tokens,total_tokens,requested_at,"
                        "agent_software_id FROM request_log "
                        "WHERE agent_software_id=? ORDER BY id",
                        (software_id,)).fetchall()
                    runtime = connection.execute(
                        "SELECT last_error FROM agent_software_runtime "
                        "WHERE software_id=?", (software_id,)).fetchone()
                self.assertEqual(len(rows), 1)
                self.assertEqual(tuple(rows[0]), (
                    "Gemini 3.8 Flash (High)", 1900, 120, 300, 2020,
                    "2026-07-08T11:05:03Z", software_id))
                self.assertIsNone(runtime[0])

                self.assertEqual(import_once(database), 0)
                with sqlite_connection(self.proxy_path) as connection:
                    count = connection.execute(
                        "SELECT count(*) FROM request_log "
                        "WHERE agent_software_id=?",
                        (software_id,)).fetchone()[0]
            self.assertEqual(count, 1)
            self.assertTrue(db_path.is_file())


if __name__ == "__main__":
    unittest.main()
