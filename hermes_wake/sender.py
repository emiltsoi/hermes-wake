# -*- coding: utf-8 -*-
"""The live send adapter — Phase 2 (WO-20261223-6 SPEC rev4 §2.1.3).

``send_wake`` wraps ``hermes_mesh.session_relay.handle_mesh_send`` — the same
send path every other mesh message uses; there is no parallel wire. For the
duration of each call it binds two env vars — ``MESH_AGENT_NAME=<mesh_address>``
and ``HERMES_HOME=<seat profile dir>`` — and restores both after. ``HERMES_HOME``
is load-bearing: ``mesh_extra()`` reads ``$HERMES_HOME/config.yaml`` and the
seat's own ``private_key_path`` lives there (signing zero's wake off the global
config would use the wrong key). ``poll_receipt`` binds the same way for
``handle_mesh_receipt``.

Tests inject the seam at ``send_wake`` / ``poll_receipt`` (the observer only
ever calls those) — a battery must never send a real mesh message.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path


def _launch_home():
    return Path(os.environ.get("HERMES_HOME") or str(Path.home() / ".hermes")).expanduser()


def seat_profile_dir(seat):
    """The seat's profile directory — seats.yaml ``profile_home`` verbatim, else
    ``~/.hermes/profiles/<agent>`` (or the profile-dir form of HERMES_HOME)."""
    if isinstance(seat, dict):
        home = seat.get("profile_home")
        if isinstance(home, str) and home.strip():
            return Path(home).expanduser()
        agent = seat.get("agent") or ""
    else:
        agent = ""
    root = _launch_home()
    if root.name == "profiles":
        return root / agent
    if root.parent.name == "profiles":
        return root.parent / agent
    return root / "profiles" / agent


def seat_mesh_address(seat):
    """The mesh target name — seats.yaml ``mesh_address``, default the agent."""
    if not isinstance(seat, dict):
        return ""
    return seat.get("mesh_address") or seat.get("agent") or ""


def ensure_live_import_paths(profile_dir):
    """Put the live call's imports on sys.path (SPEC §2.1.2): the agent install
    (``gateway.control_socket``), the seat's plugin install (``hermes_mesh`` —
    the first one imported wins for the whole process) and mesh-peer-registry
    (``mesh_core``)."""
    home = _launch_home()
    if home.parent.name == "profiles":
        home = home.parent.parent
    candidates = [
        home / "hermes-agent",
        Path.home() / ".hermes" / "hermes-agent",
        Path(profile_dir) / "plugins" / "hermes-mesh",
        Path.home() / "CascadeProjects" / "mesh-peer-registry",
    ]
    for path in candidates:
        text = str(path)
        if os.path.isdir(text) and text not in sys.path:
            sys.path.append(text)


def _bind_env(mesh_address, profile_dir):
    previous = {key: os.environ.get(key) for key in ("MESH_AGENT_NAME", "HERMES_HOME")}
    os.environ["MESH_AGENT_NAME"] = mesh_address
    os.environ["HERMES_HOME"] = str(profile_dir)
    return previous


def _restore_env(previous):
    for key, value in previous.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value


def _mesh_send(args, profile_dir):
    ensure_live_import_paths(profile_dir)
    from hermes_mesh.session_relay import handle_mesh_send

    return handle_mesh_send(args)


def _mesh_receipt(args, profile_dir):
    ensure_live_import_paths(profile_dir)
    from hermes_mesh.session_relay import handle_mesh_receipt

    return handle_mesh_receipt(args)


def send_wake(seat, message, door, task_id):
    """Send one wake through the mesh send path. Returns ``(ok, task_id, reason)``.

    The call is ``{"agent": <mesh_address>, "message": <text>, "action": "do",
    "reply": "no", "session": <door>, "task_id": <id>}``. Success = the response
    carries ``task_id`` or ``message_id`` and no ``error`` (an outbox-``queued``
    response counts; a receiver ``200 {"status":"duplicate"}`` arrives as a
    success carrying task_id). Anything else is a failure with its reason.
    """
    mesh_address = seat_mesh_address(seat)
    profile_dir = seat_profile_dir(seat)
    call = {
        "agent": mesh_address,
        "message": message,
        "action": "do",
        "reply": "no",
        "session": door,
        "task_id": task_id,
    }
    previous = _bind_env(mesh_address, profile_dir)
    try:
        result = _mesh_send(call, profile_dir)
    except Exception as exc:  # a send path that raises is a send_failed
        result = {"error": str(exc)}
    finally:
        _restore_env(previous)
    if not isinstance(result, dict):
        return False, task_id, "unexpected send response %r" % (result,)
    if result.get("error"):
        return False, task_id, str(result.get("error"))
    if result.get("task_id") or result.get("message_id") or result.get("state") == "queued":
        return True, task_id, ""
    return False, task_id, "send response carried no task_id/message_id: %r" % (result,)


def poll_receipt(seat, task_id):
    """Ask the seat for its receipt on ``task_id`` — ``handle_mesh_receipt``
    under the same per-call env binding. Always returns a dict; transport
    failures come back as ``{"answer": "unknown", "error": ...}``."""
    mesh_address = seat_mesh_address(seat)
    profile_dir = seat_profile_dir(seat)
    previous = _bind_env(mesh_address, profile_dir)
    try:
        result = _mesh_receipt({"agent": mesh_address, "message_id": task_id}, profile_dir)
    except Exception as exc:  # never raise through the poll seam
        result = {"answer": "unknown", "error": str(exc)}
    finally:
        _restore_env(previous)
    if not isinstance(result, dict):
        return {"answer": "unknown", "error": "unexpected receipt response %r" % (result,)}
    return result
