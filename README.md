# hermes-wake

Host-level **proactive wake** for a multi-agent Hermes fleet — Phase 1, **observe mode**.

A wife declares *predicates* in her own file; a host-level launchd observer evaluates them on every tick
(60 s) and writes what it *would* have woken into `wake-log.jsonl`. Nothing is sent in observe mode —
the log is compared with what actually happened, and only then is live mode (wakes) decided.

## Layout

| path | what |
|---|---|
| `bin/wake` | the wife-facing CLI — `add · test · list · example · flag · disable · enable · cap` |
| `scripts/wake-observer.py` | the observer — one tick per invocation (`--tick`) |
| `scripts/wake-observer.plist` | launchd job (`local.hermes.wake-observer`, `StartInterval` 60) |
| `scripts/test_wake.py` | the 19-test pytest battery (all acceptance criteria) |

`bin/wake` loads `scripts/wake-observer.py` by relative path so `wake test` and the observer run the **same
evaluator functions** — one evaluator, two callers.

## State root

`${WAKE_STATE_DIR:-~/.hermes/fleet/state/wake}`:

| file | what |
|---|---|
| `seats.yaml` | the cohort: `seats: [{wife, mode: observe}]` |
| `predicates/<wife>.yaml` | the wife's own declarations (she edits through `wake add`, never by hand) |
| `wake-log.jsonl` | append-only decisions — `would_wake`, `suppressed:*`, `error`, `declaration_invalid` |
| `wake-flags.jsonl` | the wife's flags (`stale | meaningless | wrong-door | too-often`) |
| `heartbeat.json` | one object per tick: `ts · seats · predicates · fired · sent · errors` |
| `marks.observe.json` | the edge-trigger marks (observe mode) |

## Declarations

`predicates/<wife>.yaml` is a top-level `predicates:` mapping keyed by declaration id:

```yaml
predicates:
  memory_md_over_85:
    type: count_threshold
    params: {path: /Users/emil/.hermes/profiles/linda/memories/MEMORY.md,
             measure: chars, limit: 20000, pct: 0.85}
    kind: W2S
    door: main
    cap: {count: 1, days: 7}
    do: "run memory-management in this session"
    enabled: true
    updated_at: 2026-12-23T02:00:00+08:00   # CLI-written; the flag-suspension anchor
```

The verb set is closed — four types:

- **`mtime`** — `{path, comparison: after|before, days}` — fires when the file's mtime moves (after), or when
  it is older than `days` (before).
- **`json_field`** — `{url, pointer}` (RFC 6901) — fires **added-only**: a list gaining an element, or a
  scalar change. Removal and reorder never fire.
- **`endpoint_body`** — `{url}` — fires when `sha256(response body)` changes after the baseline.
- **`count_threshold`** — `{path|url, measure: chars|bytes|lines, limit, pct}` — fires on the crossing;
  edge-triggered: staying over does not re-fire, re-arms when the value drops back, next crossing fires.

A declaration has `kind` (`W2S` = work-without-reporting default, `W2H` = knock), `door` (`main` or a named
door), a required `cap: {count, days}` (rolling window — **the wife's own number**, no fleet default),
and `do` (what the wife does on a wake).

## CLI

```
wake add <id> --type <mtime|json_field|endpoint_body|count_threshold> <params>          --cap <count>/<days> --do "<text>" [--kind W2S|W2H] [--door <name>] [--enabled true|false]
wake test <id>            # decision: would_wake | no_fire | disabled | error  + evidence
wake list [--json]
wake example [type]
wake flag <id> --why stale|meaningless|wrong-door|too-often
wake disable <id> | wake enable <id>
wake cap <id> <count> <days>
```

`HERMES_PROFILE` names the calling wife. `HERMES_HOME` is the Hermes home — **a Hermes session sets it to the
profile dir itself**; the profile root is `$HERMES_HOME` when its basename is `<wife>` under `profiles/`,
else `$HERMES_HOME/profiles/<wife>` (default `~/.hermes`).

Exit codes: `0` success (including a non-firing `wake test`); `2` refusal (message on stderr, nothing saved).

## Install (macOS host)

The launchd job runs the observer every 60 s. On macOS a launchd agent has **no TCC DATA grant on
`/Volumes/External`** (where seat profiles may symlink), so the job is launched through the fleet's granted
wrapper `/usr/local/libexec/fleet-host`:

```
/usr/local/libexec/fleet-host /usr/bin/python3 <checkout>/scripts/wake-observer.py --tick
```

Copy `scripts/wake-observer.plist` to `~/Library/LaunchAgents/` (fix the checkout path), then
`launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/local.hermes.wake-observer.plist`.

Verify: `heartbeat.json` `ts` advances once a minute with `sent: 0`.

## Tests

```
PY=$(/Users/emil/.hermes/fleet/shared/bin/fleet-runtime-python)   # any python with pytest + PyYAML
$PY -m pytest scripts/test_wake.py -q     # 19 passed
```

## Provenance

Phase 1 (observe mode) built and accepted 2026-12-23: design `DESIGN.md` v0.10, SPEC rev5, gate 2 / gate 3
/ gate 4 records live in the fleet artifacts (`fleet/artifacts/wo-20261214-1-proactive-wake/`).
