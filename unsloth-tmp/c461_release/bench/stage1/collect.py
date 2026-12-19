"""Collect Tier-1 Stage-1 session evidence (issue #69; ROADMAP A3).

Runs the canonical Tier-1 session as REAL PROCESSES -- hub process + CLI
processes + chaos proxy -- with ttlog JSONL attached to every process via
``bench/stage1/ttproc.py``, and writes the committed evidence set::

    bench/stage1/evidence/<UTC-date>-<short-sha>/
        hub.jsonl  hub2.jsonl     hub-process ttlog (both generations)
        ev-alice.jsonl ev-bob.jsonl ev-cara.jsonl ev-dave.jsonl
        ev-erin.jsonl              CLI-process ttlog (node.send/recv etc.)
        collector.jsonl            orchestrator ttlog (transport + phases)
        chaos-drops.jsonl          proxy drop log (P5)
        run-summary.json           machine-readable results + provenance

and prints the RESULTS.md-style restart + chaos tables (measured numbers).
The same scenarios are ASSERTED by ``test/test_transport_stage1.py`` (the
CI gate); this script exists to PRODUCE the committed session evidence with
RESULTS.md discipline: provenance = date + commit + machine + Python +
command. Every step also asserts its key invariant -- evidence must be
true, not just recorded; a failed assertion here means no evidence is
written (the run dies loud).

Usage::

    python bench/stage1/collect.py            # -> evidence/<date>-<sha>/
    python bench/stage1/collect.py --out DIR
"""
from __future__ import annotations

import argparse
import atexit
import json
import os
import platform
import queue
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

from proto import ttlog                      # noqa: E402
from proto.framing import decode_frame       # noqa: E402
from proto.framing import frame_v2_prefix    # noqa: E402
from proto.transport import (READY_PREFIX, HubClient,  # noqa: E402
                             parse_hub_addr)

#: chaos proxy + ttproc wrapper + pinned tokenizer (ARCH-9 test scope)
PROXY = _REPO / "bench" / "stage1" / "chaos_proxy.py"
TT = _REPO / "bench" / "stage1" / "ttproc.py"
QWEN4 = _REPO / "registry" / "tokenizers" / "qwen4-tokenizer.json"
#: the qwen4 family channel (registry-pinned)
CH = 1002
CLI_TIMEOUT = 180
PROXY_READY = "chaos proxy listening on "
#: chaos schedule (realized drops come from the proxy's drop log, not a
#: assumed schedule — the seed only makes the realization reproducible)
CHAOS_SEED = 20261215
CHAOS_DROP_P = 0.35
MSG_A = [f"stage1 evidence message alpha-{i} over the hub process"
         for i in range(1, 6)]
MSG_B = [f"stage1 evidence message bravo-{i} back over the hub"
         for i in range(1, 4)]
MSG_C = [f"stage1 chaos message charlie-{i} through the seeded loss"
         for i in range(1, 11)]


def _env():
    """Subprocess env with UTF-8 stdio pinned (Windows consistency)."""
    return {**os.environ, "PYTHONIOENCODING": "utf-8"}


def _git_sha():
    """Short SHA of the measured commit (RESULTS.md provenance discipline)."""
    out = subprocess.run(["git", "-C", str(_REPO), "rev-parse", "--short",
                          "HEAD"], capture_output=True, text=True,
                         encoding="utf-8")
    return out.stdout.strip() or "unknown"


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
    """One phase marker into the collector's own ttlog JSONL."""
    ttlog.log_event("stage1.phase", name=name, **fields)


#: every spawned process, reaped at exit: a loud death mid-run (an evidence
#: assertion failing) otherwise leaks hub/proxy/CLI processes that HOLD the
#: evidence file handles on Windows ("Device or resource busy" then blocks
#: cleanup of the failed run's partial evidence).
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


def run_cli(log, hub_addr, commands, timeout=CLI_TIMEOUT):
    """Run ONE real CLI process in run mode; return (proc, envelopes)."""
    proc = subprocess.run(
        [sys.executable, str(TT), str(log), "proto.cli", "--hub", hub_addr,
         "run", *commands],
        capture_output=True, text=True, encoding="utf-8", cwd=str(_REPO),
        timeout=timeout, env=_env())
    lines = [json.loads(ln) for ln in proc.stdout.splitlines() if ln.strip()]
    return proc, lines


