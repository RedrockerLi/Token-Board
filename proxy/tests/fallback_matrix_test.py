#!/usr/bin/env python3
"""Fallback-matrix experiments (A3/A4/B1/B2/B3) against mock_upstream.

Drives the real proxy with an aggregate topology (plan account with two keys
+ Deepseek-API fallback) and asserts the request_attempts chains:

  A3  no fallback account: all plan keys cooled → next request still reaches
      upstream (never locally refused with 0 attempts); upstream 429 passes
      through and recovery 200 clears the cooldown.
  A4  plan keys in quota cooldown + deepseek fallback in 30s provider-fault
      avoid → Pass 2 prefers the lighter transient fault (deepseek) first and
      recovers with 200.
  B1  non-streaming 5xx fast-fail → [plan/500, plan/500, api/200].
  B2  streaming 429 pre-commit → buffered, not written to the client →
      [plan/429, plan/429, api/200]; the attempt error keeps the HTTP-status
      reason ("Upstream returned 429"), not a truncation label.
  B3  streaming commit-then-stall (zen/go "吐首token后停滞") → semantic idle
      504 after the configured idle timeout; because content was already
      committed, NO fallback to the Deepseek-API key (attempt_count=1).
      This is review #5's baseline — measured with a short idle timeout here.

The C section covers stream terminal shapes on single-account routes (the
Anthropic-wire ones drive the Claude Code /v1/messages passthrough):

  C1  OpenAI upstream ending with [DONE] but no finish_reason → complete
      stream, no error frame, 200/[200].
  C2  Anthropic upstream ending with message_stop but no stop_reason in
      message_delta → complete stream, no error frame, 200/[200].
  C3  terminal frame without its trailing blank line AND no stop_reason in
      message_delta (so the EOF flush is the only terminal) → flushed and
      frame-terminated at EOF; complete, no error frame, 200/[200].
  C4  clean 200 with an empty body (terminal-less, nothing committed) →
      classified truncated; 502 is retryable pre-commit, so both keys are
      attempted: chain [502, 502].
  C5  content streamed then a clean, terminal-less end (committed) → the
      client keeps the content plus an error frame; request_log/attempts
      record 502 and there is NO fallback (attempt_count=1).
  C6  an immediate retry on a single-key route whose only key took a 30s
      provider-fault after C5's truncation still reaches upstream and succeeds
      with 200 (never locally refused with 0-attempt 503).
  C7  a streaming request while the only slot is occupied → clean 0-attempt
      503 ("All upstream key concurrency slots are occupied"), never a hung
      connection.
  C8  every frame delivered but the body closed without the chunked
      terminator (sloppy upstream close) → still a complete 200 stream, no
      error frame, no key fault.

The D section covers the opaque model-only 400 (OpenCode Zen/Go):

  D1  non-streaming 400 {"model":...} → same-key retry after ~1s → 200;
      both attempts carry the same upstream_key_id, the fallback key is never
      tried.
  D2  the same-key retry also gets 400 {"model":...} → terminal, exactly two
      attempts on one key, no fallback.
  D3  a structured 400 ({"error":{...}}) is a request error: one attempt, no
      backoff.
  D4  streaming opaque 400 pre-commit → same-key retry → complete 200 stream.
  D5  the Anthropic /v1/messages wire gets the same same-key retry.

Usage:
  python3 fallback_matrix_test.py <token_proxy> <schema_dir> <project_root>
"""

from __future__ import annotations

import os

import argparse
import json
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

from support import stop_process


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def wait_for_health(port: int) -> None:
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/health",
                                        timeout=0.2) as r:
                if r.status == 200:
                    return
        except OSError:
            time.sleep(0.03)
    raise AssertionError("proxy did not become healthy")


def build_scenario(conn, local_key, model, plan_keys, deepseek_key=None):
    """plan account (plan_keys) + optional deepseek account, behind aggregate."""
    from v1_fixture import build_aggregate_scenario
    return build_aggregate_scenario(
        conn, local_key, model, plan_keys, deepseek_key)


