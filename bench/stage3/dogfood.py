"""Extended dogfooding runs + Stage-3 telemetry collection (issue #72).

ROADMAP v3 Stage 3 source (a)+(b): REAL multi-process workflows on the
Stage-0/1 infrastructure (independent localhost hub processes + real CLI
processes + the MCP server surface), qwen4 test scope per ARCH-9, with
ttlog JSONL attached to every process via ``bench/stage1/ttproc.py`` and
the statistics aggregated by ``bench/stage3/aggregate.py`` WITH provenance
(RESULTS.md discipline: command + commit SHA + machine + Python).

Phases (one run, six phases — the same evidence discipline as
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
  D5  aggregation — ``aggregate.py`` over the evidence directory; the
      run-summary cross-checks the EXPECTED telemetry census (every
      number below is asserted, not recorded) and splits delivery latency
      into the live window (D1-D2 sends) vs recovery deliveries (D4
      backlog drains); writes run-summary.json + stats.json and prints
      the RESULTS.md-style tables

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

from proto import ttlog                                   # noqa: E402
from proto.framing import (VERSION, VERSION_V2, Frame,   # noqa: E402
                           decode_frame, frame_v2_prefix)
from proto.hub import StrictChannelError                # noqa: E402
from proto.transport import (READY_PREFIX, HubClient,    # noqa: E402
                             parse_hub_addr)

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

D1_SENDS = 13                     # 6 + 4 + 3
D2_SENDS = 4 if MSG_MCP else 0
D4_LIVE = 4                       # erin 2 + frank 2
BACKLOG = D1_SENDS + D2_SENDS     # spooled on hub#1, drained after restart


def _env():
    """Subprocess env with UTF-8 stdio pinned (Windows consistency)."""
    return {**os.environ, "PYTHONIOENCODING": "utf-8"}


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
            if isinstance(obj, Repl):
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


def _check(msgs, expected, node_label):
    """Assert a drain matches the expected bursts byte-exact."""
    # tokens + wire sizes re-derived from the qwen4 family
    assert len(msgs) == len(expected), (node_label, len(msgs), expected)
    for m, (sender, seq, text) in zip(msgs, expected):
        assert m["sender"] == sender, (node_label, m)
        assert m["seq"] == seq, (node_label, m)
        assert m["text"] == text, (node_label, m)
        ids = _tok(text)
        assert m["tokens"] == ids, (node_label, m)
        assert m["frame_bytes"] == _v02_len(sender, seq, ids), (node_label, m)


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
RECOVERY_RECEIVERS = {"df-erin", "df-frank", "df-mcp"}
RECOVERY_SENDERS = {"df-alice", "df-bob", "df-cara", "df-mcp"}


def _plan(d2_ran):
    """Return the expected telemetry census for a run (every D5 number).

    Derived from the phase structure, not measured — D5 asserts the
    aggregation reproduces it exactly, so the evidence is true by
    construction or the run dies loud.
    """
    d2 = D2_SENDS if d2_ran else 0
    backlog = D1_SENDS + d2
    deliveries = D1_SENDS * 2 + d2 * 3 + D4_LIVE
    # df-mcp joins hub#1 AFTER the D1 bursts, so its rejoin drains the
    # D1 backlog (A1 path) into its inbox — received via the MCP receive
    # tool in D2 (a third spool.drain event, and recovery latency pairs).
    drain_mcp = D1_SENDS if d2_ran else 0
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
    from cryptography.hazmat.primitives.asymmetric.ed25519 import (
        Ed25519PrivateKey)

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
    check("node_send == plan",
          m["node_send"]["count"] == plan["node_send"],
          f"{m['node_send']['count']} == {plan['node_send']}")
    check("hub_publish == plan",
          m["hub_publish"]["count"] == plan["node_send"],
          f"{m['hub_publish']['count']} == {plan['node_send']}")
    check("deliveries_total == plan",
          m["hub_publish"]["deliveries_total"] == plan["deliveries"],
          f"{m['hub_publish']['deliveries_total']} == {plan['deliveries']}")
    check("node_recv == plan",
          m["node_recv"]["count"] == plan["node_recv"],
          f"{m['node_recv']['count']} == {plan['node_recv']}")
    check("spool appends == plan", sp["appends"] == plan["spool_appends"],
          f"{sp['appends']} == {plan['spool_appends']}")
    check("depth high-water == plan",
          sp["depth_high_water"] == {"1002": plan["spool_appends"]},
          sp["depth_high_water"])
    check("drains == plan",
          (sp["drains"], sp["drain_frames"])
          == (plan["drains"], plan["drain_frames"]),
          f"{sp['drains']}/{sp['drain_frames']} == "
          f"{plan['drains']}/{plan['drain_frames']}")
    check("rejection reasons exact",
          rj["by_reason"] == {"bad_signature": 1, "replay": 1,
                              "unsigned": 1, "unregistered": 1},
          rj["by_reason"])
    check("recv timeouts == plan",
          rj.get("node.recv_timeout", 0) == plan["recv_timeouts"],
          f"{rj.get('node.recv_timeout', 0)} == {plan['recv_timeouts']}")
    check("hub generations == 2", ses.get("hub_generations") == 2,
          ses.get("hub_generations"))
    exp_nodes = {"df-alice", "df-bob", "df-cara", "df-erin", "df-frank"}
    if d2_ran:
        exp_nodes.add("df-mcp")
    check("node set exact", set(ses["nodes"]) == exp_nodes,
          sorted(ses["nodes"]))
    check("latency accounting exact",
          dl["paired"] == plan["live_pairs"] + plan["recovery_pairs"]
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
    check("live pairs == deliveries", len(live) == plan["live_pairs"],
          f"{len(live)} == {plan['live_pairs']}")
    check("recovery pairs == drain_frames",
          len(recovery) == plan["recovery_pairs"],
          f"{len(recovery)} == {plan['recovery_pairs']}")
    live_lats = sorted(p["latency_s"] for p in live)
    rec_lats = sorted(p["latency_s"] for p in recovery)
    check("live deliveries fast (p95 < 30 s)",
          bool(live_lats) and agg._percentile(live_lats, 95) < 30,
          f"p95={agg._percentile(live_lats, 95)}")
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
            "issue": "#72 — ROADMAP v3 Stage 3 agent-executable layer",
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
