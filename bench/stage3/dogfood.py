"""Extended dogfooding runs + Stage-3 telemetry collection (issue #72).

ROADMAP v3 Stage 3 source (a)+(b): REAL multi-process workflows on the
Stage-0/1 infrastructure (independent localhost hub processes + real CLI
processes + the MCP server surface), qwen4 test scope per ARCH-9, with
ttlog JSONL attached to every process via ``bench/stage1/ttproc.py`` and
the statistics aggregated by ``bench/stage3/aggregate.py`` WITH provenance
(RESULTS.md discipline: command + commit SHA + machine + Python).

Phases (one run, ten phases — the same evidence discipline as
``bench/stage1/collect.py``; every step asserts its key invariant, so a
failed assertion means NO evidence is written — the run dies loud):

  D1  extended 3-node conversation — alice/bob/cara real CLI repls on a
      real hub process (strict 1002 armed via the control connection);
      fan-out bursts 6+4+3, every drain byte-exact; one empty recv as a
      timeout probe (node.recv_timeout telemetry)
  D2  MCP surface node — ``ottp-mcp`` (stdio) via the ``--hub`` flag on
      the SAME hub process; an SDK client drives join/send/receive/
      status; the three CLI nodes drain the MCP node's burst (cross-
      surface interop). Skipped with a recorded note when the ``mcp``
      SDK is not installed (optional extra).
  D3  rejection paths on the real wire — unsigned / unregistered /
      bad-signature / replay frames published through the control
      connection onto the strict channel (each must raise hub-side AND
      land as a ``hub.publish_rejected`` event with the matching reason);
      a garbage socket line must draw the malformed-JSON error response
      and the server must survive it
  D4  spool backlog + hub kill/restart + recovery — hub#1 HARD-killed
      mid-session (loud sender probe), hub#2 over the SAME spool dir;
      two fresh CLI nodes (erin/frank) each drain the full 17-frame
      backlog byte-exact FIFO with 0 duplicates, then a live 2+2 exchange
      over the restarted hub
  F1  forum-surface conversation — fa/fb/fc real CLI repls on a real
      ``python -m proto.forum`` process (strict-by-default registry
      policy — the forum applies its OWN policy, no control setup);
      fan-out bursts 4+2, every drain byte-exact (issue #73)
  F2  forum strict gates on the wire — a replayed frame + an unsigned
      frame published through a control connection onto the forum's
      strict 1002 (each raises forum-side with the matching reason)
  F3  forum store-and-forward + HARD kill — fa's 2 frames spool with no
      live subscribers; a timeout probe; then the forum is HARD-killed
      mid-session (fa's next send fails loud — the B3-(a) contract)
  F4  forum restart + recovery — forum#2 over the SAME spool (legacy
      policy — the config-driven two-mode shape); fb2/fa2 drain the
      backlog byte-exact FIFO; a live 2+2 exchange over forum#2
  D5  aggregation — ``aggregate.py`` over the evidence directory; the
      run-summary cross-checks the EXPECTED telemetry census (every
      number below is asserted, not recorded) and splits delivery latency
      into the live window (D1-D2 + F1/F4 sends) vs recovery deliveries
      (D4 + F4 backlog drains); writes run-summary.json + stats.json and
      prints the RESULTS.md-style tables

Known coverage limits (documented, not gaps in the tool): ``banned``
rejections are in-process-only (no ban-complaint flow over the wire —
proto/transport.py module docstring), and ``transport.bad_frame`` needs
corruption mid-push; the aggregator censuses whatever the logs contain.

Usage::

    python bench/stage3/dogfood.py            # -> evidence/<date>-<sha>/
    python bench/stage3/dogfood.py --out DIR
"""
from __future__ import annotations

import argparse
import asyncio
import atexit
import importlib.util
import json
import os
import platform
import queue
import socket
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

from cryptography.hazmat.primitives.asymmetric.ed25519 import (  # noqa: E402
    Ed25519PrivateKey)
from proto import ttlog                                   # noqa: E402
from proto.framing import (VERSION, VERSION_V2, Frame,   # noqa: E402
                           decode_frame, encode_frame,
                           frame_v2_prefix)
from proto.hub import StrictChannelError                # noqa: E402
from proto.registry import Registry                      # noqa: E402
from proto.relay import (RELAY_READY_PREFIX,             # noqa: E402
                         RelayClient)
from proto.transport import (READY_PREFIX, HubClient,    # noqa: E402
                             frame_to_wire_hex, parse_hub_addr)

#: forum-server surface (issue #73 forum phases): the alpha product
#: surface the owner installs/tests (proto/forum.py, Cycle-312)
FORUM_READY = "forum listening on "
FCH = 1003                        # the gpt-oss family channel (legacy probe)

#: alpha.9 relay phases (ROADMAP alpha-series item 4): the alpha.8 relay
#: surface (proto/relay.py, tracker tt#19) dogfooded with REAL processes.
#: Shape B passthrough (docs/relay-design.md section 5): a real relay
#: process between the orchestrator feed (the node-A side) and a FRESH
#: destination hub process where the node-B CLI repl lives. R3's layer-2
#: replay probe REUSES the frame already in flight (no seq-2 live burst):
#: a replayed seq is refused at the relay watermark BEFORE spooling, so
#: the destination-side census stays exact.
R_MSGS = ["stage3 dogfood relay one across the hop",
          "stage3 dogfood relay two across the hop"]

#: ttproc wrapper (Stage-1 harness, reused: turns ttlog ON for a real
#: module run) + pinned qwen4 tokenizer (ARCH-9 test scope)
TT = _REPO / "bench" / "stage1" / "ttproc.py"
QWEN4 = _REPO / "registry" / "tokenizers" / "qwen4-tokenizer.json"
REGISTRY = _REPO / "registry" / "registry.json"
CH = 1002                          # the qwen4 family channel (registry-pinned)
CLI_TIMEOUT = 180

#: D1 conversation bursts (fan-out: every send reaches ALL other nodes)
MSG_A1 = [f"stage3 dogfood alpha-{i} three-node conversation"
          for i in range(1, 7)]        # alice -> (bob, cara): 6
MSG_A2 = [f"stage3 dogfood bravo-{i} back across the channel"
          for i in range(1, 5)]        # bob   -> (alice, cara): 4
MSG_A3 = [f"stage3 dogfood charlie-{i} completes the round"
          for i in range(1, 4)]        # cara  -> (alice, bob):  3
MSG_MCP = [f"stage3 dogfood mcp-surface delta-{i} from ottp-mcp"
           for i in range(1, 5)]       # df-mcp -> (alice, bob, cara): 4
MSG_ERIN = ["stage3 dogfood recovery echo one from erin",
            "stage3 dogfood recovery echo two from erin"]  # erin -> frank
MSG_FRANK = ["stage3 dogfood recovery reply one from frank",
             "stage3 dogfood recovery reply two from frank"]  # frank -> erin

#: F1 conversation bursts on the FORUM server (strict-by-default policy)
MSG_F1 = [f"stage3 dogfood forum echo-{i} on the forum surface"
          for i in range(1, 5)]        # fa -> (fb, fc): 4
MSG_F2 = [f"stage3 dogfood forum relay-{i} back across the forum"
          for i in range(1, 3)]        # fb -> (fa, fc): 2
MSG_F4 = ["stage3 dogfood forum offline one from fa",
          "stage3 dogfood forum offline two from fa"]  # fa -> spool (F3)
MSG_F5 = ["stage3 dogfood forum live one after the restart",
          "stage3 dogfood forum live two after the restart"]  # fa -> fb (F4)
MSG_F6 = ["stage3 dogfood forum reply one from fb",
          "stage3 dogfood forum reply two from fb"]  # fb -> fa (F4)
F1_SENDS = 4 + 2                  # fa 4 + fb 2
F4_LIVE = 2 + 2                   # fa 2 + fb 2
#: the F4 drains happen BEFORE the F4 live sends: the spool holds the
#: F1 conversation (6) + the F3 offline frames (2) = 8 frames at drain time
F_BACKLOG = F1_SENDS + len(MSG_F4)   # 8 frames on the spool at F4 time

D1_SENDS = 13                     # 6 + 4 + 3
D2_SENDS = 4 if MSG_MCP else 0
D4_LIVE = 4                       # erin 2 + frank 2
BACKLOG = D1_SENDS + D2_SENDS     # spooled on hub#1, drained after restart

#: Census report pinned for the run (owner instruction 7784316117 §2):
#: every CLI node of the run reports this version/build at join time, so
#: the fresh evidence carries the census surface end-to-end (items 11-12;
#: the aggregator cross-check asserts the reported version). The version
#: of record stays the fallback for a node that overrides nothing.
NODE_VERSION = "0.3.0a4"
NODE_BUILD = "c319-dogfood"


def _env():
    """Subprocess env with UTF-8 stdio pinned (Windows consistency).

    The census report (NODE_VERSION/NODE_BUILD) rides in the environment
    of every spawned process, so the hub-side census records a real
    version for every node of the run (item 11). The item-12 "old node"
    shape (OTTP_NODE_VERSION=none -> unknown) stays covered by the
    dedicated transport tests, not by this run.
    """
    return {**os.environ, "PYTHONIOENCODING": "utf-8",
            "OTTP_NODE_VERSION": NODE_VERSION,
            "OTTP_NODE_BUILD": NODE_BUILD}


def _git_sha():
    """Short SHA of the measured commit (RESULTS.md provenance discipline)."""
    out = subprocess.run(["git", "-C", str(_REPO), "rev-parse", "--short",
                          "HEAD"], capture_output=True, text=True,
                         encoding="utf-8")
    return out.stdout.strip() or "unknown"


def _now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


_TOK = None


