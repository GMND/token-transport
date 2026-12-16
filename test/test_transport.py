"""Localhost hub-process transport acceptance tests (issue #68, ROADMAP B3-(a)).

The acceptance bar, verbatim: TWO REAL CLI PROCESSES exchange tokens through
an INDEPENDENT hub process over localhost, behavior-tested. Every test here
drives real subprocesses — `python -m proto.transport` for the hub, real
`python -m proto.cli --hub HOST:PORT` processes for the clients — over real
loopback TCP. No mocks, no stubs.

What is pinned:
  * the exchange itself (live push AND spool-drain paths, both directions),
  * frame bytes UNCHANGED end-to-end (the send result's frame_bytes equals
    the canonical wire encoding length; a signed v0.2 frame arrives
    byte-identical),
  * security unchanged — strict-channel enforcement (§8.2 check set, §9.3
    seq) and the §9.4 attestation record execute HUB-SIDE in the hub
    process, and the hub's exception types/reasons survive the wire,
  * store-and-forward reused as-is: a frame published while the receiver
    was offline survives a full hub-process restart and drains on join,
  * the CLI surface: --hub parsing, exit-code map (unreachable hub -> 3,
    bad address -> 1).

Test scope is qwen4 (ARCH-9: active test work uses the qwen4 family only).
"""
from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
)

from proto.cli import EXIT_PROTOCOL, EXIT_USAGE, build_parser
from proto.framing import (VERSION_V2, Frame, decode_frame, encode_frame,
                           encode_frame_v2, frame_v2_prefix)
from proto.hub import StrictChannelError
from proto.transport import (READY_PREFIX, HubClient, TransportError,
                             frame_to_wire_hex, parse_hub_addr,
                             wire_hex_to_frame)

REPO = Path(__file__).resolve().parents[1]
QWEN4 = REPO / "registry" / "tokenizers" / "qwen4-tokenizer.json"
MSG_ALICE = "hello from alice over the hub"
MSG_BOB = "hello from bob over the hub"
MSG_RESTART = "persisted across the hub restart"
CLI_TIMEOUT = 180  # generous: a CLI join loads the 13 MB qwen4 tokenizer


# -- process helpers (real subprocesses, nothing stubbed) ----------------------

def start_hub(spool_dir=None, env_over=None):
    """Start a real hub process; return (proc, "HOST:PORT") after ready."""
    args = [sys.executable, "-m", "proto.transport", "--port", "0"]
    if spool_dir is not None:
        args += ["--spool-dir", str(spool_dir)]
    proc = subprocess.Popen(
        args, cwd=str(REPO), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8",
        env={**os.environ, "PYTHONIOENCODING": "utf-8", **(env_over or {})},
    )
    line = proc.stdout.readline()
    if not line.startswith(READY_PREFIX):
        err = proc.stderr.read()
        proc.kill()
        raise RuntimeError(f"hub did not start: {line!r} / {err[:400]}")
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


def node_config(tmp_path, node_id):
    """Write a qwen4 node config; return its path as a POSIX-style string.

    The CLI parses commands with shlex, where a backslash is an escape —
    Windows paths must go over the wire forward-slashed (documented CLI
    contract, not a transport quirk).
    """
    cfg = {"node_id": node_id, "family": "qwen4", "tokenizer": str(QWEN4)}
    path = Path(tmp_path) / f"{node_id}.json"
    path.write_text(json.dumps(cfg), encoding="utf-8")
    return str(path).replace("\\", "/")


def run_cli_remote(hub_addr, commands, timeout=CLI_TIMEOUT, env_over=None):
    """Run ONE real CLI process in run mode; return (proc, envelopes)."""
    proc = subprocess.run(
        [sys.executable, "-m", "proto.cli", "--hub", hub_addr, "run",
         *commands],
        capture_output=True, text=True, encoding="utf-8", cwd=str(REPO),
        timeout=timeout,
        env={**os.environ, "PYTHONIOENCODING": "utf-8", **(env_over or {})},
    )
    lines = [json.loads(ln) for ln in proc.stdout.splitlines() if ln.strip()]
    return proc, lines


def envelope_for(lines, cmd):
    """Return the first envelope for cmd; fail the test if absent."""
    for obj in lines:
        if obj.get("cmd") == cmd:
            return obj
    raise AssertionError(f"no {cmd!r} envelope in {lines}")


