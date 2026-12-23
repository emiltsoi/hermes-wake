"""hermes-wake — host-level proactive wake for agent fleets.

Phase 1 (observe mode): per-agent predicate declarations, a host-level observer that
evaluates them mechanically on a fixed tick, and an agent-facing CLI.

Phase 2 (live mode): a seat declared `mode: live` in seats.yaml is woken for real —
the tick gates on the seat's own gateway active-work, resolves the door to a session,
sends through the mesh send path (`sender.send_wake`) and follows the turn's
receipts. Nothing in observe mode is sent — the observer records what it *would*
have woken.
"""

__version__ = "0.3.2"
