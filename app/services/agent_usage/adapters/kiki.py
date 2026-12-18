"""Kiki usage adapter.

Kiki is a separate tool with its own data home, but it speaks the same
per-agent Kimi wire protocol, so the record reader is shared with
``kimi_code``.  Two behaviours are specific to the Kiki identity: model ids
have known routing/provider prefixes stripped before pricing, and a Kiki home
that physically resolves to a Kimi Code home (or to its sessions store) is
never collected twice.
"""

from __future__ import annotations

import errno
import os
import stat
from pathlib import Path

from ..common import (
    config_value,
    configured_extra_roots,
    source,
)
from ..ir import ParseBatch, UsageSource
from . import kimi_code

KIND = "kiki"
LABEL = "Kiki"
DESCRIPTION = "Kiki 本地会话用量"
DEFAULT_PATH = Path.home() / ".kiki"
# A logical session can span several wire files (copied homes), so one file's
# stat signature is not sufficient change detection.
ALWAYS_SCAN = True

# Strip only known routing/provider prefixes, never arbitrary slash-bearing
# model ids (e.g. Qwen/Qwen3.8-Flash).  Nested known routes are stripped in
# order, outermost first.
KIKI_MODEL_PREFIXES = (
    "axon", "axon-message", "axon-chat", "kimi-code", "anthropic",
    "deepseek", "z-ai", "hub", "stealth", "st", "minimax",
)


def normalize_kiki_model(model, prefixes=KIKI_MODEL_PREFIXES) -> str:
    """Strip known routing prefixes from one wire record's model id."""
    if not isinstance(model, str) or not model:
        return "unknown"
    normalized = model
    while True:
        slash = normalized.find("/")
        if (slash < 0 or slash == len(normalized) - 1
                or normalized[:slash] not in prefixes):
            return normalized
        normalized = normalized[slash + 1:]


def _roots(software: dict) -> list[Path]:
    """Kiki data homes; one default home, overrides replace it."""
    configured = config_value(software, "data_root", "path")
    if configured:
        return [Path(configured).expanduser()]
    override = (os.environ.get("VIBE_USAGE_KIKI_DIR", "").strip()
                or os.environ.get("KIKI_HOME", "").strip())
    return [Path(override).expanduser() if override else DEFAULT_PATH]


def _sessions_dir(root: Path) -> Path:
    # A Kiki home always contains a ``sessions/`` child, even when the home
    # directory itself happens to be named "sessions".
    return Path(root) / "sessions"


def _identity(path: Path) -> Path:
    """Physical identity of a path; a path that does not exist is its own."""
    try:
        return Path(path).resolve()
    except OSError:
        return Path(path)


def _sessions_identity(root: Path) -> Path | None:
    """Physical identity of a home's sessions store, or None when absent."""
    try:
        return Path(_sessions_dir(root)).resolve(strict=True)
    except OSError:
        return None


def independent_roots(roots: list[Path], exclude_roots: list[Path]) -> list[Path]:
    """Drop roots another identity already owns and duplicate aliases.

    Kiki and Kimi Code can share one physical home (or one sessions store via
    a symlink); counting that store under both identities would double every
    record.  Home and sessions identities are compared separately so nested
    homes (``<outer>/sessions`` as another home) are not collapsed.
    """
    seen_homes = set()
    seen_sessions = set()
    for root in exclude_roots:
        seen_homes.add(_identity(root))
        sessions_key = _sessions_identity(root)
        if sessions_key is not None:
            seen_sessions.add(sessions_key)
    result = []
    for root in roots:
        home_key = _identity(root)
        sessions_key = _sessions_identity(root)
        if home_key in seen_homes or (
                sessions_key is not None and sessions_key in seen_sessions):
            continue
        seen_homes.add(home_key)
        if sessions_key is not None:
            seen_sessions.add(sessions_key)
        result.append(root)
    return result


