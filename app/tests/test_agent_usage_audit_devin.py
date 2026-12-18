"""U26 Devin audit regression tests: platforms, roots, Orca, error isolation."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

from app.services.agent_usage import common
from app.services.agent_usage.adapters import devin
from app.services.agent_usage.importer import import_once
from app.services.agent_usage.ir import UsageSource
from app.tests.support import AppDatabaseTestCase, sqlite_connection

SCHEMA = """
CREATE TABLE sessions (
    id TEXT PRIMARY KEY,
    working_directory TEXT NOT NULL,
    model TEXT NOT NULL
);
CREATE TABLE message_nodes (
    row_id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    node_id INTEGER NOT NULL,
    chat_message TEXT NOT NULL,
    created_at INTEGER NOT NULL
);
"""


def _create_devin_db(
    path: Path,
    *,
    sessions=(("s1", "/work/project", "swe-2-high"),),
    messages=None,
) -> Path:
    if messages is None:
        messages = tuple(
            {"session_id": session_id, "node_id": 1}
            for session_id, _, _ in sessions
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite_connection(path) as conn:
        conn.executescript(SCHEMA)
        for session_id, working_dir, model in sessions:
            conn.execute(
                "INSERT INTO sessions VALUES (?,?,?)",
                (session_id, working_dir, model),
            )
        for row in messages:
            session_id = row.get("session_id", "s1")
            node_id = row.get("node_id", 1)
            role = row.get("role", "assistant")
            message_id = row.get("message_id", f"m-{session_id}-{node_id}")
            chat = {
                "message_id": message_id,
                "role": role,
                "metadata": {
                    "created_at": row.get("iso", "2026-09-18T10:00:00Z"),
                    "generation_model": row.get("model", "claude-3-7-sonnet"),
                    "metrics": {
                        "input_tokens": row.get("input_tokens", 100),
                        "output_tokens": row.get("output_tokens", 20),
                        "cache_read_tokens": row.get("cache_read_tokens", 0),
                        "cache_creation_tokens": row.get("cache_creation_tokens", 0),
                    },
                },
            }
            conn.execute(
                "INSERT INTO message_nodes (session_id, node_id, chat_message, created_at) "
                "VALUES (?,?,?,?)",
                (session_id, node_id, json.dumps(chat),
                 row.get("node_created", 1789525600)),
            )
    return path


@contextmanager
def _isolated_env(root: Path, **overrides: str):
    values = {
        "HOME": str(root / "home"),
        "XDG_DATA_HOME": str(root / "xdg-data"),
        "XDG_CONFIG_HOME": str(root / "xdg-config"),
        "APPDATA": str(root / "appdata"),
        "ORCA_CONFIG_DIR": str(root / "orca"),
        "CHISEL_SESSION_DB": "",
        "VIBE_USAGE_DEVIN_DB": "",
        "VIBE_USAGE_DEVIN_EXTRA_ROOTS": "",
        "DEVIN_EXTRA_ROOTS": "",
    }
    values.update(overrides)
    with mock.patch.dict(os.environ, values, clear=False), \
            mock.patch.object(devin.sys, "platform", "linux"):
        yield


class DevinPathResolutionTest(unittest.TestCase):
    def test_linux_and_macos_default_paths_and_override(self) -> None:
        home = Path("/home/u")
        expected = home / ".local" / "share" / "devin" / "cli" / "sessions.db"
        self.assertEqual(
            devin.resolve_devin_db_path(None, env={}, home=home, platform="linux"),
            expected,
        )
        self.assertEqual(
            devin.resolve_devin_db_path(None, env={}, home=home, platform="darwin"),
            expected,
        )
        xdg = Path("/tmp/xdg")
        xdg_expected = xdg / "devin" / "cli" / "sessions.db"
        for platform in ("linux", "darwin"):
            self.assertEqual(
                devin.resolve_devin_db_path(
                    None,
                    env={"XDG_DATA_HOME": str(xdg), "APPDATA": "/ignored"},
                    home=home,
                    platform=platform,
                ),
                xdg_expected,
            )
        self.assertEqual(
            devin.resolve_devin_db_path(
                None,
                env={"VIBE_USAGE_DEVIN_DB": "/tmp/one.db: /tmp/two.db",
                     "XDG_DATA_HOME": str(xdg)},
                home=home,
                platform="linux",
            ),
            Path("/tmp/one.db"),
        )

    def test_windows_default_path_uses_appdata_not_xdg(self) -> None:
        home = Path("/fake/home")
        self.assertEqual(
            devin.resolve_devin_db_path(
                None,
                env={},
                home=home,
                platform="win32",
            ),
            home / "AppData" / "Roaming" / "Devin" / "cli" / "sessions.db",
        )
        roaming = Path("/fake/roaming")
        self.assertEqual(
            devin.resolve_devin_db_path(
                None,
                env={"APPDATA": str(roaming), "XDG_DATA_HOME": "/fake/xdg"},
                home=home,
                platform="win32",
            ),
            roaming / "Devin" / "cli" / "sessions.db",
        )
        self.assertEqual(
            devin.resolve_devin_db_path(
                None,
                env={"VIBE_USAGE_DEVIN_DB": "/tmp/devin.db", "APPDATA": str(roaming)},
                home=home,
                platform="win32",
            ),
            Path("/tmp/devin.db"),
        )

    def test_windows_discover_reads_appdata_store(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            appdata = root / "roaming"
            db = _create_devin_db(appdata / "Devin" / "cli" / "sessions.db")
            with _isolated_env(root, APPDATA=str(appdata)), \
                    mock.patch.object(devin.sys, "platform", "win32"):
                items = devin.discover({})
                parsed = devin.parse(items[0])
        self.assertEqual([item.path for item in items], [db])
        self.assertEqual(len(parsed.events), 1)

    def test_macos_discover_uses_xdg_data_home(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            xdg_data = root / "xdg"
            db = _create_devin_db(xdg_data / "devin" / "cli" / "sessions.db")
            decoy_appdata = root / "roaming"
            _create_devin_db(decoy_appdata / "Devin" / "cli" / "sessions.db",
                             sessions=(("decoy", "/work/decoy", "m"),))
            with _isolated_env(
                    root, XDG_DATA_HOME=str(xdg_data),
                    APPDATA=str(decoy_appdata)), \
                    mock.patch.object(devin.sys, "platform", "darwin"):
                items = devin.discover({})
        self.assertEqual([item.path for item in items], [db])

    def test_vibe_override_splits_multiple_paths_and_disables_orca(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = _create_devin_db(root / "first.db")
            second = _create_devin_db(root / "second.db")
            orca = root / "orca"
            _create_devin_db(
                orca / "managed-data-accounts" / "devin" / "acct-1"
                / "data" / "devin" / "cli" / "sessions.db")
            pointer = _create_devin_db(root / "pointer.db")
            env = {
                "VIBE_USAGE_DEVIN_DB": ":".join([str(first), str(second)]),
                "ORCA_CONFIG_DIR": str(orca),
                "CHISEL_SESSION_DB": str(pointer),
                "XDG_DATA_HOME": str(root / "xdg"),
                "XDG_CONFIG_HOME": str(root / "xdg-config"),
                "HOME": str(root / "home"),
                "VIBE_USAGE_DEVIN_EXTRA_ROOTS": "",
                "DEVIN_EXTRA_ROOTS": "",
            }
            with mock.patch.dict(os.environ, env):
                paths = devin.resolve_devin_db_paths({}, env=env)
            self.assertEqual(paths, [first, second])
            self.assertEqual(devin.orca_devin_db_paths(env), [])
            with mock.patch.dict(os.environ, {
                    **{key: "" for key in (
                        "VIBE_USAGE_DEVIN_EXTRA_ROOTS", "DEVIN_EXTRA_ROOTS")},
                    **env}):
                items = devin.discover({})
            stores = items[0].context["stores"]
            self.assertEqual([store["path"] for store in stores], [first, second])
            self.assertTrue(all(store["owned"] for store in stores))


class DevinRootResolutionTest(unittest.TestCase):
    def test_configured_root_shapes_and_one_level_container(self) -> None:
        relative_shapes = (
            ("sessions.db", "root-sessions"),
            ("cli/sessions.db", "root-cli"),
            ("devin/cli/sessions.db", "root-devin"),
            ("data/devin/cli/sessions.db", "root-data-devin"),
        )
        for relative, label in relative_shapes:
            with self.subTest(shape=label), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                db = _create_devin_db(root / relative)
                self.assertEqual(devin.devin_db_paths(root), [db])
                self.assertEqual(devin.devin_db_paths(db), [db])
                with _isolated_env(root, ORCA_CONFIG_DIR=str(root / "no-orca")):
                    items = devin.discover({"config": {"data_root": str(root)}})
                    parsed = devin.parse(items[0])
                self.assertEqual([item.path for item in items], [db])
                self.assertEqual(len(parsed.events), 1)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            container = root / "container"
            first = _create_devin_db(
                container / "acct-1" / "cli" / "sessions.db",
                sessions=(("s1", "/work/one", "model-one"),),
                messages=({"session_id": "s1", "node_id": 1,
                           "model": "model-one"},))
            second = _create_devin_db(
                container / "acct-2" / "data" / "devin" / "cli" / "sessions.db",
                sessions=(("s2", "/work/two", "model-two"),),
                messages=({"session_id": "s2", "node_id": 1,
                           "model": "model-two"},))
            # Deeper than the one inspected child level is not followed.
            _create_devin_db(
                container / "acct-3" / "nested" / "cli" / "sessions.db")
            self.assertEqual(devin.devin_db_paths(container), [first, second])
            with _isolated_env(root, ORCA_CONFIG_DIR=str(root / "no-orca")):
                items = devin.discover({"config": {"data_root": str(container)}})
                parsed = devin.parse(items[0])
            self.assertEqual([item.path for item in items], [first])
            self.assertEqual(len(parsed.events), 2)

    def test_configured_extra_root_is_owned_and_aggregated(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            default_db = _create_devin_db(
                root / "xdg" / "devin" / "cli" / "sessions.db",
                sessions=(("default-s", "/work/default", "m-default"),),
                messages=({"session_id": "default-s", "node_id": 1},))
            extra_root = root / "extra"
            extra_db = _create_devin_db(
                extra_root / "data" / "devin" / "cli" / "sessions.db",
                sessions=(("extra-s", "/work/extra", "m-extra"),),
                messages=({"session_id": "extra-s", "node_id": 1},))
            with _isolated_env(root, XDG_DATA_HOME=str(root / "xdg")):
                items = devin.discover(
                    {"config": {"extra_roots": [str(extra_root)]}})
                parsed = devin.parse(items[0])
            stores = items[0].context["stores"]
            self.assertEqual(
                [(store["path"], store["owned"]) for store in stores],
                [(default_db, True), (extra_db, True)],
            )
            self.assertEqual(len(parsed.events), 2)

    def test_invalid_configured_roots_skip_with_warning(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            empty = root / "empty"
            empty.mkdir()
            missing = root / "missing"
            for software, bad_path in (
                ({"config": {"extra_roots": [str(missing)]}}, missing),
                ({"config": {"extra_roots": [str(empty)]}}, empty),
                ({"config": {"data_root": str(missing)}}, missing),
                ({"config": {"data_root": str(empty)}}, empty),
            ):
                with self.subTest(bad=str(bad_path), software=software), \
                        _isolated_env(root, ORCA_CONFIG_DIR=str(root / "no-orca")):
                    items = devin.discover(software)
                    self.assertEqual(len(items), 1)
                    self.assertTrue(items[0].context.get("discovery_warnings"))
                    parsed = devin.parse(items[0])
                self.assertTrue(parsed.skipped)
                self.assertEqual(parsed.events, ())
                self.assertTrue(parsed.warnings)
                self.assertIn(str(bad_path), parsed.warnings[0])


class DevinOrcaDiscoveryTest(unittest.TestCase):
    def test_orca_managed_accounts_and_chisel_pointers(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            orca = root / "orca"
            managed = orca / "managed-data-accounts" / "devin"
            paths = []
            for account, relative in (
                ("acct-1", ("data", "devin", "cli", "sessions.db")),
                ("acct-2", ("devin", "cli", "sessions.db")),
                ("acct-3", ("cli", "sessions.db")),
                ("acct-4", ("sessions.db",)),
            ):
                paths.append(_create_devin_db(
                    managed.joinpath(account, *relative),
                    sessions=((account, f"/work/{account}", "m"),),
                    messages=({"session_id": account, "node_id": 1},),
                ))
            pointer = _create_devin_db(
                root / "pointer.db",
                sessions=(("pointer", "/work/pointer", "m"),),
                messages=({"session_id": "pointer", "node_id": 1},),
            )
            env = {
                "ORCA_CONFIG_DIR": str(orca),
                "CHISEL_SESSION_DB": ":".join(
                    [str(pointer), str(root / "missing.db")]),
            }
            found = devin.orca_devin_db_paths(env=env, home=root / "home",
                                              platform="linux")
            self.assertEqual(found, sorted([*paths, pointer], key=str))

            with _isolated_env(
                    root, ORCA_CONFIG_DIR=str(orca),
                    CHISEL_SESSION_DB=env["CHISEL_SESSION_DB"],
                    XDG_DATA_HOME=str(root / "no-default")):
                items = devin.discover({})
                parsed = devin.parse(items[0])
            stores = items[0].context["stores"]
            self.assertEqual({store["path"] for store in stores},
                             set(found))
            self.assertTrue(all(not store["owned"] for store in stores))
            self.assertEqual(len(parsed.events), 5)
            self.assertFalse(parsed.skipped)

    def test_orca_platform_userdata_directories(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home = root / "home"
            linux_db = _create_devin_db(
                home / ".config" / "orca" / "managed-data-accounts" / "devin"
                / "a" / "cli" / "sessions.db")
            self.assertEqual(
                devin.orca_devin_db_paths({}, home, "linux"), [linux_db])

            mac_home = root / "mac-home"
            mac_db = _create_devin_db(
                mac_home / "Library" / "Application Support" / "orca"
                / "managed-data-accounts" / "devin"
                / "a" / "sessions.db")
            self.assertEqual(
                devin.orca_devin_db_paths({}, mac_home, "darwin"), [mac_db])

            win_home = root / "win-home"
            appdata = root / "roaming"
            win_db = _create_devin_db(
                appdata / "orca" / "managed-data-accounts" / "devin"
                / "a" / "devin" / "cli" / "sessions.db")
            self.assertEqual(
                devin.orca_devin_db_paths(
                    {"APPDATA": str(appdata)}, win_home, "win32"),
                [win_db],
            )


class DevinErrorIsolationTest(unittest.TestCase):
    def setUp(self) -> None:
        common.reset_sqlite_read_failures()

    def tearDown(self) -> None:
        common.reset_sqlite_read_failures()

    def test_owned_broken_store_skips_but_keeps_healthy_rows(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            broken = root / "broken.db"
            broken.write_text("not sqlite", encoding="utf-8")
            healthy = _create_devin_db(
                root / "healthy.db",
                sessions=(("healthy-s", "/work/healthy", "m-healthy"),),
                messages=({"session_id": "healthy-s", "node_id": 1,
                           "input_tokens": 7, "output_tokens": 3},),
            )
            env = {
                "VIBE_USAGE_DEVIN_DB": ":".join(
                    [str(broken), str(healthy)]),
                "HOME": str(root / "home"),
                "XDG_DATA_HOME": str(root / "xdg"),
                "XDG_CONFIG_HOME": str(root / "xdg-config"),
                "APPDATA": str(root / "appdata"),
                "ORCA_CONFIG_DIR": str(root / "orca"),
                "CHISEL_SESSION_DB": "",
                "VIBE_USAGE_DEVIN_EXTRA_ROOTS": "",
                "DEVIN_EXTRA_ROOTS": "",
            }
            with mock.patch.dict(os.environ, env), \
                    mock.patch.object(devin.sys, "platform", "linux"):
                items = devin.discover({})
                parsed = devin.parse(items[0])
            self.assertTrue(parsed.skipped)
            self.assertEqual(len(parsed.events), 1)
            self.assertEqual(parsed.events[0].prompt_tokens, 7)
            self.assertTrue(any(str(broken) in warning
                                for warning in parsed.warnings))

    def test_orca_broken_store_only_warns_when_other_store_healthy(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            orca = root / "orca"
            managed = orca / "managed-data-accounts" / "devin"
            broken = managed / "acct-0" / "cli" / "sessions.db"
            broken.parent.mkdir(parents=True)
            broken.write_text("not sqlite", encoding="utf-8")
            healthy = _create_devin_db(
                managed / "acct-1" / "sessions.db",
                sessions=(("orca-s", "/work/orca", "m-orca"),),
                messages=({"session_id": "orca-s", "node_id": 1,
                           "input_tokens": 11, "output_tokens": 4},),
            )
            with _isolated_env(
                    root, ORCA_CONFIG_DIR=str(orca),
                    XDG_DATA_HOME=str(root / "no-default")):
                items = devin.discover({})
                parsed = devin.parse(items[0])
            self.assertFalse(parsed.skipped)
            self.assertEqual(len(parsed.events), 1)
            self.assertEqual(parsed.events[0].prompt_tokens, 11)
            self.assertTrue(any(str(broken) in warning
                                for warning in parsed.warnings))

            # When every discovered store is unreadable, skip instead of
            # reporting an empty success.
            only_broken = root / "only-broken"
            broken_only = (
                only_broken / "managed-data-accounts" / "devin"
                / "acct-0" / "cli" / "sessions.db")
            broken_only.parent.mkdir(parents=True)
            broken_only.write_text("not sqlite", encoding="utf-8")
            with _isolated_env(
                    root, ORCA_CONFIG_DIR=str(only_broken),
                    XDG_DATA_HOME=str(root / "no-default")):
                items = devin.discover({})
                parsed = devin.parse(items[0])
            self.assertTrue(parsed.skipped)
            self.assertEqual(parsed.events, ())
            self.assertTrue(parsed.warnings)

    def test_owned_bad_schema_fails_while_orca_healthy_rows_survive(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            default_db = root / "xdg" / "devin" / "cli" / "sessions.db"
            default_db.parent.mkdir(parents=True)
            with sqlite_connection(default_db) as conn:
                conn.execute("CREATE TABLE foo (x INTEGER)")
            orca = root / "orca"
            healthy = _create_devin_db(
                orca / "managed-data-accounts" / "devin" / "acct-1"
                / "cli" / "sessions.db",
                sessions=(("orca-s", "/work/orca", "m-orca"),),
                messages=({"session_id": "orca-s", "node_id": 1,
                           "input_tokens": 13, "output_tokens": 2},),
            )
            with _isolated_env(
                    root, XDG_DATA_HOME=str(root / "xdg"),
                    ORCA_CONFIG_DIR=str(orca)):
                items = devin.discover({})
                parsed = devin.parse(items[0])
            stores = items[0].context["stores"]
            self.assertEqual(
                [(store["path"], store["owned"]) for store in stores],
                [(default_db, True), (healthy, False)],
            )
            self.assertTrue(parsed.skipped)
            self.assertEqual(len(parsed.events), 1)
            self.assertEqual(parsed.events[0].prompt_tokens, 13)
            self.assertTrue(any(str(default_db) in warning
                                for warning in parsed.warnings))

    def test_no_stores_is_empty_success(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with _isolated_env(root):
                items = devin.discover({})
            self.assertEqual(items, [])
            parsed = devin.parse(UsageSource(path=root / "missing.db"))
            self.assertFalse(parsed.skipped)
            self.assertEqual(parsed.events, ())
            self.assertEqual(parsed.warnings, ())

    def test_parse_merges_stores_dedupes_and_preserves_tokens(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            orca = root / "orca"
            managed = orca / "managed-data-accounts" / "devin"
            message = {
                "session_id": "s1", "node_id": 2, "message_id": "msg-1",
                "iso": "2026-09-18T10:00:00Z", "model": "claude-3-7-sonnet",
                "input_tokens": 120, "output_tokens": 35,
                "cache_read_tokens": 40, "cache_creation_tokens": 10,
            }
            default_db = _create_devin_db(
                root / "xdg" / "devin" / "cli" / "sessions.db",
                sessions=(("s1", "/work/devin-project", "swe-2-high"),),
                messages=(
                    {"session_id": "s1", "node_id": 1, "role": "user",
                     "message_id": "msg-0"},
                    message,
                ),
            )
            # A managed copy of s1 duplicates msg-1; s2 is unique to Orca.
            orca_db = _create_devin_db(
                managed / "acct-1" / "data" / "devin" / "cli" / "sessions.db",
                sessions=(
                    ("s1", "/work/devin-project", "swe-2-high"),
                    ("s2", "/work/orca-project", "swe-2-high"),
                ),
                messages=(
                    message,
                    {"session_id": "s2", "node_id": 1,
                     "message_id": "msg-orca", "model": "",
                     "iso": "2026-09-18T11:00:00Z",
                     "input_tokens": 100, "output_tokens": 200},
                ),
            )
            with _isolated_env(
                    root, XDG_DATA_HOME=str(root / "xdg"),
                    ORCA_CONFIG_DIR=str(orca)):
                items = devin.discover({})
                parsed = devin.parse(items[0])
            self.assertEqual(
                [(store["path"], store["owned"])
                 for store in items[0].context["stores"]],
                [(default_db, True), (orca_db, False)],
            )
            self.assertFalse(parsed.skipped)
            self.assertEqual(len(parsed.events), 2)
            first = parsed.events[0]
            self.assertEqual(
                (first.model, first.prompt_tokens, first.completion_tokens,
                 first.cache_read_tokens, first.total_tokens, first.project),
                ("claude-3-7-sonnet", 170, 35, 40, 205, "devin-project"),
            )
            second = parsed.events[1]
            self.assertEqual(
                (second.model, second.prompt_tokens, second.completion_tokens,
                 second.cache_read_tokens, second.total_tokens, second.project),
                ("swe-2-high", 100, 200, 0, 300, "orca-project"),
            )


class DevinImportEndToEndTest(AppDatabaseTestCase):
    def test_import_once_merges_configured_stores_and_is_idempotent(self) -> None:
        from app.db.proxy_db import ProxyDatabase

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            container = root / "devin-container"
            first = _create_devin_db(
                container / "acct-a" / "cli" / "sessions.db",
                sessions=(("s1", "/work/devin-project", "swe-2-high"),),
                messages=({
                    "session_id": "s1", "node_id": 2, "message_id": "msg-1",
                    "iso": "2026-09-18T10:00:00Z",
                    "model": "claude-3-7-sonnet",
                    "input_tokens": 120, "output_tokens": 35,
                    "cache_read_tokens": 40, "cache_creation_tokens": 10,
                },),
            )
            _create_devin_db(
                container / "acct-b" / "data" / "devin" / "cli" / "sessions.db",
                sessions=(("s2", "/work/second", "swe-2-high"),),
                messages=({
                    "session_id": "s2", "node_id": 2, "message_id": "msg-2",
                    "iso": "2026-09-18T11:00:00Z", "model": "",
                    "input_tokens": 5, "output_tokens": 7,
                },),
            )
            self.assertTrue(first.is_file())
            database = ProxyDatabase(str(self.proxy_path))
            software_id = database.create_agent_software({
                "name": "devin-agent",
                "agent_kind": "devin",
                "config": {"data_root": str(container)},
            })
            with _isolated_env(root):
                self.assertEqual(import_once(database), 2)
                with sqlite_connection(self.proxy_path) as connection:
                    rows = connection.execute(
                        "SELECT model,prompt_tokens,completion_tokens,"
                        "cache_read_tokens,total_tokens,requested_at,event_id "
                        "FROM request_log WHERE agent_software_id=? "
                        "ORDER BY requested_at,id",
                        (software_id,),
                    ).fetchall()
                self.assertEqual(
                    [tuple(row[:6]) for row in rows],
                    [
                        ("claude-3-7-sonnet", 170, 35, 40, 205,
                         "2026-09-18T10:00:00Z"),
                        ("swe-2-high", 5, 7, 0, 12,
                         "2026-09-18T11:00:00Z"),
                    ],
                )
                self.assertTrue(all(row[6].startswith("devin:")
                                    for row in rows))

                # A second pass is idempotent.
                self.assertEqual(import_once(database), 0)
                with sqlite_connection(self.proxy_path) as connection:
                    count = connection.execute(
                        "SELECT count(*) FROM request_log "
                        "WHERE agent_software_id=?",
                        (software_id,),
                    ).fetchone()[0]
            self.assertEqual(count, 2)


if __name__ == "__main__":
    unittest.main()
