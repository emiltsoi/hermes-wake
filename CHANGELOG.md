# Changelog



## v0.2.2 — 2026-12-23 — fleet-runtime launcher (interpreter)

launchd's `/usr/bin/python3` is Apple's SIP-locked 3.9.6 stub and cannot import `gateway` /
`hermes_mesh` (no `cryptography`) — measured in the Phase 2 conformance. New
`scripts/wake-observer-launcher.sh` is the plist's ProgramArguments target: it resolves a modern
Python (`$WAKE_PYTHON` → the fleet runtime-python probe → `python3` on PATH) and execs the observer
with the arguments it was given. The plist template points at the launcher.

## v0.2.1 — 2026-12-23 — tick concurrency cap

The whole-cohort observe pass (13 seats, 32 predicates) had many seats watching the same CPU-bound
HTTP source at once: the tick's 8 parallel evaluator threads pushed the tail reads past the 5 s
fetch timeout (`cannot read …: [Errno 54] Connection reset by peer` rows in `wake-log.jsonl`).
`MAX_TICK_WORKERS = 2` caps concurrent evaluator threads; the same set now evaluates with `errors: 0`.

## v0.2.0 — 2026-12-23 — first public release

Scrubbed and packaged for a general audience.

- **Package layout.** Implementation moved to `hermes_wake/` (`observer.py`, `cli.py`); `bin/wake` and
  `scripts/wake-observer.py` stay as checkout launchers at the same paths (a launchd job running the
  checkout keeps working). `pyproject.toml` added (name `hermes-wake`, console scripts `wake` and
  `wake-observer`, `requires-python >=3.11`, depends on PyYAML).
- **URL allowlist is configuration**, not a hard-coded host: `WAKE_URL_ALLOWLIST` env (comma-separated
  host:port; default `127.0.0.1:8892,localhost:8892`).
- **Vocabulary.** `agent` throughout the code, docs and fixtures (state schema: `seats.yaml` key
  `agent`, `wake-log.jsonl` field `agent`).
- `scripts/wake-observer.plist` is a generic template (placeholder checkout path, /tmp logs; the TCC
  launcher note is a comment only).
- CI: pytest on Python 3.11–3.13 (ubuntu) + `plutil -lint` of the plist (macos); PyPI publish workflow
  on `v*` tags.

## v0.1.0 — 2026-12-23 — Phase 1: observe mode

First release. The host-level observer + agent-facing CLI, observe mode only (zero sends).

- `bin/wake` CLI: `add`, `test`, `list`, `example`, `flag`, `disable`, `enable`, `cap`.
- `scripts/wake-observer.py`: one tick per invocation (`--tick`); the closed four-type evaluator vocabulary
  (`mtime`, `json_field`, `endpoint_body`, `count_threshold`); edge-trigger marks; rolling cap
  (`would_suppress: cap`); heartbeat per tick; `wake-log.jsonl` decisions.
- `scripts/wake-observer.plist`: launchd job `local.hermes.wake-observer`, StartInterval 60, launched
  through a granted launcher (TCC: a launchd agent cannot read an external volume).
- `scripts/test_wake.py`: 19-case pytest battery; 3 mutation arms killed.
- Transparency: `HERMES_HOME` is the profile dir in a Hermes session — the profile root takes either form.