class Repl:
    """One real CLI process in repl mode (piped stdin/stdout, JSONL)."""

    def __init__(self, log, hub_addr):
        """Spawn the CLI (ttlog wrapper) against hub_addr; reader thread."""
        self.proc = subprocess.Popen(
            [sys.executable, str(TT), str(log), "proto.cli",
             "--hub", hub_addr],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, encoding="utf-8",
            cwd=str(_REPO), env=_env())
        self._lines = queue.Queue()
        threading.Thread(target=self._pump, daemon=True).start()
        _CHILDREN.append(self)

    def _pump(self):
        """Reader thread: stdout lines -> queue (None sentinel at EOF)."""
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

    def finish(self, timeout=CLI_TIMEOUT):
        """Send exit, wait for the process; return (rc, stderr)."""
        self.command("exit")
        rc = self.proc.wait(timeout=timeout)
        return rc, self.proc.stderr.read()

    def stop(self):
        """Hard-stop the process (the stuck-session cleanup after a kill)."""
        if self.proc.poll() is None:
            self.proc.kill()
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            pass


def start_proxy(hub_addr, seed, drop_deliver_p, log):
    """Start the chaos proxy process; return (proc, addr)."""
    args = [sys.executable, str(PROXY), "--hub", hub_addr,
            "--seed", str(seed), "--drop-deliver-p", str(drop_deliver_p),
            "--log", str(log)]
    proc = subprocess.Popen(args, cwd=str(_REPO), stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True,
                            encoding="utf-8", env=_env())
    line = proc.stdout.readline()
    if not line.startswith(PROXY_READY):
        err = proc.stderr.read()
        proc.kill()
        raise RuntimeError(f"proxy did not start: {line!r} / {err[:400]}")
    _CHILDREN.append(proc)
    return proc, line.strip().split()[-1]


