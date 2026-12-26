"""Devin CLI and Desktop shared WAL SQLite database adapter."""

from __future__ import annotations

import os
import sqlite3
import stat
import sys
from pathlib import Path
from typing import Mapping

from ..common import (
    batch,
    config_value,
    configured_extra_roots,
    make_event,
    project_name,
    safe_int,
    source,
    sqlite_rows_snapshot,
    timestamp,
)
from ..ir import ParseBatch, UsageSource

KIND = "devin"
LABEL = "Devin"
DESCRIPTION = "Devin 本地用量"
ALWAYS_SCAN = True
# A parsed batch aggregates every Devin store on the machine (default, Orca
# managed accounts and configured roots), so the single representative file's
# fingerprint cannot tell whether the batch is still current.
PARSE_CACHE = False
if sys.platform == "win32":
    _APPDATA_BASE = os.environ.get("APPDATA", "").strip()
    DEFAULT_PATH = (
        Path(_APPDATA_BASE) if _APPDATA_BASE
        else Path.home() / "AppData" / "Roaming"
    ) / "Devin" / "cli" / "sessions.db"
else:
    DEFAULT_PATH = Path.home() / ".local" / "share" / "devin" / "cli" / "sessions.db"

NODE_COLUMNS = {"session_id", "node_id", "chat_message", "created_at"}
SESSION_COLUMNS = {"id", "working_directory", "model"}

USAGE_SQL = """
  SELECT
    m.session_id AS sessionId,
    m.row_id AS rowId,
    m.created_at AS nodeCreated,
    json_extract(m.chat_message, '$.message_id') AS messageId,
    json_extract(m.chat_message, '$.role') AS role,
    json_extract(m.chat_message, '$.metadata.is_user_input') AS isUserInput,
    json_extract(m.chat_message, '$.metadata.created_at') AS msgCreatedAt,
    json_extract(m.chat_message, '$.metadata.generation_model') AS generationModel,
    json_extract(m.chat_message, '$.metadata.metrics.input_tokens') AS inputTokens,
    json_extract(m.chat_message, '$.metadata.metrics.output_tokens') AS outputTokens,
    json_extract(m.chat_message, '$.metadata.metrics.cache_read_tokens') AS cacheReadTokens,
    json_extract(m.chat_message, '$.metadata.metrics.cache_creation_tokens') AS cacheCreationTokens,
    s.working_directory AS workingDir,
    s.model AS sessionModel
  FROM message_nodes AS m
  LEFT JOIN sessions AS s ON s.id = m.session_id
"""


def _is_file(path: Path) -> bool:
    try:
        return stat.S_ISREG(os.stat(path).st_mode)
    except OSError:
        return False


def _is_readable_file(path: Path) -> bool:
    return _is_file(path) and os.access(path, os.R_OK)


def _is_readable_dir(path: Path) -> bool:
    try:
        return stat.S_ISDIR(os.stat(path).st_mode) and os.access(path, os.R_OK)
    except OSError:
        return False


def _canonical(path: Path) -> str:
    try:
        return str(path.resolve())
    except (OSError, RuntimeError):
        return str(path)


def _expand_home_path(value: str, home: Path) -> Path:
    raw = value.strip()
    if raw == "~":
        return home
    if raw.startswith("~/") or raw.startswith("~\\"):
        return home / raw[2:]
    return Path(raw).expanduser()


def _split_paths(value: str | None, platform: str) -> list[str]:
    separator = ";" if platform == "win32" else ":"
    return [part.strip() for part in str(value or "").split(separator)
            if part.strip()]


def _default_db_path(
    env: Mapping[str, str],
    home: Path,
    platform: str,
) -> Path:
    """Align with vibe-usage getDevinDbPaths: Windows keeps %APPDATA%\\Devin\\cli; macOS uses XDG."""
    if platform == "win32":
        app_data = str(env.get("APPDATA") or "").strip()
        base = Path(app_data).expanduser() if app_data else home / "AppData" / "Roaming"
        return base / "Devin" / "cli" / "sessions.db"
    data_home = str(env.get("XDG_DATA_HOME") or "").strip()
    base = Path(data_home).expanduser() if data_home else home / ".local" / "share"
    return base / "devin" / "cli" / "sessions.db"


