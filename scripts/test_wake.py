#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Committed acceptance battery for proactive wake Phase 1 + Phase 2.

Run from the repository root with the fleet runtime:

    PY=python3   # any python with pytest + PyYAML
    $PY -m pytest scripts/test_wake.py -q

Every test is black-box at the CLI/store boundary except the evaluator-specific
URL cases, which monkeypatch fetch_url so the fixed allowlisted port is not a test
dependency.  Phase-2 tests run the tick in-process so the injectable seams
(sender.send_wake / sender.poll_receipt / observer.gateway_active_work) can be
monkeypatched — the battery never sends a real mesh message.
"""

from __future__ import annotations

import ast
import importlib.util
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
from datetime import datetime, timedelta
from pathlib import Path

import pytest
import yaml

sys.dont_write_bytecode = True

ROOT = Path(__file__).resolve().parents[1]
WAKE = ROOT / "bin" / "wake"
OBSERVER = ROOT / "scripts" / "wake-observer.py"


def run_wake(env, *args):
    return subprocess.run(
        [str(WAKE)] + [str(arg) for arg in args],
        capture_output=True,
        text=True,
        timeout=30,
        env=env,
    )


def run_observer(env):
    return subprocess.run(
        [sys.executable, str(OBSERVER), "--tick"],
        capture_output=True,
        text=True,
        timeout=30,
        env=env,
    )


def load_observer_module():
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    import hermes_wake.observer as module
    return module


def module_for_env(monkeypatch, env):
    for key in ("HERMES_HOME", "HERMES_PROFILE", "WAKE_STATE_DIR"):
        monkeypatch.setenv(key, env[key])
    return load_observer_module()


def clean_env():
    """Minimal subprocess environment: enough to run, without copying user secrets."""
    result = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", str(Path.home())),
    }
    for key in ("TMPDIR", "LANG", "LC_ALL", "LC_CTYPE"):
        if key in os.environ:
            result[key] = os.environ[key]
    return result


@pytest.fixture()
def env(tmp_path):
    home = tmp_path / "hermes-home"
    memories = home / "profiles" / "alice" / "memories"
    memories.mkdir(parents=True)
    state = tmp_path / "wake-state"
    result = clean_env()
    result.update(
        {
            "HERMES_HOME": str(home),
            "HERMES_PROFILE": "alice",
            "WAKE_STATE_DIR": str(state),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
    )
    return result


def state_dir(env):
    return Path(env["WAKE_STATE_DIR"])


def profile_dir(env):
    return Path(env["HERMES_HOME"]) / "profiles" / "alice"


def memory_path(env):
    return profile_dir(env) / "memories" / "MEMORY.md"


def predicates_file(env, agent="alice"):
    return state_dir(env) / "predicates" / (agent + ".yaml")


def write_seats(env, entries=None):
    if entries is None:
        entries = [
            {
                "agent": "alice",
                "profile_home": str(profile_dir(env)),
                "mesh_address": "alice",
                "mode": "observe",
            }
        ]
    state_dir(env).mkdir(parents=True, exist_ok=True)
    (state_dir(env) / "seats.yaml").write_text(
        yaml.safe_dump({"seats": entries}, sort_keys=False), encoding="utf-8"
    )


def read_log_rows(env):
    path = state_dir(env) / "wake-log.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def tick_ok(env):
    proc = run_observer(env)
    assert proc.returncode == 0, proc.stderr + proc.stdout
    return proc


def add_count(env, path, ident="memory", cap="3/7", pct="0.85", limit="20000"):
    return run_wake(
        env,
        "add",
        ident,
        "--type",
        "count_threshold",
        "--path",
        path,
        "--measure",
        "chars",
        "--limit",
        limit,
        "--pct",
        pct,
        "--cap",
        cap,
        "--do",
        "run memory-management in this session",
    )


def assert_added(proc):
    assert proc.returncode == 0, proc.stderr + proc.stdout
    assert "decision:" in proc.stdout


def set_mtime_seconds(path, seconds):
    ns = int(seconds * 1000000000)
    os.utime(path, ns=(ns, ns))


def test_add_types(env):
    memory = memory_path(env)
    memory.write_text("memory", encoding="utf-8")
    watched = profile_dir(env) / "memories" / "watched.txt"
    watched.write_text("watch", encoding="utf-8")

    commands = [
        (
            "mtime_one",
            ["--type", "mtime", "--path", watched, "--comparison", "after"],
        ),
        (
            "json_one",
            [
                "--type",
                "json_field",
                "--url",
                "http://127.0.0.1:8892/holding/alice",
                "--pointer",
                "/ids",
            ],
        ),
        (
            "endpoint_one",
            ["--type", "endpoint_body", "--url", "http://127.0.0.1:8892/state"],
        ),
        (
            "count_one",
            [
                "--type",
                "count_threshold",
                "--path",
                memory,
                "--measure",
                "chars",
                "--limit",
                "20000",
                "--pct",
                "0.85",
            ],
        ),
    ]
    for ident, type_args in commands:
        proc = run_wake(env, "add", ident, *type_args, "--cap", "1/7", "--do", "inspect it")
        assert_added(proc)

    listed = run_wake(env, "list")
    assert listed.returncode == 0, listed.stderr
    for ident, _ in commands:
        assert ident in listed.stdout
    data = yaml.safe_load(predicates_file(env).read_text(encoding="utf-8"))
    assert {item["type"] for item in data["predicates"].values()} == {
        "mtime",
        "json_field",
        "endpoint_body",
        "count_threshold",
    }


def test_refuse_unknown_type(env):
    proc = run_wake(env, "add", "bad", "--type", "file_changed", "--cap", "1/7", "--do", "x")
    assert proc.returncode == 2
    assert proc.stdout == ""
    for token in ("mtime", "json_field", "endpoint_body", "count_threshold", "wake example"):
        assert token in proc.stderr
    assert not predicates_file(env).exists()


def test_refuse_bounds(env):
    memory = memory_path(env)
    memory.write_text("x" * 100, encoding="utf-8")

    def count_args(path=memory, cap="1/7", pct="0.85", limit="20000"):
        return [
            "add",
            "bad_bounds",
            "--type",
            "count_threshold",
            "--path",
            str(path),
            "--measure",
            "chars",
            "--limit",
            str(limit),
            "--pct",
            str(pct),
            "--cap",
            str(cap),
            "--do",
            "x",
        ]

    cases = [
        ("pct zero", count_args(pct="0")),
        ("pct one", count_args(pct="1")),
        ("limit zero", count_args(limit="0")),
        ("cap count zero", count_args(cap="0/7")),
        ("cap days zero", count_args(cap="1/0")),
        ("cap rate too high", count_args(cap="25/1")),
        (
            "path outside",
            count_args(path=Path(os.environ.get("TMPDIR", "/tmp")) / "not-in-alice-profile"),
        ),
        (
            "url not allowlisted",
            [
                "add",
                "bad_bounds",
                "--type",
                "count_threshold",
                "--url",
                "http://example.com/source",
                "--measure",
                "chars",
                "--limit",
                "20000",
                "--pct",
                "0.85",
                "--cap",
                "1/7",
                "--do",
                "x",
            ],
        ),
        (
            "mtime days zero",
            [
                "add",
                "bad_bounds",
                "--type",
                "mtime",
                "--path",
                str(memory),
                "--comparison",
                "before",
                "--days",
                "0",
                "--cap",
                "1/7",
                "--do",
                "x",
            ],
        ),
    ]
    for label, args in cases:
        proc = run_wake(env, *args)
        assert proc.returncode == 2, label + ": " + proc.stdout + proc.stderr
        assert "example" in proc.stderr, label + ": refusal has no corrective example"
    assert not predicates_file(env).exists()


def test_wake_test_same_evaluator(env):
    memory = memory_path(env)
    memory.write_text("x" * 9, encoding="utf-8")
    proc = add_count(env, memory, "memory", cap="1/7", pct="0.8", limit="10")
    assert_added(proc)

    tested = run_wake(env, "test", "memory")
    assert tested.returncode == 0, tested.stderr
    lines = tested.stdout.splitlines()
    assert len(lines) == 2
    assert lines[0] == "decision: would_wake"
    assert lines[1] == "evidence: MEMORY.md 9/10 = 90% > 80%"
    assert not (state_dir(env) / "marks.observe.json").exists(), "wake test is read-only"

    write_seats(env)
    tick_ok(env)
    rows = read_log_rows(env)
    assert len(rows) == 1
    assert rows[0]["decision"] == "would_wake"
    assert rows[0]["evidence"] == lines[1][len("evidence: ") :]


def test_example_prints_4(env):
    proc = run_wake(env, "example")
    assert proc.returncode == 0, proc.stderr
    for typ in ("mtime", "json_field", "endpoint_body", "count_threshold"):
        assert "--type " + typ in proc.stdout
    assert "memory_md_over_85" in proc.stdout
    assert "memories/MEMORY.md" in proc.stdout


def test_enable_disable(env):
    memory = memory_path(env)
    memory.write_text("x" * 9, encoding="utf-8")
    proc = add_count(env, memory, "memory", cap="1/7", pct="0.8", limit="10")
    assert_added(proc)

    disabled = run_wake(env, "disable", "memory")
    assert disabled.returncode == 0, disabled.stderr
    data = yaml.safe_load(predicates_file(env).read_text(encoding="utf-8"))
    assert data["predicates"]["memory"]["enabled"] is False
    tested = run_wake(env, "test", "memory")
    assert tested.stdout.splitlines()[0] == "decision: disabled"

    write_seats(env)
    tick_ok(env)
    assert read_log_rows(env) == []

    enabled = run_wake(env, "enable", "memory")
    assert enabled.returncode == 0, enabled.stderr
    data = yaml.safe_load(predicates_file(env).read_text(encoding="utf-8"))
    assert data["predicates"]["memory"]["enabled"] is True
    capped = run_wake(env, "cap", "memory", "2", "30")
    assert capped.returncode == 0, capped.stderr
    data = yaml.safe_load(predicates_file(env).read_text(encoding="utf-8"))
    assert data["predicates"]["memory"]["cap"] == {"count": 2, "days": 30}
    tick_ok(env)
    rows = read_log_rows(env)
    assert len(rows) == 1
    assert rows[0]["decision"] == "would_wake"


def test_count_threshold_edges(env):
    memory = memory_path(env)
    memory.write_text("x" * 17541, encoding="utf-8")
    proc = add_count(env, memory, "memory", cap="3/7")
    assert_added(proc)
    write_seats(env)

    tick_ok(env)
    rows = read_log_rows(env)
    assert len(rows) == 1
    assert rows[0]["decision"] == "would_wake"
    assert rows[0]["evidence"] == "MEMORY.md 17541/20000 = 88% > 85%"

    tick_ok(env)
    assert len(read_log_rows(env)) == 1, "staying over the threshold must not re-fire"

    memory.write_text("x" * 1000, encoding="utf-8")
    tick_ok(env)
    assert len(read_log_rows(env)) == 1, "dropping below the threshold is not a wake"

    memory.write_text("x" * 18000, encoding="utf-8")
    tick_ok(env)
    rows = read_log_rows(env)
    assert len(rows) == 2, "the next crossing after re-arming must fire"
    assert rows[-1]["decision"] == "would_wake"
    assert rows[-1]["evidence"] == "MEMORY.md 18000/20000 = 90% > 85%"

    module = load_observer_module()
    unicode_path = profile_dir(env) / "memories" / "unicode.txt"
    unicode_path.write_text("é", encoding="utf-8")
    chars = module.evaluate_declaration(
        "chars",
        {"type": "count_threshold", "params": {"path": str(unicode_path), "measure": "chars", "limit": 2, "pct": 0.5}},
        "alice",
        None,
    )
    assert "unicode.txt 1/2 = 50% <= 50%" == chars["evidence"]
    bytes_result = module.evaluate_declaration(
        "bytes",
        {"type": "count_threshold", "params": {"path": str(unicode_path), "measure": "bytes", "limit": 4, "pct": 0.5}},
        "alice",
        None,
    )
    assert "unicode.txt 2/4 = 50% <= 50%" == bytes_result["evidence"]
    lines_path = profile_dir(env) / "memories" / "lines.txt"
    lines_path.write_text("a\nb\n", encoding="utf-8")
    lines = module.evaluate_declaration(
        "lines",
        {"type": "count_threshold", "params": {"path": str(lines_path), "measure": "lines", "limit": 4, "pct": 0.5}},
        "alice",
        None,
    )
    assert "lines.txt 2/4 = 50% <= 50%" == lines["evidence"], "a terminal newline adds no line"


def test_mtime_after_before(env):
    after = profile_dir(env) / "memories" / "after.txt"
    before = profile_dir(env) / "memories" / "before.txt"
    after.write_text("after", encoding="utf-8")
    before.write_text("before", encoding="utf-8")
    set_mtime_seconds(after, time.time() - 100)
    set_mtime_seconds(before, time.time() - 3 * 86400)

    proc = run_wake(
        env,
        "add",
        "after",
        "--type",
        "mtime",
        "--path",
        after,
        "--comparison",
        "after",
        "--cap",
        "4/7",
        "--do",
        "inspect after",
    )
    assert_added(proc)
    proc = run_wake(
        env,
        "add",
        "before",
        "--type",
        "mtime",
        "--path",
        before,
        "--comparison",
        "before",
        "--days",
        "2",
        "--cap",
        "4/7",
        "--do",
        "inspect before",
    )
    assert_added(proc)
    write_seats(env)

    tick_ok(env)
    rows = read_log_rows(env)
    assert [row["predicate"] for row in rows] == ["before"], "mtime:after's first tick is only its baseline"
    assert re.match(r"mtime=.+ age=\d+d$", rows[0]["evidence"])

    set_mtime_seconds(after, time.time() - 90)
    tick_ok(env)
    rows = read_log_rows(env)
    assert len(rows) == 2
    assert rows[-1]["predicate"] == "after"

    tick_ok(env)
    assert len(read_log_rows(env)) == 2, "neither mtime form may repeat while its mark is unchanged"

    set_mtime_seconds(before, time.time())
    tick_ok(env)
    assert len(read_log_rows(env)) == 2, "a fresh before file does not fire"

    set_mtime_seconds(before, time.time() - 3 * 86400)
    tick_ok(env)
    rows = read_log_rows(env)
    assert len(rows) == 3, "before re-arms when the mtime moves and fires when it is stale again"
    assert rows[-1]["predicate"] == "before"


def test_json_field_added_only(monkeypatch, env):
    module = module_for_env(monkeypatch, env)
    payloads = [
        {"ids": [101, 102]},
        {"ids": [102, 101]},
        {"ids": [101]},
        {"ids": [101, 103]},
        {"ids": "a"},
        {"ids": "b"},
        {"other": 1},
    ]

    def fake_fetch(url):
        return json.dumps(payloads.pop(0)).encode("utf-8")

    monkeypatch.setattr(module, "fetch_url", fake_fetch)
    decl = {
        "type": "json_field",
        "params": {"url": "http://127.0.0.1:8892/holding/alice", "pointer": "/ids"},
    }

    mark = None
    result = module.evaluate_declaration("json", decl, "alice", mark)
    assert result["decision"] == "no_fire", "first evaluation stores the baseline"
    mark = result["mark"]

    result = module.evaluate_declaration("json", decl, "alice", mark)
    assert result["decision"] == "no_fire", "a reorder is not an addition"
    mark = result["mark"]

    result = module.evaluate_declaration("json", decl, "alice", mark)
    assert result["decision"] == "no_fire", "a removal is not an addition"
    mark = result["mark"]

    result = module.evaluate_declaration("json", decl, "alice", mark)
    assert result["decision"] == "would_wake", "a genuinely added list element fires"

    result = module.evaluate_declaration("json", decl, "alice", None)
    assert result["decision"] == "no_fire", "scalar first evaluation is a baseline"
    result = module.evaluate_declaration("json", decl, "alice", result["mark"])
    assert result["decision"] == "would_wake", "a scalar change fires"

    result = module.evaluate_declaration("json", decl, "alice", result["mark"])
    assert result["decision"] == "error", "an unresolvable pointer is an error"


def test_endpoint_body_sha(monkeypatch, env):
    module = module_for_env(monkeypatch, env)
    responses = [b"one", b"two", module.SourceError("HTTP 503")]

    def fake_fetch(url):
        item = responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    real_fetch = module.fetch_url
    monkeypatch.setattr(module, "fetch_url", fake_fetch)
    decl = {"type": "endpoint_body", "params": {"url": "http://127.0.0.1:8892/state"}}

    first = module.evaluate_declaration("endpoint", decl, "alice", None)
    assert first["decision"] == "no_fire", "first evaluation stores the baseline"
    second = module.evaluate_declaration("endpoint", decl, "alice", first["mark"])
    assert second["decision"] == "would_wake"
    assert re.match(r"sha256=[0-9a-f]{16} was [0-9a-f]{16}$", second["evidence"])
    third = module.evaluate_declaration("endpoint", decl, "alice", second["mark"])
    assert third["decision"] == "error", "a non-2xx response is an error, not a fire"

    class RejectingOpener:
        @staticmethod
        def open(request, timeout):
            raise urllib.error.HTTPError(request.full_url, 503, "busy", {}, None)

    monkeypatch.setattr(module, "fetch_url", real_fetch)
    monkeypatch.setattr(module, "_URL_OPENER", RejectingOpener)
    with pytest.raises(module.SourceError, match="HTTP 503"):
        module.fetch_url("http://127.0.0.1:8892/state")


def test_source_error_counts(monkeypatch, env):
    missing = profile_dir(env) / "memories" / "MISSING.md"
    proc = add_count(env, missing, "missing_file", cap="1/7", pct="0.8", limit="10")
    assert_added(proc)
    tested = run_wake(env, "test", "missing_file")
    assert tested.returncode == 0, tested.stderr
    assert tested.stdout.splitlines()[0] == "decision: error"

    data = yaml.safe_load(predicates_file(env).read_text(encoding="utf-8"))
    data["predicates"]["bad_url"] = {
        "type": "endpoint_body",
        "params": {"url": "http://127.0.0.1:8892/unreachable"},
        "kind": "W2S",
        "door": "main",
        "cap": {"count": 1, "days": 7},
        "do": "inspect endpoint",
        "enabled": True,
    }
    predicates_file(env).write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    write_seats(env)

    module = module_for_env(monkeypatch, env)

    def fail_fetch(url):
        raise module.SourceError("connection refused")

    monkeypatch.setattr(module, "fetch_url", fail_fetch)
    heartbeat = module.tick()
    rows = read_log_rows(env)
    assert len(rows) == 2
    assert {row["decision"] for row in rows} == {"error"}
    assert heartbeat["errors"] >= 1
    assert not any(row["decision"] == "would_wake" for row in rows)

    too_big = profile_dir(env) / "memories" / "too-big.bin"
    with too_big.open("wb") as fh:
        fh.seek(module.MAX_FILE_BYTES)
        fh.write(b"x")
    big = module.evaluate_declaration(
        "big",
        {"type": "count_threshold", "params": {"path": str(too_big), "measure": "bytes", "limit": module.MAX_FILE_BYTES * 2, "pct": 0.5}},
        "alice",
        None,
    )
    assert big["decision"] == "error", "a file over 8 MiB is an error"


def test_observe_no_send(monkeypatch, env):
    tree = ast.parse(OBSERVER.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            if (isinstance(func, ast.Name) and func.id == "mesh_send") or (
                isinstance(func, ast.Attribute) and func.attr == "mesh_send"
            ):
                raise AssertionError("observer source contains a mesh_send call")

    memory = memory_path(env)
    memory.write_text("x" * 9, encoding="utf-8")
    proc = add_count(env, memory, "memory", cap="1/7", pct="0.8", limit="10")
    assert_added(proc)
    write_seats(env)

    module = module_for_env(monkeypatch, env)
    sends = []
    monkeypatch.setattr(module, "mesh_send", lambda *args, **kwargs: sends.append((args, kwargs)), raising=False)
    module.tick()
    assert sends == []

    rows = read_log_rows(env)
    assert len(rows) == 1
    row = rows[0]
    assert row["decision"] == "would_wake"
    assert row["decision"] != "wake"
    assert set(row) == {"ts", "agent", "predicate", "decision", "evidence", "message_id", "door", "would_suppress", "via"}
    assert row["message_id"] is None
    assert row["would_suppress"] is None


def test_cap_would_suppress(env, tmp_path):
    memory = memory_path(env)
    memory.write_text("x" * 9, encoding="utf-8")
    proc = add_count(env, memory, "memory", cap="1/7", pct="0.8", limit="10")
    assert_added(proc)
    write_seats(env)

    tick_ok(env)
    memory.write_text("x", encoding="utf-8")
    tick_ok(env)
    memory.write_text("x" * 9, encoding="utf-8")
    tick_ok(env)
    rows = read_log_rows(env)
    assert len(rows) == 2
    assert rows[0]["would_suppress"] is None
    assert rows[1]["would_suppress"] == "cap"

    env2 = env.copy()
    env2["WAKE_STATE_DIR"] = str(tmp_path / "slid-state")
    proc = add_count(env2, memory, "memory", cap="1/7", pct="0.8", limit="10")
    assert_added(proc)
    write_seats(env2)
    old_ts = (datetime.now().astimezone() - timedelta(days=8)).isoformat()
    log_path = state_dir(env2) / "wake-log.jsonl"
    with log_path.open("a", encoding="utf-8") as fh:
        fh.write(
            json.dumps(
                {
                    "ts": old_ts,
                    "agent": "alice",
                    "predicate": "memory",
                    "decision": "would_wake",
                    "evidence": "seeded outside the window",
                    "message_id": None,
                    "door": "main",
                    "would_suppress": None,
                }
            )
            + "\n"
        )
    tick_ok(env2)
    rows = read_log_rows(env2)
    assert rows[-1]["decision"] == "would_wake"
    assert rows[-1]["would_suppress"] is None, "the cap opens again after the rolling window slides"


def test_heartbeat_overwrite(env):
    memory = memory_path(env)
    memory.write_text("x" * 9, encoding="utf-8")
    proc = add_count(env, memory, "memory", cap="1/7", pct="0.8", limit="10")
    assert_added(proc)
    write_seats(env)
    heartbeat_path = state_dir(env) / "heartbeat.json"
    state_dir(env).mkdir(parents=True, exist_ok=True)
    heartbeat_path.write_text('{"sentinel":true}\n', encoding="utf-8")

    tick_ok(env)
    heartbeat = json.loads(heartbeat_path.read_text(encoding="utf-8"))
    assert set(heartbeat) == {"ts", "seats", "predicates", "fired", "sent", "errors", "via"}
    assert heartbeat["seats"] == 1
    assert heartbeat["predicates"] == 1
    assert heartbeat["fired"] == 1
    assert heartbeat["sent"] == 0
    assert heartbeat["errors"] == 0
    assert "sentinel" not in heartbeat

    heartbeat_path.write_text('{"sentinel":true}\n', encoding="utf-8")
    tick_ok(env)
    heartbeat = json.loads(heartbeat_path.read_text(encoding="utf-8"))
    assert set(heartbeat) == {"ts", "seats", "predicates", "fired", "sent", "errors", "via"}
    assert heartbeat["sent"] == 0


def test_tick_provenance(monkeypatch, env):
    """A wake-log row and the heartbeat both carry where the tick was launched from."""
    memory = memory_path(env)
    memory.write_text("x" * 9, encoding="utf-8")
    proc = add_count(env, memory, "memory", cap="1/7", pct="0.8", limit="10")
    assert_added(proc)
    write_seats(env)

    module = module_for_env(monkeypatch, env)
    monkeypatch.setattr(module.os, "getppid", lambda: 1)
    assert module.tick_origin() == "launchd", "a tick whose parent is launchd is a launchd tick"
    monkeypatch.setattr(module.os, "getppid", lambda: 4242)
    assert module.tick_origin() == "manual", "any other parent is a manual tick"

    monkeypatch.setattr(module, "tick_origin", lambda: "launchd")
    heartbeat = module.tick()

    rows = read_log_rows(env)
    assert len(rows) == 1
    assert rows[0]["via"] == "launchd"
    assert heartbeat["via"] == "launchd"
    on_disk = json.loads((state_dir(env) / "heartbeat.json").read_text(encoding="utf-8"))
    assert on_disk["via"] == "launchd"


def test_seats_filter(env):
    memory = memory_path(env)
    memory.write_text("x" * 9, encoding="utf-8")
    proc = add_count(env, memory, "memory", cap="1/7", pct="0.8", limit="10")
    assert_added(proc)
    source = predicates_file(env).read_bytes()
    predicates_file(env, "other").write_bytes(source)
    predicates_file(env, "michi").write_bytes(source)
    write_seats(
        env,
        [
            {"agent": "alice", "profile_home": str(profile_dir(env)), "mesh_address": "alice", "mode": "observe"},
            {"agent": "other", "profile_home": "/tmp/other", "mesh_address": "other", "mode": "off"},
        ],
    )

    tick_ok(env)
    rows = read_log_rows(env)
    assert rows
    assert {row["agent"] for row in rows} == {"alice"}
    heartbeat = json.loads((state_dir(env) / "heartbeat.json").read_text(encoding="utf-8"))
    assert heartbeat["seats"] == 1


def test_three_meaningless_flags(env):
    memory = memory_path(env)
    memory.write_text("x" * 9, encoding="utf-8")
    for ident in ("suspended", "control"):
        proc = add_count(env, memory, ident, cap="2/7", pct="0.8", limit="10")
        assert_added(proc)

    for _ in range(3):
        proc = run_wake(env, "flag", "suspended", "--why", "meaningless")
        assert proc.returncode == 0, proc.stderr
    for why in ("meaningless", "meaningless", "stale"):
        proc = run_wake(env, "flag", "control", "--why", why)
        assert proc.returncode == 0, proc.stderr

    write_seats(env)
    tick_ok(env)
    tick_ok(env)
    rows = read_log_rows(env)
    suspended_rows = [row for row in rows if row["predicate"] == "suspended"]
    control_rows = [row for row in rows if row["predicate"] == "control"]
    assert len(suspended_rows) == 1, "a suppression is logged once per arming, not every tick"
    assert suspended_rows[0]["decision"] == "suppressed:flags"
    assert not any(row["decision"] == "would_wake" for row in suspended_rows)
    assert [row["decision"] for row in control_rows] == ["would_wake"], "only meaningless flags count"

    enabled = run_wake(env, "enable", "suspended")
    assert enabled.returncode == 0, enabled.stderr
    tick_ok(env)
    rows = read_log_rows(env)
    suspended_rows = [row for row in rows if row["predicate"] == "suspended"]
    assert suspended_rows[-1]["decision"] == "would_wake", "wake enable moves updated_at past the flags"


def test_duplicate_id_refused(env):
    memory = memory_path(env)
    memory.write_text("x", encoding="utf-8")
    proc = add_count(env, memory, "memory")
    assert_added(proc)
    before = predicates_file(env).read_bytes()
    duplicate = add_count(env, memory, "memory")
    assert duplicate.returncode == 2
    assert "already exists" in duplicate.stderr
    assert predicates_file(env).read_bytes() == before


def test_list_json_shape(env):
    memory = memory_path(env)
    memory.write_text("x", encoding="utf-8")
    proc = add_count(env, memory, "memory", cap="1/7")
    assert_added(proc)

    human = run_wake(env, "list")
    assert human.returncode == 0, human.stderr
    assert "observer last tick: never — not running" in human.stdout
    assert "0/1 in 7d — next allowed now" in human.stdout

    listed = run_wake(env, "list", "--json")
    assert listed.returncode == 0, listed.stderr
    data = json.loads(listed.stdout)
    assert set(data) == {"agent", "declarations_file", "predicates", "observer"}
    assert data["agent"] == "alice"
    assert len(data["predicates"]) == 1
    pred = data["predicates"][0]
    assert set(pred) == {"id", "type", "enabled", "state", "cap", "last_evaluated", "last_fired", "flags"}
    assert pred["id"] == "memory"
    assert pred["type"] == "count_threshold"
    assert pred["enabled"] is True
    assert pred["state"] == "enabled"
    assert set(pred["cap"]) == {"count", "days", "used", "next_allowed"}
    assert pred["cap"] == {"count": 1, "days": 7, "used": 0, "next_allowed": "now"}
    assert set(data["observer"]) == {"last_tick", "age_s", "running"}
    assert data["observer"] == {"last_tick": None, "age_s": None, "running": False}

    unknown = run_wake(env, "test", "unknown")
    assert unknown.returncode == 2
    assert unknown.stdout == ""
    assert "decision:" not in unknown.stderr

    broken_data = yaml.safe_load(predicates_file(env).read_text(encoding="utf-8"))
    broken_data["predicates"]["broken"] = {
        "type": "count_threshold",
        "params": {"path": str(memory), "measure": "chars", "limit": 100, "pct": 0.5},
        "kind": "W2S",
        "door": "main",
        "do": "missing cap",
        "enabled": True,
    }
    predicates_file(env).write_text(yaml.safe_dump(broken_data, sort_keys=False), encoding="utf-8")
    invalid_test = run_wake(env, "test", "broken")
    assert invalid_test.returncode == 2
    assert invalid_test.stdout == ""
    invalid_list = run_wake(env, "list", "--json")
    invalid_pred = [row for row in json.loads(invalid_list.stdout)["predicates"] if row["id"] == "broken"][0]
    assert invalid_pred["state"] == "invalid"
    human_invalid = run_wake(env, "list")
    assert "broken — invalid — cap is missing" in human_invalid.stdout


def test_profile_path_rules(tmp_path):
    def make_env(home, state):
        result = clean_env()
        result.update(
            {
                "HERMES_HOME": str(home),
                "HERMES_PROFILE": "alice",
                "WAKE_STATE_DIR": str(state),
                "PYTHONDONTWRITEBYTECODE": "1",
            }
        )
        return result

    def count_command(memory, ident="memory"):
        return (
            "add",
            ident,
            "--type",
            "count_threshold",
            "--path",
            str(memory),
            "--measure",
            "chars",
            "--limit",
            "100",
            "--pct",
            "0.5",
            "--cap",
            "1/7",
            "--do",
            "inspect memory",
        )

    real_profile = tmp_path / "real-alice"
    real_memory = real_profile / "memories" / "MEMORY.md"
    real_memory.parent.mkdir(parents=True)
    real_memory.write_text("x", encoding="utf-8")
    symlink_home = tmp_path / "symlink-home"
    (symlink_home / "profiles").mkdir(parents=True)
    os.symlink(str(real_profile), str(symlink_home / "profiles" / "alice"))
    symlink_env = make_env(symlink_home, tmp_path / "symlink-state")
    linked_memory = symlink_home / "profiles" / "alice" / "memories" / "MEMORY.md"
    proc = run_wake(symlink_env, *count_command(linked_memory))
    assert proc.returncode == 0, "a symlinked profile is legal through realpath: " + proc.stderr

    traversal_home = tmp_path / "traversal-home"
    alice = traversal_home / "profiles" / "alice" / "memories"
    other = traversal_home / "profiles" / "other" / "memories"
    alice.mkdir(parents=True)
    other.mkdir(parents=True)
    (other / "MEMORY.md").write_text("secret sibling", encoding="utf-8")
    traversal_env = make_env(traversal_home, tmp_path / "traversal-state")
    traversal = traversal_home / "profiles" / "alice" / ".." / "other" / "memories" / "MEMORY.md"
    proc = run_wake(traversal_env, *count_command(traversal))
    assert proc.returncode == 2
    assert "outside" in proc.stderr
    assert not (tmp_path / "traversal-state" / "predicates" / "alice.yaml").exists()

    unset_env = make_env(traversal_home, tmp_path / "unset-state")
    unset_env.pop("HERMES_PROFILE", None)
    proc = run_wake(unset_env, *count_command(alice / "MEMORY.md"))
    assert proc.returncode == 2
    assert "HERMES_PROFILE" in proc.stderr

    override_home = tmp_path / "override-home"
    override_memory = override_home / "profiles" / "alice" / "memories" / "MEMORY.md"
    override_memory.parent.mkdir(parents=True)
    override_memory.write_text("x", encoding="utf-8")
    override_env = make_env(override_home, tmp_path / "override-state")
    proc = run_wake(override_env, *count_command(override_memory))
    assert proc.returncode == 0, "HERMES_HOME makes the temp profile legal: " + proc.stderr

    # rev4: a Hermes session sets HERMES_HOME to the profile dir itself. That dir IS the
    # agent's profile root, so her own MEMORY.md is legal and a sibling agent is still refused.
    session_home = tmp_path / "session-home" / "profiles" / "alice"
    session_memory = session_home / "memories" / "MEMORY.md"
    session_memory.parent.mkdir(parents=True)
    session_memory.write_text("x", encoding="utf-8")
    session_sibling = tmp_path / "session-home" / "profiles" / "other" / "memories"
    session_sibling.mkdir(parents=True)
    (session_sibling / "MEMORY.md").write_text("secret sibling", encoding="utf-8")
    session_env = make_env(session_home, tmp_path / "session-state")
    proc = run_wake(session_env, *count_command(session_memory, "memory_in_session"))
    assert proc.returncode == 0, (
        "HERMES_HOME naming the agent's profile dir is that profile root: " + proc.stderr
    )

    session_traversal = session_home / ".." / "other" / "memories" / "MEMORY.md"
    session_traversal_env = make_env(session_home, tmp_path / "session-traversal-state")
    proc = run_wake(session_traversal_env, *count_command(session_traversal, "session_traversal"))
    assert proc.returncode == 2
    assert "outside" in proc.stderr
    assert not (tmp_path / "session-traversal-state" / "predicates" / "alice.yaml").exists()

    # the basename is not enough on its own: the parent must be a profiles/ directory.
    stray_home = tmp_path / "not-profiles" / "alice"
    stray_memory = stray_home / "memories" / "MEMORY.md"
    stray_memory.parent.mkdir(parents=True)
    stray_memory.write_text("x", encoding="utf-8")
    stray_env = make_env(stray_home, tmp_path / "stray-state")
    proc = run_wake(stray_env, *count_command(stray_memory, "memory_outside_profiles"))
    assert proc.returncode == 2
    assert "outside" in proc.stderr


# ---------------------------------------------------------------------------
# Phase 2 — live W2S wakes (WO-20261223-6, SPEC rev4)
#
# All live ticks run in-process via module_for_env + module.tick(); every send
# goes through the injectable seams (sender.send_wake / sender.poll_receipt)
# and the idle gate through observer.gateway_active_work — nothing touches the
# mesh, the control socket or a real profile.
# ---------------------------------------------------------------------------


def live_seat(env, **over):
    seat = {
        "agent": "alice",
        "profile_home": str(profile_dir(env)),
        "mesh_address": "alice",
        "mode": "live",
    }
    seat.update(over)
    return seat


def write_global_config(env, extra):
    config = Path(env["HERMES_HOME"]) / "config.yaml"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(
        yaml.safe_dump({"platforms": {"mesh": {"extra": extra}}}, sort_keys=False),
        encoding="utf-8",
    )


def write_profile_config(env, extra):
    config = profile_dir(env) / "config.yaml"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(
        yaml.safe_dump({"platforms": {"mesh": {"extra": extra}}}, sort_keys=False),
        encoding="utf-8",
    )


def prepare_live(monkeypatch, module, units=None, gate=None, send=None, poll=None):
    """Bind the live seams for one in-process tick.

    Returns {"send": [...], "poll": [...]} call recorders. `units` is the
    active-work list the gate answers (or `gate` replaces the whole seam);
    `send` / `poll` replace the default ok-send / absent-answer fakes.
    """
    if gate is not None:
        monkeypatch.setattr(module, "gateway_active_work", gate)
    else:
        monkeypatch.setattr(module, "gateway_active_work", lambda profile_dir: (units or [], None))

    sends = []

    def fake_send(seat, message, door, task_id):
        sends.append({"seat": dict(seat), "message": message, "door": door, "task_id": task_id})
        if send is not None:
            return send(seat, message, door, task_id)
        return True, task_id, ""

    monkeypatch.setattr(module.sender, "send_wake", fake_send)

    polls = []

    def fake_poll(seat, task_id):
        polls.append({"seat": dict(seat), "task_id": task_id})
        if poll is not None:
            return poll(seat, task_id)
        return {"answer": "absent"}

    monkeypatch.setattr(module.sender, "poll_receipt", fake_poll)
    return {"send": sends, "poll": polls}


def live_marks(env):
    path = state_dir(env) / "marks.json"
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def read_receipt_rows(env):
    path = state_dir(env) / "wake-receipts.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def seed_log_row(env, **fields):
    row = {
        "ts": datetime.now().astimezone().isoformat(),
        "agent": "alice",
        "predicate": "memory",
        "decision": "wake",
        "evidence": "seeded",
        "message_id": None,
        "door": "main",
        "would_suppress": None,
    }
    row.update(fields)
    state_dir(env).mkdir(parents=True, exist_ok=True)
    with (state_dir(env) / "wake-log.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row) + "\n")
    return row


def live_setup(env, monkeypatch, cap="1/7", **seams):
    """Predicates + seats + global target_session + seams for a live alice."""
    module = module_for_env(monkeypatch, env)
    memory = memory_path(env)
    memory.write_text("x" * 9, encoding="utf-8")
    proc = add_count(env, memory, "memory", cap=cap, pct="0.8", limit="10")
    assert_added(proc)
    write_seats(env, [live_seat(env)])
    write_global_config(env, {"target_session": "telegram:dm:7945905361"})
    calls = prepare_live(monkeypatch, module, **seams)
    return module, memory, calls


def rearm(module, env, memory, under="x", over=None):
    """Drive a count_threshold condition false then true again (two ticks)."""
    memory.write_text(under, encoding="utf-8")
    module.tick()
    memory.write_text(over if over is not None else "x" * 9, encoding="utf-8")
    module.tick()


def test_live_send_once(monkeypatch, env):
    module, _memory, calls = live_setup(env, monkeypatch)
    heartbeat = module.tick()

    assert len(calls["send"]) == 1
    call = calls["send"][0]
    assert call["seat"]["agent"] == "alice"
    assert call["seat"]["mesh_address"] == "alice"
    assert call["door"] == "main"
    assert call["task_id"]

    rows = read_log_rows(env)
    assert len(rows) == 1
    row = rows[0]
    assert row["decision"] == "wake"
    assert row["message_id"] == call["task_id"]
    assert row["door"] == "main"
    assert row["agent"] == "alice"
    assert row["predicate"] == "memory"
    assert heartbeat["sent"] == 1
    assert heartbeat["fired"] == 1
    assert heartbeat["errors"] == 0

    mark = live_marks(env)["alice"]["memory"]
    assert mark["armed"] is False, "a sent wake advances the edge-trigger mark"
    assert mark["pending"] == [{"task_id": call["task_id"], "ts": row["ts"]}]

    module.tick()
    assert len(calls["send"]) == 1, "the disarmed predicate does not send again"


def test_live_message_text(monkeypatch, env):
    module, _memory, calls = live_setup(env, monkeypatch)
    module.tick()
    assert calls["send"][0]["message"] == (
        "you have a turn: memory — ~/.hermes/fleet/state/wake/predicates/alice.yaml"
        "\ndo: run memory-management in this session"
    )


def test_live_sends_session_always(monkeypatch, env):
    module = module_for_env(monkeypatch, env)
    seat = live_seat(env)
    calls = []

    def fake_mesh_send(args, profile_dir):
        calls.append(args)
        return {"task_id": args["task_id"], "status": "delivered"}

    monkeypatch.setattr(module.sender, "_mesh_send", fake_mesh_send)
    ok, _tid, _reason = module.sender.send_wake(seat, "msg", "main", "tid-main")
    assert ok
    ok, _tid, _reason = module.sender.send_wake(seat, "msg", "work", "tid-work")
    assert ok
    assert calls[0]["session"] == "main", "session=<door> is passed even for main"
    assert calls[1]["session"] == "work"
    for call in calls:
        assert call["agent"] == "alice"
        assert call["action"] == "do"
        assert call["reply"] == "no"

    # and the observer hands the declared door straight through to the adapter
    memory = memory_path(env)
    memory.write_text("x" * 9, encoding="utf-8")
    proc = run_wake(
        env,
        "add",
        "work",
        "--type",
        "count_threshold",
        "--path",
        memory,
        "--measure",
        "chars",
        "--limit",
        "10",
        "--pct",
        "0.8",
        "--cap",
        "1/7",
        "--door",
        "work",
        "--do",
        "inspect work",
    )
    assert_added(proc)
    write_seats(env, [live_seat(env)])
    write_profile_config(env, {"session_map": {"work": "telegram:group:-42"}})
    sends = prepare_live(monkeypatch, module)
    module.tick()
    assert [call["door"] for call in sends["send"]] == ["work"]


def test_idle_gate_busy(monkeypatch, env):
    module, _memory, calls = live_setup(
        env,
        monkeypatch,
        units=[{"kind": "chat", "session": "agent:main:telegram:dm:7945905361"}],
    )
    heartbeat = module.tick()

    assert calls["send"] == []
    rows = read_log_rows(env)
    assert len(rows) == 1
    assert rows[0]["decision"] == "suppressed:busy"
    assert heartbeat["sent"] == 0
    assert heartbeat["fired"] == 1, "a suppressed crossing still counts as fired"

    mark = live_marks(env)["alice"]["memory"]
    assert mark.get("armed", True) is True, "a suppression does not advance the mark"
    assert mark["suppression_logged"] == ["suppressed:busy"]

    module.tick()
    assert len(read_log_rows(env)) == 1, "a suppression is logged once per arming"


def test_idle_gate_sessionless_never_blocks(monkeypatch, env):
    module, _memory, calls = live_setup(
        env,
        monkeypatch,
        units=[{"kind": "cron"}, {"kind": "api"}, {"kind": "deferred"}],
    )
    module.tick()
    assert len(calls["send"]) == 1
    assert read_log_rows(env)[-1]["decision"] == "wake"


def test_idle_gate_fail_closed(monkeypatch, env):
    module, memory, calls = live_setup(
        env,
        monkeypatch,
        gate=lambda profile_dir: (None, "control socket timed out"),
    )
    module.tick()
    assert calls["send"] == []
    rows = read_log_rows(env)
    assert len(rows) == 1
    assert rows[0]["decision"] == "suppressed:busy"
    assert "gate unavailable" in rows[0]["evidence"]

    def raising_gate(profile_dir):
        raise OSError("socket missing")

    monkeypatch.setattr(module, "gateway_active_work", raising_gate)
    rearm(module, env, memory)
    rows = read_log_rows(env)
    busy = [row for row in rows if row["decision"] == "suppressed:busy"]
    assert len(busy) == 2, "a raising gate seam fails closed too"
    assert calls["send"] == []


def test_idle_gate_key_from_config(monkeypatch, env):
    module, memory, calls = live_setup(env, monkeypatch, cap="3/7")
    write_profile_config(env, {"target_session": "telegram:dm:SPECIAL"})

    monkeypatch.setattr(
        module,
        "gateway_active_work",
        lambda profile_dir: ([{"kind": "chat", "session": "agent:main:telegram:dm:SPECIAL"}], None),
    )
    module.tick()
    assert calls["send"] == []
    assert read_log_rows(env)[-1]["decision"] == "suppressed:busy"

    monkeypatch.setattr(
        module,
        "gateway_active_work",
        lambda profile_dir: ([{"kind": "chat", "session": "agent:main:telegram:dm:OTHER"}], None),
    )
    rearm(module, env, memory)
    assert len(calls["send"]) == 1, "a unit holding another session's key does not block"

    write_profile_config(env, {})
    monkeypatch.setattr(
        module,
        "gateway_active_work",
        lambda profile_dir: ([{"kind": "chat", "session": "agent:main:telegram:dm:7945905361"}], None),
    )
    rearm(module, env, memory)
    assert read_log_rows(env)[-1]["decision"] == "suppressed:busy", (
        "profile without target_session falls back to the global config"
    )


def test_door_unmapped_no_fallback(monkeypatch, env):
    module = module_for_env(monkeypatch, env)
    memory = memory_path(env)
    memory.write_text("x" * 9, encoding="utf-8")
    proc = run_wake(
        env,
        "add",
        "work",
        "--type",
        "count_threshold",
        "--path",
        memory,
        "--measure",
        "chars",
        "--limit",
        "10",
        "--pct",
        "0.8",
        "--cap",
        "1/7",
        "--door",
        "work",
        "--do",
        "inspect work",
    )
    assert_added(proc)
    proc = add_count(env, memory, "memory", cap="1/7", pct="0.8", limit="10")
    assert_added(proc)
    write_seats(env, [live_seat(env)])
    write_global_config(env, {"target_session": "telegram:dm:7945905361"})
    write_profile_config(
        env,
        {
            "target_session": "telegram:dm:7945905361",
            "session_map": {"main": "telegram:dm:999"},
        },
    )
    calls = prepare_live(
        monkeypatch,
        module,
        units=[{"kind": "chat", "session": "agent:main:telegram:dm:999"}],
    )
    module.tick()

    rows = read_log_rows(env)
    by_predicate = {row["predicate"]: row["decision"] for row in rows}
    assert by_predicate["work"] == "suppressed:door-unmapped"
    assert by_predicate["memory"] == "wake", (
        "door 'main' resolves target_session — never the session_map's 'main' entry"
    )
    assert len(calls["send"]) == 1
    assert calls["send"][0]["door"] == "main"


def test_send_failed_retries(monkeypatch, env):
    attempts = []

    def flaky(seat, message, door, task_id):
        attempts.append(task_id)
        if len(attempts) == 1:
            return False, task_id, "E-BUSY endpoint refused"
        return True, task_id, ""

    module, _memory, calls = live_setup(env, monkeypatch, send=flaky)
    heartbeat = module.tick()
    rows = read_log_rows(env)
    assert len(rows) == 1
    assert rows[0]["decision"] == "send_failed"
    assert "E-BUSY endpoint refused" in rows[0]["evidence"]
    assert heartbeat["errors"] == 1
    mark = live_marks(env)["alice"]["memory"]
    assert mark.get("armed", True) is True, "a send_failed does not advance the mark"
    assert mark["attempt_task_id"] == calls["send"][0]["task_id"], (
        "the mark holds the minted task_id so the retry reuses it"
    )

    heartbeat = module.tick()
    rows = read_log_rows(env)
    assert len(rows) == 2
    assert rows[-1]["decision"] == "wake", "the next tick sends again"
    assert heartbeat["sent"] == 1


def test_cap_counts_wake_rows_only(monkeypatch, env):
    seed_log_row(env, decision="would_wake")
    seed_log_row(env, decision="send_failed")
    module, memory, calls = live_setup(env, monkeypatch, cap="1/7")
    module.tick()
    assert len(calls["send"]) == 1, "would_wake and send_failed rows do not consume the live cap"
    assert read_log_rows(env)[-1]["decision"] == "wake"

    rearm(module, env, memory)
    rows = read_log_rows(env)
    assert rows[-1]["decision"] == "suppressed:cap", "the wake row itself does count"
    assert len(calls["send"]) == 1


def test_receipt_poll_terminal(monkeypatch, env):
    module, _memory, calls = live_setup(env, monkeypatch)
    module.tick()
    task_id = calls["send"][0]["task_id"]

    answers = [
        {"answer": "state", "state": "delivered", "session": "agent:main:telegram:dm:7945905361", "ambiguous": False},
        {"answer": "state", "state": "turn_started", "session": "agent:main:telegram:dm:7945905361", "ambiguous": False},
        {"answer": "state", "state": "turn_completed", "session": "agent:main:telegram:dm:7945905361", "ambiguous": False},
    ]

    def fake_poll(seat, task_id):
        calls["poll"].append(task_id)
        return answers.pop(0)

    monkeypatch.setattr(module.sender, "poll_receipt", fake_poll)
    for _ in range(3):
        module.tick()

    rows = read_receipt_rows(env)
    assert [row["state"] for row in rows] == ["delivered", "turn_started", "turn_completed"]
    for row in rows:
        assert row["message_id"] == task_id
        assert row["agent"] == "alice"
        assert row["predicate"] == "memory"
        assert row["session"] == "agent:main:telegram:dm:7945905361"
        assert row["ambiguous"] is False

    assert live_marks(env)["alice"]["memory"]["pending"] == [], "terminal drops the entry"
    module.tick()
    assert calls["poll"].count(task_id) == 3, "polling stops at the terminal state"


def test_receipt_poll_terminal_turn_aborted(monkeypatch, env):
    """AC-11 names both terminal states; turn_aborted needs its own leg or
    dropping it from RECEIPT_TERMINAL_STATES leaves the selection green."""
    module, _memory, calls = live_setup(env, monkeypatch)
    module.tick()
    task_id = calls["send"][0]["task_id"]

    answers = [
        {"answer": "state", "state": "delivered", "session": "agent:main:telegram:dm:7945905361", "ambiguous": False},
        {"answer": "state", "state": "turn_aborted", "session": "agent:main:telegram:dm:7945905361", "ambiguous": True},
    ]

    def fake_poll(seat, task_id):
        calls["poll"].append(task_id)
        if answers:
            return answers.pop(0)
        return {"answer": "state", "state": "turn_aborted", "session": "agent:main:telegram:dm:7945905361", "ambiguous": True}

    monkeypatch.setattr(module.sender, "poll_receipt", fake_poll)
    for _ in range(2):
        module.tick()

    rows = read_receipt_rows(env)
    assert [row["state"] for row in rows] == ["delivered", "turn_aborted"]
    for row in rows:
        assert row["message_id"] == task_id
        assert row["agent"] == "alice"
        assert row["predicate"] == "memory"
        assert row["session"] == "agent:main:telegram:dm:7945905361"
    assert rows[1]["ambiguous"] is True

    assert live_marks(env)["alice"]["memory"]["pending"] == [], "turn_aborted drops the entry"
    module.tick()
    assert calls["poll"].count(task_id) == 2, "polling stops at turn_aborted"


def test_receipt_poll_unknown_after_T(monkeypatch, env):
    module, _memory, calls = live_setup(env, monkeypatch)
    t0 = datetime.now().astimezone()
    module.tick(now=t0)
    task_id = calls["send"][0]["task_id"]

    module.tick(now=t0 + timedelta(minutes=16))
    rows = read_receipt_rows(env)
    assert len(rows) == 1
    assert rows[0]["state"] == "unknown"
    assert rows[0]["message_id"] == task_id
    assert calls["poll"] == [], "an entry past T expires without another poll"
    assert live_marks(env)["alice"]["memory"]["pending"] == []


def test_live_edge_no_refire(monkeypatch, env):
    module, memory, calls = live_setup(env, monkeypatch, cap="3/7")
    module.tick()
    assert len(calls["send"]) == 1

    module.tick()
    assert len(calls["send"]) == 1, "staying above the threshold does not re-fire"

    memory.write_text("x", encoding="utf-8")
    module.tick()
    assert len(calls["send"]) == 1

    memory.write_text("x" * 9, encoding="utf-8")
    module.tick()
    assert len(calls["send"]) == 2, "the next crossing after re-arming sends again"
    assert [row["decision"] for row in read_log_rows(env)] == ["wake", "wake"]
    assert len(live_marks(env)["alice"]["memory"]["pending"]) == 2


def test_observe_unchanged_no_send(monkeypatch, env):
    """AC-14's leg hooks the injectable seam sender.send_wake — an observe seat
    must never reach it, however the live branch changes (gate 2 note). The gate
    path is held fully open so a mutant that drops the mode check DOES reach the
    seam (and goes red)."""
    module = module_for_env(monkeypatch, env)
    memory = memory_path(env)
    memory.write_text("x" * 9, encoding="utf-8")
    proc = add_count(env, memory, "memory", cap="1/7", pct="0.8", limit="10")
    assert_added(proc)
    write_seats(env)
    write_global_config(env, {"target_session": "telegram:dm:7945905361"})

    sends = []
    polls = []
    monkeypatch.setattr(
        module.sender, "send_wake", lambda *a, **k: sends.append((a, k)) or (True, "x", "")
    )
    monkeypatch.setattr(
        module.sender, "poll_receipt", lambda *a, **k: polls.append((a, k)) or {"answer": "absent"}
    )
    monkeypatch.setattr(module, "gateway_active_work", lambda profile_dir: ([], None))
    heartbeat = module.tick()

    assert sends == []
    assert polls == []
    rows = read_log_rows(env)
    assert len(rows) == 1
    assert rows[0]["decision"] == "would_wake"
    assert rows[0]["message_id"] is None
    assert heartbeat["sent"] == 0
    assert (state_dir(env) / "marks.observe.json").exists()


def test_heartbeat_live_counters(monkeypatch, env):
    module, memory, calls = live_setup(env, monkeypatch, cap="3/7")
    heartbeat = module.tick()
    assert heartbeat["sent"] == 1, "one wake row was written this tick"
    assert heartbeat["fired"] == 1

    heartbeat = module.tick()
    assert heartbeat["sent"] == 0
    assert heartbeat["fired"] == 0, "no crossing this tick"

    memory.write_text("x", encoding="utf-8")
    module.tick()
    memory.write_text("x" * 9, encoding="utf-8")
    monkeypatch.setattr(
        module,
        "gateway_active_work",
        lambda profile_dir: ([{"kind": "chat", "session": "agent:main:telegram:dm:7945905361"}], None),
    )
    heartbeat = module.tick()
    assert heartbeat["fired"] == 1, "a suppressed crossing still counts"
    assert heartbeat["sent"] == 0, "a suppressed tick writes no wake row"


def test_seat_mode_validation(monkeypatch, env):
    module = module_for_env(monkeypatch, env)
    memory = memory_path(env)
    memory.write_text("x" * 9, encoding="utf-8")
    proc = add_count(env, memory, "memory", cap="1/7", pct="0.8", limit="10")
    assert_added(proc)
    write_seats(env, [live_seat(env, mode="Live")])
    calls = prepare_live(monkeypatch, module)

    heartbeat = module.tick()
    rows = read_log_rows(env)
    assert len(rows) == 1
    assert rows[0]["decision"] == "error"
    assert "seat alice mode 'Live' not one of observe|live|off" in rows[0]["evidence"]
    assert heartbeat["errors"] == 1
    assert heartbeat["seats"] == 0, "the bad-mode seat does not count as a seat that ran"
    assert calls["send"] == [], "the bad-mode seat was skipped before any send"


def test_gate_route_match(monkeypatch, env):
    module, memory, calls = live_setup(
        env,
        monkeypatch,
        units=[
            {"kind": "session", "session": "sess-abc", "route": "agent:main:telegram:dm:7945905361"}
        ],
    )
    module.tick()
    assert calls["send"] == []
    assert read_log_rows(env)[-1]["decision"] == "suppressed:busy"

    monkeypatch.setattr(
        module,
        "gateway_active_work",
        lambda profile_dir: ([{"kind": "managed"}], None),
    )
    rearm(module, env, memory)
    assert len(calls["send"]) == 1, "a managed unit carries neither field and does not block"


def test_retry_reuses_task_id(monkeypatch, env):
    module, _memory, calls = live_setup(
        env, monkeypatch, send=lambda seat, message, door, task_id: (False, task_id, "endpoint down")
    )
    module.tick()
    assert read_log_rows(env)[-1]["decision"] == "send_failed"

    monkeypatch.setattr(
        module.sender,
        "send_wake",
        lambda seat, message, door, task_id: calls["send"].append(
            {"seat": dict(seat), "message": message, "door": door, "task_id": task_id}
        )
        or (True, task_id, ""),
    )
    module.tick()
    assert read_log_rows(env)[-1]["decision"] == "wake"
    first, second = calls["send"][0]["task_id"], calls["send"][1]["task_id"]
    assert first == second, "the retry passes the fire's minted task_id verbatim"

    pending = live_marks(env)["alice"]["memory"]["pending"]
    assert pending == [{"task_id": first, "ts": read_log_rows(env)[-1]["ts"]}], (
        "one pending entry per fire"
    )


def test_send_env_binding(monkeypatch, env):
    module = module_for_env(monkeypatch, env)
    seat = live_seat(env)
    seen = {}

    def fake_mesh_send(args, profile_dir):
        seen["HERMES_HOME"] = os.environ.get("HERMES_HOME")
        seen["MESH_AGENT_NAME"] = os.environ.get("MESH_AGENT_NAME")
        seen["profile_dir_arg"] = str(profile_dir)
        return {"task_id": args["task_id"], "status": "delivered"}

    monkeypatch.setattr(module.sender, "_mesh_send", fake_mesh_send)
    monkeypatch.delenv("MESH_AGENT_NAME", raising=False)
    ok, task_id, reason = module.sender.send_wake(seat, "you have a turn: x", "main", "tid-25")
    assert (ok, task_id, reason) == (True, "tid-25", "")
    assert seen["HERMES_HOME"] == str(profile_dir(env)), "HERMES_HOME binds the seat profile dir verbatim"
    assert seen["MESH_AGENT_NAME"] == "alice"
    assert seen["profile_dir_arg"] == str(profile_dir(env))
    assert os.environ.get("MESH_AGENT_NAME") is None, "MESH_AGENT_NAME is restored (was unset)"
    assert os.environ.get("HERMES_HOME") == env["HERMES_HOME"], "HERMES_HOME is restored"

    monkeypatch.setenv("MESH_AGENT_NAME", "preset")
    ok, _tid, _reason = module.sender.send_wake(seat, "m", "main", "tid-26")
    assert ok
    assert os.environ.get("MESH_AGENT_NAME") == "preset", "a pre-set value is restored too"


def test_door_alphabet_refused(env):
    memory = memory_path(env)
    memory.write_text("x", encoding="utf-8")
    for bad_door in ("bad door", "slash/door", "x" * 129):
        proc = run_wake(
            env,
            "add",
            "bad_door",
            "--type",
            "count_threshold",
            "--path",
            memory,
            "--measure",
            "chars",
            "--limit",
            "10",
            "--pct",
            "0.8",
            "--cap",
            "1/7",
            "--door",
            bad_door,
            "--do",
            "inspect",
        )
        assert proc.returncode == 2, bad_door + ": " + proc.stdout
        assert "door" in proc.stderr
    assert not predicates_file(env).exists(), "a refused door saves nothing"

    proc = run_wake(
        env,
        "add",
        "ok_door",
        "--type",
        "count_threshold",
        "--path",
        memory,
        "--measure",
        "chars",
        "--limit",
        "10",
        "--pct",
        "0.8",
        "--cap",
        "1/7",
        "--door",
        "work-room_1:2.3",
        "--do",
        "inspect",
    )
    assert_added(proc)


def test_pending_list_survives_refire(monkeypatch, env):
    module, memory, calls = live_setup(env, monkeypatch, cap="3/7")
    module.tick()
    first = calls["send"][0]["task_id"]
    assert live_marks(env)["alice"]["memory"]["pending"] == [
        {"task_id": first, "ts": read_log_rows(env)[-1]["ts"]}
    ]

    rearm(module, env, memory)
    assert len(calls["send"]) == 2
    second = calls["send"][1]["task_id"]
    pending = live_marks(env)["alice"]["memory"]["pending"]
    assert [entry["task_id"] for entry in pending] == [first, second], (
        "a re-fire while the earlier receipt still polls appends a second entry"
    )

    polled = []

    def fake_poll(seat, task_id):
        polled.append(task_id)
        if task_id == first:
            return {"answer": "state", "state": "turn_completed", "session": "s", "ambiguous": False}
        return {"answer": "state", "state": "delivered", "session": "s", "ambiguous": False}

    monkeypatch.setattr(module.sender, "poll_receipt", fake_poll)
    module.tick()

    assert first in polled and second in polled, "the poll walks every entry — no orphan"
    rows = read_receipt_rows(env)
    by_id = {row["message_id"]: row["state"] for row in rows}
    assert by_id[first] == "turn_completed"
    assert by_id[second] == "delivered"
    pending = live_marks(env)["alice"]["memory"]["pending"]
    assert [entry["task_id"] for entry in pending] == [second], (
        "the terminal entry is removed; the still-running one keeps polling"
    )


def test_wake_list_seat_mode_line(env):
    listed = run_wake(env, "list")
    assert listed.returncode == 0, listed.stderr
    assert listed.stdout.splitlines()[0] == "seat: alice — mode: off", (
        "a seat absent from seats.yaml defaults to off"
    )

    memory = memory_path(env)
    memory.write_text("x", encoding="utf-8")
    proc = add_count(env, memory, "memory", cap="1/7")
    assert_added(proc)

    write_seats(env)
    listed = run_wake(env, "list")
    assert listed.stdout.splitlines()[0] == "seat: alice — mode: observe"

    write_seats(env, [live_seat(env)])
    listed = run_wake(env, "list")
    assert listed.stdout.splitlines()[0] == "seat: alice — mode: live"


def test_seat_profile_dir_default(monkeypatch, env):
    """The profile-home fallback resolves <home>/profiles/<agent> for every
    HERMES_HOME shape — including HERMES_HOME already being a profile dir."""
    module = module_for_env(monkeypatch, env)
    home = Path(env["HERMES_HOME"])
    seat = {"agent": "isa", "mesh_address": "isa"}

    monkeypatch.delenv("HERMES_HOME", raising=False)
    assert module.sender.seat_profile_dir(seat) == Path.home() / ".hermes" / "profiles" / "isa"

    monkeypatch.setenv("HERMES_HOME", str(home))
    assert module.sender.seat_profile_dir(seat) == home / "profiles" / "isa"

    monkeypatch.setenv("HERMES_HOME", str(home / "profiles" / "linda"))
    assert module.sender.seat_profile_dir(seat) == home / "profiles" / "isa", (
        "a profile-dir HERMES_HOME anchors at profiles/, not inside the profile"
    )

    monkeypatch.setenv("HERMES_HOME", str(home / "profiles"))
    assert module.sender.seat_profile_dir(seat) == home / "profiles" / "isa"

    assert module.sender.seat_profile_dir(
        {"agent": "isa", "profile_home": "/tmp/custom-home"}
    ) == Path("/tmp/custom-home"), "profile_home passes verbatim"
