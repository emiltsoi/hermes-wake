# hermes-wake

Host-level **proactive wake** for agent fleets — Phase 1, **observe mode**.

An agent declares *predicates* in its own file; a host-level observer (a launchd job, one tick every
60 s) evaluates them mechanically and writes what it *would* have woken into `wake-log.jsonl`.
Nothing is sent in observe mode — the log is compared with what actually happened, and only then is
live mode (sends) decided.

## Layout

| path | what |
|---|---|
| `hermes_wake/observer.py` | the observer — one tick per invocation (`--tick`) — and the CLI implementation |
| `hermes_wake/cli.py` | the `wake` CLI entry point |
| `bin/wake` | checkout launcher for `wake` |
| `scripts/wake-observer.py` | checkout launcher for the observer |
| `scripts/wake-observer.plist` | launchd job template (`StartInterval` 60) |
| `scripts/test_wake.py` | the 19-test pytest battery |

`wake test` and the observer run the **same evaluator functions** — one evaluator, two callers.

## Install

### Package (CLI + observer entry points)

```
pip install hermes-wake
wake example                     # print a declaration template
wake-observer --tick             # run one observe tick
```

### Checkout + launchd (the host-level observer)

```
git clone https://github.com/emiltsoi/hermes-wake
# edit ProgramArguments in scripts/wake-observer.plist to your checkout path
cp scripts/wake-observer.plist ~/Library/LaunchAgents/local.hermes.wake-observer.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/local.hermes.wake-observer.plist
```

`ProgramArguments` runs `scripts/wake-observer-launcher.sh`: it resolves a modern Python — `$WAKE_PYTHON`, then
`$WAKE_PYTHON_RESOLVER` (a command that prints a python path; default the fleet runtime-python probe), then
`python3` on PATH — because launchd's `/usr/bin/python3` may be too old for the observer's imports.

A launchd agent has no macOS TCC DATA grant on external volumes. If your checkout lives on one, prefix
`ProgramArguments` with a granted launcher (children inherit its grant) — see the plist comment.

Verify: `heartbeat.json` `ts` advances once a minute with `"sent": 0`.

## State root

`${WAKE_STATE_DIR:-~/.hermes/fleet/state/wake}`:

| file | what |
|---|---|
| `seats.yaml` | the cohort: `seats: [{agent, mode: observe}]` |
| `predicates/<agent>.yaml` | the agent's own declarations (written through `wake add`, not by hand) |
| `wake-log.jsonl` | append-only decisions — `would_wake`, `suppressed:*`, `error`, `declaration_invalid`; every row carries `via: launchd\|manual` |
| `wake-flags.jsonl` | the agent's flags (`stale | meaningless | wrong-door | too-often`) |
| `heartbeat.json` | one object per tick: `ts · seats · predicates · fired · sent · errors · via` |
| `marks.observe.json` | the edge-trigger marks |

## Declarations

`predicates/<agent>.yaml` is a top-level `predicates:` mapping keyed by declaration id:

```yaml
predicates:
  memory_md_over_85:
    type: count_threshold
    params: {path: /home/me/.hermes/profiles/alice/memories/MEMORY.md,
             measure: chars, limit: 20000, pct: 0.85}
    kind: W2S            # W2S = work-without-reporting (default) · W2H = knock
    door: main
    cap: {count: 1, days: 7}     # rolling window — the agent's own number
    do: "run memory-management in this session"
    enabled: true
    updated_at: 2026-12-23T02:00:00+08:00   # CLI-written; the flag-suspension anchor
```

The verb set is closed — four types:

- **`mtime`** — `{path, comparison: after|before, days}` — fires when the file's mtime moves (after), or
  when it is older than `days` (before).
- **`json_field`** — `{url, pointer}` (RFC 6901) — fires **added-only**: a list gaining an element, or a
  scalar change; removal and reorder never fire.
- **`endpoint_body`** — `{url}` — fires when `sha256(response body)` changes after the baseline.
- **`count_threshold`** — `{path|url, measure: chars|bytes|lines, limit, pct}` — fires on the crossing;
  edge-triggered: staying over does not re-fire, it re-arms when the value drops back, the next
  crossing fires.

A declaration has `kind`, `door` (`main` or a named door), a required `cap: {count, days}` and `do`
(what the agent does on a wake). `wake disable` / `wake enable` toggle `enabled`; the CLI writes
`updated_at` on every write, and the observer stops waking a declaration after three `meaningless`
flags since that timestamp.

## CLI

```
wake add <id> --type <mtime|json_field|endpoint_body|count_threshold> <params> \
         --cap <count>/<days> --do "<text>" [--kind W2S|W2H] [--door <name>] [--enabled true|false]
wake test <id>            # decision: would_wake | no_fire | disabled | error  + evidence
wake list [--json]
wake example [type]
wake flag <id> --why stale|meaningless|wrong-door|too-often
wake disable <id> | wake enable <id>
wake cap <id> <count> <days>
```

- `HERMES_PROFILE` names the calling agent.
- `HERMES_HOME` is the Hermes home; **a Hermes session sets it to the profile dir itself** — the
  profile root is `$HERMES_HOME` when its basename is `<agent>` under `profiles/`, else
  `$HERMES_HOME/profiles/<agent>` (default `~/.hermes`).
- `WAKE_URL_ALLOWLIST` — comma-separated host:port allowlist for URL-type predicates
  (default `127.0.0.1:8892,localhost:8892`).
- exit codes: `0` success (including a non-firing `wake test`); `2` refusal (message on stderr,
  nothing saved).

## Tests

```
pip install -e . pytest
pytest scripts/test_wake.py -q     # 19 passed
```

CI runs the battery on Python 3.11–3.13 (ubuntu) and `plutil -lint` of the plist (macos).

## License

MIT — see [LICENSE](LICENSE).