def send(proxy_port, local_key, body, timeout=30):
    req = urllib.request.Request(
        f"http://127.0.0.1:{proxy_port}/v1/chat/completions",
        data=json.dumps(body).encode(),
        headers={"Authorization": f"Bearer {local_key}",
                 "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            r.read()
            return r.status
    except urllib.error.HTTPError as e:
        e.read()
        return e.code
    except Exception as e:  # noqa: BLE001 — e.g. truncated stream (B3)
        return 0


def send_path(proxy_port, local_key, path, body, timeout=30):
    """POST `body` to `path` and return (status, decoded response text)."""
    req = urllib.request.Request(
        f"http://127.0.0.1:{proxy_port}{path}",
        data=json.dumps(body).encode(),
        headers={"Authorization": f"Bearer {local_key}",
                 "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")
    except Exception:  # noqa: BLE001 — a stream without a proper ending
        return 0, ""


def attempt_rows(db_path, request_log_id):
    """(status_code, error) of each attempt of a request, in attempt order."""
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute(
            "SELECT status_code, error FROM request_attempts "
            "WHERE request_log_id=? ORDER BY attempt_index",
            (request_log_id,)).fetchall()
    finally:
        conn.close()


def attempt_detail(db_path, request_log_id):
    """(status_code, upstream_key_id) per attempt, in attempt order."""
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute(
            "SELECT status_code, upstream_key_id FROM request_attempts "
            "WHERE request_log_id=? ORDER BY attempt_index",
            (request_log_id,)).fetchall()
    finally:
        conn.close()


def ctrl(upstream_port, payload):
    """Seed/clear the mock's out-of-band control surface."""
    req = urllib.request.Request(
        f"http://127.0.0.1:{upstream_port}/__ctrl",
        data=json.dumps(payload).encode(), method="POST",
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=5) as r:
        r.read()


def latest_attempts(db_path, model, min_id=0):
    conn = sqlite3.connect(db_path)
    try:
        for _ in range(120):
            row = conn.execute(
                "SELECT id, attempt_count, status_code FROM request_log "
                "WHERE model=? AND id>? ORDER BY id DESC LIMIT 1",
                (model, min_id),
            ).fetchone()
            if row:
                attempts = conn.execute(
                    "SELECT a.status_code FROM request_attempts a "
                    "WHERE a.request_log_id=? ORDER BY a.attempt_index",
                    (row[0],),
                ).fetchall()
                return (row[0], row[1], [a[0] for a in attempts])
            time.sleep(0.05)
        return None
    finally:
        conn.close()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("token_proxy", type=str)
    ap.add_argument("schema_dir", type=str)
    ap.add_argument("project_root", type=str)
    args = ap.parse_args()

    proxy_binary = Path(args.token_proxy).resolve()
    schema_dir = Path(args.schema_dir).resolve()
    project_root = Path(args.project_root).resolve()
    sys.path.insert(0, str(project_root))
    from scripts.mock_upstream import Handler, ThreadingHTTPServer
    from v1_fixture import ensure_v2_database

    upstream_port = free_port()
    upstream = ThreadingHTTPServer(("127.0.0.1", upstream_port), Handler)
    threading.Thread(target=upstream.serve_forever, daemon=True).start()

    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "token-board.db"
        ensure_v2_database(db_path, schema_dir)
        conn = sqlite3.connect(db_path)
        base_url = f"http://127.0.0.1:{upstream_port}"
        try:
            build_scenario(conn, "tb-a3", "a3-model", ["sk-a3-p1", "sk-a3-p2"])
            _, _, a4_deepseek_keys = build_scenario(
                conn, "tb-a4", "a4-model", ["sk-a4-p1", "sk-a4-p2"], "sk-a4-d")
            build_scenario(conn, "tb-b1", "b1-model", ["sk-b1-p1", "sk-b1-p2"], "sk-b1-d")
            build_scenario(conn, "tb-b2", "b2-model", ["sk-b2-p1", "sk-b2-p2"], "sk-b2-d")
            build_scenario(conn, "tb-b3", "b3-model", ["sk-b3-p1"], "sk-b3-d")
            # C-scenarios: single-account routes for stream terminal shapes.
            # The anthropic-wire accounts drive the Claude Code passthrough.
            from v1_fixture import add_plain_route, add_upstream
            for local_key, keys, api_format in (
                ("tb-c1", ["sk-c1-p1"], "openai"),
                ("tb-c2", ["sk-c2-p1"], "anthropic"),
                ("tb-c3", ["sk-c3-p1"], "anthropic"),
                ("tb-c4", ["sk-c4-p1", "sk-c4-p2"], "anthropic"),
                ("tb-c5", ["sk-c5-p1", "sk-c5-p2"], "anthropic"),
                ("tb-c6", ["sk-c6-p1"], "anthropic"),
                ("tb-c8", ["sk-c8-p1"], "anthropic"),
            ):
                c_account, c_upstream, _ = add_upstream(
                    conn, local_key, "", keys, api_format=api_format)
                add_plain_route(conn, local_key, f"{local_key}-route",
                                c_upstream, c_account)
            # C7: a single in-flight slot, for the local-capacity 0-attempt path.
            c7_account, c7_upstream, _ = add_upstream(
                conn, "tb-c7", "", ["sk-c7-p1"], api_format="anthropic",
                max_concurrency=1)
            add_plain_route(conn, "tb-c7", "tb-c7-route", c7_upstream,
                            c7_account)
            # D-scenarios: opaque model-only 400 on aggregate routes (plan
            # keys first, metered fallback last) plus one Anthropic route.
            for local_key in ("tb-d1", "tb-d2", "tb-d3", "tb-d4"):
                build_scenario(conn, local_key, f"{local_key[3:]}-model",
                               [f"sk-{local_key[3:]}-p1",
                                f"sk-{local_key[3:]}-p2"],
                               f"sk-{local_key[3:]}-d")
            d5_account, d5_upstream, _ = add_upstream(
                conn, "tb-d5", "", ["sk-d5-p1"], api_format="anthropic")
            add_plain_route(conn, "tb-d5", "tb-d5-route", d5_upstream,
                            d5_account)
            conn.execute("UPDATE upstreams SET base_url=?", (base_url,))
            # Fast B3 baseline: shrink the OpenAI-format semantic idle timeout
            # so the commit-then-stall → 504 round-trip completes in seconds.
            conn.execute(
                "UPDATE proxy_timeout_config SET "
                "streaming_first_byte_timeout=10, streaming_idle_timeout=4 "
                "WHERE endpoint_kind='chat'")
            conn.commit()
        finally:
            conn.close()

        proxy_port = free_port()
        proxy = subprocess.Popen(
            [str(proxy_binary), "--db", str(db_path), "--host", "127.0.0.1",
             "--port", str(proxy_port)],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
            env=os.environ.copy())
        try:
            wait_for_health(proxy_port)
            common = {"messages": [{"role": "user", "content": "hi"}]}

            # ── A3: no fallback; both plan keys GoUsageLimit → still reaches upstream ──
            send(proxy_port, "tb-a3", {**common, "model": "a3-model", "stream": False,
                "mock_status_by_key": {"sk-a3-p1": 429, "sk-a3-p2": 429},
                "mock_error_type_by_key": {"sk-a3-p1": "GoUsageLimitError",
                                           "sk-a3-p2": "GoUsageLimitError"}})
            rid, n, st = latest_attempts(db_path, "a3-model")
            assert st == [429, 429], f"A3 req1 chain {st}"
            # Upstream still 429 → proxy forwards and returns real 429 (not 0-attempt)
            status = send(proxy_port, "tb-a3", {**common, "model": "a3-model",
                "stream": False,
                "mock_status_by_key": {"sk-a3-p1": 429, "sk-a3-p2": 429},
                "mock_error_type_by_key": {"sk-a3-p1": "GoUsageLimitError",
                                           "sk-a3-p2": "GoUsageLimitError"}})
            rid2, n2, st2 = latest_attempts(db_path, "a3-model", rid)
            assert status == 429 and st2 == [429, 429], \
                f"A3 req2 must forward to upstream: {status=} {n2=} {st2}"
            # Upstream recovers → fallback attempt succeeds with 200
            status = send(proxy_port, "tb-a3", {**common, "model": "a3-model", "stream": False})
            _, n3, st3 = latest_attempts(db_path, "a3-model", rid2)
            assert status == 200 and n3 == 1 and st3 == [200], \
                f"A3 req3 must recover immediately: {status=} {n3=} {st3}"
            print(f"A3 OK: all plan cooled, no fallback -> forwards to upstream "
                  f"(chain1={st}, chain2={st2}, recovery={st3})")

            # ── A4: plan keys cooled + fallback 502 → fallback prefers lighter fault ──
            # Pin the mock so the startup cooldown probe cannot clear the plan
            # keys' 5h cooldown via GET /models before req2 runs.
            ctrl(upstream_port, {"set": {"sk-a4-p1": 429, "sk-a4-p2": 429}})
            send(proxy_port, "tb-a4", {**common, "model": "a4-model", "stream": False,
                "mock_status_by_key": {"sk-a4-p1": 429, "sk-a4-p2": 429, "sk-a4-d": 502},
                "mock_error_type_by_key": {"sk-a4-p1": "GoUsageLimitError",
                                           "sk-a4-p2": "GoUsageLimitError"}})
            rid, _, st = latest_attempts(db_path, "a4-model")
            assert st == [429, 429, 502], f"A4 req1 chain {st}"
            # req2 (immediate): Pass 2 ranks transient provider fault (deepseek)
            # ahead of 5h quota cooldown (plan keys), so deepseek is tried first
            # and succeeds when its transient 502 clears.
            status = send(proxy_port, "tb-a4", {**common, "model": "a4-model", "stream": False})
            ctrl(upstream_port, {"clear": ["sk-a4-p1", "sk-a4-p2"]})
            rid2, n2, st2 = latest_attempts(db_path, "a4-model", rid)
            rows2 = attempt_detail(db_path, rid2)
            assert status == 200 and n2 == 1 and st2 == [200], \
                f"A4 req2 must recover via fallback key: {status=} {n2=} {st2}"
            assert rows2[0][1] == a4_deepseek_keys[0], \
                f"A4 req2 must prefer provider-fault deepseek over cooled plan keys: {rows2} vs {a4_deepseek_keys}"
            print(f"A4 OK: fallback 502 preferred over cooled plan keys on next "
                  f"request and recovered (chain1={st}, chain2={st2})")

            # ── B1: non-streaming 5xx fast-fail → next candidates ──
            send(proxy_port, "tb-b1", {**common, "model": "b1-model", "stream": False,
                "mock_status_by_key": {"sk-b1-p1": 500, "sk-b1-p2": 500, "sk-b1-d": 200}})
            rid, _, st = latest_attempts(db_path, "b1-model")
            assert st == [500, 500, 200], f"B1 chain {st}"
            print(f"B1 OK: non-streaming 5xx fast-fail falls through ({st})")

            # ── B2: streaming 429 pre-commit → buffered, fall back ──
            send(proxy_port, "tb-b2", {**common, "model": "b2-model", "stream": True,
                "mock_status_by_key": {"sk-b2-p1": 429, "sk-b2-p2": 429, "sk-b2-d": 200}})
            rid, _, st = latest_attempts(db_path, "b2-model")
            assert st == [429, 429, 200], f"B2 chain {st}"
            rows = attempt_rows(db_path, rid)
            # 04-C-19: the HTTP-status reason stays the prefix, and the attempt
            # now also carries an excerpt of the upstream body.
            error = rows[0][1]
            assert error.strip(), f"B2 attempt error must not be empty: {rows[0]}"
            assert error.startswith("Upstream returned 429"), (
                f"B2 attempt error must keep the HTTP-status reason: {rows[0]}")
            assert error != "Upstream returned 429", (
                f"B2 attempt error must carry the upstream excerpt: {rows[0]}")
            print(f"B2 OK: streaming 429 pre-commit buffered -> fallback ({st}), "
                  f"error kept as HTTP status")

            # ── B3: commit-then-stall → semantic idle 504, NO fallback (#5) ──
            # mock_stall_after=2 commits a SEMANTIC frame (role-start +
            # reasoning delta) before the stall — the true "吐首token后停滞"
            # shape.  (stall_after=1 would stall before any semantic event.)
            start = time.monotonic()
            send(proxy_port, "tb-b3", {**common, "model": "b3-model", "stream": True,
                "mock_stall_after": 2, "mock_stall_secs": 8.0}, timeout=20)
            rid, n, st = latest_attempts(db_path, "b3-model")
            elapsed = time.monotonic() - start
            assert st == [504] and n == 1, f"B3 must be single-attempt 504: {st}"
            assert elapsed < 8.5, f"B3 must 504 at the 4s idle timeout, took {elapsed:.1f}s"
            print(f"B3 OK (#5 baseline): commit-then-stall -> 504 after "
                  f"{elapsed:.1f}s, attempt_count=1, NO fallback to deepseek ({st})")

            # ── C: stream terminal shapes ────────────────────────────────
            def anthropic_body(model, extra):
                return {"model": model, "max_tokens": 16, "stream": True,
                        "messages": [{"role": "user", "content": "hi"}],
                        **extra}

            # C1: [DONE] without finish_reason is still a complete stream.
            status, text = send_path(
                proxy_port, "tb-c1", "/v1/chat/completions",
                {**common, "model": "c1-model", "stream": True,
                 "mock_omit_finish_reason": True})
            assert status == 200, f"C1 status {status}"
            assert "[DONE]" in text, f"C1 must complete the stream: {text[-200:]}"
            assert '"error"' not in text, f"C1 must not surface an error: {text[-300:]}"
            _, n, st = latest_attempts(db_path, "c1-model")
            assert st == [200] and n == 1, f"C1 chain {st}"
            print("C1 OK: [DONE]-only OpenAI stream completes without error frame")

            # C2: message_stop without stop_reason is still a complete stream.
            status, text = send_path(
                proxy_port, "tb-c2", "/v1/messages",
                anthropic_body("c2-model", {"mock_omit_stop_reason": True}))
            assert status == 200, f"C2 status {status}"
            assert "event: message_stop" in text, f"C2 missing message_stop: {text[-300:]}"
            assert "event: error" not in text, f"C2 must not surface an error: {text[-300:]}"
            _, n, st = latest_attempts(db_path, "c2-model")
            assert st == [200] and n == 1, f"C2 chain {st}"
            print("C2 OK: message_stop-only Anthropic stream completes without error frame")

            # C3: the ONLY terminal is the trailing message_stop, stripped of
            # its blank line (stop_reason null) — the EOF flush must rescue
            # it, the proxy must re-terminate the dangling frame for the
            # client, and the stream stays a complete success.
            status, text = send_path(
                proxy_port, "tb-c3", "/v1/messages",
                anthropic_body("c3-model", {"mock_omit_stop_reason": True,
                                            "mock_strip_final_blank": True}))
            assert status == 200, f"C3 status {status}"
            assert "event: error" not in text, f"C3 must not surface an error: {text[-300:]}"
            assert text.endswith('"message_stop"}\n\n'), (
                f"C3 EOF-flushed terminal must be frame-terminated: {text[-200:]!r}")
            _, n, st = latest_attempts(db_path, "c3-model")
            assert st == [200] and n == 1, f"C3 chain {st}"
            print("C3 OK: EOF-flushed terminal frame rescued and frame-terminated")

            # C4: clean 200 with an empty body — truncated with nothing
            # committed, so 502 is retryable and both keys are attempted.
            status, text = send_path(
                proxy_port, "tb-c4", "/v1/messages",
                anthropic_body("c4-model", {"mock_empty_stream": True}))
            assert status == 502, f"C4 status {status}"
            assert "truncated" in text, f"C4 error body: {text[-300:]}"
            _, n, st = latest_attempts(db_path, "c4-model")
            assert st == [502, 502] and n == 2, f"C4 chain {st} attempts {n}"
            print("C4 OK: uncommitted truncation is 502 and falls back (chain [502, 502])")

            # C5: content streamed, then a clean terminal-less end.  The
            # client keeps the content plus an error frame; the request is
            # recorded as 502 and cannot fall back post-commit (the route has
            # a second, reachable key precisely so attempt_count==1 proves
            # the no-fallback invariant rather than the topology).
            status, text = send_path(
                proxy_port, "tb-c5", "/v1/messages",
                anthropic_body("c5-model", {"mock_omit_stop_reason": True,
                                            "mock_omit_terminal": True}))
            assert status == 200, f"C5 status {status}"
            assert "event: error" in text and "truncated" in text, (
                f"C5 must surface a truncation error: {text[-300:]}")
            _, n, st = latest_attempts(db_path, "c5-model")
            assert st == [502] and n == 1, f"C5 chain {st} attempts {n}"
            print("C5 OK: committed truncation -> error frame, recorded 502, no fallback")

            # C6: a single-key route whose only key took a 30s provider fault
            # after truncation must STILL forward the immediate retry instead
            # of returning a local 0-attempt 503.
            status, text = send_path(
                proxy_port, "tb-c6", "/v1/messages",
                anthropic_body("c6-model", {"mock_omit_stop_reason": True,
                                            "mock_omit_terminal": True}))
            assert status == 200 and "event: error" in text, (status, text[-200:])
            rid6, n6, st6 = latest_attempts(db_path, "c6-model")
            assert st6 == [502] and n6 == 1, f"C6 truncation chain {st6}"
            status, text = send_path(
                proxy_port, "tb-c6", "/v1/messages", anthropic_body("c6-model", {}))
            assert status == 200, f"C6 retry status {status}: {text[-300:]}"
            assert "event: message_stop" in text, f"C6 retry body: {text[-300:]}"
            assert "event: error" not in text, f"C6 retry error: {text[-300:]}"
            _, n6b, st6b = latest_attempts(db_path, "c6-model", rid6)
            assert n6b == 1 and st6b == [200], f"C6 retry must reach upstream: {n6b} {st6b}"
            print("C6 OK: single-key retry after truncation forwards immediately -> 200")

            # C7: while the only slot is occupied by an in-flight stream, a
            # second streaming request has no capacity and must get a clean
            # 0-attempt 503 (never a hung connection).
            holder = {}
            def hold_slot():
                holder["r"] = send_path(
                    proxy_port, "tb-c7", "/v1/messages",
                    anthropic_body("c7-model", {"mock_stall_after": 1,
                                                "mock_stall_secs": 6.0}),
                    timeout=30)
            holder_thread = threading.Thread(target=hold_slot)
            holder_thread.start()
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                with urllib.request.urlopen(
                        f"http://127.0.0.1:{proxy_port}/health", timeout=0.5) as r:
                    if json.loads(r.read())["concurrency"] >= 1:
                        break
                time.sleep(0.02)
            else:
                raise AssertionError("C7 holder never occupied the slot")
            status, text = send_path(
                proxy_port, "tb-c7", "/v1/messages", anthropic_body("c7-model", {}))
            assert status == 503, f"C7 status {status}"
            assert "concurrency slots" in text, f"C7 body: {text[-300:]}"
            holder_thread.join(timeout=30)
            assert holder.get("r", (0, ""))[0] == 200, f"C7 holder {holder.get('r', (0, ''))[0]}"
            print("C7 OK: streaming local-capacity exhaustion -> clean 0-attempt 503")

            # C8: every frame delivered, but the body closes without the
            # chunked terminator — still a complete stream (no error frame,
            # no key fault), never a 502 read-failure.
            status, text = send_path(
                proxy_port, "tb-c8", "/v1/messages",
                anthropic_body("c8-model", {"mock_omit_chunk_terminator": True}))
            assert status == 200, f"C8 status {status}"
            assert "event: message_stop" in text, f"C8 missing message_stop: {text[-200:]}"
            assert "event: error" not in text, f"C8 must not surface an error: {text[-300:]}"
            _, n, st = latest_attempts(db_path, "c8-model")
            assert st == [200] and n == 1, f"C8 chain {st}"
            print("C8 OK: sloppy close without the chunked terminator stays a success")

            # ── D: opaque model-only 400 → same-key retry after ~1s ───────
            # D1: the first 400 {"model":...}, the retry succeeds on the SAME
            # key; the metered fallback is never touched.
            start = time.monotonic()
            status = send(proxy_port, "tb-d1", {
                **common, "model": "d1-model", "stream": False,
                "mock_status_once_by_key": {"sk-d1-p1": 400,
                                            "sk-d1-p2": 400},
                "mock_error_body": {"model": "d1-model"}})
            elapsed = time.monotonic() - start
            rid, n, st = latest_attempts(db_path, "d1-model")
            rows = attempt_detail(db_path, rid)
            assert status == 200, f"D1 status {status}"
            assert st == [400, 200] and n == 2, f"D1 chain {st} attempts {n}"
            assert rows[0][1] == rows[1][1], f"D1 must retry the same key: {rows}"
            assert elapsed >= 0.95, f"D1 retry must wait ~1s, took {elapsed:.2f}s"
            print(f"D1 OK: opaque 400 retried on the same key after "
                  f"{elapsed:.2f}s -> 200 ({st})")

            # D2: the same-key retry also gets the opaque 400.  The request is
            # terminal: exactly two attempts on one key, no fallback.
            start = time.monotonic()
            status = send(proxy_port, "tb-d2", {
                **common, "model": "d2-model", "stream": False,
                "mock_status_once_by_key": {"sk-d2-p1": 400,
                                            "sk-d2-p2": 400},
                "mock_status_by_key": {"sk-d2-p1": 400, "sk-d2-p2": 400,
                                       "sk-d2-d": 200},
                "mock_error_body": {"model": "d2-model"}})
            elapsed = time.monotonic() - start
            rid, n, st = latest_attempts(db_path, "d2-model")
            rows = attempt_detail(db_path, rid)
            assert status == 400, f"D2 status {status}"
            assert st == [400, 400] and n == 2, f"D2 chain {st} attempts {n}"
            assert rows[0][1] == rows[1][1], f"D2 must stay on one key: {rows}"
            assert elapsed >= 0.95, f"D2 retry must wait ~1s, took {elapsed:.2f}s"
            print(f"D2 OK: repeated opaque 400 stays terminal after "
                  f"{elapsed:.2f}s ({st})")

            # D3: a structured 400 is a request error — no retry, no backoff.
            start = time.monotonic()
            status = send(proxy_port, "tb-d3", {
                **common, "model": "d3-model", "stream": False,
                "mock_status": 400,
                "mock_error_body": {"error": {
                    "message": "bad request",
                    "type": "invalid_request_error"}}})
            elapsed = time.monotonic() - start
            rid, n, st = latest_attempts(db_path, "d3-model")
            assert status == 400, f"D3 status {status}"
            assert st == [400] and n == 1, f"D3 must not retry: {st} {n}"
            assert elapsed < 0.9, f"D3 must not sleep, took {elapsed:.2f}s"
            print(f"D3 OK: structured 400 is terminal without backoff ({st})")

            # D4: streaming pre-commit opaque 400 → same-key retry → complete
            # 200 stream.
            start = time.monotonic()
            status, text = send_path(
                proxy_port, "tb-d4", "/v1/chat/completions",
                {**common, "model": "d4-model", "stream": True,
                 "mock_status_once_by_key": {"sk-d4-p1": 400,
                                             "sk-d4-p2": 400},
                 "mock_error_body": {"model": "d4-model"}})
            elapsed = time.monotonic() - start
            rid, n, st = latest_attempts(db_path, "d4-model")
            rows = attempt_detail(db_path, rid)
            assert status == 200, f"D4 status {status}"
            assert "[DONE]" in text, f"D4 must complete the stream: {text[-200:]}"
            assert st == [400, 200] and n == 2, f"D4 chain {st} attempts {n}"
            assert rows[0][1] == rows[1][1], f"D4 must retry the same key: {rows}"
            assert elapsed >= 0.95, f"D4 retry must wait ~1s, took {elapsed:.2f}s"
            print(f"D4 OK: streaming opaque 400 retried on the same key after "
                  f"{elapsed:.2f}s -> 200 ({st})")

            # D5: the Anthropic /v1/messages wire uses the same rule.  The
            # one-shot is seeded out-of-band because the body flag would be a
            # converted request field; the opaque body itself still travels
            # through the passthrough path.
            ctrl(upstream_port, {"set_once": {"sk-d5-p1": 400}})
            status, text = send_path(
                proxy_port, "tb-d5", "/v1/messages",
                anthropic_body("d5-model",
                               {"mock_error_body": {"model": "d5-model"}}))
            ctrl(upstream_port, {"clear_once": ["sk-d5-p1"]})
            rid, n, st = latest_attempts(db_path, "d5-model")
            rows = attempt_detail(db_path, rid)
            assert status == 200, f"D5 status {status}"
            assert "event: message_stop" in text, (
                f"D5 must complete the stream: {text[-200:]}")
            assert st == [400, 200] and n == 2, f"D5 chain {st} attempts {n}"
            assert rows[0][1] == rows[1][1], f"D5 must retry the same key: {rows}"
            print(f"D5 OK: Anthropic wire opaque 400 retried on the same key ({st})")

            print("fallback matrix tests passed")
        finally:
            diagnostics = stop_process(proxy, check_returncode=False)
            if proxy.returncode not in (0, -15):
                print(diagnostics, file=sys.stderr)

    upstream.shutdown()
    upstream.server_close()


if __name__ == "__main__":
    main()