def _tok(msg):
    """qwen4 token ids for msg (the family tokenizer, loaded once)."""
    global _TOK
    if _TOK is None:
        from tokenizers import Tokenizer
        _TOK = Tokenizer.from_file(str(QWEN4))
    return _TOK.encode(msg).ids


def _v02_len(sender, seq, ids):
    """Canonical v0.2 wire size: signature base + sig_len byte + 64 B sig."""
    return len(frame_v2_prefix(CH, sender, seq, ids)) + 1 + 64


def _v01_len(sender, seq, ids):
    """Canonical v0.1 wire size (the legacy/unsigned frame — §10 window)."""
    return len(encode_frame(CH, sender, seq, ids))


def _node_config(out_dir, node_id):
    """Write a qwen4 node config; return its forward-slashed path string."""
    cfg = {"node_id": node_id, "family": "qwen4",
           "tokenizer": str(QWEN4).replace("\\", "/")}
    path = Path(out_dir) / f"{node_id}.json"
    path.write_text(json.dumps(cfg), encoding="utf-8")
    return str(path).replace("\\", "/")


def _phase(name, **fields):
    """One phase marker into the orchestrator's own ttlog JSONL."""
    ttlog.log_event("stage3.phase", name=name, **fields)


#: every spawned process, reaped at exit: a loud death mid-run otherwise
#: leaks hub/CLI/MCP processes that HOLD the evidence file handles on
#: Windows ("Device or resource busy" then blocks cleanup — the Cycle-257
#: lesson; the Stage-1 collect.py reaper pattern, reused).
_CHILDREN = []


def _reap():
    """Best-effort kill of every still-alive spawned process (atexit)."""
    for obj in _CHILDREN:
        try:
            if isinstance(obj, (Repl, RelayFeed)):
                obj.stop()
            elif obj.poll() is None:
                obj.kill()
        except Exception:
            pass


atexit.register(_reap)


# ---------------------------------------------------------------- harness

def start_hub(spool_dir, log):
    """Start the hub PROCESS via the ttproc wrapper; return (proc, addr)."""
    args = [sys.executable, str(TT), str(log), "proto.transport",
            "--host", "127.0.0.1", "--port", "0",
            "--spool-dir", str(spool_dir)]
    proc = subprocess.Popen(args, cwd=str(_REPO), stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True,
                            encoding="utf-8", env=_env())
    line = proc.stdout.readline()
    if not line.startswith(READY_PREFIX):
        err = proc.stderr.read()
        proc.kill()
        raise RuntimeError(f"hub did not start: {line!r} / {err[:400]}")
    _CHILDREN.append(proc)
    return proc, line.strip().split()[-1]


def stop_hub(proc):
    """Terminate a hub process (kill fallback); never raises."""
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)


def kill_hub(proc):
    """HARD-kill a hub process (the mid-session kill); never raises."""
    if proc.poll() is None:
        proc.kill()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        pass


def start_relay(relay_to, log, state_dir):
    """Start the RELAY PROCESS via the ttproc wrapper; return (proc, addr).

    The ready line is the relay's own ("relay listening on HOST:PORT");
    the wrapper only turns ttlog ON. ``--relay-to`` is the alpha.8 opt-in
    flag (REQUIRED — the relay does not run without it).
    """
    args = [sys.executable, str(TT), str(log), "proto.relay",
            "--relay-to", relay_to, "--state-dir", str(state_dir)]
    proc = subprocess.Popen(args, cwd=str(_REPO), stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True,
                            encoding="utf-8", env=_env())
    line = proc.stdout.readline()
    if not line.startswith(RELAY_READY_PREFIX):
        err = proc.stderr.read()
        proc.kill()
        raise RuntimeError(f"relay did not start: {line!r} / {err[:400]}")
    _CHILDREN.append(proc)
    return proc, line.strip().split()[-1]


def stop_relay(proc):
    """Terminate a relay process (kill fallback); never raises."""
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)


def _wait_for_log(path, needle, min_count=1, timeout=8.0):
    r"""Poll a JSONL log until ``needle`` appears >= ``min_count`` times.

    The dest-hub ``hub.node_leave`` events for cleanly-closed R-phase
    connections are logged by the hub's reader threads ASYNCHRONOUSLY
    after the client closes — D5 aggregates right after the R phase, so
    the phase waits for the leaves to be on disk (deterministic evidence,
    no sleep-guessing). The needle is matched against the serialized
    record (ttlog uses compact separators, so ``\"event\":\"...\"`` has
    no space). Returns the log text either way; the caller's D5
    cross-check is the real gate.
    """
    deadline = time.monotonic() + timeout
    text = ""
    while time.monotonic() < deadline:
        p = Path(path)
        text = p.read_text(encoding="utf-8") if p.exists() else ""
        if text.count(needle) >= min_count:
            return text
        time.sleep(0.1)
    return text


def _forum_config(out_dir, name, **over):
    """Write a forum config file; return its forward-slashed path string.

    Closed-schema keys only (FORUM_KEYS); the registry path is absolute so
    the forum process finds it from any cwd.
    """
    cfg = {"public": False, "host": "127.0.0.1", "port": 0,
           "registry": str(REGISTRY).replace("\\", "/"),
           "spool_dir": str(out_dir / "forum-spool").replace("\\", "/"),
           "default_mode": "strict", "legacy_channels": [],
           "strict_channels": [], "auto_update": False}
    cfg.update(over)
    path = Path(out_dir) / f"{name}.json"
    path.write_text(json.dumps(cfg), encoding="utf-8")
    return str(path).replace("\\", "/")


def start_forum(spool_cfg, log):
    """Start the FORUM PROCESS via the ttproc wrapper; return (proc, addr).

    The ready line is the forum's own ("forum listening on HOST:PORT");
    the wrapper only turns ttlog ON. The forum applies its OWN channel
    policy (strict-by-default on registry channels) — no control setup.
    """
    args = [sys.executable, str(TT), str(log), "proto.forum",
            "--config", spool_cfg]
    proc = subprocess.Popen(args, cwd=str(_REPO), stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True,
                            encoding="utf-8", env=_env())
    line = proc.stdout.readline()
    if not line.startswith(FORUM_READY):
        err = proc.stderr.read()
        proc.kill()
        raise RuntimeError(f"forum did not start: {line!r} / {err[:400]}")
    _CHILDREN.append(proc)
    return proc, line.strip().split()[-1]


class Repl:
    """One real CLI process in repl mode (piped stdin/stdout, JSONL).

    The Stage-1 harness pattern, reused: spawn the CLI under the ttproc
    ttlog wrapper against a hub addr, reader thread, one command in / one
    envelope out per step.
    """

    def __init__(self, log, hub_addr, node_id):
        """Spawn the CLI (ttlog wrapper) against hub_addr; reader thread."""
        self.proc = subprocess.Popen(
            [sys.executable, str(TT), str(log), "proto.cli",
             "--hub", hub_addr],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, encoding="utf-8",
            cwd=str(_REPO), env=_env())
        self.node_id = node_id
        self._lines = queue.Queue()
        threading.Thread(target=self._pump, daemon=True).start()
        _CHILDREN.append(self)

    def _pump(self):
        try:
            for line in self.proc.stdout:
                self._lines.put(line)
        finally:
            self._lines.put(None)

    def command(self, line):
        """Write one command line to the CLI's stdin."""
        self.proc.stdin.write(line + "\n")
        self.proc.stdin.flush()

    def expect(self, cmd, timeout=CLI_TIMEOUT):
        """Read stdout until one JSON envelope for cmd arrives."""
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"no {cmd!r} envelope within {timeout}s")
            line = self._lines.get(timeout=remaining)
            if line is None:
                raise RuntimeError(
                    f"CLI exited (rc={self.proc.poll()}) before {cmd!r}")
            line = line.strip()
            if not line:
                continue
            obj = json.loads(line)
            if obj.get("cmd") == cmd:
                return obj

    def join(self, out_dir, node_id, timeout=CLI_TIMEOUT):
        """Join + assert the envelope; return it."""
        self.command(f"join {_node_config(out_dir, node_id)}")
        env = self.expect("join", timeout)
        assert env["ok"] and env["result"]["channel"] == CH, env
        return env

    def send(self, msg, timeout=CLI_TIMEOUT):
        """Send + assert an ok envelope; return it."""
        self.command(f"send {msg}")
        env = self.expect("send", timeout)
        assert env["ok"], env
        return env

    def recv(self, count, timeout=60):
        """Recv + assert an ok envelope; return the message list."""
        self.command(f"recv {count} {timeout}")
        env = self.expect("recv")
        assert env["ok"], env
        return env["result"]["messages"]

    def stop(self):
        """Hard-stop the process; never raises."""
        if self.proc.poll() is None:
            self.proc.kill()
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            pass


class _RelayHubAdapter:
    """Duck-typed hub for the feed node: publish goes through the relay.

    ``Node.send`` publishes to its ``hub`` object; this adapter routes that
    publish to the RELAY process (wire-hex submit) while the node's
    ``join``/``channel_mode`` stay on the destination ``HubClient`` (the
    relay holds no subscriptions — delivery lives on the egress peer's
    side, design section 2.4). No ``node.send`` telemetry is re-emitted
    here: the relay forwards through the destination hub, which logs its
    own ``hub.publish``; the feed's ``node.send`` was already logged by
    ``Node.send`` itself.
    """

    def __init__(self, relay: RelayClient, dest: HubClient):
        """Bind the adapter to one relay ingress client + dest client."""
        self.relay = relay
        self.dest = dest
        #: every wire hex submitted through the relay (the replay probe
        #: re-injects a captured frame — the design's threat model).
        self.submissions: list[str] = []

    def join(self, node_id, channel, public_key_hex, vocab_sha256=None,
             node_version=None, build_id=None):
        """Join the DESTINATION hub; return its live inbox queue."""
        return self.dest.join(node_id, channel, public_key_hex,
                              vocab_sha256=vocab_sha256,
                              node_version=node_version, build_id=build_id)

    def channel_mode(self, channel):
        """Return the DESTINATION hub's mode for one channel."""
        return self.dest.channel_mode(channel)

    def publish(self, frame):
        """Submit one decoded frame through the relay; return the result."""
        wire = frame_to_wire_hex(frame)
        self.submissions.append(wire)
        return self.relay.relay_frame(wire)