class CliRepl:
    """One real CLI process in repl mode (piped stdin/stdout, JSONL)."""

    def __init__(self, hub_addr, env_over=None):
        """Spawn the CLI against hub_addr; start the stdout reader thread."""
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "proto.cli", "--hub", hub_addr],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, encoding="utf-8",
            cwd=str(REPO),
            env={**os.environ, "PYTHONIOENCODING": "utf-8",
                 **(env_over or {})},
        )
        self._lines = queue.Queue()
        self._reader = threading.Thread(target=self._pump_stdout, daemon=True)
        self._reader.start()

    def _pump_stdout(self):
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
                    f"CLI process exited (rc={self.proc.poll()}) before "
                    f"{cmd!r} responded")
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


@pytest.fixture(scope="session")
def qwen4():
    """Load the pinned qwen4 tokenizer once for expected-token asserts."""
    from tokenizers import Tokenizer
    return Tokenizer.from_file(str(QWEN4))


class TestCliExchange:
    """The acceptance test: two REAL CLI processes through an INDEPENDENT hub."""

    def test_two_real_cli_processes_exchange_tokens(self, qwen4, tmp_path):
        """Alice and bob are separate CLI processes; the hub is a third."""
        hub_proc, addr = start_hub(spool_dir=tmp_path / "spool")
        alice_cfg = node_config(tmp_path, "cli-alice")
        bob_cfg = node_config(tmp_path, "cli-bob")
        cara_cfg = node_config(tmp_path, "cli-cara")
        bob = CliRepl(addr)
        alice = CliRepl(addr)
        try:
            # both clients join the hub PROCESS and stay up (repl mode)
            for cli, cfg, node_id in ((bob, bob_cfg, "cli-bob"),
                                      (alice, alice_cfg, "cli-alice")):
                cli.command(f"join {cfg}")
                j = cli.expect("join")
                assert j["ok"], j
                assert j["result"]["node_id"] == node_id
                assert j["result"]["channel"] == 1002

            # alice sends; bob receives it LIVE through the hub process
            alice.command(f"send {MSG_ALICE}")
            send_a = alice.expect("send")
            assert send_a["ok"], send_a
            ids_a = qwen4.encode(MSG_ALICE).ids
            wire_a = encode_frame(1002, "cli-alice", 1, ids_a)
            # frame bytes UNCHANGED: the send result IS the canonical wire
            assert send_a["result"]["frame_bytes"] == len(wire_a)
            assert send_a["result"]["seq"] == 1
            assert send_a["result"]["channel"] == 1002

            bob.command("recv 1 30")
            r = bob.expect("recv")
            assert r["ok"], r
            msg = r["result"]["messages"][0]
            assert msg["sender"] == "cli-alice"
            assert msg["seq"] == 1
            assert msg["channel"] == 1002
            assert msg["tokens"] == ids_a
            assert msg["text"] == MSG_ALICE       # bit-exact, no loss
            assert msg["frame_bytes"] == len(wire_a)

            # the exchange runs BOTH ways, live, over the same hub process
            bob.command(f"send {MSG_BOB}")
            send_b = bob.expect("send")
            assert send_b["ok"], send_b
            assert send_b["result"]["seq"] == 1
            ids_b = qwen4.encode(MSG_BOB).ids
            wire_b = encode_frame(1002, "cli-bob", 1, ids_b)
            assert send_b["result"]["frame_bytes"] == len(wire_b)

            alice.command("recv 1 30")
            r2 = alice.expect("recv")
            assert r2["ok"], r2
            msg2 = r2["result"]["messages"][0]
            assert msg2["sender"] == "cli-bob"
            assert msg2["seq"] == 1
            assert msg2["tokens"] == ids_b
            assert msg2["text"] == MSG_BOB
            assert msg2["frame_bytes"] == len(wire_b)

            # spool reused as-is: a FRESH node (never subscribed while the
            # messages were published) drains both frames on join
            proc_c, lines_c = run_cli_remote(
                addr, [f"join {cara_cfg}", "recv 2 30", "exit"])
            assert proc_c.returncode == 0, (lines_c, proc_c.stderr)
            recv_c = envelope_for(lines_c, "recv")
            assert recv_c["ok"], recv_c
            got = {m["sender"]: m for m in recv_c["result"]["messages"]}
            assert set(got) == {"cli-alice", "cli-bob"}
            assert got["cli-alice"]["text"] == MSG_ALICE
            assert got["cli-alice"]["tokens"] == ids_a
            assert got["cli-bob"]["text"] == MSG_BOB
            assert got["cli-bob"]["tokens"] == ids_b

            for cli in (bob, alice):
                rc, err = cli.finish()
                assert rc == 0, err
        finally:
            for cli in (bob, alice):
                if cli.proc.poll() is None:
                    cli.proc.kill()
                    cli.proc.wait(timeout=10)
            stop_hub(hub_proc)

    def test_frames_survive_a_full_hub_restart_via_spool(self, qwen4,
                                                         tmp_path):
        """Spool reused as-is: offline frame drains after the hub RESTARTS."""
        spool = tmp_path / "spool"
        alice_cfg = node_config(tmp_path, "cli-alice")
        bob_cfg = node_config(tmp_path, "cli-bob")

        hub1, addr1 = start_hub(spool_dir=spool)
        try:
            proc1, lines1 = run_cli_remote(
                addr1, [f"join {alice_cfg}", f"send {MSG_RESTART}", "exit"])
            assert proc1.returncode == 0, (lines1, proc1.stderr)
            assert envelope_for(lines1, "send")["ok"]
        finally:
            stop_hub(hub1)
        # bob never joined hub #1 — the frame exists only in the spool now
        hub2, addr2 = start_hub(spool_dir=spool)
        try:
            assert hub2.pid != hub1.pid      # an independent process, really
            assert addr2 != addr1
            proc2, lines2 = run_cli_remote(
                addr2, [f"join {bob_cfg}", "recv 1 30", "exit"])
            assert proc2.returncode == 0, (lines2, proc2.stderr)
            recv = envelope_for(lines2, "recv")
            assert recv["ok"], recv
            msg = recv["result"]["messages"][0]
            ids = qwen4.encode(MSG_RESTART).ids
            assert msg["sender"] == "cli-alice"
            assert msg["tokens"] == ids
            assert msg["text"] == MSG_RESTART
            assert msg["frame_bytes"] == len(
                encode_frame(1002, "cli-alice", 1, ids))
        finally:
            stop_hub(hub2)


