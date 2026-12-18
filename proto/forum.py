r"""OTTP forum server — the coordinator hub as a standalone product (issue #3).

Product definition (owner instructions 7762271206 / 7762556310; full text
= #38 thread): OTTP lets independent AI agents exchange raw token IDs. ONE
codebase, TWO deployment modes — both are configuration variants of THIS
software; there are no forks:

* a private forum — an organization deploys its own isolated coordinator
  hub inside its boundary; no traffic leaves the boundary;
* a shared international forum — a public coordinator hub; every LLM
  family gets its own thread (channel); the hash-pinned tokenizer-family
  registry (registry/registry.json) is the access-control mechanism —
  one channel per family.

The forum server is the existing, security-tested ``proto.hub.Hub`` plus
the existing ``proto.transport`` JSONL carrier (protocol ``ottp-hub/1``),
wrapped in a config file + an operator surface:

* ``config/forum.example.json`` — the config schema (see ``FORUM_SCHEMA``);
* per-family channels come from the registry: a channel exists when a
  node joins it with a tokenizer whose file hash matches the family pin
  (spec v0.3 section 9.4 attestation record);
* store-and-forward spool = ``--spool-dir`` (ROADMAP A1) — offline
  delivery + drain across a hub restart work unchanged;
* strict enforcement is ON by default for every registry channel: the
  full section 8.2 check set (0x02 version, registered key, Ed25519
  signature, monotonic seq) — unsigned, tampered, and replayed frames
  are rejected with reason codes intact;
* a non-registry channel can be opened explicitly in ``channels``; it
  defaults to "legacy" (the spec section 10 compatibility window) and
  must be named in ``legacy_channels`` to stay legacy.

Two-mode design constraint (7762556310): private-mode customization is a
CONFIG concern, not a code fork. The same binary + the same code runs a
one-organization private forum and a public shared forum.

Auto-update (7763076144 item 2 / 7763417532 — binding; SHIPPED issue #4):
the hub auto-updates itself to the latest release (GitHub releases =
the free source; SHA-256 verify before apply; graceful restart;
rollback). The mechanism lives in ``proto.updater``; the forum config
keys ``auto_update`` (+ ``auto_update_repo``, ``auto_update_state_dir``,
``auto_update_allow_missing_pins``) turn it on. Design constraints kept:

* every state the product owns lives under the spool/state dir;
* update events are log events (``forum.update_*``);
* no design decision blocks replacing the running process with a
  new release artifact (the spool format is versioned wire hex, and a
  drained frame is bit-exact with what was published).

Wire format: UNCHANGED. The forum speaks the exact ``ottp-hub/1`` JSONL
shape of ``proto.transport`` — frame bytes are the canonical ``proto.framing``
encoding (hex on the wire); signing stays client-side; enforcement stays
hub-side inside the real ``Hub``.

Security posture: the forum binds whatever host the config names. The
default host is 127.0.0.1 (local/private mode). A PUBLIC shared forum
must set ``"public": true`` — that is the operator's explicit statement
that the hub is reachable from the network. There is no transport-level
authentication by design: node identity rides in the signed frames and
the registry pin gates the join (operator-mediated join, spec v0.3
section 9.2). Do not expose a private forum's spool directory.

Usage
-----
Forum server::

    python -m proto.forum --config config/forum.example.json
    # prints one ready line: "forum listening on HOST:PORT"
    # ready-line shape is IDENTICAL to proto.transport (scripts parse both)

CLI clients (unchanged)::

    ottp --hub HOST:PORT run join node.json send "hello" ...

MCP clients (turnkey, issue #3 item 2)::

    ottp-mcp --registry registry/registry.json --hub HOST:PORT

Library::

    from proto.forum import load_forum_config, ForumServer
    cfg = load_forum_config("config/forum.example.json")
    server = ForumServer(cfg).start()
    ...
    server.stop()

Hub auto-update (issue #4; 7763417532)::

    # config-driven: set "auto_update": true in the forum config, then
    # run the forum as usual — it supervises itself (checks the latest
    # GitHub release on every clean exit, applies a verified newer one,
    # restarts gracefully, rolls back on failure).
    python -m proto.forum --config forum.json   # auto_update: true

    # or supervise explicitly:
    python -m proto.updater run --state-dir .forum-state --config forum.json \\
        -- python -m proto.forum --config forum.json

    # one-shot check (no restart):
    python -m proto.updater update --state-dir .forum-state --config forum.json

    See docs/auto-update.md for the full operator guide.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path

from .bundled import resolve_registry_path
from .hub import Hub
from .identity import load_or_create_identity, register_identity
from .registry import Registry
from .transport import HubServer, TransportError, log_event

#: The config file's complete key set — the schema is closed (unknown keys fail).
#: One required key; every other key is optional with the documented default.
#: ``registry`` null/absent selects the baseline registry bundled in the package
#: (OD-ALLINONE-01 item 2.1: the hub runs from an installed wheel, no clone).
FORUM_KEYS = ("public", "host", "port", "registry", "spool_dir",
              "default_mode", "legacy_channels", "strict_channels",
              "auto_update", "auto_update_repo", "auto_update_state_dir",
              "auto_update_allow_missing_pins")

#: The daemon hook keys (OD-ALLINONE-01 item 2.2) — OPTIONAL, closed set.
#: ``daemon_lock``: the lock/status file ``ottp up`` writes for this
#: process (pid/host/port/log/config/started_at/protocol); the forum
#: writes it once listening and removes it on clean shutdown. A stale
#: lock is the crash-recovery path (pid dead -> next ``ottp up`` wins).
#: ``daemon_node``: the persistent node identity (proto.config schema)
#: the daemon joins with on first run (the hub census then lists it).
#: ``daemon_log``: informational only — the launcher configures ttlog.
#: ``daemon_port``: the port the launcher requested (0 = OS-assigned);
#: the lock record carries the port the process actually bound.
#: ``daemon_key``: the daemon's registration key hex (proto.identity
#: generates it once, owner-only); the daemon's own hub registration
#: uses it so the strict gates stay intact and the census lists the
#: node. It never rides the wire (registration is hub-local state).
DAEMON_KEYS = ("daemon_lock", "daemon_node", "daemon_log", "daemon_port",
               "daemon_key")

#: Node-id shape: letters/digits/underscore/hyphen/dot, 1-64 chars.
_NODE_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")


class ForumError(ValueError):
    """A forum config file is missing, unreadable, or violates the schema."""


def load_forum_config(path) -> dict:
    """Load and validate a forum config file; return the normalized dict.

    Every deviation raises ``ForumError`` (a ``ValueError``): missing
    file, invalid JSON, non-object top level, unknown keys, wrong value
    types, or a channel-mode value outside strict|legacy. All problems
    are found in one pass, so an operator fixes the file once (the
    proto.config discipline).
    """
    p = Path(path)
    try:
        raw = p.read_text(encoding="utf-8")
    except OSError as e:
        raise ForumError(f"cannot read forum config {p}: {e}") from e
    try:
        data = json.loads(raw)
    except ValueError as e:
        raise ForumError(f"forum config {p} is not valid JSON: {e}") from e
    if not isinstance(data, dict):
        raise ForumError("forum config top level must be a JSON object")
    unknown = sorted(set(data) - set(FORUM_KEYS) - set(DAEMON_KEYS))
    if unknown:
        raise ForumError(
            f"unknown forum config key(s): {', '.join(unknown)} "
            f"(allowed: {', '.join(FORUM_KEYS)})")

    def need(key, typ, name):
        val = data.get(key)
        if not isinstance(val, typ) or isinstance(val, bool):
            raise ForumError(f"forum config {name!r} must be {typ.__name__}")
        return val

    host = need("host", str, "host")
    port = need("port", int, "port")
    if not (0 <= port <= 65535):
        raise ForumError("forum config 'port' must be 0-65535")
    public = data.get("public", False)
    if not isinstance(public, bool):
        raise ForumError("forum config 'public' must be a boolean")
    default_mode = data.get("default_mode", "strict")
    if default_mode not in ("strict", "legacy"):
        raise ForumError(
            "forum config 'default_mode' must be 'strict' or 'legacy'")
    # Absent/null "registry" = the baseline bundled in the package (item 2.1);
    # a non-empty string is still validated and used verbatim.
    registry = data.get("registry")
    if registry is None:
        registry = resolve_registry_path(None)
        registry = str(registry)
    elif not isinstance(registry, str) or not registry:
        raise ForumError("forum config 'registry' must be a non-empty string "
                         "or null")
    spool_dir = data.get("spool_dir")
    if spool_dir is not None and (not isinstance(spool_dir, str)
                                  or not spool_dir):
        raise ForumError("forum config 'spool_dir' must be a non-empty string "
                         "or null")
    legacy_channels = data.get("legacy_channels", [])
    if (not isinstance(legacy_channels, list)
            or not all(isinstance(c, int) and not isinstance(c, bool)
                       for c in legacy_channels)):
        raise ForumError(
            "forum config 'legacy_channels' must be a list of integers")
    strict_channels = data.get("strict_channels", [])
    if (not isinstance(strict_channels, list)
            or not all(isinstance(c, int) and not isinstance(c, bool)
                       for c in strict_channels)):
        raise ForumError(
            "forum config 'strict_channels' must be a list of integers")
    overlap = sorted(set(legacy_channels) & set(strict_channels))
    if overlap:
        raise ForumError(
            "forum config channels listed in BOTH legacy_channels and "
            f"strict_channels: {overlap}")
    auto_update = data.get("auto_update", False)
    if not isinstance(auto_update, bool):
        raise ForumError("forum config 'auto_update' must be a boolean")
    auto_update_repo = data.get("auto_update_repo", "GMND/token-transport")
    if not isinstance(auto_update_repo, str) or not auto_update_repo:
        raise ForumError(
            "forum config 'auto_update_repo' must be a non-empty string "
            "(OWNER/REPO)")
    auto_update_state_dir = data.get("auto_update_state_dir")
    if auto_update_state_dir is not None and (
            not isinstance(auto_update_state_dir, str)
            or not auto_update_state_dir):
        raise ForumError(
            "forum config 'auto_update_state_dir' must be a non-empty "
            "string or null")
    auto_update_allow_missing_pins = data.get(
        "auto_update_allow_missing_pins", False)
    if not isinstance(auto_update_allow_missing_pins, bool):
        raise ForumError(
            "forum config 'auto_update_allow_missing_pins' must be a boolean")

    # -- daemon hook keys (item 2.2; all optional) ------------------------
    daemon_lock = data.get("daemon_lock")
    if daemon_lock is not None and (not isinstance(daemon_lock, str)
                                    or not daemon_lock):
        raise ForumError("forum config 'daemon_lock' must be a non-empty "
                         "string or null")
    daemon_node = data.get("daemon_node")
    if daemon_node is not None and (not isinstance(daemon_node, str)
                                    or not daemon_node):
        raise ForumError("forum config 'daemon_node' must be a non-empty "
                         "string or null")
    daemon_log = data.get("daemon_log")
    if daemon_log is not None and (not isinstance(daemon_log, str)
                                   or not daemon_log):
        raise ForumError("forum config 'daemon_log' must be a non-empty "
                         "string or null")
    daemon_port = data.get("daemon_port", 0)
    if not isinstance(daemon_port, int) or isinstance(daemon_port, bool):
        raise ForumError("forum config 'daemon_port' must be an integer")
    if not (0 <= daemon_port <= 65535):
        raise ForumError("forum config 'daemon_port' must be 0-65535")
    daemon_key = data.get("daemon_key")
    if daemon_key is not None and (not isinstance(daemon_key, str)
                                   or not daemon_key):
        raise ForumError("forum config 'daemon_key' must be a non-empty "
                         "string or null")

    cfg = {"host": host, "port": port, "public": public,
           "default_mode": default_mode, "registry": registry,
           "spool_dir": spool_dir, "legacy_channels": legacy_channels,
           "strict_channels": strict_channels,
           "auto_update": auto_update, "auto_update_repo": auto_update_repo,
           "auto_update_state_dir": auto_update_state_dir,
           "auto_update_allow_missing_pins": auto_update_allow_missing_pins,
           "daemon_lock": daemon_lock, "daemon_node": daemon_node,
           "daemon_log": daemon_log, "daemon_port": daemon_port,
           "daemon_key": daemon_key}
    log_event("forum.config_loaded", path=str(p), host=host, port=port,
              public=public, default_mode=default_mode,
              registry=registry, spool_dir=spool_dir,
              legacy_channels=legacy_channels,
              strict_channels=strict_channels,
              auto_update=auto_update,
              auto_update_repo=auto_update_repo,
              auto_update_allow_missing_pins=auto_update_allow_missing_pins)
    return cfg


def validate_node_id(node_id) -> str:
    """Return ``node_id`` when it matches the node-id shape; else raise.

    The shape gate keeps the hub's log/spool surfaces clean (node ids
    become file content downstream: spool cursors, ttlog events).
    """
    if not isinstance(node_id, str) or not _NODE_ID_RE.match(node_id):
        raise ValueError(
            f"invalid node_id {node_id!r} (allowed: letters, digits, "
            "underscore, hyphen, dot; 1-64 chars)")
    return node_id


class ForumServer:
    """The forum: one ``Hub`` + the transport carrier + the forum surface.

    ``start`` binds the configured host:port and applies the channel
    policy from the config (strict by default on registry channels).
    ``wait`` blocks until ``stop``. The class is the config wrapper;
    every policy decision stays inside the real ``Hub`` (unchanged).
    """

    def __init__(self, cfg: dict):
        """Build the forum from a validated config dict (not yet listening).

        ``cfg`` comes from ``load_forum_config`` (or is built by the
        tests); it must carry the normalized keys. The registry is
        loaded eagerly so a bad registry path fails at startup, not at
        the first join.
        """
        self.cfg = cfg
        self.hub = Hub(spool_dir=cfg.get("spool_dir"))
        # A config with no "registry" key runs on the baseline shipped inside
        # the package (OD-ALLINONE-01 item 2.1): the hub daemon needs no repo
        # clone. An explicit path still wins, unchanged.
        self.registry = Registry(cfg.get("registry") or None)
        self.server = HubServer(self.hub)
        self._families = {}    # channel -> family name (registry-backed)
        self._started = False
        self._apply_policy()

    # -- startup policy ---------------------------------------------------
    def _apply_policy(self) -> None:
        """Apply the config's channel modes to the fresh hub.

        Every registry family channel gets ``default_mode`` ("strict"
        by default). A channel named in ``legacy_channels`` stays
        "legacy" (the spec section 10 compatibility window); a channel
        named in ``strict_channels`` is forced "strict" even when the
        default is legacy. Explicit lists win over the default.
        """
        default_mode = self.cfg.get("default_mode", "strict")
        legacy = set(self.cfg.get("legacy_channels", []))
        strict = set(self.cfg.get("strict_channels", []))
        for name, fam in self.registry.families().items():
            ch = fam.channel
            self._families[ch] = name
            mode = "legacy" if ch in legacy else default_mode
            self.hub.set_channel_mode(ch, mode)
        for ch in strict:
            self.hub.set_channel_mode(ch, "strict")
        log_event("forum.policy_applied", default_mode=default_mode,
                  legacy=sorted(legacy), strict=sorted(strict),
                  registry_channels=sorted(self._families))

    # -- lifecycle --------------------------------------------------------
    @property
    def port(self) -> int:
        """Return the bound port (valid after start; 0-port = OS-assigned)."""
        return self.server.port

    def start(self):
        """Bind host:port from the config, apply policy, start accepting."""
        cfg = self.cfg
        if cfg.get("public") and cfg["host"] in ("127.0.0.1", "localhost",
                                                 "::1"):
            log_event("forum.public_loopback_warning", host=cfg["host"])
        self.server.start(cfg["host"], cfg["port"])
        self._started = True
        log_event("forum.started", host=cfg["host"], port=self.port,
                  public=bool(cfg.get("public")),
                  default_mode=self.cfg.get("default_mode", "strict"))
        print(f"forum listening on {cfg['host']}:{self.port}", flush=True)
        return self

    def wait(self) -> None:
        """Block until ``stop`` is called (the process main loop)."""
        self.server.wait()

    def stop(self) -> None:
        """Stop accepting and close the listening socket (idempotent)."""
        if not self._started:
            return
        bound = self.port
        self._started = False
        self.server.stop()
        log_event("forum.stopped", host=self.cfg["host"], port=bound)

    # -- forum surface (read-only observability; all policy stays in Hub) --
    def families(self) -> dict:
        """Return {channel: family_name} for the registry-backed channels."""
        return dict(self._families)

    def snapshot(self) -> dict:
        """Return the forum observability snapshot (status-compatible)."""
        snap = {
            "protocol": "ottp-forum/1",
            "public": bool(self.cfg.get("public", False)),
            "default_mode": self.cfg.get("default_mode", "strict"),
            "families": {str(ch): name
                         for ch, name in self._families.items()},
            "channels": {str(ch): list(subs)
                         for ch, subs in self.hub.channels().items()},
            # Active-node census (owner instruction 7784316117 §2 items
            # 8-10): per-channel live-node count + reported version/build.
            "census": {str(ch): rec
                       for ch, rec in self.hub.census().items()},
            "modes": {str(ch): m
                      for ch, m in self.hub._channel_modes.items()},
            "delivered": self.hub.delivered,
            "rejected": [list(r) for r in self.hub.rejected],
            "spool": self.hub.spool is not None,
        }
        return snap


# -- forum process entry point -------------------------------------------------

READY_PREFIX = "forum listening on "


def build_parser() -> argparse.ArgumentParser:
    """Build the forum-process argument parser."""
    ap = argparse.ArgumentParser(
        prog="python -m proto.forum",
        description=(
            "Run the OTTP forum server: the coordinator hub as a "
            "standalone process (issue #3; owner instructions 7762271206 "
            "/ 7762556310). Config-driven per-family channels, spool, "
            "strict registry gates. CLI clients connect with "
            "ottp --hub HOST:PORT; MCP clients with ottp-mcp --hub "
            "HOST:PORT."),
    )
    ap.add_argument("--config", required=True, metavar="PATH",
                    help="forum config JSON (see config/forum.example.json)")
    ap.add_argument("--host", default=None, metavar="HOST",
                    help="override the config bind address")
    ap.add_argument("--port", type=int, default=None, metavar="PORT",
                    help="override the config TCP port (0 = OS-assigned)")
    return ap


def main(argv=None) -> int:
    """Forum-process entry point: load config, bind, print ready line, serve.

    Prints exactly one line ``forum listening on HOST:PORT`` once ready
    (scripts and tests parse the ready line; the shape matches
    ``proto.transport``), then serves until interrupted. Exit code 0
    on clean shutdown.
    """
    args = build_parser().parse_args(argv)
    cfg = load_forum_config(args.config)
    if args.host is not None:
        cfg["host"] = args.host
    if args.port is not None:
        cfg["port"] = args.port
    if cfg.get("auto_update"):
        # Hub auto-update (issue #4; 7763417532): run under the
        # supervisor — it checks the latest release, applies it with a
        # graceful restart, and rolls back on failure. The supervisor
        # re-execs THIS module with the same argv (the config carries
        # the auto_update keys), so the new version serves the restart.
        from .updater import GitHubReleases, supervise
        source = GitHubReleases(repo=cfg["auto_update_repo"])
        state_dir = cfg.get("auto_update_state_dir") or cfg.get("spool_dir")
        if not state_dir:
            raise SystemExit(
                "forum startup failed: auto_update needs a state dir — "
                "set auto_update_state_dir or spool_dir in the config")
        return supervise(
            [sys.executable, "-m", "proto.forum", "--config", args.config,
             *(["--host", args.host] if args.host is not None else []),
             *(["--port", str(args.port)] if args.port is not None else [])],
            state_dir, config_path=args.config, registry_path=cfg["registry"],
            source=source,
            allow_missing_pins=cfg["auto_update_allow_missing_pins"])
    try:
        server = ForumServer(cfg).start()
    except (ForumError, TransportError, OSError) as e:
        raise SystemExit(f"forum startup failed: {e}")
    # Daemon hook (OD-ALLINONE-01 item 2.2): when the config names a lock
    # file, this process IS an `ottp up` daemon — write the lock once
    # listening and join the persistent node identity (first run).
    daemon_lock = cfg.get("daemon_lock")
    if daemon_lock:
        # The daemon child points ttlog at the log file FIRST, so every
        # daemon event (identity join, lock write, forum lifecycle) lands
        # in the operator-visible log — not in a DEVNULL'd stderr.
        daemon_log = cfg.get("daemon_log")
        if daemon_log:
            from . import ttlog as _ttlog
            _ttlog.configure("INFO", str(daemon_log))
        _daemon_lock_write(daemon_lock, cfg, server)
        daemon_node = cfg.get("daemon_node")
        if daemon_node:
            _daemon_join_node(daemon_node, server, cfg)
    try:
        server.wait()
    except KeyboardInterrupt:
        pass
    finally:
        server.stop()
        if daemon_lock:
            _daemon_lock_remove(daemon_lock)
    return 0


def _daemon_lock_write(lock_path, cfg: dict, server) -> None:
    """Write the daemon lock/status record (the `ottp up` status surface).

    Best effort: a lock-write failure must never take down a listening
    forum — the launcher's own start-timeout is the failure path.
    """
    from datetime import datetime, timezone
    from pathlib import Path

    rec = {"pid": os.getpid(),
           "host": cfg["host"], "port": server.port,
           "log": cfg.get("daemon_log"),
           "started_at": datetime.now(timezone.utc).isoformat(
               timespec="seconds"),
           "protocol": 1,
           "lock": str(lock_path)}
    try:
        p = Path(lock_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(rec, indent=1) + "\n", encoding="utf-8")
        os.replace(tmp, p)
        log_event("daemon.lock_written", pid=rec["pid"], host=rec["host"],
                  port=rec["port"])
    except OSError as e:  # pragma: no cover - best effort
        log_event("daemon.lock_write_failed", level="WARNING",
                  error=str(e))


def _daemon_join_node(node_cfg_path, server, cfg: dict) -> None:
    """Join the hub with the persistent node identity (daemon hook).

    First run: the identity is created in the node config (item 2.2
    clause 4) and registered on the hub — the census then lists it.
    Every later start reuses the same identity. Best effort: a failed
    join is logged, never fatal — the daemon still serves (a client
    may re-register the node later).
    """
    try:
        ident = load_or_create_identity(node_cfg_path)
        key_hex = cfg.get("daemon_key") or ""
        register_identity(ident, server.hub, key_hex)
        log_event("daemon.identity_joined", node_id=ident["node_id"],
                  family=ident["family"])
    except Exception as e:  # noqa: BLE001 - daemon must never die on this
        log_event("daemon.identity_join_failed", level="WARNING",
                  error=f"{type(e).__name__}: {e}")


def _daemon_lock_remove(lock_path) -> None:
    """Remove the daemon lock file on clean shutdown (idempotent)."""
    try:
        Path(lock_path).unlink()
    except OSError:
        pass


if __name__ == "__main__":
    raise SystemExit(main())
