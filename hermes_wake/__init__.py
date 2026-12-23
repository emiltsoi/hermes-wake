"""hermes-wake — host-level proactive wake for agent fleets.

Phase 1 (observe mode): per-agent predicate declarations, a host-level observer that
evaluates them mechanically on a fixed tick, and an agent-facing CLI.

Nothing in observe mode is sent — the observer records what it *would* have woken.
"""

__version__ = "0.2.1"