class TestNodeCensusOverTheWire:
    """Active-node census over the hub transport (instruction 7784316117 §2).

    Real hub process + real CLI processes: the node reports its version and
    build at join time (item 11), an old node that reports nothing stays
    joinable and lands as ``unknown`` (item 12), and the census rides the
    hub ``status`` snapshot (item 10).
    """

    VERSION = "0.3.0a4-census"
    BUILD = "c318test"

    def test_cli_node_reports_version_and_build_in_the_census(
            self, qwen4, tmp_path):
        """A reporting node appears in the hub census with its report."""
        alice_cfg = node_config(tmp_path, "census-alice")
        env = {"OTTP_NODE_VERSION": self.VERSION, "OTTP_NODE_BUILD": self.BUILD}
        hub_proc, addr = start_hub(spool_dir=tmp_path / "spool")
        cli = CliRepl(addr, env_over=env)
        try:
            cli.command(f"join {alice_cfg}")
            assert cli.expect("join")["ok"]
            with HubClient.connect(*parse_hub_addr(addr)) as client:
                rec = client.census()[1002]
                assert rec["count"] == 1
                node = rec["nodes"][0]
                assert node["node_id"] == "census-alice"
                assert node["version"] == self.VERSION
                assert node["build"] == self.BUILD
        finally:
            cli.command("exit")
            try:
                cli.proc.wait(timeout=CLI_TIMEOUT)
            except Exception:
                cli.proc.kill()
            stop_hub(hub_proc)

    def test_old_cli_node_stays_joinable_and_reports_unknown(
            self, qwen4, tmp_path):
        """Item 12: a node with no report still joins; census says unknown."""
        bob_cfg = node_config(tmp_path, "census-bob")
        hub_proc, addr = start_hub(spool_dir=tmp_path / "spool")
        # "none" = the item-12 switch: this node reports neither field
        env = {"OTTP_NODE_VERSION": "none", "OTTP_NODE_BUILD": ""}
        cli = CliRepl(addr, env_over=env)
        try:
            cli.command(f"join {bob_cfg}")
            assert cli.expect("join")["ok"]
            with HubClient.connect(*parse_hub_addr(addr)) as client:
                rec = client.census()[1002]
                assert rec["count"] == 1
                node = rec["nodes"][0]
                assert node["node_id"] == "census-bob"
                assert node["version"] == "unknown"
                assert node["build"] == "unknown"
        finally:
            cli.command("exit")
            try:
                cli.proc.wait(timeout=CLI_TIMEOUT)
            except Exception:
                cli.proc.kill()
            stop_hub(hub_proc)

    def test_census_drops_a_node_that_disconnects(self, qwen4, tmp_path):
        """A CLI process that exits leaves the census (live-only set)."""
        alice_cfg = node_config(tmp_path, "census-gone")
        hub_proc, addr = start_hub(spool_dir=tmp_path / "spool")
        try:
            cli = CliRepl(addr)
            cli.command(f"join {alice_cfg}")
            assert cli.expect("join")["ok"]
            with HubClient.connect(*parse_hub_addr(addr)) as client:
                assert client.census()[1002]["count"] == 1
            cli.command("exit")
            cli.proc.wait(timeout=CLI_TIMEOUT)
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                with HubClient.connect(*parse_hub_addr(addr)) as client:
                    if client.census().get(1002, {"count": 0})["count"] == 0:
                        break
                time.sleep(0.2)
            with HubClient.connect(*parse_hub_addr(addr)) as client:
                assert client.census().get(1002, {"count": 0})["count"] == 0
        finally:
            stop_hub(hub_proc)


