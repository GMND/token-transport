"""Structured JSONL logging for the prototype (ROADMAP item A3).

Every interesting thing the transport does — a node sending, a node
receiving, the hub publishing or rejecting, the spool appending or
draining, moderation accepting a complaint or issuing a ban — is
emitted as ONE JSON object per line (JSONL). JSONL because the point of
the log is post-hoc analysis by machines and humans alike: every line is
independently parseable, greppable, and replayable, with no multi-line
record framing to get wrong.

Design rules (prototype scope, matching the rest of ``proto``):

  * ``configure(level, path=None)`` sets the sink. ``path=None`` (the
    default) writes to stderr so a short-lived demo leaves no files;
    a path writes JSONL there (append mode, UTF-8, parent dirs created).
  * ``log_event(event, **fields)`` emits one record. Records always
    carry the same three fixed keys first — ``ts`` (ISO-8601 UTC with
    milliseconds), ``event`` (the event name), ``level`` (the severity
    name) — followed by the caller's fields in call order.
  * ``level`` filters: an event below the configured threshold is
    dropped. Levels are the standard four (DEBUG/INFO/WARNING/ERROR).
  * Logging is OFF until ``configure`` is called, and ``log_event``
    NEVER raises: a logging failure must not take down a send, a
    receive, or a ban. Fields that are not JSON-serialisable fall back
    to ``str`` rather than exploding mid-transport.
  * A single module-level sink, guarded by a lock, because the hub is
    single-threaded and the MCP server may hand frames across threads.

Wiring (ROADMAP A3): ``Node.send``/``Node.recv`` (proto.node),
``Hub.publish`` and the ban path (proto.hub), spool writes and drains
(proto.spool), and moderation decisions (proto.moderation).

Usage::

    from proto import ttlog

    ttlog.configure("INFO", "run.jsonl")   # or omit path -> stderr
    ttlog.log_event("node.send", node_id="alice", channel=1001)
"""
from __future__ import annotations

import json
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path

DEBUG = 10
INFO = 20
WARNING = 30
ERROR = 40

LEVELS = {"DEBUG": DEBUG, "INFO": INFO, "WARNING": WARNING, "ERROR": ERROR}
_NAMES = {v: k for k, v in LEVELS.items()}

_lock = threading.Lock()
_state = {"enabled": False, "level": INFO, "path": None, "fh": None}


class LogError(ValueError):
    """Raised for an unusable log level at configure time."""


def _resolve_level(level) -> int:
    """Map a level (int or name, case-insensitive) to its severity number.

    Raises LogError for anything else — a typo'd level is a programming
    error and should be loud, unlike a logging failure at emit time.
    """
    if isinstance(level, bool):  # bool is an int subclass; never a level
        raise LogError(f"invalid log level: {level!r}")
    if isinstance(level, int):
        if level in _NAMES:
            return level
        raise LogError(f"invalid log level: {level!r}")
    if isinstance(level, str):
        key = level.strip().upper()
        if key in LEVELS:
            return LEVELS[key]
    raise LogError(f"invalid log level: {level!r}")


def configure(level="INFO", path=None, enabled=True) -> None:
    """Set the log sink: minimum ``level``, output ``path`` (None = stderr).

    ``enabled=False`` silences logging without touching the configured
    sink (useful for tests and for the MCP server's quiet mode). Calling
    configure again closes the previous file handle first, so switching
    paths mid-run leaks nothing on Windows.
    """
    lvl = _resolve_level(level)
    with _lock:
        fh = _state["fh"]
        _state["fh"] = None
        if fh is not None:
            try:
                fh.close()
            except OSError:  # pragma: no cover - defensive
                pass
        _state["enabled"] = bool(enabled)
        _state["level"] = lvl
        _state["path"] = None
        if enabled and path is not None:
            p = Path(path)
            if p.parent and str(p.parent) not in ("", "."):
                p.parent.mkdir(parents=True, exist_ok=True)
            _state["fh"] = open(p, "a", encoding="utf-8")
            _state["path"] = str(p)


def log_event(event, *, level="INFO", **fields) -> None:
    """Emit one JSONL record ``{ts, event, level, **fields}``.

    Dropped silently when logging is disabled or ``level`` is below the
    configured threshold. Never raises — see the module docstring.
    """
    try:
        lvl = _resolve_level(level)
    except LogError:
        return  # bad level at a call site: drop, do not crash the caller
    try:
        with _lock:
            if not _state["enabled"] or lvl < _state["level"]:
                return
            record = {
                "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
                "event": event,
                "level": _NAMES[lvl],
            }
            record.update(fields)
            line = json.dumps(record, default=str, separators=(",", ":")) + "\n"
            fh = _state["fh"]
            if fh is not None:
                fh.write(line)
                fh.flush()
            else:
                sys.stderr.write(line)
                sys.stderr.flush()
    except Exception:  # pragma: no cover - logging must never break transport
        pass


def current_path():
    """Return the configured output path, or None for the stderr sink."""
    with _lock:
        return _state["path"]


def is_enabled() -> bool:
    """Whether logging is currently on."""
    with _lock:
        return bool(_state["enabled"])
