# Changelog

## v0.3.2 — 2026-12-24 — tick provenance: every wake-log row and the heartbeat carry `via`

`hermes_wake/observer.py` gains `tick_origin()` — `"launchd"` when the process's parent is
launchd (`os.getppid() == 1`), `"manual"` otherwise. `append_decision` writes `"via":
tick_origin()` on every wake-log row and the tick's `heartbeat.json` object carries the same
field, so a row can be attributed to the tick that produced it — a manual tick inside a Hermes
session inherits that session's `HERMES_HOME` and was indistinguishable from the real one.
`scripts/test_wake.py`: one new test `test_tick_provenance`; the two exact-key-set assertions
(wake-log row, heartbeat) gain `via`.


## v0.3.1 — 2026-12-24 — the wake message carries the predicate's `do` text (WO-20261224-8)

The live wake message gains a second line: `you have a turn: <predicate> — <path>\ndo: <text>` — the
one-line `do` from the declaration, so the reader can act from the message itself.


## v0.3.0 — 2026-12-23 — Phase 2: live W2S wakes (WO-20261223-6)

A seat declared `mode: live` in `seats.yaml` is woken for real; observe seats and
the whole Phase-1 path are unchanged (`marks.observe.json`, `would_wake`,
`would_suppress`).

- `hermes_wake/sender.py` (new): `send_wake(seat, message, door, task_id)` wraps
  `handle_mesh_send` — `{"agent": <mesh_address>, "message", "action": "do",
  "reply": "no", "session": <door>, "task_id"}` — binding `MESH_AGENT_NAME` +
  `HERMES_HOME` per call and restoring both; `poll_receipt` does the same for
  `handle_mesh_receipt`. Both are the injectable test seams.
- Idle gate per seat: `query_gateway_control(<profile dir verbatim>, "active-work",
  5.0)`; a unit blocks only when its `route`/`session` equals `agent:main:` +
  `target_session` (profile config, global `~/.hermes/config.yaml` fallback) or the
  named door's `session_map` value. Errors fail closed → `suppressed:busy`.
- Send outcome: `wake` (cap-counted, mark advanced, `pending` list gains
  `{"task_id","ts"}`) or `send_failed` (mark holds `attempt_task_id`; the retry
  reuses it — `_seen_message_ids` dedupes on it, and a lost-response retry lands
  the receiver's duplicate-`200` as a normal success). Suppressions log once per
  arming per kind via the mark's `suppression_logged` set.
- Receipts: one `handle_mesh_receipt` poll per outstanding wake per tick →
  `wake-receipts.jsonl` on state change; drops at terminal or after 15 min
  (`unknown`).
- `seats.yaml` `mode` must be `observe|live|off` — anything else is an `error`
  row + skipped seat. Declaration `door` now enforces the envelope token alphabet
  `[A-Za-z0-9_.:-]{1,128}` at `wake add` and at tick validation.
- Heartbeat: `fired` counts crossings for both modes (widens the Phase-1 observe
  count to include flags-suppressed crossings); `sent` counts `wake` rows;
  `errors` includes send/poll errors and bad modes.
- `wake list` gains a first line `seat: <agent> — mode: <live|observe|off>`;
  `--json` unchanged; `cap_status` counts `wake` rows for live seats.
- `scripts/test_wake.py`: 23-case Phase-2 battery added (all sends through the
  injectable seam — no real mesh).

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