class RelayFeed:
    """The node-A side of the alpha.8 relay topology (alpha.9 R phases).

    One in-process ``Node`` (real identity, qwen4 tokenizer, the registry
    pin) whose ``publish`` goes to the RELAY process over ``RelayClient``
    (via ``_RelayHubAdapter``) instead of a hub, while its ``join`` /
    ``channel_mode`` go to the destination hub over a separate
    ``HubClient`` connection. The node's own ``node.send`` telemetry lands
    in the orchestrator log, so the cross-hop latency pairs in D5.
    """

    def __init__(self, node_id: str, relay_addr: str, dest_addr: str):
        """Build the feed: real Node + relay ingress + destination join."""
        from tokenizers import Tokenizer

        from proto.node import Node

        identity = Ed25519PrivateKey.generate()
        tokenizer = Tokenizer.from_file(str(QWEN4))
        registry = Registry(REGISTRY)
        fam = registry.family("qwen4")
        assert fam.channel == CH, fam
        self.relay = RelayClient.connect(*parse_hub_addr(relay_addr))
        self.dest = HubClient.connect(*parse_hub_addr(dest_addr))
        self.adapter = _RelayHubAdapter(self.relay, self.dest)
        self.node = Node(node_id, "qwen4", tokenizer, identity,
                         self.adapter, CH,
                         vocab_sha256=fam.vocab_sha256,
                         node_version=NODE_VERSION, build_id=NODE_BUILD)
        self.node_id = node_id
        _CHILDREN.append(self)

    def send(self, msg: str) -> int:
        """Send one text frame through the relay; return the wire size."""
        return self.node.send(text=msg)

    def relay_submit(self, wire_hex: str) -> dict:
        """Submit one raw wire-hex frame through the relay (replay probe)."""
        return self.relay.relay_frame(wire_hex)

    def stop(self):
        """Close the relay + destination clients; never raises."""
        for client in (self.relay, self.dest):
            try:
                client.close()
            except Exception:  # pragma: no cover - best-effort cleanup
                pass


def _check(msgs, expected, node_label, legacy=False):
    """Assert a drain matches the expected bursts byte-exact.

    ``legacy=True`` expects v0.1 wire sizes (the forum#2 legacy policy
    sends unsigned frames — the §10 compatibility window).
    """
    # tokens + wire sizes re-derived from the qwen4 family
    assert len(msgs) == len(expected), (node_label, len(msgs), expected)
    for m, (sender, seq, text) in zip(msgs, expected):
        assert m["sender"] == sender, (node_label, m)
        assert m["seq"] == seq, (node_label, m)
        assert m["text"] == text, (node_label, m)
        ids = _tok(text)
        assert m["tokens"] == ids, (node_label, m)
        want = (_v01_len(sender, seq, ids) if legacy
                else _v02_len(sender, seq, ids))
        assert m["frame_bytes"] == want, (node_label, m)


def _expected_burst(sender, messages, start_seq=1):
    """[(sender, seq, text)] for one burst, in send order."""
    return [(sender, start_seq + i, t) for i, t in enumerate(messages)]


def _payload(result):
    """Unwrap an MCP CallToolResult -> its JSON payload (D2)."""
    assert not result.is_error, f"tool call errored: {result.content}"
    assert result.content and result.content[0].type == "text"
    return json.loads(result.content[0].text)


#: D4 recovery classification: a latency pair is a RECOVERY delivery when a
#: fresh post-restart node (erin/frank) drains a frame originally published
#: during the D1/D2 live window (alice/bob/cara/df-mcp). Everything else is
#: a live delivery. This makes len(live)==deliveries_total and
#: len(recovery)==drain_frames exact cross-checks in D5.
#: The alpha.9 R phases extend the classification: df-rx (the receiver that
#: joins AFTER the relayed frames spooled) drains them as recovery
#: deliveries; df-rfeed (the feed) never receives anything.
RECOVERY_RECEIVERS = {"df-erin", "df-frank", "df-mcp", "df-fb2", "df-fa2",
                      "df-rx"}
RECOVERY_SENDERS = {"df-alice", "df-bob", "df-cara", "df-mcp", "df-fa",
                    "df-fb", "df-rfeed"}


def _plan(d2_ran):
    """Return the expected telemetry census for a run (every D5 number).

    Derived from the phase structure, not measured — D5 asserts the
    aggregation reproduces it exactly, so the evidence is true by
    construction or the run dies loud. The forum phases (F1-F4, issue
    #73) add their own exact counts on top of the D1-D5 structure.
    """
    d2 = D2_SENDS if d2_ran else 0
    backlog = D1_SENDS + d2
    deliveries = D1_SENDS * 2 + d2 * 3 + D4_LIVE
    # df-mcp joins hub#1 AFTER the D1 bursts, so its rejoin drains the
    # D1 backlog (A1 path) into its inbox — received via the MCP receive
    # tool in D2 (a third spool.drain event, and recovery latency pairs).
    drain_mcp = D1_SENDS if d2_ran else 0
    # -- forum phases (issue #73) ----------------------------------------
    # F1: fa sends 4 (fb+fc live), fb sends 2 (fa+fc live), fc sends 0.
    f1_deliveries = F1_SENDS * 2
    # F2: rejection probes only (replay + unsigned) — 0 deliveries.
    f2_deliveries = 0
    # F3: fa sends 2 frames. fb/fc are STOPPED (CLI processes ended) and
    # the F-316-1 fix (issue #74, Hub.leave on conn_close) has REMOVED
    # their subscriptions — the frames spool with NO live subscribers and
    # count ZERO deliveries (before the fix they landed in 4 dead queues;
    # item 26 re-measurement moves this number to 0). The frames stay in
    # the spool — F4 drains them (f_drain_frames below).
    f3_dead_deliveries = 0
    # F4: fb2's join drains the whole F-backlog (F_BACKLOG frames — every
    # frame is from fa/fb, none from fb2); fa2's rejoin drains the SAME
    # backlog (fa2 is a DIFFERENT node id — pending_for only excludes the
    # drainer's own frames, and fa2 never sent anything before its join).
    f4_drain_frames = 2 * F_BACKLOG
    f4_deliveries = F4_LIVE
    return {
        "d2_ran": d2_ran,
        "backlog": backlog,
        "node_send": D1_SENDS + d2 + D4_LIVE,
        "deliveries": deliveries,
        "node_recv": deliveries + 2 * backlog + drain_mcp,
        "live_pairs": deliveries,
        "recovery_pairs": 2 * backlog + drain_mcp,
        "spool_appends": D1_SENDS + d2 + D4_LIVE,
        "drains": 2 + (1 if d2_ran else 0),
        "drain_frames": 2 * backlog + drain_mcp,
        "rejections": 4,
        "recv_timeouts": 1 + (1 if d2_ran else 0),
        "hub_generations": 2,
        "nodes": 5 + (1 if d2_ran else 0),
        # -- forum additions (exact census, issue #73) --------------------
        "forum_starts": 2,          # forum#1 strict + forum#2 legacy
        "forum_stops": 0,           # both forums die by kill/terminate
        "forum_policy_modes": {"strict": 1, "legacy": 1},
        "f_sends": F1_SENDS + len(MSG_F4) + F4_LIVE,   # 6 + 2 + 4 = 12
        "f_deliveries": (f1_deliveries + f2_deliveries
                         + f3_dead_deliveries + f4_deliveries),
        # every delivery reaches a live CLI -> produces a latency pair
        # (post-F-316-1 there are no dead-queue deliveries left to miss)
        "f_latency_pairs": f1_deliveries + f2_deliveries
                         + f3_dead_deliveries + f4_deliveries,
        "f_spool_appends": F1_SENDS + len(MSG_F4) + F4_LIVE,   # 12
        "f_spool_drains": 2,        # fb2 join + fa2 rejoin
        "f_drain_frames": f4_drain_frames,
        "f_timeouts": 1,            # F3 empty-recv probe
        "f_rejections": 2,          # F2: replay + unsigned on strict 1002
        # forum node recv: fa 2 + fb 4 + fc 6 + fb2 10 + fa2 10 = 32
        "f_recvs": 32,
        # -- hub active-node census (owner instruction 7784316117 §2) ----
        # Exact by phase structure: every join of the run, every clean
        # disconnect, the live-node high-water, and the version/build the
        # CLI nodes report (NODE_VERSION/NODE_BUILD pinned in _env()).
        # The control connections (D3/F2) never join -> they leave no
        # census record. A HARD-killed hub (hub#1, forum#1) takes its
        # live nodes' subscriptions with it — those nodes get NO leave
        # event (alice/bob/cara on hub#1; fa on forum#1): the census
        # counts live nodes only, and a dead process logs nothing.
        "census_joins": {str(CH): 11 + 2},   # + the R feed + df-rx joins
        "census_leaves": 7 + 2,              # + the R feed + df-rx leaves
        "census_active_high_water": {str(CH): 4},   # hub#1 with df-mcp
        "census_version": NODE_VERSION,
        "census_build": NODE_BUILD,
        "census_reported_nodes": 13,         # every join logged a version
        # -- alpha.9 relay phases (ROADMAP alpha-series item 4) ------------
        # R: the feed's 2 frames spool at the destination (no live
        # subscriber yet); df-rx joins AFTER and drains them as recovery
        # deliveries. The layer-2 replay probe is refused at the relay
        # watermark BEFORE spooling (no extra destination records).
        "r_sends": len(R_MSGS),             # df-rfeed 2 (node.send census)
        "r_deliveries": 0,                  # no live subscriber at forward
        "r_recvs": len(R_MSGS),             # df-rx drains 2 at join
        "r_spool_appends": len(R_MSGS),     # destination-hub spool
        "r_drains": 1,                      # df-rx join drain
        "r_drain_frames": len(R_MSGS),
        "r_latency_pairs": len(R_MSGS),     # all recovery (cross-hop)
        "relay_servers": 1,                 # the relay process
        "relay_ingress": {"opened": 1, "closed": 1},
        "relay_spooled": len(R_MSGS),
        "relay_forwarded": len(R_MSGS),
        "relay_replay_dropped": 1,          # the R3 probe (layer 2)
        "relay_redrained_frames": len(R_MSGS),
        "relay_spool_appends": len(R_MSGS),  # relay's OWN spool
        "relay_depth_high_water": {str(CH): len(R_MSGS)},
        "hub_generations_r": 1,             # the destination hub
    }