def _child_dirs(directory: Path) -> list[Path]:
    try:
        entries = list(os.scandir(directory))
    except OSError:
        return []
    result = []
    for entry in entries:
        try:
            if entry.is_dir(follow_symlinks=True):
                result.append(Path(entry.path))
        except OSError:
            continue
    return result


def devin_db_paths(value: str | Path) -> list[Path]:
    """Align with vibe-usage devinDbPaths: resolve a configured root to readable sessions.db files.

    Accepts the database file itself, a Devin data directory (``sessions.db``,
    ``cli/sessions.db``, ``devin/cli/sessions.db``, ``data/devin/cli/sessions.db``)
    or an Orca managed-data-accounts container and inspects at most one child
    level below it.
    """
    root = Path(value).expanduser()
    if _is_readable_file(root) and str(root).endswith(".db"):
        return [root]
    if not _is_readable_dir(root):
        return []

    relatives = (
        ("sessions.db",),
        ("cli", "sessions.db"),
        ("devin", "cli", "sessions.db"),
        ("data", "devin", "cli", "sessions.db"),
    )
    found: list[Path] = []

    def consider(path: Path) -> None:
        if _is_readable_file(path):
            found.append(path)

    for relative in relatives:
        consider(root.joinpath(*relative))
    for child in _child_dirs(root):
        for relative in relatives:
            consider(child.joinpath(*relative))
    return sorted(set(found), key=str)


def _orca_config_dir(
    env: Mapping[str, str],
    home: Path,
    platform: str,
) -> Path:
    override = str(env.get("ORCA_CONFIG_DIR") or "").strip()
    if override:
        return _expand_home_path(override, home)
    if platform == "darwin":
        return home / "Library" / "Application Support" / "orca"
    if platform == "win32":
        app_data = str(env.get("APPDATA") or "").strip()
        base = Path(app_data).expanduser() if app_data else home / "AppData" / "Roaming"
        return base / "orca"
    xdg_config = str(env.get("XDG_CONFIG_HOME") or "").strip()
    base = Path(xdg_config).expanduser() if xdg_config else home / ".config"
    return base / "orca"


def orca_devin_db_paths(
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
    platform: str | None = None,
) -> list[Path]:
    """Align with vibe-usage orcaDevinDbPaths: managed account stores plus CHISEL_SESSION_DB pointers.

    ``VIBE_USAGE_DEVIN_DB`` replaces machine discovery so a synthetic fixture
    database never also reads the developer machine's real Orca accounts.
    """
    env = os.environ if env is None else env
    home = Path.home() if home is None else Path(home)
    platform = sys.platform if platform is None else platform
    if str(env.get("VIBE_USAGE_DEVIN_DB") or "").strip():
        return []

    found: list[Path] = []
    for raw in _split_paths(env.get("CHISEL_SESSION_DB"), platform):
        path = _expand_home_path(raw, home)
        if _is_file(path):
            found.append(path)

    managed = (_orca_config_dir(env, home, platform)
               / "managed-data-accounts" / "devin")
    for account in _child_dirs(managed):
        for relative in (
            ("data", "devin", "cli", "sessions.db"),
            ("devin", "cli", "sessions.db"),
            ("cli", "sessions.db"),
            ("sessions.db",),
        ):
            path = account.joinpath(*relative)
            if _is_file(path):
                found.append(path)
    return sorted(set(found), key=str)


