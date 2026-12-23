#!/bin/bash
# wake-observer-launcher.sh — the launchd job's entry point.
#
# launchd hands the job a bare PATH and Apple's system python3 (/usr/bin/python3, 3.9.6, SIP —
# it cannot import gateway/hermes_mesh: No module named cryptography). This launcher resolves a
# modern interpreter and execs the observer with the arguments it was given.
#
# Resolution: $WAKE_PYTHON, then $WAKE_PYTHON_RESOLVER (a command that PRINTS a python path and
# takes no arguments; default ~/.hermes/fleet/shared/bin/fleet-runtime-python on fleet hosts),
# then python3 on PATH. A resolver that is set or present but fails is error 78, never a silent
# fall back.
set -u
DEFAULT_RESOLVER="$HOME/.hermes/fleet/shared/bin/fleet-runtime-python"

if [ -n "${WAKE_PYTHON:-}" ]; then
    PY="$WAKE_PYTHON"
elif [ -n "${WAKE_PYTHON_RESOLVER:-}" ]; then
    [ -x "$WAKE_PYTHON_RESOLVER" ] || { echo "wake-observer-launcher: resolver not executable: $WAKE_PYTHON_RESOLVER" >&2; exit 78; }
    PY="$("$WAKE_PYTHON_RESOLVER" 2>/dev/null)" || { echo "wake-observer-launcher: resolver failed: $WAKE_PYTHON_RESOLVER" >&2; exit 78; }
elif [ -x "$DEFAULT_RESOLVER" ]; then
    PY="$("$DEFAULT_RESOLVER" 2>/dev/null)" || { echo "wake-observer-launcher: fleet-runtime-python failed" >&2; exit 78; }
else
    PY="$(command -v python3 || true)"
fi

if [ -z "${PY:-}" ] || [ ! -x "$PY" ]; then
    echo "wake-observer-launcher: no usable python (WAKE_PYTHON/resolver/PATH) — got: '${PY:-}'" >&2
    exit 78
fi

exec "$PY" "$(cd "$(dirname "$0")" && pwd)/wake-observer.py" "$@"
