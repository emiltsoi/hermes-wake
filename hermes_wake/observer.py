#!/usr/bin/python3
# -*- coding: utf-8 -*-
"""Proactive-wake observer — observe + live modes.

One invocation of ``--tick`` evaluates the seats named in seats.yaml whose mode is
``observe`` or ``live``.  Observe seats write would_wake decisions and keep their
edge-trigger state in marks.observe.json; live seats gate (idle → door → send)
and keep theirs in marks.json.  The CLI in fleet/bin/wake imports this file so
`wake test` and the observer run the same evaluator functions.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import copy
import hashlib
import json
import math
import os
import re
import stat
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml

from . import sender

TYPE_NAMES = ("mtime", "json_field", "endpoint_body", "count_threshold")
TYPE_LIST_TEXT = "mtime | json_field | endpoint_body | count_threshold"
FLAG_REASONS = ("stale", "meaningless", "wrong-door", "too-often")
DEFAULT_URL_ALLOWLIST = "127.0.0.1:8892,localhost:8892"
# A declaration `door` is sent as the envelope `session` token — it must satisfy
# the mesh envelope token alphabet (mesh_core.envelope._ENVELOPE_TOKEN_RE).
DOOR_TOKEN_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
RECEIPT_TERMINAL_STATES = frozenset(("turn_completed", "turn_aborted"))
RECEIPT_MAX_AGE = timedelta(minutes=15)


def allowed_url_netlocs():
    """The URL host:port allowlist for `json_field` / `endpoint_body` / url count_threshold.

    Read from the WAKE_URL_ALLOWLIST environment variable (comma-separated netlocs, e.g.
    "127.0.0.1:8892,my-host.example:8892"); defaults to loopback only.
    """
    raw = os.environ.get("WAKE_URL_ALLOWLIST", "").strip() or DEFAULT_URL_ALLOWLIST
    return frozenset(part.strip().lower() for part in raw.split(",") if part.strip())
MAX_FILE_BYTES = 8 * 1024 * 1024
URL_TIMEOUT_S = 5.0
# Cap concurrent evaluator threads: the cohort's url predicates (wo_in_my_hand) all read one
# door host whose requests are CPU-bound; 8 parallel reads blew the 5 s fetch timeout (2026-12-23).
MAX_TICK_WORKERS = 2
TICK_DEADLINE_S = 50.0
OBSERVER_RUNNING_AGE_S = 120.0

TOP_LEVEL_FIELDS = frozenset(("type", "params", "kind", "door", "cap", "do", "enabled", "updated_at"))
PARAM_FIELDS = {
    "mtime": frozenset(("path", "comparison", "days")),
    "json_field": frozenset(("url", "pointer")),
    "endpoint_body": frozenset(("url",)),
    "count_threshold": frozenset(("path", "url", "measure", "limit", "pct")),
}


class SourceError(Exception):
    """A source could not be read or parsed as data."""


class PredicateFileError(Exception):
    """A predicates YAML file is absent of the required shape or cannot be parsed."""


class CliRefusal(Exception):
    """A user-facing refusal: exit 2, message on stderr, nothing saved."""


# ---------------------------------------------------------------------------
# Time, paths, and small store helpers
# ---------------------------------------------------------------------------


def now_local():
    return datetime.now().astimezone()


def isoformat(dt):
    return dt.astimezone().isoformat(timespec="microseconds")


def now_iso():
    return isoformat(now_local())


def parse_timestamp(value):
    """Parse an aware RFC-3339 timestamp (or a datetime loaded by PyYAML)."""
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str):
        text = value.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            return None
    else:
        return None
    if dt.tzinfo is None or dt.utcoffset() is None:
        return None
    return dt.astimezone()


def state_root_path():
    return Path(os.environ.get("WAKE_STATE_DIR") or str(Path.home() / ".hermes" / "fleet" / "state" / "wake")).expanduser()


def hermes_home_path():
    return Path(os.environ.get("HERMES_HOME") or str(Path.home() / ".hermes")).expanduser()


def profile_root_for(agent):
    """The agent's profile root — the one directory the path bound may name.

    A Hermes session sets HERMES_HOME to the profile dir itself, so when its basename
    is the agent's name under a ``profiles/`` directory that dir IS the root (rev4);
    a fleet-root HERMES_HOME keeps the ``$HERMES_HOME/profiles/<agent>`` shape.
    """
    home = hermes_home_path()
    if home.name == agent and home.parent.name == "profiles":
        return home
    return home / "profiles" / agent


def predicates_dir(root):
    return Path(root) / "predicates"


def predicates_file(root, agent):
    return predicates_dir(root) / (agent + ".yaml")


def load_predicates_file(path):
    path = Path(path)
    if not path.exists():
        return {"predicates": {}}
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, yaml.YAMLError) as exc:
        raise PredicateFileError("cannot parse %s: %s" % (path, exc))
    if data is None:
        return {"predicates": {}}
    if not isinstance(data, dict) or not isinstance(data.get("predicates"), dict):
        raise PredicateFileError("%s must be a mapping with a top-level predicates: mapping" % path)
    return data


def atomic_write_text(path, text):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix="." + path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
        try:
            dir_fd = os.open(str(path.parent), os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def write_predicates_file(path, data):
    atomic_write_text(path, yaml.safe_dump(data, sort_keys=False, allow_unicode=True))


def write_json_atomic(path, obj):
    atomic_write_text(path, json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n")


def load_json_object(path):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def append_jsonl(path, row):
    """Append one complete JSON object line, flushing it before returning."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n"
    data = line.encode("utf-8")
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
    try:
        view = memoryview(data)
        while view:
            written = os.write(fd, view)
            if written <= 0:
                raise OSError("short write appending to %s" % path)
            view = view[written:]
        os.fsync(fd)
    finally:
        os.close(fd)


def iter_jsonl(path):
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        return
    for line in lines:
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            yield row


# ---------------------------------------------------------------------------
# Declaration validation
# ---------------------------------------------------------------------------


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value):
    return (isinstance(value, int) or isinstance(value, float)) and not isinstance(value, bool)


def example_profile_path(agent):
    return str(profile_root_for(agent) / "memories" / "MEMORY.md")


def path_validation_error(path, agent):
    example = example_profile_path(agent)
    if not isinstance(path, str) or not path:
        return "path %r is invalid: it must be an absolute path — example: --path %s" % (path, example)
    if "~" in path:
        return "path %r is invalid: use an absolute path without '~' — example: --path %s" % (path, example)
    if not os.path.isabs(path):
        return "path %r is invalid: it must be absolute — example: --path %s" % (path, example)
    profile_real = os.path.realpath(str(profile_root_for(agent)))
    path_real = os.path.realpath(path)
    try:
        common = os.path.commonpath((profile_real, path_real))
    except ValueError:
        common = None
    if common != profile_real:
        return (
            "path %r is outside agent %r's profile %r after symlinks are resolved — example: --path %s"
            % (path, agent, profile_real, example)
        )
    return None