def _collect_stores(
    software: dict | None = None,
    *,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
    platform: str | None = None,
) -> tuple[list[dict], tuple[str, Path] | None]:
    env = os.environ if env is None else env
    home = Path.home() if home is None else Path(home)
    platform = sys.platform if platform is None else platform
    software = software or {}

    default_paths: list[Path] = []
    root_paths: list[Path] = []
    owned: list[Path] = []

    configured = config_value(software, "data_root", "path")
    if configured:
        root = Path(configured).expanduser()
        resolved = devin_db_paths(root)
        if not resolved:
            return [], (
                f"devin: 数据根目录不可用，已跳过本次 Devin 同步: {root}",
                root,
            )
        default_paths.extend(resolved)
        owned.extend(resolved)
    else:
        override = str(env.get("VIBE_USAGE_DEVIN_DB") or "").strip()
        if override:
            for raw in _split_paths(override, platform):
                path = _expand_home_path(raw, home)
                if _is_file(path):
                    default_paths.append(path)
            owned.extend(default_paths)
        else:
            default_db = _default_db_path(env, home, platform)
            if _is_file(default_db):
                default_paths.append(default_db)
                owned.append(default_db)

    orca_paths = orca_devin_db_paths(env, home, platform)

    for extra in configured_extra_roots(software, KIND):
        resolved = devin_db_paths(extra)
        if not resolved:
            return [], (
                f"devin: 额外根目录不可用，已跳过本次 Devin 同步: {extra}",
                extra,
            )
        root_paths.extend(resolved)
        owned.extend(resolved)

    owned_keys = {_canonical(path) for path in owned}
    seen: set[str] = set()
    stores: list[dict] = []
    for path in (*default_paths, *orca_paths, *root_paths):
        key = _canonical(path)
        if key in seen:
            continue
        seen.add(key)
        stores.append({"path": path, "owned": key in owned_keys})
    return stores, None


def resolve_devin_db_path(
    software: dict | None = None,
    *,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
    platform: str | None = None,
) -> Path:
    env = os.environ if env is None else env
    home = Path.home() if home is None else Path(home)
    platform = sys.platform if platform is None else platform
    if software and config_value(software, "data_root", "path"):
        root = Path(config_value(software, "data_root", "path")).expanduser()
        resolved = devin_db_paths(root)
        if resolved:
            return resolved[0]
        if _is_file(root) or str(root).endswith(".db"):
            return root
        return root / "sessions.db"
    override = str(env.get("VIBE_USAGE_DEVIN_DB") or "").strip()
    if override:
        paths = _split_paths(override, platform)
        if paths:
            return _expand_home_path(paths[0], home)
    return _default_db_path(env, home, platform)


def resolve_devin_db_paths(
    software: dict | None = None,
    *,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
    platform: str | None = None,
) -> list[Path]:
    stores, _ = _collect_stores(
        software, env=env, home=home, platform=platform)
    return [store["path"] for store in stores]


def discover(software: dict, stop_event=None) -> list[UsageSource]:
    stores, warning = _collect_stores(software)
    if warning is not None:
        # A configured root that resolves to no database is skipped, never an
        # empty success: an empty success would prune this source's prior state.
        message, warning_path = warning
        return [source(
            warning_path,
            key="devin-discovery",
            discovery_warnings=(message,),
        )]
    if not stores:
        return []
    return [source(stores[0]["path"], stores=stores)]


def _resolve_timestamp(row) -> str | None:
    msg_created = row["msgCreatedAt"]
    if msg_created:
        ts = timestamp(msg_created)
        if ts:
            return ts
    node_created = row["nodeCreated"]
    if node_created is not None:
        try:
            val = float(node_created)
            if val > 0:
                return timestamp(val)
        except (TypeError, ValueError):
            return None
    return None