def _kimi_code_roots(software: dict | None = None) -> list[Path]:
    """Kimi Code homes, for the independence check above.

    The software row passed here belongs to Kiki, so its ``data_root`` and
    scalar extra-root list must not be mistaken for Kimi Code roots; resolve
    Kimi Code from its own environment/defaults instead.  Kind-specific
    Kimi Code entries in the same config block are still honored.
    """
    current, _legacy = kimi_code._roots({})
    roots = list(current)
    config = (software or {}).get("config")
    if isinstance(config, dict):
        filtered = {}
        for key in ("kimi_code_extra_roots", "kimi_code_extra_root",
                    "extra_kimi_code_roots", "extra_kimi_code_root"):
            if key in config:
                filtered[key] = config[key]
        for key in ("extra_roots", "extraRoots", "extra_data_roots"):
            value = config.get(key)
            if isinstance(value, dict) and value.get(kimi_code.KIND):
                filtered["extra_roots"] = {
                    kimi_code.KIND: value[kimi_code.KIND]}
                break
        if filtered:
            roots.extend(configured_extra_roots(
                {"config": filtered}, kimi_code.KIND))
    return roots


def _readable_directory(path: Path) -> tuple[bool, OSError | None]:
    """Match the reference readable-dir probe: missing/not-dir vs read error."""
    try:
        info = path.stat()
    except (FileNotFoundError, NotADirectoryError):
        return False, None
    except OSError as exc:
        return False, exc
    if not stat.S_ISDIR(info.st_mode):
        return False, None
    try:
        with os.scandir(path):
            pass
    except (FileNotFoundError, NotADirectoryError):
        return False, None
    except OSError as exc:
        return False, exc
    return True, None


def _optional_index_error(home: Path) -> OSError | None:
    """Optional ``session_index.jsonl`` must be absent or a readable file."""
    path = home / "session_index.jsonl"
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        return exc
    if not stat.S_ISREG(info.st_mode):
        return OSError(errno.EISDIR, "not a file", str(path))
    try:
        with path.open("rb"):
            pass
    except FileNotFoundError:
        return None
    except OSError as exc:
        return exc
    return None


def inspect_kiki_home(home: Path) -> tuple[bool, OSError | None]:
    """Validate one Kiki home: readable sessions/ and optional index file."""
    sessions_ok, sessions_error = _readable_directory(_sessions_dir(home))
    if sessions_error is not None:
        return False, sessions_error
    if not sessions_ok:
        return False, None
    index_error = _optional_index_error(home)
    if index_error is not None:
        return False, index_error
    return True, None


def discover(software: dict, stop_event=None) -> list[UsageSource]:
    default_roots = _roots(software)
    extra_roots = configured_extra_roots(software, KIND)
    invalid_extras: list[tuple[Path, str]] = []
    valid_extras: list[Path] = []
    for extra in extra_roots:
        ok, error = inspect_kiki_home(extra)
        if error is not None:
            invalid_extras.append((
                extra,
                f"kiki: 额外根目录读取失败，已保留上次同步数据: {extra}",
            ))
        elif not ok:
            invalid_extras.append((
                extra,
                f"kiki: 额外根目录不可用，已跳过本次 Kiki 同步: {extra}",
            ))
        else:
            valid_extras.append(extra)
    if invalid_extras:
        # An invalid extra home is a skipped sync, never an empty success.
        return [source(
            invalid_extras[0][0],
            key="kiki-discovery",
            discovery_warnings=tuple(
                message for _, message in invalid_extras),
        )]

    roots = independent_roots(
        [*default_roots, *valid_extras], _kimi_code_roots(software))
    failures: list[tuple[Path, str]] = []
    root_sessions = [(root, _sessions_dir(root)) for root in roots]
    out = kimi_code._collect_current_sources(
        root_sessions, kind=KIND, failures=failures, stop_event=stop_event)
    if failures:
        # The reference Kiki parser returns a skipped, empty result on any
        # read failure so the source keeps its previous sync state intact.
        return [source(
            failures[0][0],
            key="kiki-discovery",
            discovery_warnings=tuple(dict.fromkeys(
                message for _, message in failures)),
        )]
    return list(dict.fromkeys(out))


def parse(item: UsageSource, stop_event=None, **_) -> ParseBatch:
    return kimi_code._parse_current_wire(
        item,
        kind=KIND,
        normalize_model=normalize_kiki_model,
        stop_event=stop_event,
        warning_kind=KIND,
    )