# ---------------------------------------------------------------- phases

def _phase_d1(out_dir, addr1, summary):
    """D1: extended 3-node conversation on the real hub process.

    alice/bob/cara real CLI repls join the strict-armed qwen4 channel;
    fan-out bursts 6+4+3 (every send reaches BOTH other subscribers);
    every drain asserted byte-exact; one empty recv as the timeout probe.
    Returns (alice, bob, cara) repls (still alive for D4's kill probe).
    """
    alice = Repl(out_dir / "df-alice.jsonl", addr1, "df-alice")
    bob = Repl(out_dir / "df-bob.jsonl", addr1, "df-bob")
    cara = Repl(out_dir / "df-cara.jsonl", addr1, "df-cara")
    pubkeys = {}
    for node, nid in ((alice, "df-alice"), (bob, "df-bob"),
                      (cara, "df-cara")):
        je = node.join(out_dir, nid)
        pubkeys[nid] = je["result"]["public_key"][:16] + "..."
    t_live_start = _now_iso()

    # alice -> (bob, cara): 6
    for i, msg in enumerate(MSG_A1, 1):
        env = alice.send(msg)
        assert env["result"]["seq"] == i, env
    exp_a1 = _expected_burst("df-alice", MSG_A1)
    _check(bob.recv(6), exp_a1, "bob<-alice")
    _check(cara.recv(6), exp_a1, "cara<-alice")

    # bob -> (alice, cara): 4
    for i, msg in enumerate(MSG_A2, 1):
        env = bob.send(msg)
        assert env["result"]["seq"] == i, env
    exp_a2 = _expected_burst("df-bob", MSG_A2)
    _check(alice.recv(4), exp_a2, "alice<-bob")
    _check(cara.recv(4), exp_a2, "cara<-bob")

    # cara -> (alice, bob): 3
    for i, msg in enumerate(MSG_A3, 1):
        env = cara.send(msg)
        assert env["result"]["seq"] == i, env
    exp_a3 = _expected_burst("df-cara", MSG_A3)
    _check(alice.recv(3), exp_a3, "alice<-cara")
    _check(bob.recv(3), exp_a3, "bob<-cara")

    # timeout probe: an empty recv IS a timeout for scripting (exit 4)
    alice.command("recv 1 0.3")
    env = alice.expect("recv")
    assert not env["ok"] and env.get("exit") == 4, env

    summary["d1"] = {
        "nodes": ["df-alice", "df-bob", "df-cara"], "mode": "strict",
        "pubkeys": pubkeys,
        "bursts": {"alice": 6, "bob": 4, "cara": 3},
        "sends": D1_SENDS, "deliveries": D1_SENDS * 2,
        "drains_byte_exact": True, "duplicates": 0,
        "timeout_probe": "recv 1 0.3 on an empty inbox -> ok=false exit 4",
        "live_window_start": t_live_start,
    }
    _phase("d1_conversation", sends=D1_SENDS)
    return alice, bob, cara


def _phase_d2(out_dir, addr1, alice, bob, cara, summary):
    """D2: the MCP surface (ottp-mcp stdio) on the SAME hub process.

    The server is spawned under the ttproc ttlog wrapper with --hub
    (issue #72 wiring) and auto-joins as df-mcp; an MCP SDK client drives
    initialize/status/join-check/send/receive; the three CLI nodes then
    drain df-mcp's burst (cross-surface interop). Returns True when it
    ran, False when the optional SDK is missing (recorded, not fatal).
    """
    try:
        import mcp  # noqa: F401
        from mcp.client.session import ClientSession
        from mcp.client.stdio import StdioServerParameters, stdio_client
    except ImportError:
        summary["d2"] = {"skipped": "mcp SDK not installed "
                                    "(optional extra ottp[mcp])"}
        _phase("d2_skipped")
        return False

    env = _env()
    env["PYTHONPATH"] = str(_REPO) + os.pathsep + env.get("PYTHONPATH", "")
    params = StdioServerParameters(
        command=sys.executable,
        args=[str(TT), str(out_dir / "df-mcp.jsonl"), "tt_mcp",
              "--registry", str(REGISTRY),
              "--node-config", _node_config(out_dir, "df-mcp"),
              "--hub", addr1],
        env=env)

    # df-mcp joins AFTER the D1 bursts: its rejoin drains the D1 backlog
    # (A1 path) into its inbox — the MCP surface gets spool-recovery
    # evidence too (a third spool.drain event, counted in the plan).
    exp_d1_backlog = (_expected_burst("df-alice", MSG_A1)
                      + _expected_burst("df-bob", MSG_A2)
                      + _expected_burst("df-cara", MSG_A3))

    async def scenario():
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                info = await session.initialize()
                assert info.server_info.name == "ottp", info
                st = _payload(await session.call_tool("status", {}))
                assert st["joined"] is True, st
                assert st["node"]["node_id"] == "df-mcp", st
                assert st["node"]["channel"] == CH, st
                # A1 recovery at the MCP surface: the join drained the
                # D1 backlog into the inbox; receive() must give it back
                drained = _payload(await session.call_tool(
                    "receive", {"count": len(exp_d1_backlog),
                                "timeout": 30}))["messages"]
                _check(drained, exp_d1_backlog, "df-mcp-backlog")
                for i, msg in enumerate(MSG_MCP, 1):
                    sent = _payload(await session.call_tool(
                        "send", {"text": msg}))
                    assert sent["seq"] == i and sent["frame_bytes"] > 0, sent
                # the MCP node's own empty receive -> node.recv_timeout
                got = _payload(await session.call_tool(
                    "receive", {"count": 1, "timeout": 0.3}))
                assert got == {"messages": []}, got
                st2 = _payload(await session.call_tool("status", {}))
                assert st2["node"]["sent"] == len(MSG_MCP), st2

    asyncio.run(scenario())
    exp_mcp = _expected_burst("df-mcp", MSG_MCP)
    for label, node in (("alice", alice), ("bob", bob), ("cara", cara)):
        _check(node.recv(len(MSG_MCP)), exp_mcp, f"{label}<-df-mcp")

    summary["d2"] = {
        "node": "df-mcp", "surface": "ottp-mcp stdio (MCP SDK client)",
        "hub": "hub#1 process via --hub", "sent": len(MSG_MCP),
        "join_drain": ("A1 recovery at the MCP surface: the join drained "
                       f"the {len(exp_d1_backlog)}-frame D1 backlog; "
                       "receive() returned it byte-exact"),
        "cli_drains": "alice/bob/cara each 4, byte-exact",
        "empty_receive": "node.recv_timeout telemetry from df-mcp",
    }
    _phase("d2_mcp_surface", sent=len(MSG_MCP))
    return True


def _phase_d3(out_dir, addr1, spool_dir, summary):
    """D3: rejection paths on the real wire + garbage-line resilience.

    Through the control connection onto strict-armed 1002: an unsigned
    v0.1 frame, a v0.2 frame from an unregistered key, a byte-corrupted
    signature over alice's real spooled frame, and the frame itself
    replayed (stale seq) — each must raise hub-side with the matching
    reason AND land as a hub.publish_rejected event. Then a raw socket
    garbage line must draw the malformed-JSON error response and the hub
    must survive it (status call afterwards).
    """
    host, port = parse_hub_addr(addr1)
    ctl = HubClient.connect(host, port)
    ids = [5, 6, 7]
    rejections = {}

    def expect_reject(frame, reason):
        try:
            ctl.publish(frame)
        except StrictChannelError as e:
            assert e.reason == reason, (reason, e.reason)
            rejections[reason] = True
            return
        raise AssertionError(f"{reason} frame was ACCEPTED by the hub")

    # 1. unsigned v0.1 on a strict channel -> reason=unsigned
    expect_reject(Frame(channel=CH, sender="df-rogue", seq=901,
                        tokens=ids, version=VERSION), "unsigned")

    # 2. v0.2 signed with a fresh, NEVER-registered key -> unregistered
    rogue_key = Ed25519PrivateKey.generate()
    prefix = frame_v2_prefix(CH, "df-rogue2", 902, ids)
    rogue_sig = rogue_key.sign(prefix)
    expect_reject(Frame(channel=CH, sender="df-rogue2", seq=902,
                        tokens=ids, version=VERSION_V2,
                        signature=rogue_sig), "unregistered")

    # 3+4. alice's real spooled frame (spool line 0 = df-alice seq 1):
    # corrupted signature -> bad_signature; the frame itself -> replay
    spool_log = Path(spool_dir) / f"channel_{CH}.log"
    first = decode_frame(bytes.fromhex(spool_log.read_text(
        encoding="ascii").splitlines()[0]))
    assert first.sender == "df-alice" and first.seq == 1, first
    bad_sig = bytes([first.signature[0] ^ 0xFF]) + first.signature[1:]
    expect_reject(Frame(channel=CH, sender=first.sender, seq=first.seq,
                        tokens=first.tokens, version=VERSION_V2,
                        signature=bad_sig), "bad_signature")
    expect_reject(Frame(channel=CH, sender=first.sender, seq=first.seq,
                        tokens=first.tokens, version=VERSION_V2,
                        signature=first.signature), "replay")

    # 5. a raw-socket garbage line: malformed-JSON error response, and the
    #    hub server survives it (the status call below is the proof)
    s = socket.create_connection((host, port), timeout=10)
    try:
        s.sendall(b"this is not json\n")
        resp = s.makefile("rb").readline()
        assert b"malformed JSON" in resp, resp
    finally:
        s.close()
    st = ctl.call("status")
    assert st["modes"].get(str(CH)) == "strict", st
    ctl.close()

    summary["d3"] = {
        "rejections_raised_client_side": sorted(rejections),
        "mechanism": "control-connection publishes onto strict 1002; each "
                     "raised StrictChannelError with the matching reason",
        "garbage_line": "raw socket -> malformed-JSON error response; hub "
                        "survived (status ok, strict still armed)",
        "note": "hub-side telemetry cross-checked in D5 (by_reason census)",
    }
    _phase("d3_rejections", reasons=sorted(rejections))