def url_validation_error(url):
    example = "http://127.0.0.1:8892/status"
    if not isinstance(url, str) or not url:
        return "url %r is invalid — example: --url %s" % (url, example)
    try:
        parsed = urllib.parse.urlparse(url)
    except ValueError:
        return "url %r is invalid — example: --url %s" % (url, example)
    if parsed.scheme != "http" or not parsed.netloc:
        return "url %r is invalid: use plain http with an explicit host — example: --url %s" % (url, example)
    allowed = allowed_url_netlocs()
    if parsed.netloc.lower() not in allowed:
        return (
            "url %r is not on the allowlist (%s) — example: --url %s"
            % (url, " | ".join(sorted(allowed)), example)
        )
    return None


def _validate_days(value, field, errors):
    if not _is_int(value) or value < 1:
        errors.append("%s %r is out of bounds: days >= 1 — example: --days 7" % (field, value))
        return False
    return True


def validate_cap(cap):
    errors = []
    if cap is None:
        return ["cap is missing — cap is required; example: --cap 1/7 (1 per 7 days — at most one wake in any 7-day window)"]
    if not isinstance(cap, dict):
        return ["cap %r is invalid: use {count: N, days: D} — example: --cap 1/7" % (cap,)]
    unknown = sorted(set(cap) - {"count", "days"})
    if unknown:
        errors.append("cap has unknown field %r; allowed fields: count | days — example: --cap 1/7" % unknown[0])
    count = cap.get("count")
    days = cap.get("days")
    if count is None:
        errors.append("cap.count is missing — example: --cap 1/7")
    elif not _is_int(count) or count < 1:
        errors.append("cap count %r is out of bounds: count >= 1 — example: --cap 1/7" % (count,))
    if days is None:
        errors.append("cap.days is missing — example: --cap 1/7")
    elif not _is_int(days) or days < 1:
        errors.append("cap days %r is out of bounds: days >= 1 — example: --cap 1/7" % (days,))
    if not errors and count > 24 * days:
        errors.append(
            "cap count %r is out of bounds: count <= 24 * days (%d) — example: --cap 1/7"
            % (count, 24 * days)
        )
    return errors


def validate_declaration(decl_id, decl, agent):
    """Return validation error strings. Empty list means the declaration parses."""
    if not isinstance(decl, dict):
        return ["declaration %r must be a mapping" % decl_id]

    errors = []
    unknown = sorted(set(decl) - TOP_LEVEL_FIELDS)
    if unknown:
        errors.append(
            "unknown field %r; allowed fields: type | params | kind | door | cap | do | enabled | updated_at"
            % unknown[0]
        )

    typ = decl.get("type")
    if typ is None:
        errors.append("type is missing; use one of: %s — try: wake example mtime" % TYPE_LIST_TEXT)
    elif typ not in TYPE_NAMES:
        errors.append(
            "type %r is not one of: %s — try: wake example mtime" % (typ, TYPE_LIST_TEXT)
        )

    kind = decl.get("kind", "W2S")
    if kind not in ("W2S", "W2H"):
        errors.append("kind %r is invalid: use W2S or W2H — example: --kind W2S" % (kind,))

    door = decl.get("door", "main")
    if not isinstance(door, str) or not DOOR_TOKEN_RE.match(door):
        errors.append(
            "door %r is invalid: a door name must match [A-Za-z0-9_.:-]{1,128} — example: --door main" % (door,)
        )

    do = decl.get("do")
    if not isinstance(do, str) or not do.strip() or "\n" in do or "\r" in do:
        errors.append('do %r is invalid: one non-empty line is required — example: --do "run memory-management in this session"' % (do,))

    enabled = decl.get("enabled", True)
    if not isinstance(enabled, bool):
        errors.append("enabled %r is invalid: use true or false — example: --enabled true" % (enabled,))

    if "updated_at" in decl and parse_timestamp(decl.get("updated_at")) is None:
        errors.append("updated_at %r is invalid: use an aware RFC-3339 timestamp" % (decl.get("updated_at"),))

    errors.extend(validate_cap(decl.get("cap")))

    params = decl.get("params")
    if params is None:
        params = {}
        errors.append("params is missing — try: wake example %s" % (typ if typ in TYPE_NAMES else "mtime"))
    elif not isinstance(params, dict):
        errors.append("params %r is invalid: it must be a mapping" % (params,))
        params = {}

    if typ in TYPE_NAMES and isinstance(params, dict):
        unexpected = sorted(set(params) - PARAM_FIELDS[typ])
        if unexpected:
            errors.append(
                "unknown params field %r for type %s — try: wake example %s" % (unexpected[0], typ, typ)
            )

        if typ == "mtime":
            path = params.get("path")
            if path is None:
                errors.append("mtime param path is missing — example: --path %s" % example_profile_path(agent))
            else:
                err = path_validation_error(path, agent)
                if err:
                    errors.append(err)
            comparison = params.get("comparison", "after")
            if comparison not in ("after", "before"):
                errors.append("comparison %r is invalid: use after or before — example: --comparison after" % (comparison,))
            if comparison == "before" and "days" not in params:
                errors.append("mtime before requires days — example: --comparison before --days 7")
            if "days" in params:
                _validate_days(params.get("days"), "mtime days", errors)

        elif typ == "json_field":
            url = params.get("url")
            if url is None:
                errors.append("json_field param url is missing — example: --url http://127.0.0.1:8892/holding/%s" % agent)
            else:
                err = url_validation_error(url)
                if err:
                    errors.append(err)
            pointer = params.get("pointer")
            if not isinstance(pointer, str) or (pointer and not pointer.startswith("/")):
                errors.append("json_field pointer %r is invalid: use an RFC-6901 JSON pointer — example: --pointer /ids" % (pointer,))

        elif typ == "endpoint_body":
            url = params.get("url")
            if url is None:
                errors.append("endpoint_body param url is missing — example: --url http://127.0.0.1:8892/state")
            else:
                err = url_validation_error(url)
                if err:
                    errors.append(err)

        elif typ == "count_threshold":
            has_path = "path" in params and params.get("path") is not None
            has_url = "url" in params and params.get("url") is not None
            if has_path == has_url:
                errors.append(
                    "count_threshold needs exactly one source: --path or --url — example: --path %s"
                    % example_profile_path(agent)
                )
            if has_path:
                err = path_validation_error(params.get("path"), agent)
                if err:
                    errors.append(err)
            if has_url:
                err = url_validation_error(params.get("url"))
                if err:
                    errors.append(err)
            measure = params.get("measure")
            if measure not in ("chars", "bytes", "lines"):
                errors.append("measure %r is invalid: use chars | bytes | lines — example: --measure chars" % (measure,))
            limit = params.get("limit")
            if not _is_int(limit) or limit < 1:
                errors.append("limit %r is out of bounds: limit >= 1 — example: --limit 20000" % (limit,))
            pct = params.get("pct")
            if not _is_number(pct) or not (0 < pct < 1):
                errors.append("pct %r is out of bounds: 0 < pct < 1 — example: --pct 0.85" % (pct,))

    return errors


def normalized_declaration(decl):
    out = copy.deepcopy(decl)
    out.setdefault("kind", "W2S")
    out.setdefault("door", "main")
    out.setdefault("enabled", True)
    out.setdefault("params", {})
    return out


# ---------------------------------------------------------------------------
# Sources and evaluators
# ---------------------------------------------------------------------------


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_URL_OPENER = urllib.request.build_opener(_NoRedirect)