def parse(item: UsageSource, stop_event=None, **_) -> ParseBatch:
    discovery_warnings = tuple(
        str(value) for value in (item.context.get("discovery_warnings") or ())
        if value
    )
    if discovery_warnings:
        return batch([], 0, skipped=True, warnings=discovery_warnings)

    raw_stores = item.context.get("stores")
    if isinstance(raw_stores, list):
        stores = []
        for entry in raw_stores:
            if isinstance(entry, dict):
                stores.append((
                    Path(entry.get("path") or item.path),
                    bool(entry.get("owned", True)),
                ))
            else:
                stores.append((Path(entry), True))
    else:
        stores = [(item.path, True)]

    existing = [(path, owned) for path, owned in stores if _is_file(path)]
    if not existing:
        # No stores at all is a genuine empty success, not a failed read.
        return batch([], 0)

    warnings: list[str] = []
    rows: list[sqlite3.Row] = []
    record_count = 0
    read_ok = 0
    owned_failed = False
    stopped = False

    for path, owned in existing:
        if stop_event is not None and stop_event.is_set():
            stopped = True
            break
        try:
            node_info = sqlite_rows_snapshot(
                path, "PRAGMA table_info(message_nodes)", raise_on_error=True)
            node_cols = {str(record["name"]) for record in node_info}
            if not NODE_COLUMNS.issubset(node_cols):
                warnings.append(
                    f"devin: 不认识的表结构 {path} "
                    f"(table message_nodes missing required columns)"
                )
                if owned:
                    owned_failed = True
                continue

            session_info = sqlite_rows_snapshot(
                path, "PRAGMA table_info(sessions)", raise_on_error=True)
            session_cols = {str(record["name"]) for record in session_info}
            if not SESSION_COLUMNS.issubset(session_cols):
                warnings.append(
                    f"devin: 不认识的表结构 {path} "
                    f"(table sessions missing required columns)"
                )
                if owned:
                    owned_failed = True
                continue

            store_rows = sqlite_rows_snapshot(
                path, USAGE_SQL, raise_on_error=True)
        except Exception as err:  # noqa: BLE001 - isolate one store's failure
            warnings.append(f"devin: 无法读取 {path}: {err}")
            if owned:
                owned_failed = True
            continue

        # Push row by row: a managed store can hold more rows than a single
        # bulk expression should materialize.
        for row in store_rows:
            rows.append(row)
        record_count += len(store_rows)
        read_ok += 1

    if stopped or (stop_event is not None and stop_event.is_set()):
        return batch([], record_count, skipped=True, warnings=warnings)

    # A failure in a store we own (the default database or a configured root)
    # protects the source's prior state; an auto-discovered Orca store only
    # warns. If nothing could be read at all, skip instead of reporting a
    # falsely empty success.
    skipped = owned_failed or read_ok == 0

    seen = set()
    events = []
    stopped = False
    for row in rows:
        if stop_event is not None and stop_event.is_set():
            stopped = True
            break

        session_id = str(row["sessionId"] or "").strip()
        if not session_id:
            continue

        message_id = str(row["messageId"] or f"row:{row['rowId']}")
        dedup_key = f"{session_id}|{message_id}"
        if dedup_key in seen:
            continue
        seen.add(dedup_key)

        if row["role"] != "assistant":
            continue

        ts = _resolve_timestamp(row)
        if not ts:
            continue

        input_tokens = safe_int(row["inputTokens"]) + safe_int(row["cacheCreationTokens"])
        cached_tokens = safe_int(row["cacheReadTokens"])
        output_tokens = safe_int(row["outputTokens"])
        if input_tokens + cached_tokens + output_tokens == 0:
            continue

        model = str(row["generationModel"] or row["sessionModel"] or "unknown").strip() or "unknown"
        working_dir = row["workingDir"]
        project = project_name(working_dir, "unknown") if working_dir else "unknown"

        event = make_event(
            kind=KIND,
            source_key=item.state_key,
            ordinal=dedup_key,
            model=model,
            requested_at=ts,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cached_input_tokens=cached_tokens,
            project=project,
            session_id=session_id,
        )
        if event:
            events.append(event)

    return batch(events, record_count,
                 skipped=skipped or stopped, warnings=warnings)