def _phase_d4(out_dir, spool_dir, hub1, alice, bob, cara, summary, d2_ran):
    """D4: mid-session hub kill + restart over the SAME spool + recovery.

    hub#1 is HARD-killed while alice's session is alive (her next send
    must fail loud — the B3-(a) no-auto-reconnect contract); hub#2 starts
    over the same spool dir; two fresh CLI nodes (erin/frank) join and
    each drain the full backlog byte-exact FIFO with 0 duplicates, then a
    live 2+2 exchange runs over the restarted hub.
    """
    kill_hub(hub1)
    summary["t_kill_iso"] = _now_iso()
    alice.command("send post-kill probe")
    env = alice.expect("send")
    assert not env["ok"] and "TransportError" in env.get("error", ""), env
    probe = env["error"]
    alice.stop()
    bob.stop()
    cara.stop()

    hub2, addr2 = start_hub(spool_dir, out_dir / "hub2.jsonl")
    assert hub2.pid != hub1.pid
    h2, p2 = parse_hub_addr(addr2)
    ctl2 = HubClient.connect(h2, p2)
    st = ctl2.call("status")
    assert st["modes"] == {}, st      # mode state is hub memory (observed)
    ctl2.set_channel_mode(CH, "strict")
    assert ctl2.channel_mode(CH) == "strict"

    erin = Repl(out_dir / "df-erin.jsonl", addr2, "df-erin")
    frank = Repl(out_dir / "df-frank.jsonl", addr2, "df-frank")
    erin.join(out_dir, "df-erin")
    frank.join(out_dir, "df-frank")

    exp_backlog = (_expected_burst("df-alice", MSG_A1)
                   + _expected_burst("df-bob", MSG_A2)
                   + _expected_burst("df-cara", MSG_A3))
    if d2_ran:
        exp_backlog += _expected_burst("df-mcp", MSG_MCP)
    _check(erin.recv(len(exp_backlog)), exp_backlog, "erin-backlog")
    _check(frank.recv(len(exp_backlog)), exp_backlog, "frank-backlog")

    # live 2+2 over the restarted hub (erin seq 1-2, frank seq 1-2)
    for i, msg in enumerate(MSG_ERIN, 1):
        env = erin.send(msg)
        assert env["result"]["seq"] == i, env
    _check(frank.recv(len(MSG_ERIN)),
           _expected_burst("df-erin", MSG_ERIN), "frank<-erin")
    for i, msg in enumerate(MSG_FRANK, 1):
        env = frank.send(msg)
        assert env["result"]["seq"] == i, env
    _check(erin.recv(len(MSG_FRANK)),
           _expected_burst("df-frank", MSG_FRANK), "erin<-frank")

    erin.stop()
    frank.stop()
    ctl2.close()
    stop_hub(hub2)
    summary["d4"] = {
        "kill": "hub#1 HARD-killed mid-session (alice still connected)",
        "probe_after_kill": probe,
        "reconnect": ("the CLI cannot reconnect (B3-(a): one join per "
                      "connection, no auto-reconnect); post-restart "
                      "sessions are fresh CLI processes — the A1 rejoin "
                      "path"),
        "hub2_pid": hub2.pid, "hub2_addr": addr2,
        "mode_state_after_restart": "empty (hub memory) — re-armed strict",
        "backlog_drained": {"df-erin": len(exp_backlog),
                            "df-frank": len(exp_backlog)},
        "byte_exact": True, "duplicates": 0, "fifo": "exact (append order)",
        "live_exchange_after_restart": "erin 2 + frank 2, byte-exact",
    }
    _phase("d4_recovery", drained=len(exp_backlog))


def _phase_f1(out_dir, addr, summary):
    """F1: 3-node conversation on the FORUM server (strict by policy).

    fa/fb/fc real CLI repls join the strict-by-default qwen4 channel —
    the forum applies its OWN policy at startup (no control setup);
    fan-out bursts 4+2 (every send reaches BOTH other subscribers);
    every drain asserted byte-exact; the registry gate IS the join gate
    (hash-pinned tokenizer, §9.4 attestation). Returns (fa, fb, fc).
    """
    fa = Repl(out_dir / "df-fa.jsonl", addr, "df-fa")
    fb = Repl(out_dir / "df-fb.jsonl", addr, "df-fb")
    fc = Repl(out_dir / "df-fc.jsonl", addr, "df-fc")
    pubkeys = {}
    for node, nid in ((fa, "df-fa"), (fb, "df-fb"), (fc, "df-fc")):
        je = node.join(out_dir, nid)
        pubkeys[nid] = je["result"]["public_key"][:16] + "..."

    # fa -> (fb, fc): 4
    for i, msg in enumerate(MSG_F1, 1):
        env = fa.send(msg)
        assert env["result"]["seq"] == i, env
    exp_f1 = _expected_burst("df-fa", MSG_F1)
    _check(fb.recv(len(MSG_F1)), exp_f1, "fb<-fa")
    _check(fc.recv(len(MSG_F1)), exp_f1, "fc<-fa")

    # fb -> (fa, fc): 2
    for i, msg in enumerate(MSG_F2, 1):
        env = fb.send(msg)
        assert env["result"]["seq"] == i, env
    exp_f2 = _expected_burst("df-fb", MSG_F2)
    _check(fa.recv(len(MSG_F2)), exp_f2, "fa<-fb")
    _check(fc.recv(len(MSG_F2)), exp_f2, "fc<-fb")

    summary["f1"] = {
        "nodes": ["df-fa", "df-fb", "df-fc"],
        "policy": "forum strict-by-default (no control setup)",
        "bursts": {"fa": len(MSG_F1), "fb": len(MSG_F2)},
        "sends": F1_SENDS, "deliveries": F1_SENDS * 2,
        "drains_byte_exact": True, "duplicates": 0, "pubkeys": pubkeys,
    }
    _phase("f1_forum_conversation", sends=F1_SENDS)
    return fa, fb, fc


def _phase_f2(out_dir, addr, summary):
    """F2: the forum's strict gates on the wire (replay + unsigned).

    Through a control connection onto the forum's strict 1002: fa's
    real spooled frame replayed (stale seq -> reason=replay) and an
    unsigned v0.1 frame (-> reason=unsigned). Each must raise forum-
    side with the matching reason AND land as hub.publish_rejected.
    """
    host, port = parse_hub_addr(addr)
    ctl = HubClient.connect(host, port)
    ids = [11, 12, 13]

    spool_log = Path(out_dir) / "forum-spool" / f"channel_{CH}.log"
    first = decode_frame(bytes.fromhex(spool_log.read_text(
        encoding="ascii").splitlines()[0]))
    assert first.sender == "df-fa" and first.seq == 1, first

    # 1. replay: the frame itself, again (stale seq on a registered key)
    try:
        ctl.publish(Frame(channel=CH, sender=first.sender, seq=first.seq,
                          tokens=first.tokens, version=VERSION_V2,
                          signature=first.signature))
    except StrictChannelError as e:
        assert e.reason == "replay", (e.reason, e.reason)
    else:
        raise AssertionError("replayed frame was ACCEPTED by the forum")

    # 2. unsigned v0.1 on a strict channel
    try:
        ctl.publish(Frame(channel=CH, sender="df-rogue", seq=901,
                          tokens=ids, version=VERSION))
    except StrictChannelError as e:
        assert e.reason == "unsigned", (e.reason, e.reason)
    else:
        raise AssertionError("unsigned frame was ACCEPTED by the forum")

    summary["f2"] = {
        "rejections": {"replay": 1, "unsigned": 1},
        "mechanism": "control-connection publishes onto strict 1002; each "
                     "raised StrictChannelError with the matching reason",
        "note": "hub-side telemetry cross-checked in D5 (by_reason census)",
    }
    ctl.close()
    _phase("f2_forum_gates", rejections=2)