def fetch_url(url):
    """Plain GET with the design's 5 s timeout. Non-2xx is an error, never data."""
    request = urllib.request.Request(url, headers={"User-Agent": "wake-observer/1"})
    try:
        with _URL_OPENER.open(request, timeout=URL_TIMEOUT_S) as response:
            status = getattr(response, "status", response.getcode())
            if status < 200 or status >= 300:
                raise SourceError("HTTP %s from %s" % (status, url))
            return response.read()
    except urllib.error.HTTPError as exc:
        raise SourceError("HTTP %s from %s" % (exc.code, url))
    except urllib.error.URLError as exc:
        raise SourceError("cannot read %s: %s" % (url, exc.reason))
    except TimeoutError:
        raise SourceError("cannot read %s: timed out after %ss" % (url, URL_TIMEOUT_S))
    except OSError as exc:
        raise SourceError("cannot read %s: %s" % (url, exc))


def stat_file(path):
    try:
        st = os.stat(path)
    except OSError as exc:
        raise SourceError("cannot read %s: %s" % (path, exc))
    if not stat.S_ISREG(st.st_mode):
        raise SourceError("cannot read %s: not a regular file" % path)
    if st.st_size > MAX_FILE_BYTES:
        raise SourceError("%s is %d bytes, over the %d-byte bound" % (path, st.st_size, MAX_FILE_BYTES))
    return st


def read_file_bytes(path):
    st = stat_file(path)
    try:
        data = Path(path).read_bytes()
    except OSError as exc:
        raise SourceError("cannot read %s: %s" % (path, exc))
    return data, st.st_size


def _dt_from_ns(ns):
    return datetime.fromtimestamp(ns / 1000000000.0, tz=timezone.utc).astimezone()