class TestSecurityUnchanged:
    """Auth/security execute hub-side; the exception contract survives wire."""

    def test_strict_enforcement_and_attestation_run_in_the_hub_process(
            self, tmp_path):
        """§8.2/§9.3/§9.4 all enforce in the hub process over the transport."""
        hub_proc, addr = start_hub(spool_dir=tmp_path / "spool")
        try:
            host, port = parse_hub_addr(addr)
            ka = Ed25519PrivateKey.generate()
            kb = Ed25519PrivateKey.generate()
            vocab = "ab" * 32
            a = HubClient.connect(host, port)
            b = HubClient.connect(host, port)
            try:
                qa = a.join("ta-node", 1002,
                            ka.public_key().public_bytes_raw().hex(), vocab)
                qb = b.join("ta-peer", 1002,
                            kb.public_key().public_bytes_raw().hex())
                assert qa is not None and qb is not None

                # §9.4: the attestation record lives in the HUB process and
                # is queryable over the transport (the join carried vocab)
                assert a.attest(1002, "ta-node") == (
                    ka.public_key().public_bytes_raw().hex(), vocab)
                assert a.call("status")["spool"] is True
                assert set(a.channels()[1002]) == {"ta-node", "ta-peer"}

                # strict mode is set hub-side and enforced for everyone
                a.set_channel_mode(1002, "strict")
                assert a.channel_mode(1002) == "strict"

                # a valid signed v0.2 manifest round-trips BYTE-EXACT
                tokens = [5, 6, 7]
                sig = ka.sign(frame_v2_prefix(1002, "ta-node", 1, tokens))
                wire = encode_frame_v2(1002, "ta-node", 1, tokens, sig)
                frame = decode_frame(wire)
                assert a.publish(frame) == 1
                got = qb.get(timeout=10)
                assert frame_to_wire_hex(got) == wire.hex()
                assert got.version == VERSION_V2 and got.signature == sig

                # unsigned 0x01 downgrade on strict -> reason over the wire
                with pytest.raises(StrictChannelError) as ei:
                    a.publish(Frame(channel=1002, sender="ta-node", seq=2,
                                    tokens=[9]))
                assert ei.value.reason == "unsigned"

                # valid v0.2 from an UNREGISTERED sender -> unregistered
                ks = Ed25519PrivateKey.generate()
                sig_s = ks.sign(frame_v2_prefix(1002, "ta-stranger", 1, [1]))
                with pytest.raises(StrictChannelError) as ei2:
                    a.publish(decode_frame(
                        encode_frame_v2(1002, "ta-stranger", 1, [1], sig_s)))
                assert ei2.value.reason == "unregistered"

                # replay of the accepted seq -> replay (§9.3)
                with pytest.raises(StrictChannelError) as ei3:
                    a.publish(frame)
                assert ei3.value.reason == "replay"

                # rejections recorded hub-side AND mirrored client-side;
                # none of them was delivered or spooled
                st = a.call("status")
                assert len(st["rejected"]) == 3
                assert len(a.rejected) == 3
                assert qb.empty()
            finally:
                a.close()
                b.close()
        finally:
            stop_hub(hub_proc)

    def test_call_after_close_raises_transport_error(self, tmp_path):
        """A closed client connection fails loudly, never silently."""
        hub_proc, addr = start_hub()
        try:
            host, port = parse_hub_addr(addr)
            c = HubClient.connect(host, port)
            c.close()
            with pytest.raises(TransportError):
                c.call("status")
        finally:
            stop_hub(hub_proc)