def _phase_f3(out_dir, forum1, fa, fb, fc, summary):
    """F3: offline frames + timeout probe, then the FORUM#1 HARD kill.

    fb/fc stop (their CLI processes end); fa's 2 frames spool with NO
    live subscribers — store-and-forward while the forum lives. fa's
    empty recv is the timeout probe (exit 4). Then forum#1 is
    HARD-killed mid-session while fa's session is alive (fa's next send
    must fail loud — the B3-(a) no-auto-reconnect contract).
    """
    fb.stop()
    fc.stop()
    for i, msg in enumerate(MSG_F4, 1):
        env = fa.send(msg)
        assert env["result"]["seq"] == len(MSG_F1) + i, env  # fa seq 5, 6

    # spool-only: no live subscriber -> the frames land in the spool log
    spool_log = Path(out_dir) / "forum-spool" / f"channel_{CH}.log"
    lines = spool_log.read_text(encoding="ascii").splitlines()
    assert len(lines) == F1_SENDS + len(MSG_F4), len(lines)

    # timeout probe: fa's own empty recv (nothing left in its inbox)
    fa.command("recv 1 0.3")
    env = fa.expect("recv")
    assert not env["ok"] and env.get("exit") == 4, env

    summary["t_f_kill_iso"] = _now_iso()
    kill_hub(forum1)          # HARD kill (forum#1 is a process)
    fa.command("send post-kill probe")
    env = fa.expect("send")
    assert not env["ok"] and "TransportError" in env.get("error", ""), env
    probe = env["error"]
    fa.stop()

    summary["f3"] = {
        "offline_frames": len(MSG_F4),
        "spool_lines_after": len(lines),
        "timeout_probe": "recv 1 0.3 on an empty inbox -> ok=false exit 4",
        "probe_after_kill": probe,
        "kill": "forum#1 HARD-killed mid-session (fa still connected)",
    }
    _phase("f3_forum_offline", spooled=len(MSG_F4))


def _phase_f4(out_dir, summary, forum_spool_dir):
    """F4: FORUM#2 over the SAME spool + restart recovery + live 2+2.

    forum#2 starts over forum#1's spool dir with the LEGACY policy on
    the qwen4 channel (the config-driven two-mode shape: same binary,
    different config). fb's join drains the whole F-backlog byte-exact
    FIFO (A1 recovery at the forum surface); fa REJOINS (fresh CLI
    process — B3-(a): one join per connection) and drains the backlog
    minus its own frames; then a live 2+2 exchange over forum#2.
    """
    cfg2 = _forum_config(out_dir, "forum2", spool_dir=str(forum_spool_dir),
                         default_mode="legacy", legacy_channels=[CH])
    forum2, addr2 = start_forum(cfg2, out_dir / "forum2.jsonl")

    fb2 = Repl(out_dir / "df-fb2.jsonl", addr2, "df-fb2")
    fb2.join(out_dir, "df-fb2")
    exp_backlog = (_expected_burst("df-fa", MSG_F1)
                   + _expected_burst("df-fb", MSG_F2)
                   + _expected_burst("df-fa", MSG_F4, start_seq=5))
    assert len(exp_backlog) == F_BACKLOG, len(exp_backlog)
    _check(fb2.recv(len(exp_backlog)), exp_backlog, "fb2-backlog")

    # fa2 rejoins (fresh process, fresh cursor) -> drains the SAME full
    # backlog (pending_for excludes only the DRAINER's own frames; fa2
    # never sent anything, so it gets all F_BACKLOG frames)
    fa2 = Repl(out_dir / "df-fa2.jsonl", addr2, "df-fa2")
    fa2.join(out_dir, "df-fa2")
    _check(fa2.recv(len(exp_backlog)), exp_backlog, "fa2-backlog")

    # live 2+2 over forum#2 (fa2 seq 1-2; fb2 continues its own seq)
    for i, msg in enumerate(MSG_F5, 1):
        env = fa2.send(msg)
        assert env["result"]["seq"] == i, env
    _check(fb2.recv(len(MSG_F5)), _expected_burst("df-fa2", MSG_F5),
           "fb2<-fa2", legacy=True)
    for i, msg in enumerate(MSG_F6, 1):
        env = fb2.send(msg)
        assert env["result"]["seq"] == i, env  # fb2 is fresh: seq 1, 2
    _check(fa2.recv(len(MSG_F6)), _expected_burst("df-fb2", MSG_F6),
           "fa2<-fb2", legacy=True)

    fa2.stop()
    fb2.stop()
    stop_hub(forum2)
    summary["f4"] = {
        "forum2_policy": "legacy default + 1002 legacy (config-driven)",
        "backlog_drained": {"df-fb2": len(exp_backlog),
                            "df-fa2": len(exp_backlog)},
        "byte_exact": True, "duplicates": 0, "fifo": "exact (append order)",
        "live_exchange_after_restart": "fa2 2 + fb2 2, byte-exact",
    }
    _phase("f4_forum_restart", drained=len(exp_backlog))


def _phase_r(out_dir, summary):
    """R: the alpha.8 relay surface with REAL processes (alpha.9).

    Shape B passthrough (docs/relay-design.md section 5): a real relay
    process between the orchestrator feed (the node-A side) and a FRESH
    destination hub process. The feed's frames spool at the destination
    (the receiver joins AFTER — the relay holds no subscriptions, design
    section 2.4); df-rx then drains them as RECOVERY deliveries, so every
    relayed delivery is a deterministic recovery latency pair (the
    cross-hop path: feed send -> relay spool -> forward -> dest spool ->
    rx join drain). The layer-2 replay probe re-injects a CAPTURED frame
    (the design's threat model): the relay watermark refuses it BEFORE
    spooling, so the destination-side census stays exact.
    """
    relay_spool = out_dir / "relay-spool"
    dest_spool = out_dir / "dest-spool"
    # R0: destination hub (strict 1002 armed) + the relay process
    hubr, addr_dest = start_hub(dest_spool, out_dir / "hubr.jsonl")
    hr, pr = parse_hub_addr(addr_dest)
    ctlr = HubClient.connect(hr, pr)
    ctlr.set_channel_mode(CH, "strict")
    assert ctlr.channel_mode(CH) == "strict"
    relay, addr_relay = start_relay(addr_dest, out_dir / "relay.jsonl",
                                    relay_spool)
    summary["r0"] = {"dest_addr": addr_dest, "relay_addr": addr_relay,
                     "dest_pid": hubr.pid, "relay_pid": relay.pid,
                     "dest_spool": str(dest_spool),
                     "relay_spool": str(relay_spool), "mode": "strict"}
    _phase("r0_relay_setup", dest=addr_dest, relay=addr_relay)

    # R1: the feed (node-A side) submits the two relayed frames; the
    # relay spools + forwards each to the destination hub (no live
    # subscriber yet -> the frames SPool there, deliveries=0).
    feed = RelayFeed("df-rfeed", addr_relay, addr_dest)
    for i, msg in enumerate(R_MSGS):
        wire = feed.send(msg)
        assert wire > 0, (msg, wire)
    # the feed submitted exactly one wire hex per message (its adapter
    # records every submission for the R3 replay probe)
    assert len(feed.adapter.submissions) == len(R_MSGS)
    # the frames are on the DESTINATION spool (relay spooled them; the
    # peer link forwarded them; nothing was delivered to a live node)
    dest_log = Path(dest_spool) / f"channel_{CH}.log"
    lines = dest_log.read_text(encoding="ascii").splitlines()
    assert len(lines) == len(R_MSGS), lines
    # the relay's own spool + forward events (deterministic: the relay's
    # submit path logs them synchronously before the response returns)
    relay_log_text = _wait_for_log(out_dir / "relay.jsonl",
                                   '"event":"relay.spooled"',
                                   min_count=len(R_MSGS))
    assert relay_log_text.count('"event":"relay.spooled"') >= len(R_MSGS)
    assert relay_log_text.count('"event":"relay.forwarded"') >= len(R_MSGS)

    # R2: df-rx joins the destination hub AFTER the frames spooled ->
    # the A1 join drain delivers them RECOVERY-style, byte-exact FIFO.
    rx = Repl(out_dir / "df-rx.jsonl", addr_dest, "df-rx")
    rx.join(out_dir, "df-rx")
    exp_r = _expected_burst("df-rfeed", R_MSGS)
    _check(rx.recv(len(exp_r)), exp_r, "rx<-rfeed")
    # attribution across the hop (design section 2.4): the frames carry
    # the FEED's identity + the feed's signature, byte-exact.
    sent_hex = feed.adapter.submissions[0]
    sent_frame = decode_frame(bytes.fromhex(sent_hex))
    rx_frame = decode_frame(bytes.fromhex(lines[0]))
    assert rx_frame.sender == sent_frame.sender == "df-rfeed"
    assert rx_frame.channel == CH and rx_frame.seq == sent_frame.seq
    assert frame_to_wire_hex(rx_frame) == sent_hex

    # R3: the layer-2 replay probe — re-inject a CAPTURED frame (the
    # design's threat model). The relay watermark refuses it BEFORE
    # spooling; the relay reports it as an ERROR (relay_replay).
    try:
        feed.relay_submit(sent_hex)
    except ValueError as e:
        assert "relay replay rejected" in str(e), str(e)
    else:
        raise AssertionError("replayed frame was ACCEPTED by the relay")
    # the destination spool is unchanged (the replay never reached it)
    lines_after = dest_log.read_text(encoding="ascii").splitlines()
    assert len(lines_after) == len(R_MSGS), lines_after
    # the relay logged the drop (layer 2, before spooling)
    _wait_for_log(out_dir / "relay.jsonl", '"event":"relay.replay_drop"')

    # teardown order matters for the census (every event lands on disk
    # before D5 aggregates):
    #   1. close the feed + rx (their client closes make the dest hub log
    #      hub.node_leave asynchronously, AND the relay's serve() thread
    #      logs relay.conn_close once the feed's ingress socket closes);
    #   2. wait for BOTH dest-hub leaves AND the relay ingress conn_close
    #      on disk (the D5 census is deterministic — no sleep-guessing);
    #   3. stop the relay, then the dest hub.
    feed.stop()
    rx.stop()
    ctlr.close()
    _wait_for_log(out_dir / "hubr.jsonl",
                  '"event":"hub.node_leave","channel":1002', min_count=2)
    _wait_for_log(out_dir / "relay.jsonl", '"event":"relay.conn_close"')
    stop_relay(relay)
    stop_hub(hubr)
    summary["r"] = {
        "feed": "df-rfeed", "receiver": "df-rx",
        "relay_frames": len(R_MSGS),
        "dest_spool_lines": len(lines),
        "replay_probe": "captured frame re-injected -> relay_replay "
                        "(layer 2 watermark, before spooling)",
        "attribution": "rx received the feed's frames byte-exact with "
                       "the feed's (sender, channel, seq) + signature",
    }
    _phase("r_relay_hop", frames=len(R_MSGS))