def main():
    """Run the canonical Tier-1 session; write the evidence set + tables."""
    ap = argparse.ArgumentParser(description="Stage-1 Tier-1 evidence run")
    ap.add_argument("--out", default=None,
                    help="evidence dir (default bench/stage1/evidence/"
                         "<UTC-date>-<short-sha>)")
    args = ap.parse_args()
    if args.out is None:
        day = datetime.now(timezone.utc).strftime("%Y%m%d")
        args.out = str(_REPO / "bench" / "stage1" / "evidence"
                       / f"{day}-{_git_sha()}")
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    spool = out_dir / "spool"
    ttlog.configure("DEBUG", str(out_dir / "collector.jsonl"))
    summary = {
        "provenance": {
            "date_utc": datetime.now(timezone.utc).isoformat(
                timespec="seconds"),
            "commit_measured": _git_sha(),
            "machine": platform.platform(),
            "python": sys.version.split()[0],
            "command": "python bench/stage1/collect.py",
            "topology": ("one host: hub processes + CLI processes + chaos "
                         "proxy, all real subprocesses on loopback TCP"),
        },
        "p1": {}, "p2": {}, "p3": {}, "p4": {}, "p5": {},
        "findings": [
            "F-257-1: no product path could make the CLI sign on a strict "
            "channel (Node's send view was never synced); join-time "
            "channel-mode sync added in proto/node.py.",
            "F-257-2: HubClient kept the 10s connect timeout on the "
            "lifetime socket -- an idle reader thread died at 10s and "
            "healthy sessions reported 'connection closed'; the socket now "
            "goes blocking after the connect attempt (proto/transport.py).",
        ],
    }

    t_start = time.monotonic()
    hub1, addr1 = start_hub(spool, out_dir / "hub.jsonl")
    h1, p1 = parse_hub_addr(addr1)
    ctl = HubClient.connect(h1, p1)
    ctl.set_channel_mode(CH, "strict")
    assert ctl.channel_mode(CH) == "strict"
    summary["p1"] = {"hub_addr": addr1, "mode": "strict",
                     "seconds": round(time.monotonic() - t_start, 3)}
    _phase("p1_strict", addr=addr1)

    # -- P2: acceptance-1 evidence — two REAL CLI processes, signed exchange
    alice_cfg = _node_config(out_dir, "ev-alice")
    bob_cfg = _node_config(out_dir, "ev-bob")
    alice = Repl(out_dir / "alice.jsonl", addr1)
    bob = Repl(out_dir / "bob.jsonl", addr1)
    t2 = time.monotonic()
    alice.command(f"join {alice_cfg}")
    je = alice.expect("join")
    assert je["ok"] and je["result"]["channel"] == CH, je
    summary["p2"] = {"alice_node": "ev-alice", "bob_node": "ev-bob",
                     "alice_pubkey": je["result"]["public_key"]}
    bob.command(f"join {bob_cfg}")
    je2 = bob.expect("join")
    assert je2["ok"], je2

    sent_a = []
    for i, msg in enumerate(MSG_A, 1):
        alice.command(f"send {msg}")
        env = alice.expect("send")
        assert env["ok"], env
        ids = _tok(msg)
        size = _v02_len("ev-alice", i, ids)
        assert env["result"]["seq"] == i, env
        assert env["result"]["frame_bytes"] == size, env
        sent_a.append((i, ids, size, msg))
    bob.command("recv 5 60")
    env = bob.expect("recv")
    assert env["ok"], env
    msgs = env["result"]["messages"]
    assert len(msgs) == 5, msgs
    for m, (seq, ids, size, msg) in zip(msgs, sent_a):
        assert m["sender"] == "ev-alice" and m["seq"] == seq, m
        assert m["text"] == msg and m["tokens"] == ids, m
        assert m["frame_bytes"] == size, m
    summary["p2"]["alice_to_bob"] = {"count": 5, "zero_loss": True,
                                     "wire_sizes": [s for _, _, s, _ in sent_a]}

    sent_b = []
    for i, msg in enumerate(MSG_B, 1):
        bob.command(f"send {msg}")
        env = bob.expect("send")
        assert env["ok"], env
        ids = _tok(msg)
        size = _v02_len("ev-bob", i, ids)
        assert env["result"]["seq"] == i, env
        assert env["result"]["frame_bytes"] == size, env
        sent_b.append((i, ids, size, msg))
    alice.command("recv 3 60")
    env = alice.expect("recv")
    assert env["ok"], env
    msgs = env["result"]["messages"]
    assert len(msgs) == 3, msgs
    for m, (seq, ids, size, msg) in zip(msgs, sent_b):
        assert m["sender"] == "ev-bob" and m["seq"] == seq, m
        assert m["text"] == msg and m["tokens"] == ids, m
        assert m["frame_bytes"] == size, m
    summary["p2"]["bob_to_alice"] = {"count": 3, "zero_loss": True}
    summary["p2"]["seconds"] = round(time.monotonic() - t2, 3)
    _phase("p2_signed_exchange", frames=8)

    # -- P3: MID-SESSION kill — the CLI sessions are alive across it
    kill_hub(hub1)
    alice.command("send post-kill probe")
    env = alice.expect("send")
    assert not env["ok"] and "TransportError" in env["error"], env
    summary["p3"] = {"kill": "hard kill of hub#1 mid-session",
                     "probe_after_kill": env["error"],
                     "reconnect": ("the CLI cannot reconnect (B3-(a): one "
                                   "join per connection, no auto-reconnect); "
                                   "post-restart sessions are fresh CLI "
                                   "processes — the A1 rejoin path")}
    alice.stop()
    bob.stop()
    _phase("p3_mid_session_kill")

    # -- P4: hub#2 over the SAME spool; strict re-armed; fresh-CLI drain
    t4 = time.monotonic()
    hub2, addr2 = start_hub(spool, out_dir / "hub2.jsonl")
    assert hub2.pid != hub1.pid
    h2, p2 = parse_hub_addr(addr2)
    ctl2 = HubClient.connect(h2, p2)
    st = ctl2.call("status")
    assert st["modes"] == {}          # mode state is in hub memory (observed)
    ctl2.set_channel_mode(CH, "strict")
    cara_cfg = _node_config(out_dir, "ev-cara")
    proc_c, lines_c = run_cli(
        out_dir / "cara.jsonl", addr2,
        [f"join {cara_cfg}", "recv 5 60", "exit"])
    assert proc_c.returncode == 0, lines_c
    recv_c = [e for e in lines_c if e.get("cmd") == "recv"][0]
    assert recv_c["ok"], recv_c
    msgs = recv_c["result"]["messages"]
    assert len(msgs) == 5, msgs
    for m, (seq, ids, size, msg) in zip(msgs, sent_a):
        assert m["sender"] == "ev-alice" and m["seq"] == seq, m
        assert m["text"] == msg and m["tokens"] == ids, m
        assert m["frame_bytes"] == size, m
    summary["p4"] = {"hub2_pid": hub2.pid, "hub2_addr": addr2,
                     "drained": 5, "duplicates": 0, "byte_exact": True,
                     "join_plus_drain_seconds": round(time.monotonic() - t4, 3)}
    _phase("p4_restart_drain", drained=5)

    # -- P5: chaos — deliver-loss injection (real CLI through a real proxy).
    # ISOLATED session: a fresh hub process on a FRESH spool, mirroring the
    # CI test. hub#2's spool still carries the P2/P4 history, and a fresh
    # receiver drains it into the live stream (a multi-sender seq mix that
    # breaks the single-sender accounting below), so the chaos phase gets
    # an empty spool of its own.
    hub3, addr3 = start_hub(out_dir / "spool-chaos", out_dir / "hub3.jsonl")
    proxy, paddr = start_proxy(addr3, CHAOS_SEED, CHAOS_DROP_P,
                               out_dir / "chaos-drops.jsonl")
    dave = Repl(out_dir / "dave.jsonl", paddr)
    erin = Repl(out_dir / "erin.jsonl", paddr)
    t5 = time.monotonic()
    dave.command(f"join {_node_config(out_dir, 'ev-dave')}")
    je = dave.expect("join")
    assert je["ok"], je
    erin.command(f"join {_node_config(out_dir, 'ev-erin')}")
    je2 = erin.expect("join")
    assert je2["ok"], je2

    for i, msg in enumerate(MSG_C, 1):
        dave.command(f"send {msg}")
        env = dave.expect("send")
        assert env["ok"], env
        assert env["result"]["seq"] == i, env

    erin.command("recv 10 60")
    env = erin.expect("recv")
    assert env["ok"], env
    got = env["result"]["messages"]
    assert all(m["sender"] == "ev-dave" for m in got), got
    got_seqs = [m["seq"] for m in got]
    assert got_seqs == sorted(got_seqs), "FIFO broken under chaos"
    drops = [json.loads(ln) for ln in
             (out_dir / "chaos-drops.jsonl").read_text(
                 encoding="utf-8").splitlines() if ln.strip()]
    dropped_seqs = sorted(decode_frame(bytes.fromhex(e["frame_hex"])).seq
                          for e in drops if e["kind"] == "deliver")
    missing = [s for s in range(1, 11) if s not in got_seqs]
    assert missing == dropped_seqs, (missing, dropped_seqs)
    assert len(got) + len(dropped_seqs) == 10

    summary["p5"] = {"seed": CHAOS_SEED, "drop_deliver_p": CHAOS_DROP_P,
                     "session": "isolated: fresh hub#3 process on a fresh "
                                "spool (mirrors the CI test)",
                     "published": 10, "received": len(got),
                     "dropped": len(dropped_seqs),
                     "dropped_seqs": dropped_seqs,
                     "received_seqs": got_seqs,
                     "fifo_among_arrivals": True,
                     "accounting": "received + dropped == published",
                     "seconds": round(time.monotonic() - t5, 3)}
    dave.stop()
    erin.stop()
    stop_hub(proxy)
    stop_hub(hub3)
    _phase("p5_chaos", received=len(got), dropped=len(dropped_seqs))

    # -- P6: tables + machine-readable summary ---------------------------
    ctl.close()
    ctl2.close()
    stop_hub(hub2)
    p2, p4 = summary["p2"], summary["p4"]
    summary["restart_table"] = [
        ["Live signed exchange (alice->bob / bob->alice)",
         f"{p2['alice_to_bob']['count']}/5 + "
         f"{p2['bob_to_alice']['count']}/3 byte-exact, zero loss"],
        ["Hub kill mid-session -> sender probe",
         "TransportError envelope (loud; recorded in run-summary p3)"],
        ["Hub restart (independent process, same spool dir)",
         f"pid {hub1.pid} -> {hub2.pid}, new port"],
        ["Delivered after restart + fresh-CLI join (FIFO drain)",
         f"{p4['drained']}/5 byte-exact (cara, never subscribed on hub#1)"],
        ["Duplicates after rejoin", "0"],
        ["Join + drain time after restart",
         f"{p4['join_plus_drain_seconds']} s "
         "(incl. CLI start + tokenizer load + registry pin check)"],
        ["Spool files", "channel_1002.log + channel_1002.cursors.json"],
    ]
    summary["chaos_table"] = [
        ["Seeded deliver-loss injection (real proxy process)",
         f"{summary['p5']['dropped']} of {summary['p5']['published']} "
         "deliver lines dropped"],
        ["Accounting: received + dropped == published",
         f"{summary['p5']['received']} + {summary['p5']['dropped']} == "
         f"{summary['p5']['published']}"],
        ["FIFO order among arrivals", "exact (ascending seq)"],
        ["Gaps detectable via seq", "yes — gaps == the realized drop log"],
        ["Duplicates", "0"],
    ]
    summary["total_seconds"] = round(time.monotonic() - t_start, 3)
    summary["evidence_files"] = sorted(
        p.name for p in out_dir.iterdir() if p.is_file())
    (out_dir / "run-summary.json").write_text(
        json.dumps(summary, indent=1), encoding="utf-8")
    _phase("p6_done", total=summary["total_seconds"])
    print(f"evidence written to {out_dir}")
    print()
    print("## Restart resilience — Tier-1 process-level (issue #69)")
    print()
    print("| Check | Result |")
    print("|---|---|")
    for row in summary["restart_table"]:
        print(f"| {row[0]} | {row[1]} |")
    print()
    print("## Chaos loss-injection — Tier-1 (seeded, real proxy process)")
    print()
    print("| Check | Result |")
    print("|---|---|")
    for row in summary["chaos_table"]:
        print(f"| {row[0]} | {row[1]} |")
    print()
    print("Provenance:", json.dumps(summary["provenance"], indent=1))


if __name__ == "__main__":
    main()