def _mtime_evidence(ns, now):
    dt = _dt_from_ns(ns)
    age_days = int((now - dt).total_seconds() // 86400)
    return "mtime=%s age=%dd" % (dt.isoformat(timespec="seconds"), age_days)


def resolve_json_pointer(document, pointer):
    if pointer == "":
        return document
    current = document
    for raw_part in pointer.split("/")[1:]:
        part = raw_part.replace("~1", "/").replace("~0", "~")
        if isinstance(current, dict):
            if part not in current:
                raise SourceError("pointer %s does not resolve" % pointer)
            current = current[part]
        elif isinstance(current, list):
            if part == "-" or not part.isdigit():
                raise SourceError("pointer %s does not resolve" % pointer)
            index = int(part)
            if index >= len(current):
                raise SourceError("pointer %s does not resolve" % pointer)
            current = current[index]
        else:
            raise SourceError("pointer %s does not resolve" % pointer)
    return current


def json_value_text(value):
    text = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    if len(text) > 200:
        text = text[:197] + "..."
    return text


def _url_label(url):
    parsed = urllib.parse.urlparse(url)
    label = os.path.basename(parsed.path.rstrip("/"))
    return label or parsed.netloc


def _body_bytes(body):
    return body.encode("utf-8") if isinstance(body, str) else body


def _evaluation(decision, evidence, mark_before, mark_after, triggered=False, condition=False):
    return {
        "decision": decision,
        "evidence": evidence,
        "mark": mark_after,
        "mark_before": mark_before,
        "triggered": triggered,
        "condition": condition,
    }


def normalized_mark(mark, typ):
    if isinstance(mark, dict) and mark.get("type") == typ:
        return copy.deepcopy(mark)
    return {"type": typ}


def measure_count_source(params):
    measure = params.get("measure")
    if params.get("path") is not None:
        path = params.get("path")
        body, file_size = read_file_bytes(path)
        label = os.path.basename(path) or path
        size = file_size
    else:
        url = params.get("url")
        body = _body_bytes(fetch_url(url))
        label = _url_label(url)
        size = len(body)

    if measure == "bytes":
        return label, size
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise SourceError("cannot decode %s as UTF-8: %s" % (label, exc))
    if measure == "chars":
        return label, len(text)
    return label, len(text.splitlines())


def percent_nearest(numerator, denominator):
    return int(math.floor((float(numerator) / float(denominator)) * 100.0 + 0.5))


def evaluate_declaration(decl_id, decl, agent, mark=None, assume_armed=False, now=None):
    """Evaluate one valid declaration.

    This is the single evaluator used by both the observer and `wake test`.  The
    returned `mark` is the mark after a normal fire/non-fire; callers that suppress
    a fire decide separately whether to advance it.  Nothing in this function writes.
    """
    del agent  # validation has already scoped paths to the declaring agent
    now = now or now_local()
    decl = normalized_declaration(decl)
    typ = decl.get("type")
    mark_before = normalized_mark(mark, typ)

    if decl.get("enabled") is False:
        return _evaluation("disabled", "enabled: false", mark_before, copy.deepcopy(mark_before))

    params = decl.get("params", {})
    try:
        if typ == "mtime":
            path = params.get("path")
            st = stat_file(path)
            ns = st.st_mtime_ns
            evidence = _mtime_evidence(ns, now)
            comparison = params.get("comparison", "after")
            mark_after = copy.deepcopy(mark_before)
            if comparison == "after":
                if "mtime_ns" not in mark_before:
                    mark_after["mtime_ns"] = ns
                    return _evaluation("no_fire", evidence, mark_before, mark_after)
                if ns != mark_before.get("mtime_ns"):
                    mark_after["mtime_ns"] = ns
                    return _evaluation("would_wake", evidence, mark_before, mark_after, True, True)
                return _evaluation("no_fire", evidence, mark_before, mark_after)

            days = params.get("days")
            condition = now - _dt_from_ns(ns) > timedelta(days=days)
            if not condition:
                mark_after.pop("fired_mtime_ns", None)
                return _evaluation("no_fire", evidence, mark_before, mark_after)
            already = mark_before.get("fired_mtime_ns") == ns and not assume_armed
            if already:
                return _evaluation("no_fire", evidence, mark_before, mark_after, False, True)
            mark_after["fired_mtime_ns"] = ns
            return _evaluation("would_wake", evidence, mark_before, mark_after, True, True)

        if typ == "json_field":
            url = params.get("url")
            body = _body_bytes(fetch_url(url))
            try:
                document = json.loads(body.decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as exc:
                raise SourceError("unparseable JSON from %s: %s" % (url, exc))
            pointer = params.get("pointer")
            value = resolve_json_pointer(document, pointer)
            evidence = "pointer=%s value=%s" % (pointer, json_value_text(value))
            mark_after = copy.deepcopy(mark_before)
            if "seen" not in mark_before:
                mark_after["seen"] = copy.deepcopy(value)
                return _evaluation("no_fire", evidence, mark_before, mark_after)
            old = mark_before.get("seen")
            if isinstance(old, list) and isinstance(value, list):
                condition = any(item not in old for item in value)
            else:
                condition = value != old
            mark_after["seen"] = copy.deepcopy(value)
            if condition:
                return _evaluation("would_wake", evidence, mark_before, mark_after, True, True)
            return _evaluation("no_fire", evidence, mark_before, mark_after)

        if typ == "endpoint_body":
            url = params.get("url")
            body = _body_bytes(fetch_url(url))
            sha = hashlib.sha256(body).hexdigest()
            old_sha = mark_before.get("sha256")
            evidence = "sha256=%s was %s" % (sha[:16], old_sha[:16] if isinstance(old_sha, str) else "none")
            mark_after = copy.deepcopy(mark_before)
            mark_after["sha256"] = sha
            if "sha256" not in mark_before:
                return _evaluation("no_fire", evidence, mark_before, mark_after)
            if sha != old_sha:
                return _evaluation("would_wake", evidence, mark_before, mark_after, True, True)
            return _evaluation("no_fire", evidence, mark_before, mark_after)

        if typ == "count_threshold":
            label, value = measure_count_source(params)
            limit = params.get("limit")
            pct = params.get("pct")
            threshold = limit * pct
            condition = value > threshold
            operator = ">" if condition else "<="
            evidence = "%s %d/%d = %d%% %s %d%%" % (
                label,
                value,
                limit,
                percent_nearest(value, limit),
                operator,
                percent_nearest(pct, 1),
            )
            mark_after = copy.deepcopy(mark_before)
            armed = True if assume_armed else mark_before.get("armed", True)
            if condition and armed:
                mark_after["armed"] = False
                return _evaluation("would_wake", evidence, mark_before, mark_after, True, True)
            if not condition:
                mark_after["armed"] = True
            return _evaluation("no_fire", evidence, mark_before, mark_after, False, condition)

        raise SourceError("unknown declaration type %r" % (typ,))
    except SourceError as exc:
        return _evaluation("error", str(exc), mark_before, copy.deepcopy(mark_before))


# ---------------------------------------------------------------------------
# Wake log, caps, flags, and observer status
# ---------------------------------------------------------------------------


def wake_log_path(root):
    return Path(root) / "wake-log.jsonl"


def wake_flags_path(root):
    return Path(root) / "wake-flags.jsonl"


def heartbeat_path(root):
    return Path(root) / "heartbeat.json"


def observe_marks_path(root):
    return Path(root) / "marks.observe.json"


def live_marks_path(root):
    return Path(root) / "marks.json"


def wake_receipts_path(root):
    return Path(root) / "wake-receipts.jsonl"


def tick_origin():
    """Where this tick was launched from — ``launchd`` when the parent is the loader, else ``manual``.

    A tick run by hand inside a Hermes session inherits that session's HERMES_HOME; every
    wake-log row and heartbeat records which of the two produced it.
    """
    return "launchd" if os.getppid() == 1 else "manual"


def append_decision(root, ts, agent, predicate, decision, evidence, door, would_suppress=None, message_id=None):
    row = {
        "ts": ts,
        "agent": agent,
        "predicate": predicate,
        "decision": decision,
        "evidence": evidence,
        "message_id": message_id,
        "door": door,
        "would_suppress": would_suppress,
        "via": tick_origin(),
    }
    append_jsonl(wake_log_path(root), row)
    return row


def cap_status(root, agent, predicate, cap, now=None, decision="would_wake"):
    now = now or now_local()
    count = cap.get("count") if isinstance(cap, dict) else None
    days = cap.get("days") if isinstance(cap, dict) else None
    if not _is_int(count) or not _is_int(days) or count < 1 or days < 1:
        return {"count": count, "days": days, "used": 0, "next_allowed": None}
    cutoff = now - timedelta(days=days)
    stamps = []
    for row in iter_jsonl(wake_log_path(root)) or ():
        if row.get("agent") != agent or row.get("predicate") != predicate:
            continue
        if row.get("decision") != decision:
            continue
        ts = parse_timestamp(row.get("ts"))
        if ts is not None and ts >= cutoff:
            stamps.append(ts)
    stamps.sort()
    used = len(stamps)
    if used >= count:
        next_allowed = isoformat(stamps[0] + timedelta(days=days))
    else:
        next_allowed = "now"
    return {"count": count, "days": days, "used": used, "next_allowed": next_allowed}


def cap_plain(count, days):
    noun = "wake" if count == 1 else "wakes"
    return "%d per %d days — at most %s %s in any %d-day window" % (
        count,
        days,
        "one" if count == 1 else str(count),
        noun,
        days,
    )


def iter_flags(root):
    return iter_jsonl(wake_flags_path(root)) or ()


def meaningless_flag_count(root, agent, predicate, decl):
    anchor = parse_timestamp(decl.get("updated_at")) if isinstance(decl, dict) else None
    count = 0
    for row in iter_flags(root):
        if row.get("agent") != agent or row.get("predicate") != predicate or row.get("why") != "meaningless":
            continue
        ts = parse_timestamp(row.get("ts"))
        if ts is None:
            continue
        if anchor is None or ts > anchor:
            count += 1
    return count


def total_flag_count(root, agent, predicate):
    count = 0
    for row in iter_flags(root):
        if row.get("agent") == agent and row.get("predicate") == predicate:
            count += 1
    return count


def predicate_history(root, agent, predicate):
    last_evaluated = None
    last_fired = None
    for row in iter_jsonl(wake_log_path(root)) or ():
        if row.get("agent") != agent or row.get("predicate") != predicate:
            continue
        ts = row.get("ts") if isinstance(row.get("ts"), str) else None
        if ts:
            last_evaluated = ts
        if row.get("decision") in ("wake", "would_wake") and ts:
            last_fired = ts
    return last_evaluated, last_fired


def observer_status(root, now=None):
    now = now or now_local()
    heartbeat = load_json_object(heartbeat_path(root))
    last_tick = heartbeat.get("ts") if isinstance(heartbeat.get("ts"), str) else None
    ts = parse_timestamp(last_tick) if last_tick else None
    if ts is None:
        return {"last_tick": None, "age_s": None, "running": False}
    age = max(0.0, (now - ts).total_seconds())
    return {"last_tick": last_tick, "age_s": age, "running": age <= OBSERVER_RUNNING_AGE_S}


def format_age(seconds):
    seconds = int(seconds)
    if seconds < 60:
        return "%ds" % seconds
    if seconds < 3600:
        return "%dm" % (seconds // 60)
    return "%dh" % (seconds // 3600)


def observer_line(status):
    if status.get("last_tick") is None:
        return "observer last tick: never — not running"
    age = format_age(status.get("age_s") or 0)
    return "observer last tick: %s — %s" % (age, "running" if status.get("running") else "not running")


# ---------------------------------------------------------------------------
# The observe-mode tick
# ---------------------------------------------------------------------------


def load_seats(root):
    path = Path(root) / "seats.yaml"
    if not path.exists():
        return []
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, yaml.YAMLError):
        return []

    seats = []
    if isinstance(raw, dict) and isinstance(raw.get("seats"), list):
        items = raw.get("seats")
        for item in items:
            if isinstance(item, dict) and isinstance(item.get("agent"), str):
                seat = dict(item)
                seat["mode"] = seat.get("mode", "off")
                seats.append(seat)
    elif isinstance(raw, dict) and isinstance(raw.get("seats"), dict):
        for agent, item in raw.get("seats", {}).items():
            if isinstance(item, dict):
                seat = dict(item)
                seat["agent"] = agent
                seat["mode"] = seat.get("mode", "off")
                seats.append(seat)
    elif isinstance(raw, list):
        for item in raw:
            if isinstance(item, dict) and isinstance(item.get("agent"), str):
                seat = dict(item)
                seat["mode"] = seat.get("mode", "off")
                seats.append(seat)
    elif isinstance(raw, dict):
        for agent, item in raw.items():
            if agent == "seats" or not isinstance(item, dict):
                continue
            seat = dict(item)
            seat["agent"] = agent
            seat["mode"] = seat.get("mode", "off")
            seats.append(seat)
    return seats


def _raw_door(raw):
    if isinstance(raw, dict) and isinstance(raw.get("door"), str) and raw.get("door"):
        return raw.get("door")
    return "main"


def seat_mode_for(root, agent):
    """The caller's declared seat mode (``off`` when the seat isn't in seats.yaml)."""
    for seat in load_seats(root):
        if seat.get("agent") == agent:
            mode = seat.get("mode")
            return mode if isinstance(mode, str) else "off"
    return "off"


# --- live mode: door resolution, idle gate, send, receipts ----------------------
#
# Door → session (SPEC §2.1.5): `door: "main"` resolves through the seat
# profile's platforms.mesh.extra.target_session (the shared global
# ~/.hermes/config.yaml is the fallback); a named door resolves through
# platforms.mesh.extra.session_map (a seat-level session_map in seats.yaml
# overrides when present). `main` is reserved — never looked up in session_map.


def _config_mesh_extra(config_path):
    try:
        data = yaml.safe_load(Path(config_path).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, yaml.YAMLError):
        return {}
    if not isinstance(data, dict):
        return {}
    platforms = data.get("platforms")
    mesh = platforms.get("mesh") if isinstance(platforms, dict) else None
    extra = mesh.get("extra") if isinstance(mesh, dict) else None
    return extra if isinstance(extra, dict) else {}


def seat_target_session(profile_dir):
    home = hermes_home_path()
    if home.parent.name == "profiles":
        home = home.parent.parent
    for config_path in (Path(profile_dir) / "config.yaml", home / "config.yaml"):
        target = _config_mesh_extra(config_path).get("target_session")
        if isinstance(target, str) and target.strip():
            return target.strip()
    return None


def seat_session_map(seat, profile_dir):
    override = seat.get("session_map") if isinstance(seat, dict) else None
    if isinstance(override, dict) and override:
        return override
    mapping = _config_mesh_extra(Path(profile_dir) / "config.yaml").get("session_map")
    return mapping if isinstance(mapping, dict) else {}


def seat_gate_key(seat, profile_dir, door):
    """(key, error) — the full `agent:main:<platform:chat_type:chat_id>` session
    key the gate compares against a unit's `route`/`session`."""
    if door == "main":
        target = seat_target_session(profile_dir)
        if target is None:
            return None, "door 'main' unresolved: no target_session in profile or global config"
        return "agent:main:" + target, None
    value = seat_session_map(seat, profile_dir).get(door)
    if not isinstance(value, str) or not value.strip():
        return None, "door %r is not in the seat's session_map" % (door,)
    return "agent:main:" + value.strip(), None


def gateway_active_work(profile_dir):
    """(units, error) — the seat gateway's active-work units over the control
    socket; (None, reason) on any failure so the caller can fail-closed."""
    try:
        sender.ensure_live_import_paths(profile_dir)
        from gateway.control_socket import query_gateway_control
    except Exception as exc:  # unreachable gate is a suppression, not a crash
        return None, str(exc)
    try:
        answer = query_gateway_control(Path(profile_dir), "active-work", timeout=5.0)
    except Exception as exc:  # timeout/socket errors land here too
        return None, str(exc)
    if not isinstance(answer, dict) or not isinstance(answer.get("active_work"), list):
        return None, "no active_work answer"
    return answer["active_work"], None


def gate_blocks(units, gate_key):
    """A unit blocks the wake only when its `route` (or `session`) equals the
    resolved key — sessionless units (cron/api/deferred) and `managed` units
    (which have no route) never block."""
    return any(
        unit.get("route") == gate_key or unit.get("session") == gate_key
        for unit in units
        if isinstance(unit, dict)
    )


def append_receipt(root, ts, agent, predicate, message_id, state, session, ambiguous):
    row = {
        "ts": ts,
        "message_id": message_id,
        "agent": agent,
        "predicate": predicate,
        "state": state,
        "session": session,
        "ambiguous": ambiguous,
    }
    append_jsonl(wake_receipts_path(root), row)
    return row


def last_receipt_state(root, message_id):
    state = None
    for row in iter_jsonl(wake_receipts_path(root)):
        if row.get("message_id") == message_id:
            state = row.get("state")
    return state


def poll_seat_pending(root, seat, marks, ts, now):
    """One poll per outstanding wake this tick (§2.1.9). Walks the seat's live
    marks' `pending` lists — appends to wake-receipts.jsonl on state change,
    drops entries at a terminal state or after T = 15 min (one `unknown`
    row). Returns the poll error count for this tick's heartbeat."""
    agent = seat["agent"]
    errors = 0
    agent_marks = marks.get(agent)
    if not isinstance(agent_marks, dict):
        return 0
    for decl_id, mark in agent_marks.items():
        if not isinstance(mark, dict):
            continue
        pending = mark.get("pending")
        if not isinstance(pending, list) or not pending:
            continue
        keep = []
        for entry in pending:
            if not isinstance(entry, dict) or not entry.get("task_id"):
                continue
            anchor = parse_timestamp(entry.get("ts"))
            if anchor is not None and anchor.tzinfo is None:
                anchor = anchor.astimezone()
            if anchor is None or now - anchor > RECEIPT_MAX_AGE:
                append_receipt(root, ts, agent, decl_id, entry["task_id"], "unknown", None, False)
                continue
            try:
                answer = sender.poll_receipt(seat, entry["task_id"])
            except Exception:  # a poll seam that raises counts once and retries
                errors += 1
                keep.append(entry)
                continue
            if not isinstance(answer, dict) or answer.get("error") is not None:
                errors += 1
                keep.append(entry)
                continue
            if answer.get("answer") == "state":
                state = answer.get("state")
                if state != last_receipt_state(root, entry["task_id"]):
                    append_receipt(
                        root, ts, agent, decl_id, entry["task_id"], state,
                        answer.get("session"), bool(answer.get("ambiguous")),
                    )
                if state in RECEIPT_TERMINAL_STATES:
                    continue
            keep.append(entry)
        mark["pending"] = keep
    return errors


def _suppression_logged(mark):
    logged = mark.get("suppression_logged")
    if isinstance(logged, str):
        return {logged}
    if isinstance(logged, (list, set, frozenset)):
        return {item for item in logged if isinstance(item, str)}
    return set()


def live_fire(root, ts, now, seat, decl_id, decl, result):
    """Handle a triggered live evaluation (§2.1.4–§2.1.8).

    flags → cap → door → idle gate → send. Returns (final_mark, sent, errors):
    suppressed kinds log once per arming through the mark's `suppression_logged`
    set; send_failed logs once per arming too but holds the minted task_id in
    `attempt_task_id` so the retry reuses it; a successful send advances the
    evaluator mark and appends one `pending` entry for the receipt poll.
    """
    agent = seat["agent"]
    door = decl.get("door", "main")
    evidence = result.get("evidence", "")
    mark = copy.deepcopy(result.get("mark_before", {}))
    mark["type"] = decl.get("type")
    logged = _suppression_logged(mark)

    decision = None
    if meaningless_flag_count(root, agent, decl_id, decl) >= 3:
        decision = "suppressed:flags"
    else:
        cap = cap_status(root, agent, decl_id, decl.get("cap"), now, decision="wake")
        if _is_int(cap.get("count")) and cap["used"] >= cap["count"]:
            decision = "suppressed:cap"
            evidence = "%s — cap %d/%d in %dd" % (evidence, cap["used"], cap["count"], cap["days"])
        else:
            profile_dir = sender.seat_profile_dir(seat)
            gate_key, door_error = seat_gate_key(seat, profile_dir, door)
            if door_error:
                decision = "suppressed:door-unmapped"
                evidence = "%s — %s" % (evidence, door_error)
            else:
                try:
                    units, gate_error = gateway_active_work(profile_dir)
                except Exception as exc:  # a gate seam that raises fails closed
                    units, gate_error = None, str(exc)
                if gate_error is not None or not isinstance(units, list):
                    decision = "suppressed:busy"
                    evidence = "%s — gate unavailable: %s" % (evidence, gate_error or "no active_work answer")
                elif gate_blocks(units, gate_key):
                    decision = "suppressed:busy"
                    evidence = "%s — session busy: %s" % (evidence, gate_key)

    if decision:
        if decision not in logged:
            append_decision(root, ts, agent, decl_id, decision, evidence, door)
        logged.add(decision)
        mark["suppression_logged"] = sorted(logged)
        return mark, 0, 0

    task_id = mark.get("attempt_task_id")
    if not isinstance(task_id, str) or not task_id:
        task_id = str(uuid.uuid4())
    message = "you have a turn: %s — ~/.hermes/fleet/state/wake/predicates/%s.yaml\ndo: %s" % (decl_id, agent, decl.get("do", ""))
    try:
        ok, sent_id, reason = sender.send_wake(seat, message, door, task_id)
    except Exception as exc:  # an injected seam that raises is a send_failed
        ok, sent_id, reason = False, task_id, str(exc)
    if not ok:
        mark["attempt_task_id"] = task_id
        if "send_failed" not in logged:
            append_decision(root, ts, agent, decl_id, "send_failed", "%s — send_failed: %s" % (evidence, reason), door)
        logged.add("send_failed")
        mark["suppression_logged"] = sorted(logged)
        return mark, 0, 1

    mark = copy.deepcopy(result.get("mark", {}))
    mark["type"] = decl.get("type")
    pending = mark.get("pending")
    if not isinstance(pending, list):
        pending = []
    pending.append({"task_id": sent_id, "ts": ts})
    mark["pending"] = pending
    mark.pop("attempt_task_id", None)
    mark.pop("suppression_logged", None)
    append_decision(root, ts, agent, decl_id, "wake", evidence, door, message_id=sent_id)
    return mark, 1, 0


def tick(state_root=None, now=None):
    """Run one tick across observe + live seats. Returns the heartbeat counters."""
    root = Path(state_root) if state_root is not None else state_root_path()
    now = now or now_local()
    ts = isoformat(now)
    root.mkdir(parents=True, exist_ok=True)
    predicates_dir(root).mkdir(parents=True, exist_ok=True)

    seats = load_seats(root)
    observe_seats = []
    live_seats = []
    errors = 0
    for seat in seats:
        agent = seat.get("agent")
        if not isinstance(agent, str):
            continue
        mode = seat.get("mode")
        if mode == "observe":
            observe_seats.append(seat)
        elif mode == "live":
            live_seats.append(seat)
        elif mode == "off":
            continue
        else:
            append_decision(
                root, ts, agent, "<seat>", "error",
                "seat %s mode '%s' not one of observe|live|off" % (agent, mode), "main",
            )
            errors += 1
    active_seats = observe_seats + live_seats

    marks = load_json_object(observe_marks_path(root))
    live_marks = load_json_object(live_marks_path(root))

    # Receipt poll — outstanding wakes from previous ticks (§2.1.9); entries
    # minted this tick aren't touched.
    for seat in live_seats:
        errors += poll_seat_pending(root, seat, live_marks, ts, now)

    fired = 0
    sent = 0
    predicate_count = 0
    work_items = []

    for seat in active_seats:
        agent = seat.get("agent")
        path = predicates_file(root, agent)
        if not path.exists():
            continue
        try:
            data = load_predicates_file(path)
        except PredicateFileError as exc:
            append_decision(root, ts, agent, "<file>", "declaration_invalid", "declaration_invalid: %s <file> %s" % (agent, exc), "main")
            errors += 1
            continue

        seat_marks = live_marks if seat.get("mode") == "live" else marks
        for raw_id, raw_decl in data.get("predicates", {}).items():
            decl_id = str(raw_id)
            predicate_count += 1
            validation_errors = validate_declaration(decl_id, raw_decl, agent)
            if validation_errors:
                reason = "; ".join(validation_errors)
                append_decision(
                    root,
                    ts,
                    agent,
                    decl_id,
                    "declaration_invalid",
                    "declaration_invalid: %s %s %s" % (agent, decl_id, reason),
                    _raw_door(raw_decl),
                )
                errors += 1
                continue
            decl = normalized_declaration(raw_decl)
            if decl.get("enabled") is False:
                continue
            agent_marks = seat_marks.get(agent) if isinstance(seat_marks.get(agent), dict) else {}
            work_items.append((seat, decl_id, decl, copy.deepcopy(agent_marks.get(decl_id, {}))))

    results = {}
    if work_items:
        executor = concurrent.futures.ThreadPoolExecutor(max_workers=min(MAX_TICK_WORKERS, len(work_items)))
        try:
            futures = []
            for seat, decl_id, decl, mark in work_items:
                futures.append(
                    ((seat["agent"], decl_id), executor.submit(evaluate_declaration, decl_id, decl, seat["agent"], mark, False, now))
                )
            deadline = time.monotonic() + TICK_DEADLINE_S
            for key, future in futures:
                agent, decl_id = key
                item = next(item for item in work_items if (item[0]["agent"], item[1]) == key)
                timeout = max(0.001, deadline - time.monotonic())
                try:
                    results[key] = future.result(timeout=timeout)
                except concurrent.futures.TimeoutError:
                    mark_before = normalized_mark(item[3], item[2].get("type"))
                    results[key] = _evaluation("error", "evaluation exceeded the 50 s tick deadline", mark_before, copy.deepcopy(mark_before))
                except Exception as exc:
                    mark_before = normalized_mark(item[3], item[2].get("type"))
                    results[key] = _evaluation("error", "evaluator error: %s" % exc, mark_before, copy.deepcopy(mark_before))
        finally:
            executor.shutdown(wait=False, cancel_futures=True)

    for seat, decl_id, decl, _old_mark in work_items:
        agent = seat["agent"]
        mode = seat.get("mode")
        result = results.get((agent, decl_id))
        if result is None:
            continue
        door = decl.get("door", "main")
        seat_marks = live_marks if mode == "live" else marks

        if mode == "live" and result.get("triggered"):
            fired += 1
            final_mark, sent_inc, error_inc = live_fire(root, ts, now, seat, decl_id, decl, result)
            sent += sent_inc
            errors += error_inc
        else:
            final_mark = copy.deepcopy(result.get("mark", {}))
            final_mark["type"] = decl.get("type")

            if result.get("decision") == "error":
                append_decision(root, ts, agent, decl_id, "error", result.get("evidence", "error"), door)
                errors += 1
            elif result.get("triggered"):
                fired += 1
                suspended = meaningless_flag_count(root, agent, decl_id, decl) >= 3
                if suspended:
                    final_mark = copy.deepcopy(result.get("mark_before", {}))
                    final_mark["type"] = decl.get("type")
                    already_logged = bool(final_mark.get("flags_suppression_logged"))
                    if not already_logged:
                        append_decision(root, ts, agent, decl_id, "suppressed:flags", result.get("evidence", ""), door)
                    final_mark["flags_suppression_logged"] = True
                else:
                    cap = cap_status(root, agent, decl_id, decl.get("cap"), now)
                    would_suppress = "cap" if cap.get("used", 0) >= cap.get("count", 1) else None
                    append_decision(
                        root,
                        ts,
                        agent,
                        decl_id,
                        "would_wake",
                        result.get("evidence", ""),
                        door,
                        would_suppress,
                    )
                    final_mark.pop("flags_suppression_logged", None)
            else:
                if not result.get("condition"):
                    final_mark.pop("flags_suppression_logged", None)
                    if mode == "live":
                        final_mark.pop("suppression_logged", None)
                        final_mark.pop("attempt_task_id", None)

        final_mark["last_evaluated"] = ts
        seat_marks.setdefault(agent, {})
        if not isinstance(seat_marks.get(agent), dict):
            seat_marks[agent] = {}
        seat_marks[agent][decl_id] = final_mark

    write_json_atomic(observe_marks_path(root), marks)
    write_json_atomic(live_marks_path(root), live_marks)
    heartbeat = {
        "ts": ts,
        "seats": len(active_seats),
        "predicates": predicate_count,
        "fired": fired,
        "sent": sent,
        "errors": errors,
        "via": tick_origin(),
    }
    write_json_atomic(heartbeat_path(root), heartbeat)
    return heartbeat


def observer_main(argv=None):
    parser = argparse.ArgumentParser(prog="wake-observer.py")
    parser.add_argument("--tick", action="store_true", help="run one observer tick")
    args = parser.parse_args(argv)
    if args.tick:
        tick()
        return 0
    parser.error("--tick is required")
    return 2


# ---------------------------------------------------------------------------
# The agent-facing CLI (imported by fleet/bin/wake)
# ---------------------------------------------------------------------------


def require_agent():
    agent = os.environ.get("HERMES_PROFILE")
    if agent is None or not agent.strip():
        raise CliRefusal(
            "HERMES_PROFILE is not set; it names the calling agent — example: HERMES_PROFILE=alice wake list"
        )
    agent = agent.strip()
    if agent in (".", "..") or "/" in agent or "\x00" in agent:
        raise CliRefusal("HERMES_PROFILE %r is not an agent name — example: HERMES_PROFILE=alice wake list" % agent)
    return agent


def cli_load_predicates(root, agent):
    path = predicates_file(root, agent)
    try:
        return path, load_predicates_file(path)
    except PredicateFileError as exc:
        raise CliRefusal(str(exc))


def parse_cap_text(text):
    if text is None:
        return None
    parts = text.split("/")
    if len(parts) != 2:
        raise CliRefusal("cap %r is invalid: use <count>/<days> — example: --cap 1/7" % text)
    try:
        count = int(parts[0], 10)
        days = int(parts[1], 10)
    except ValueError:
        raise CliRefusal("cap %r is invalid: count and days are integers — example: --cap 1/7" % text)
    return {"count": count, "days": days}


def parse_enabled_text(text):
    if text is None:
        return True
    if text == "true":
        return True
    if text == "false":
        return False
    raise CliRefusal("enabled %r is invalid: use true or false — example: --enabled true" % text)


def validate_or_refuse(decl_id, decl, agent):
    errors = validate_declaration(decl_id, decl, agent)
    if errors:
        raise CliRefusal("; ".join(errors))


def command_add(args):
    agent = require_agent()
    root = state_root_path()
    path, data = cli_load_predicates(root, agent)
    predicates = data["predicates"]
    if args.id in predicates:
        raise CliRefusal(
            "id %r already exists for agent %r; the existing declaration is untouched — choose a new id, for example %r"
            % (args.id, agent, args.id + "-2")
        )

    params = {}
    for name in ("path", "comparison", "days", "url", "pointer", "measure", "limit", "pct"):
        value = getattr(args, name)
        if value is not None:
            params[name] = value

    decl = {
        "type": args.type,
        "params": params,
        "kind": args.kind or "W2S",
        "door": args.door or "main",
        "cap": parse_cap_text(args.cap),
        "do": args.do,
        "enabled": parse_enabled_text(args.enabled),
    }
    validate_or_refuse(args.id, decl, agent)
    decl["updated_at"] = now_iso()
    predicates[args.id] = decl
    predicates_dir(root).mkdir(parents=True, exist_ok=True)
    write_predicates_file(path, data)

    evaluation = evaluate_declaration(args.id, decl, agent, None, True)
    print("added %s" % args.id)
    print("decision: %s" % evaluation["decision"])
    print("evidence: %s" % evaluation["evidence"])
    print("cap: %s" % cap_plain(decl["cap"]["count"], decl["cap"]["days"]))
    return 0


def command_test(args):
    agent = require_agent()
    root = state_root_path()
    _path, data = cli_load_predicates(root, agent)
    predicates = data["predicates"]
    if args.id not in predicates:
        raise CliRefusal("id %r is not declared for agent %r" % (args.id, agent))
    raw = predicates[args.id]
    errors = validate_declaration(args.id, raw, agent)
    if errors:
        raise CliRefusal("declaration %r is invalid: %s" % (args.id, "; ".join(errors)))
    decl = normalized_declaration(raw)
    marks = load_json_object(live_marks_path(root) if seat_mode_for(root, agent) == "live" else observe_marks_path(root))
    agent_marks = marks.get(agent) if isinstance(marks.get(agent), dict) else {}
    evaluation = evaluate_declaration(args.id, decl, agent, agent_marks.get(args.id), True)
    print("decision: %s" % evaluation["decision"])
    print("evidence: %s" % evaluation["evidence"])
    return 0


def command_list(args):
    agent = require_agent()
    root = state_root_path()
    path, data = cli_load_predicates(root, agent)
    mode = seat_mode_for(root, agent)
    marks = load_json_object(live_marks_path(root) if mode == "live" else observe_marks_path(root))
    agent_marks = marks.get(agent) if isinstance(marks.get(agent), dict) else {}
    cap_decision = "wake" if mode == "live" else "would_wake"
    rows = []
    for raw_id, raw in data["predicates"].items():
        decl_id = str(raw_id)
        errors = validate_declaration(decl_id, raw, agent)
        valid = not errors
        decl = normalized_declaration(raw) if isinstance(raw, dict) else {}
        enabled = decl.get("enabled") if isinstance(decl.get("enabled"), bool) else False
        state = "invalid" if not valid else ("enabled" if enabled else "disabled")
        cap = cap_status(root, agent, decl_id, decl.get("cap") if isinstance(decl, dict) else None, decision=cap_decision)
        last_evaluated, last_fired = predicate_history(root, agent, decl_id)
        mark = agent_marks.get(decl_id) if isinstance(agent_marks.get(decl_id), dict) else {}
        if isinstance(mark.get("last_evaluated"), str):
            last_evaluated = mark.get("last_evaluated")
        rows.append(
            {
                "id": decl_id,
                "type": raw.get("type") if isinstance(raw, dict) else None,
                "enabled": enabled,
                "state": state,
                "reason": "; ".join(errors) if errors else None,
                "cap": cap,
                "last_evaluated": last_evaluated,
                "last_fired": last_fired,
                "flags": total_flag_count(root, agent, decl_id),
            }
        )

    status = observer_status(root)
    if args.json:
        printable_rows = []
        for row in rows:
            out = dict(row)
            out.pop("reason", None)
            printable_rows.append(out)
        print(
            json.dumps(
                {
                    "agent": agent,
                    "declarations_file": str(path),
                    "predicates": printable_rows,
                    "observer": status,
                },
                ensure_ascii=False,
                separators=(",", ":"),
            )
        )
        return 0

    print("seat: %s — mode: %s" % (agent, mode))
    for row in rows:
        if row["state"] == "invalid":
            print("%s — invalid — %s" % (row["id"], row["reason"]))
            continue
        cap = row["cap"]
        print(
            "%s — %s — %s — %s/%s in %sd — next allowed %s — last evaluated %s — last fired %s — flags %d"
            % (
                row["id"],
                row["state"],
                row["type"],
                cap.get("used", 0),
                cap.get("count"),
                cap.get("days"),
                cap.get("next_allowed"),
                row["last_evaluated"] or "never",
                row["last_fired"] or "never",
                row["flags"],
            )
        )
    print(observer_line(status))
    return 0


def example_text(typ, agent):
    profile = str(profile_root_for(agent))
    memory = profile + "/memories/MEMORY.md"
    values = {"memory": memory, "agent": agent}
    templates = {
        "mtime": (
            "# mtime — fire once when the file's mtime moves after the stored baseline\n"
            'wake add file_changed_example --type mtime --path %(memory)s --comparison after --cap 1/7 --do "inspect the changed file"'
        ),
        "json_field": (
            "# json_field — fire only when a list gains an element (or a scalar changes)\n"
            'wake add new_assignment_example --type json_field --url http://127.0.0.1:8892/holding/%(agent)s --pointer /ids --cap 1/7 --do "read the new assignment"'
        ),
        "endpoint_body": (
            "# endpoint_body — fire when sha256(response body) changes after the baseline\n"
            'wake add endpoint_changed_example --type endpoint_body --url http://127.0.0.1:8892/state --cap 1/7 --do "inspect the changed endpoint"'
        ),
        "count_threshold": (
            "# count_threshold — the worked memory declaration: MEMORY.md over 85%% of 20,000 chars\n"
            'wake add memory_md_over_85 --type count_threshold --path %(memory)s --measure chars --limit 20000 --pct 0.85 --cap 1/7 --do "run memory-management in this session"'
        ),
    }
    return templates[typ] % values


def command_example(args):
    agent = os.environ.get("HERMES_PROFILE") or "alice"
    if args.type:
        if args.type not in TYPE_NAMES:
            raise CliRefusal(
                "type %r is not one of: %s — try: wake example mtime" % (args.type, TYPE_LIST_TEXT)
            )
        print(example_text(args.type, agent))
        return 0
    print("\n\n".join(example_text(typ, agent) for typ in TYPE_NAMES))
    print("\ncap means: %s" % cap_plain(1, 7))
    return 0


def command_flag(args):
    agent = require_agent()
    root = state_root_path()
    _path, data = cli_load_predicates(root, agent)
    if args.id not in data["predicates"]:
        raise CliRefusal("id %r is not declared for agent %r" % (args.id, agent))
    if args.why not in FLAG_REASONS:
        raise CliRefusal(
            "why %r is not one of: stale | meaningless | wrong-door | too-often — example: wake flag %s --why meaningless"
            % (args.why, args.id)
        )
    append_jsonl(
        wake_flags_path(root),
        {"ts": now_iso(), "agent": agent, "predicate": args.id, "why": args.why},
    )
    print("flagged %s %s" % (args.id, args.why))
    return 0


def _rewrite_declaration(args, enabled_value=None, new_cap=None, verb=None):
    agent = require_agent()
    root = state_root_path()
    path, data = cli_load_predicates(root, agent)
    predicates = data["predicates"]
    if args.id not in predicates:
        raise CliRefusal("id %r is not declared for agent %r" % (args.id, agent))
    if not isinstance(predicates[args.id], dict):
        raise CliRefusal("declaration %r is invalid: it must be a mapping" % args.id)
    decl = copy.deepcopy(predicates[args.id])
    if enabled_value is not None:
        decl["enabled"] = enabled_value
    if new_cap is not None:
        decl["cap"] = new_cap
    validate_or_refuse(args.id, decl, agent)
    decl["updated_at"] = now_iso()
    predicates[args.id] = decl
    write_predicates_file(path, data)
    if verb == "cap":
        print("cap %s: %s" % (args.id, cap_plain(new_cap["count"], new_cap["days"])))
    else:
        print("%s %s" % (verb, args.id))
    return 0


def command_disable(args):
    return _rewrite_declaration(args, enabled_value=False, verb="disabled")


def command_enable(args):
    return _rewrite_declaration(args, enabled_value=True, verb="enabled")


def command_cap(args):
    return _rewrite_declaration(args, new_cap={"count": args.count, "days": args.days}, verb="cap")


def build_cli_parser():
    parser = argparse.ArgumentParser(prog="wake")
    sub = parser.add_subparsers(dest="command", required=True)

    add = sub.add_parser("add")
    add.add_argument("id")
    add.add_argument("--type")
    add.add_argument("--path")
    add.add_argument("--comparison")
    add.add_argument("--days", type=int)
    add.add_argument("--url")
    add.add_argument("--pointer")
    add.add_argument("--measure")
    add.add_argument("--limit", type=int)
    add.add_argument("--pct", type=float)
    add.add_argument("--cap")
    add.add_argument("--do")
    add.add_argument("--kind")
    add.add_argument("--door")
    add.add_argument("--enabled")
    add.set_defaults(handler=command_add)

    test = sub.add_parser("test")
    test.add_argument("id")
    test.set_defaults(handler=command_test)

    list_parser = sub.add_parser("list")
    list_parser.add_argument("--json", action="store_true")
    list_parser.set_defaults(handler=command_list)

    example = sub.add_parser("example")
    example.add_argument("type", nargs="?")
    example.set_defaults(handler=command_example)

    flag = sub.add_parser("flag")
    flag.add_argument("id")
    flag.add_argument("--why")
    flag.set_defaults(handler=command_flag)

    disable = sub.add_parser("disable")
    disable.add_argument("id")
    disable.set_defaults(handler=command_disable)

    enable = sub.add_parser("enable")
    enable.add_argument("id")
    enable.set_defaults(handler=command_enable)

    cap = sub.add_parser("cap")
    cap.add_argument("id")
    cap.add_argument("count", type=int)
    cap.add_argument("days", type=int)
    cap.set_defaults(handler=command_cap)
    return parser


def cli_main(argv=None):
    parser = build_cli_parser()
    args = parser.parse_args(argv)
    try:
        return args.handler(args)
    except CliRefusal as exc:
        print("refusal: %s" % exc, file=sys.stderr)
        return 2


def main(argv=None):
    return observer_main(argv)


if __name__ == "__main__":
    sys.exit(main())