def _phase_d5(out_dir, summary, d2_ran):
    """D5: aggregate the run's telemetry + assert the expected census.

    Runs bench/stage3/aggregate.py over the evidence directory (its
    tables print; stats.json is written INTO the evidence set), then
    cross-checks every deterministic number against _plan() — the run is
    only recorded when the aggregation reproduces the phase structure
    exactly. Also splits delivery latency into the live window vs the
    recovery deliveries (D4 backlog drains).
    """
    spec = importlib.util.spec_from_file_location(
        "stage3_aggregate", _REPO / "bench" / "stage3" / "aggregate.py")
    agg = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(agg)
    rc = agg.main([str(out_dir), "--json", str(out_dir / "stats.json")])
    assert rc == 0
    stats = json.loads((out_dir / "stats.json").read_text(encoding="utf-8"))
    plan = _plan(d2_ran)
    checks = []

    def check(name, ok, detail):
        checks.append({"check": name, "ok": bool(ok), "detail": str(detail)})
        assert ok, f"D5 cross-check FAILED: {name} -> {detail}"

    m, dl = stats["messages"], stats["delivery_latency"]
    rj, sp, ses = stats["rejections"], stats["spool"], stats["sessions"]
    rl = stats["relay"]
    check("node_send == plan",
          m["node_send"]["count"] == (plan["node_send"] + plan["f_sends"]
                                      + plan["r_sends"]),
          f"{m['node_send']['count']} == {plan['node_send']} + "
          f"{plan['f_sends']} + {plan['r_sends']}")
    check("hub_publish == plan",
          m["hub_publish"]["count"] == (plan["node_send"] + plan["f_sends"]
                                        + plan["r_sends"]),
          f"{m['hub_publish']['count']} == {plan['node_send']} + "
          f"{plan['f_sends']} + {plan['r_sends']}")
    check("deliveries_total == plan",
          m["hub_publish"]["deliveries_total"]
          == (plan["deliveries"] + plan["f_deliveries"]
              + plan["r_deliveries"]),
          f"{m['hub_publish']['deliveries_total']} == {plan['deliveries']} + "
          f"{plan['f_deliveries']} + {plan['r_deliveries']}")
    check("node_recv == plan",
          m["node_recv"]["count"] == (plan["node_recv"] + plan["f_recvs"]
                                      + plan["r_recvs"]),
          f"{m['node_recv']['count']} == {plan['node_recv']} + "
          f"{plan['f_recvs']} + {plan['r_recvs']}")
    check("spool appends == plan",
          sp["appends"] == (plan["spool_appends"] + plan["f_spool_appends"]
                            + plan["r_spool_appends"]),
          f"{sp['appends']} == {plan['spool_appends']} + "
          f"{plan['f_spool_appends']} + {plan['r_spool_appends']}")
    check("depth high-water == plan",
          sp["depth_high_water"] == {"1002": plan["spool_appends"]},
          sp["depth_high_water"])
    check("drains == plan",
          (sp["drains"], sp["drain_frames"])
          == (plan["drains"] + plan["f_spool_drains"] + plan["r_drains"],
              plan["drain_frames"] + plan["f_drain_frames"]
              + plan["r_drain_frames"]),
          f"{sp['drains']}/{sp['drain_frames']} == "
          f"{plan['drains'] + plan['f_spool_drains'] + plan['r_drains']}/"
          f"{plan['drain_frames'] + plan['f_drain_frames'] + plan['r_drain_frames']}")
    check("rejection reasons exact",
          rj["by_reason"] == {"bad_signature": 1, "replay": 2,
                              "unsigned": 2, "unregistered": 1},
          rj["by_reason"])
    check("recv timeouts == plan",
          rj.get("node.recv_timeout", 0)
          == plan["recv_timeouts"] + plan["f_timeouts"],
          f"{rj.get('node.recv_timeout', 0)} == {plan['recv_timeouts']} + "
          f"{plan['f_timeouts']}")
    # (the D-phase hub-generation + node-set checks moved to the forum
    #  census block below — the forum phases run BEFORE D5 aggregation)
    exp_nodes = {"df-alice", "df-bob", "df-cara", "df-erin", "df-frank"}
    if d2_ran:
        exp_nodes.add("df-mcp")
    # forum recovery pairs: the F-backlog drains (fb2 + fa2 each drain
    # the 10 backlog frames; every backlog frame was sent by df-fa/df-fb)
    f_recovery_pairs = plan["f_drain_frames"]
    # the alpha.9 R phases add 2 recovery pairs (df-rx drains the feed's
    # 2 relayed frames at its join — cross-hop recovery deliveries)
    r_recovery_pairs = plan["r_latency_pairs"]
    check("latency accounting exact",
          dl["paired"] == (plan["live_pairs"] + plan["recovery_pairs"]
                           + f_recovery_pairs + plan["f_latency_pairs"]
                           + r_recovery_pairs)
          and dl["unmatched_sends"] == 0 and dl["redeliveries"] == 0
          and dl["negative_excluded"] == 0,
          f"paired={dl['paired']} unmatched={dl['unmatched_sends']} "
          f"redeliveries={dl['redeliveries']} "
          f"negative={dl['negative_excluded']}")

    def is_recovery(p):
        return (p["receiver"] in RECOVERY_RECEIVERS
                and p["sender"] in RECOVERY_SENDERS)

    pairs = stats["latency_pairs"]
    recovery = [p for p in pairs if is_recovery(p)]
    live = [p for p in pairs if not is_recovery(p)]
    check("live pairs == deliveries",
          len(live) == plan["live_pairs"] + plan["f_latency_pairs"],
          f"{len(live)} == {plan['live_pairs']} + {plan['f_latency_pairs']}")
    check("recovery pairs == drain_frames",
          len(recovery) == (plan["recovery_pairs"] + f_recovery_pairs
                            + r_recovery_pairs),
          f"{len(recovery)} == {plan['recovery_pairs']} + "
          f"{f_recovery_pairs} + {r_recovery_pairs}")
    live_lats = sorted(p["latency_s"] for p in live)
    rec_lats = sorted(p["latency_s"] for p in recovery)
    check("live deliveries fast (p95 < 30 s)",
          bool(live_lats) and agg._percentile(live_lats, 95) < 30,
          f"p95={agg._percentile(live_lats, 95)}")
    # -- forum-phase census (issue #73): exact, asserted ------------------
    fo = stats["forum"]
    check("forum starts == plan", fo["starts"] == plan["forum_starts"],
          f"{fo['starts']} == {plan['forum_starts']}")
    check("forum stops == plan", fo["stops"] == plan["forum_stops"],
          f"{fo['stops']} == {plan['forum_stops']}")
    check("forum policy modes == plan",
          fo["policy_events_by_mode"] == plan["forum_policy_modes"],
          fo["policy_events_by_mode"])
    check("forum sends == plan",
          m["node_send"]["count"] == (plan["node_send"] + plan["f_sends"]
                                      + plan["r_sends"]),
          f"{m['node_send']['count']} == "
          f"{plan['node_send']} + {plan['f_sends']} + {plan['r_sends']}")
    check("forum deliveries == plan",
          m["hub_publish"]["deliveries_total"]
          == (plan["deliveries"] + plan["f_deliveries"]
              + plan["r_deliveries"]),
          f"{m['hub_publish']['deliveries_total']} == "
          f"{plan['deliveries']} + {plan['f_deliveries']} + "
          f"{plan['r_deliveries']}")
    check("forum spool appends == plan",
          sp["appends"] == (plan["spool_appends"] + plan["f_spool_appends"]
                            + plan["r_spool_appends"]),
          f"{sp['appends']} == {plan['spool_appends']} + "
          f"{plan['f_spool_appends']} + {plan['r_spool_appends']}")
    # (the forum spool is a SEPARATE directory — its indices are their own
    #  space; the aggregator's per-channel depth high-water is max(index)+1
    #  across all files, so the D-phase check above already covers it)
    check("forum drains == plan",
          sp["drains"] == (plan["drains"] + plan["f_spool_drains"]
                           + plan["r_drains"]),
          f"{sp['drains']} == {plan['drains']} + {plan['f_spool_drains']} + "
          f"{plan['r_drains']}")
    check("forum drain frames == plan",
          sp["drain_frames"] == (plan["drain_frames"]
                                 + plan["f_drain_frames"]
                                 + plan["r_drain_frames"]),
          f"{sp['drain_frames']} == {plan['drain_frames']} + "
          f"{plan['f_drain_frames']} + {plan['r_drain_frames']}")
    # (the combined rejection census is asserted by "rejection reasons
    #  exact" above — D3's 4 + F2's 2; the F2 contribution is replay +1
    #  and unsigned +1)
    check("forum recv timeouts == plan",
          rj.get("node.recv_timeout", 0)
          == plan["recv_timeouts"] + plan["f_timeouts"],
          f"{rj.get('node.recv_timeout', 0)} == {plan['recv_timeouts']} + "
          f"{plan['f_timeouts']}")
    exp_nodes_f = exp_nodes | {"df-fa", "df-fb", "df-fc", "df-fb2",
                               "df-fa2", "df-rfeed", "df-rx"}
    check("node set exact (with forum + relay)",
          set(ses["nodes"]) == exp_nodes_f, sorted(ses["nodes"]))
    check("hub generations == plan",
          ses.get("hub_generations") == (plan["hub_generations"] + 2
                                         + plan["hub_generations_r"]),
          f"{ses.get('hub_generations')} == {plan['hub_generations']} + 2 "
          "(forum#1 + forum#2) + 1 (the R destination hub)")
    # -- hub active-node census (owner instruction 7784316117 §2; item 26
    #    re-measurement): the census telemetry of the run is exact too ----
    nc = stats["node_census"]
    check("census joins == plan",
          nc["joins_by_channel"] == plan["census_joins"],
          f"{nc['joins_by_channel']} == {plan['census_joins']}")
    check("census leaves == plan",
          nc["leaves"] == plan["census_leaves"],
          f"{nc['leaves']} == {plan['census_leaves']} "
          "(13 joins - the 4 nodes of the HARD-killed generations)")
    check("census active high-water == plan",
          nc["active_high_water"] == plan["census_active_high_water"],
          f"{nc['active_high_water']} == "
          f"{plan['census_active_high_water']}")
    check("census versions exact",
          nc["versions_reported"] == {plan["census_version"]: 13},
          nc["versions_reported"])
    check("census every node reported the pinned build",
          all(info["build"] == plan["census_build"]
              for info in nc["nodes"].values()),
          sorted({info["build"] for info in nc["nodes"].values()}))
    # item 21/22 invariant: a delivery counts ONLY at a live handoff —
    # every delivery of the run produced a node.recv (a latency pair), so
    # paired == deliveries_total + drain_frames and there are ZERO
    # dead-queue deliveries (pre-F-316-1 the F3 shape added 4).
    check("zero dead-queue deliveries (item 21/22)",
          dl["paired"] == m["hub_publish"]["deliveries_total"]
          + sp["drain_frames"],
          f"paired={dl['paired']} == deliveries "
          f"{m['hub_publish']['deliveries_total']} + drain_frames "
          f"{sp['drain_frames']}")
    # -- alpha.9 relay-surface census: exact, asserted --------------------
    check("relay servers == plan",
          rl["servers_started"] == plan["relay_servers"],
          f"{rl['servers_started']} == {plan['relay_servers']}")
    check("relay ingress conns == plan",
          rl["ingress_conns"] == plan["relay_ingress"],
          f"{rl['ingress_conns']} == {plan['relay_ingress']}")
    check("relay spooled == plan",
          rl["spooled"] == plan["relay_spooled"],
          f"{rl['spooled']} == {plan['relay_spooled']}")
    check("relay forwarded == plan",
          rl["forwarded"] == plan["relay_forwarded"],
          f"{rl['forwarded']} == {plan['relay_forwarded']}")
    check("relay replay drops == plan",
          rl["replay_dropped"] == plan["relay_replay_dropped"],
          f"{rl['replay_dropped']} == {plan['relay_replay_dropped']}")
    check("relay redrained frames == plan",
          rl["redrained_frames"] == plan["relay_redrained_frames"],
          f"{rl['redrained_frames']} == {plan['relay_redrained_frames']}")
    check("relay spool appends == plan",
          rl["spool"]["appends"] == plan["relay_spool_appends"],
          f"{rl['spool']['appends']} == {plan['relay_spool_appends']}")
    check("relay spool depth high-water == plan",
          rl["spool"]["depth_high_water"] == plan["relay_depth_high_water"],
          f"{rl['spool']['depth_high_water']} == "
          f"{plan['relay_depth_high_water']}")

    summary["d5"] = {
        "checks": checks,
        "all_green": all(c["ok"] for c in checks),
        "latency_live_seconds": agg._stats(live_lats),
        "latency_recovery_seconds": agg._stats(rec_lats),
        "latency_note": ("live = pump deliveries during the sessions; "
                         "recovery = D4 backlog drains (includes the "
                         "restart + rejoin wait, not network latency)"),
        "stats_file": "stats.json",
    }
    _phase("d5_aggregated", checks=len(checks))