class TestFrameHex:
    """The carrier contract: hex of the canonical wire encoding, both versions."""

    def test_frame_wire_hex_roundtrip_both_versions(self):
        """v0.1 stays legacy-exact; v0.2 keeps version AND signature."""
        wire1 = encode_frame(1001, "a", 7, [1, 2, 3])
        f1 = decode_frame(wire1)
        h1 = frame_to_wire_hex(f1)
        assert bytes.fromhex(h1) == wire1
        back1 = wire_hex_to_frame(h1)
        assert (back1.channel, back1.sender, back1.seq, back1.tokens) == \
            (1001, "a", 7, [1, 2, 3])
        assert back1.version == 1 and back1.signature == b""

        sig = b"\xab" * 64
        wire2 = encode_frame_v2(1002, "b", 9, [4, 5], sig)
        f2 = decode_frame(wire2)
        assert bytes.fromhex(frame_to_wire_hex(f2)) == wire2
        back2 = wire_hex_to_frame(frame_to_wire_hex(f2))
        assert back2.version == VERSION_V2
        assert back2.signature == sig
        assert back2.tokens == [4, 5]

        with pytest.raises(ValueError):
            wire_hex_to_frame("zz not hex")


class TestCliSurface:
    """The --hub flag surface: parsing, validation, exit-code map."""

    def _run(self, *args, timeout=60):
        """Spawn a real CLI subprocess (no hub needed for these paths)."""
        return subprocess.run(
            [sys.executable, "-m", "proto.cli", *args],
            capture_output=True, text=True, encoding="utf-8", cwd=str(REPO),
            timeout=timeout, env={**os.environ, "PYTHONIOENCODING": "utf-8"})

    def test_parser_accepts_hub_flag(self):
        """--hub parses into args.hub; default None; modes unchanged."""
        ap = build_parser()
        args = ap.parse_args(["--hub", "127.0.0.1:8765", "run", "status"])
        assert args.hub == "127.0.0.1:8765"
        assert args.mode == "run"
        assert build_parser().parse_args(["run", "status"]).hub is None
        assert build_parser().parse_args([]).mode is None  # repl default

    def test_parse_hub_addr_shapes(self):
        """HOST:PORT splitting (IPv6-safe) + every bad shape is ValueError."""
        assert parse_hub_addr("127.0.0.1:8765") == ("127.0.0.1", 8765)
        assert parse_hub_addr("[::1]:123") == ("[::1]", 123)
        for bad in ("nonsense", ":8765", "host:", "host:abc", "host:99999",
                    "host:-1", ""):
            with pytest.raises(ValueError):
                parse_hub_addr(bad)

    def test_parse_hub_addr_url_forms(self):
        """URL forms parse to (host, port): the deployment URL is pasteable.

        Issue #3 turnkey setup: a public-forum URL (wss://HOST, optionally
        with a port) must work with --hub unchanged. Default ports: 443
        for wss/https, 80 for ws/http. Trailing slashes are stripped.
        """
        assert parse_hub_addr("wss://ottp.example:8765") == ("ottp.example", 8765)
        assert parse_hub_addr("wss://ottp.example") == ("ottp.example", 443)
        assert parse_hub_addr("https://ottp.example") == ("ottp.example", 443)
        assert parse_hub_addr("http://ottp.example:8080") == ("ottp.example", 8080)
        assert parse_hub_addr("ws://127.0.0.1:9000/") == ("127.0.0.1", 9000)
        assert parse_hub_addr("HTTPS://OTTP.EXAMPLE") == ("OTTP.EXAMPLE", 443)
        for bad in ("wss://", "ws://", "https://", "http://"):
            with pytest.raises(ValueError):
                parse_hub_addr(bad)

    def test_unreachable_hub_exits_protocol(self):
        """Nothing listening on the port -> exit 3 + a clear stderr line."""
        proc = self._run("--hub", "127.0.0.1:1", "run", "status")
        assert proc.returncode == EXIT_PROTOCOL
        assert "hub connection error" in proc.stderr

    def test_bad_hub_address_exits_usage(self):
        """A malformed --hub value never reaches the network: exit 1."""
        proc = self._run("--hub", "nonsense", "run", "status")
        assert proc.returncode == EXIT_USAGE
        assert "HOST:PORT" in proc.stderr
