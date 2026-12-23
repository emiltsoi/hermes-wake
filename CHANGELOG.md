# Changelog

## v0.1.0 — 2026-12-23 — Phase 1: observe mode

First release. The host-level observer + wife-facing CLI, observe mode only (zero sends).

- `bin/wake` CLI: `add`, `test`, `list`, `example`, `flag`, `disable`, `enable`, `cap`.
- `scripts/wake-observer.py`: one tick per invocation (`--tick`); the closed four-type evaluator vocabulary
  (`mtime`, `json_field`, `endpoint_body`, `count_threshold`); edge-trigger marks; rolling cap
  (`would_suppress: cap`); heartbeat per tick; `wake-log.jsonl` decisions.
- `scripts/wake-observer.plist`: launchd job `local.hermes.wake-observer`, StartInterval 60, launched
  through `/usr/local/libexec/fleet-host` (TCC: a launchd agent cannot read `/Volumes/External`).
- `scripts/test_wake.py`: 19-case pytest battery; 3 mutation arms killed.
- Transparency: `HERMES_HOME` is the profile dir in a Hermes session — the profile root takes either form.