def main():
    """Run the Stage-3 dogfood; write the evidence set + tables."""
    ap = argparse.ArgumentParser(
        description="Stage-3 extended dogfood run (issue #72)")
    ap.add_argument("--out", default=None,
                    help="evidence dir (default bench/stage3/evidence/"
                         "<UTC-date>-<short-sha>)")
    args = ap.parse_args()
    if args.out is None:
        day = datetime.now(timezone.utc).strftime("%Y%m%d")
        args.out = str(_REPO / "bench" / "stage3" / "evidence"
                       / f"{day}-{_git_sha()}")
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    spool = out_dir / "spool"
    ttlog.configure("DEBUG", str(out_dir / "collector.jsonl"))
    t_start = time.monotonic()
    summary = {
        "provenance": {
            "date_utc": datetime.now(timezone.utc).isoformat(
                timespec="seconds"),
            "commit_measured": _git_sha(),
            "machine": platform.platform(),
            "python": sys.version.split()[0],
            "command": "python bench/stage3/dogfood.py",
            "topology": ("one host: hub processes + CLI processes + MCP "
                         "server process, all real subprocesses on "
                         "loopback TCP; ttlog JSONL attached to every "
                         "process via bench/stage1/ttproc.py"),
            "family": "qwen4 (ARCH-9 test scope)", "channel": CH,
            "issue": ("#72 + #73 — ROADMAP v3 Stage 3 agent-executable "
                      "layer; forum-surface phases (issue #73)"),
        },
        "findings": [
            "F-259-1 (OC-4, FIXED this cycle): ottp-mcp could not attach "
            "to an independent hub process — TransportSession supported "
            "hub_addr (B3-(a), issue #68) but the server main() never "
            "exposed it; added --hub HOST:PORT (tt_mcp/server.py) + the "
            "behavior test test_mcp_stdio.py::"
            "test_mcp_server_attaches_to_independent_hub.",
            "F-259-2 (observation, NO code change): the hub server answers "
            "a malformed request line with an error response but emits no "
            "telemetry event; this run asserts the response directly (D3). "
            "A hub.bad_request_line event is a candidate for a later "
            "cycle if the owner wants the hub-side census complete.",
            "F-316-1 (observation, NO code change): the hub does not "
            "clean up subscriptions when a node's connection closes — "
            "frames published after a subscriber's disconnect still count "
            "as deliveries into the dead queue (F3 measures this: 2 "
            "offline frames * 2 dead subscribers = 4 deliveries, no "
            "latency pairs). A memory leak + a telemetry distortion; the "
            "fix is a product change (subscription cleanup on "
            "conn_close) — a candidate for a later cycle if the owner "
            "wants it.",
            "Coverage limits (documented in RESULTS.md): banned "
            "rejections are in-process-only (no ban-complaint flow over "
            "the wire — proto/transport.py docstring); transport.bad_frame "
            "needs corruption mid-push — not exercised by this topology. "
            "The aggregator censuses what the logs contain; zeros are "
            "real measurements.",
        ],
    }

    # -- D0/D1: hub#1 + strict + the 3-node conversation
    hub1, addr1 = start_hub(spool, out_dir / "hub.jsonl")
    h1, p1 = parse_hub_addr(addr1)
    ctl = HubClient.connect(h1, p1)
    ctl.set_channel_mode(CH, "strict")
    assert ctl.channel_mode(CH) == "strict"
    summary["d0"] = {"hub_addr": addr1, "hub_pid": hub1.pid,
                     "spool_dir": str(spool), "mode": "strict"}
    _phase("d0_setup", addr=addr1)
    alice, bob, cara = _phase_d1(out_dir, addr1, summary)
    d2_ran = _phase_d2(out_dir, addr1, alice, bob, cara, summary)
    _phase_d3(out_dir, addr1, spool, summary)
    ctl.close()

    # -- D4: kill/restart/recovery (needs the live alice repl for the probe)
    _phase_d4(out_dir, spool, hub1, alice, bob, cara, summary, d2_ran)

    # -- F1-F4: the FORUM product surface (issue #73) ---------------------
    forum_spool = out_dir / "forum-spool"
    cfg1 = _forum_config(out_dir, "forum1", spool_dir=str(forum_spool))
    forum1, addrf = start_forum(cfg1, out_dir / "forum1.jsonl")
    summary["f0"] = {"forum_addr": addrf, "forum_pid": forum1.pid,
                     "spool_dir": str(forum_spool),
                     "policy": "strict-by-default on registry channels"}
    _phase("f0_forum_setup", addr=addrf)
    fa, fb, fc = _phase_f1(out_dir, addrf, summary)
    _phase_f2(out_dir, addrf, summary)
    _phase_f3(out_dir, forum1, fa, fb, fc, summary)
    _phase_f4(out_dir, summary, forum_spool)

    # -- R: the alpha.8 relay surface (alpha.9; ROADMAP alpha-series 4) --
    _phase_r(out_dir, summary)

    # -- D5: aggregate + cross-checks + summary
    _phase_d5(out_dir, summary, d2_ran)
    summary["total_seconds"] = round(time.monotonic() - t_start, 3)
    summary["evidence_files"] = sorted(
        p.name for p in out_dir.iterdir() if p.is_file())
    (out_dir / "run-summary.json").write_text(
        json.dumps(summary, indent=1), encoding="utf-8")
    _phase("d5_done", total=summary["total_seconds"])

    print(f"evidence written to {out_dir}")
    print()
    print("## Stage-3 dogfood cross-checks (issue #72)")
    print()
    print("| Check | Result |")
    print("|---|---|")
    for c in summary["d5"]["checks"]:
        print(f"| {c['check']} | {'GREEN' if c['ok'] else 'FAIL'}"
              f" — {c['detail']} |")
    lv = summary["d5"]["latency_live_seconds"]
    rv = summary["d5"]["latency_recovery_seconds"]
    print()
    print(f"- live delivery latency: n={lv.get('count')} "
          f"p50={lv.get('p50')}s p95={lv.get('p95')}s max={lv.get('max')}s")
    print(f"- recovery deliveries:   n={rv.get('count')} "
          f"p50={rv.get('p50')}s max={rv.get('max')}s")
    print()
    print("Provenance:", json.dumps(summary["provenance"], indent=1))


if __name__ == "__main__":
    main()
