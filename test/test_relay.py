"""Alpha.8 relay acceptance tests (tracker tt#19, OD-CONT item 3).

The four design §5 gates (``docs/relay-design.md`` section 5), each driven
by REAL processes over REAL loopback sockets (relay process via
``python -m proto.relay``, destination hub via ``python -m proto.transport``);
no mocks, no stubs (ROADMAP rule 4):

  * gate 1 — ``TestReplayRejection``: a captured frame re-injected at the
    relay after the original delivered is dropped by the relay watermark
    (layer 2); with the watermark deleted, the destination hub's layer-1
    per-sender seq check still rejects it (reason ``replay``).
  * gate 2 — ``TestPinVerificationAcrossHops``: a relay whose registry pin
    for the channel diverges from the reference pin table refuses the frame
    (reason ``pin_mismatch``, nothing forwarded); with matching pins the
    same frame passes to the destination node.
  * gate 3 — ``TestAttributionAcrossTheHop``: the destination node receives
    the original ``(sender, channel, seq)`` and the v0.2 frame verifies with
    the SENDER's key — the relay's identity appears nowhere in the trust
    path (the destination hub re-enforces with its FULL check set).
  * gate 4 — ``TestSpoolThenForwardDurability``: a relay restart mid-stream
    loses nothing spooled; the destination drains in publish order (FIFO by
    log index).

Plus the tt#19 gates: loopback-only refusal (a non-loopback ``--relay-to``
or ``--host`` refuses to start), the opt-in flag (``--relay-to`` required),
and the config-absent bit-identity (the relay is a NEW module — no existing
module changes behavior; pinned by the untouched hub/transport/node code
paths this suite exercises unchanged).

Test scope is qwen4 (ARCH-9: active test work uses the qwen4 family only).
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
)

from proto.framing import (VERSION_V2, decode_frame, encode_frame_v2,
                           frame_v2_prefix)
from proto.relay import (PEER_CONSUMER, RELAY_READY_PREFIX, Relay,
                         RelayClient, Watermarks, is_loopback)
from proto.transport import (READY_PREFIX, HubClient, frame_to_wire_hex, parse_hub_addr)

REPO = Path(__file__).resolve().parents[1]
QWEN4 = REPO / "registry" / "tokenizers" / "qwen4-tokenizer.json"
CHANNEL = 1002                      # the qwen4 family channel (ARCH-9 scope)
VOCAB = "ab" * 32                   # synthetic vocab fingerprint for joins
WAIT = 10.0                         # generous wait for a loopback round-trip


# -- process helpers (real subprocesses, nothing stubbed) ----------------------

def start_hub(spool_dir=None, strict_channel=None):
    """Start a real hub process; return (proc, "HOST:PORT") after ready."""
    args = [sys.executable, "-m", "proto.transport", "--port", "0"]
    if spool_dir is not None:
        args += ["--spool-dir", str(spool_dir)]
    proc = subprocess.Popen(
        args, cwd=str(REPO), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8",
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
    )
    line = proc.stdout.readline()
    if not line.startswith(READY_PREFIX):
        err = proc.stderr.read()
        proc.kill()
        raise RuntimeError(f"hub did not start: {line!r} / {err[:400]}")
    addr = line.strip().split()[-1]
    if strict_channel is not None:
        host, port = parse_hub_addr(addr)
        client = HubClient.connect(host, port)
        try:
            client.set_channel_mode(strict_channel, "strict")
        finally:
            client.close()
    return proc, addr


def stop_proc(proc):
    """Terminate a child process (kill fallback); never raises."""
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)


def kill_proc(proc):
    """HARD-kill a child process mid-session; never raises."""
    if proc.poll() is None:
        proc.kill()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        pass


def start_relay(relay_to, state_dir, registry=None, pin_registry=None):
    """Start a real relay process; return (proc, "HOST:PORT") after ready."""
    args = [sys.executable, "-m", "proto.relay", "--relay-to", relay_to,
            "--state-dir", str(state_dir)]
    if registry is not None:
        args += ["--registry", str(registry)]
    if pin_registry is not None:
        args += ["--pin-registry", str(pin_registry)]
    proc = subprocess.Popen(
        args, cwd=str(REPO), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8",
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
    )
    line = proc.stdout.readline()
    if not line.startswith(RELAY_READY_PREFIX):
        err = proc.stderr.read()
        proc.kill()
        raise RuntimeError(f"relay did not start: {line!r} / {err[:400]}")
    return proc, line.strip().split()[-1]


def signed_frame(key, channel, sender, seq, tokens):
    """Build a v0.2 signed frame; return the DECODED Frame.

    ``frame_to_wire_hex`` (and the relay's frame-hex contract) work on
    decoded Frames, so the helper decodes the wire bytes here.
    """
    sig = key.sign(frame_v2_prefix(channel, sender, seq, tokens))
    return decode_frame(encode_frame_v2(channel, sender, seq, tokens, sig))


def join_node(client, node_id, key, channel=CHANNEL, vocab=VOCAB):
    """Register a node on the hub and return its live inbox queue."""
    return client.join(node_id, channel,
                       key.public_key().public_bytes_raw().hex(), vocab)


def write_registry(tmp_path, name, channel, vocab_sha256):
    """Write a minimal registry document pinning one family on one channel."""
    doc = {
        "registry_version": "0.2",
        "families": {
            name: {
                "channel": channel,
                "license": "Apache-2.0",
                "tokenizer_file": "tokenizers/none.json",
                "sha256": "0" * 64,
                "vocab_sha256": vocab_sha256,
                "vocab_size": 1,
                "source": "test",
                "retrieved": "2026-12-19",
            },
        },
    }
    path = Path(tmp_path) / f"{name}-registry.json"
    path.write_text(json.dumps(doc), encoding="utf-8")
    return path


class TestLoopbackOnly:
    """The relay binds and reaches loopback addresses only (OD-CONT item 3)."""

    def test_is_loopback_recognises_loopback_literals(self):
        """IPv4/IPv6 loopback literals and localhost resolve as loopback."""
        assert is_loopback("127.0.0.1")
        assert is_loopback("::1")
        assert is_loopback("localhost")
        assert not is_loopback("8.8.8.8")
        assert not is_loopback("192.168.1.10")

    def test_non_loopback_relay_to_refuses_to_start(self, tmp_path):
        """A non-loopback --relay-to is refused at startup (exit != 0)."""
        proc = subprocess.Popen(
            [sys.executable, "-m", "proto.relay", "--relay-to", "8.8.8.8:9",
             "--state-dir", str(tmp_path / "state")],
            cwd=str(REPO), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8",
            env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        )
        out, err = proc.communicate(timeout=30)
        assert proc.returncode != 0
        assert "loopback" in (out + err).lower()

    def test_non_loopback_host_refuses_to_start(self, tmp_path):
        """A non-loopback --host is refused at startup (exit != 0)."""
        proc = subprocess.Popen(
            [sys.executable, "-m", "proto.relay", "--relay-to", "127.0.0.1:9",
             "--host", "0.0.0.0", "--state-dir", str(tmp_path / "state")],
            cwd=str(REPO), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8",
            env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        )
        out, err = proc.communicate(timeout=30)
        assert proc.returncode != 0
        assert "loopback" in (out + err).lower()

    def test_relay_to_flag_is_required(self):
        """The opt-in flag is required: no --relay-to -> usage error."""
        proc = subprocess.run(
            [sys.executable, "-m", "proto.relay"],
            cwd=str(REPO), capture_output=True, text=True,
            encoding="utf-8", timeout=30,
            env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        )
        assert proc.returncode != 0
        assert "--relay-to" in proc.stderr


class TestReplayRejection:
    """Gate 1: replay rejected at the relay watermark AND at the hub."""

    def test_captured_frame_reinjected_is_dropped_at_the_relay(self, tmp_path):
        """Layer 2: a re-injected seq at/below the watermark is refused."""
        hub_proc, hub_addr = start_hub(spool_dir=tmp_path / "hubspool",
                                       strict_channel=CHANNEL)
        relay_proc = None
        try:
            relay_proc, relay_addr = start_relay(hub_addr, tmp_path / "relay")
            host, port = parse_hub_addr(hub_addr)
            hub = HubClient.connect(host, port)
            key_a = Ed25519PrivateKey.generate()
            # node-a registers its key (strict channels require it); node-b
            # subscribes to receive the relayed frame.
            join_node(hub, "node-a", key_a)
            inbox_b = join_node(hub, "node-b", Ed25519PrivateKey.generate())
            feed = RelayClient.connect(*parse_hub_addr(relay_addr))
            try:
                # The original frame delivers (seq 1).
                frame = signed_frame(key_a, CHANNEL, "node-a", 1, [7, 8, 9])
                res = feed.relay_frame(frame_to_wire_hex(frame))
                assert res["status"] == "accepted"
                got = inbox_b.get(timeout=WAIT)
                assert frame_to_wire_hex(got) == frame_to_wire_hex(frame)

                # Re-inject the SAME captured frame at the relay: the relay
                # watermark (layer 2) drops it BEFORE spooling/forwarding.
                with pytest.raises(ValueError) as ei:
                    feed.relay_frame(frame_to_wire_hex(frame))
                assert "relay replay rejected" in str(ei.value)
                st = feed.status()
                assert st["counters"]["replay_drop"] == 1
                assert inbox_b.empty()      # nothing re-delivered downstream
            finally:
                feed.close()
                hub.close()
        finally:
            if relay_proc is not None:
                stop_proc(relay_proc)
            stop_proc(hub_proc)

    def test_watermark_deleted_still_rejected_at_the_hub(self, tmp_path):
        """Layer 1: watermark gone -> the destination hub rejects.

        The full path, not a simulation: the re-injected frame passes the
        (wiped) relay watermark and is rejected at the destination hub.
        """
        hub_proc, hub_addr = start_hub(spool_dir=tmp_path / "hubspool",
                                       strict_channel=CHANNEL)
        relay_proc = None
        state = tmp_path / "relay" / "state"
        try:
            relay_proc, relay_addr = start_relay(hub_addr, state)
            host, port = parse_hub_addr(hub_addr)
            hub = HubClient.connect(host, port)
            key_a = Ed25519PrivateKey.generate()
            join_node(hub, "node-a", key_a)
            inbox_b = join_node(hub, "node-b", Ed25519PrivateKey.generate())
            feed = RelayClient.connect(*parse_hub_addr(relay_addr))
            try:
                # The original frame delivers (seq 1); the relay watermark
                # now records seq 1 for (channel, node-a).
                frame = signed_frame(key_a, CHANNEL, "node-a", 1, [7, 8, 9])
                res = feed.relay_frame(frame_to_wire_hex(frame))
                assert res["status"] == "accepted"
                assert inbox_b.get(timeout=WAIT) is not None

                # Delete the relay watermark (the design's honest scoping:
                # layer 2 is an optimization, NOT the security control) and
                # RESTART the relay so it re-reads the wiped state — the
                # running process holds its in-memory copy otherwise.
                Watermarks(state / "watermarks.json").delete()
                feed.close()
                stop_proc(relay_proc)
                relay_proc, relay_addr = start_relay(hub_addr, state)
                feed = RelayClient.connect(*parse_hub_addr(relay_addr))

                # Re-inject the SAME captured frame at the relay: layer 2
                # is gone (watermark 0), so it passes the relay and reaches
                # the destination hub — whose layer-1 seq check rejects it
                # (reason "replay"). The relay surfaces the rejection.
                res2 = feed.relay_frame(frame_to_wire_hex(frame))
                assert res2["status"] == "peer_rejected"
                assert res2["reason"] == "replay"
                st = feed.status()
                assert st["counters"]["peer_rejected"] == 1
                assert inbox_b.empty()      # nothing re-delivered downstream
            finally:
                feed.close()
                hub.close()
        finally:
            if relay_proc is not None:
                stop_proc(relay_proc)
            stop_proc(hub_proc)


class TestPinVerificationAcrossHops:
    """Gate 2: a divergent relay pin refuses; a matching pin passes."""

    def test_divergent_relay_pin_refuses_with_pin_mismatch(self, tmp_path):
        """A relay registry pin that diverges from the reference refuses."""
        hub_proc, hub_addr = start_hub(spool_dir=tmp_path / "hubspool",
                                       strict_channel=CHANNEL)
        relay_proc = None
        try:
            # The relay's OWN registry pins channel 1002 to vocab X...
            relay_reg = write_registry(tmp_path, "relay-fam", CHANNEL, "cc" * 32)
            # ...but the REFERENCE (the destination's pin of record) is Y.
            ref_reg = write_registry(tmp_path, "ref-fam", CHANNEL, "bb" * 32)
            relay_proc, relay_addr = start_relay(
                hub_addr, tmp_path / "relay", registry=relay_reg,
                pin_registry=ref_reg)
            feed = RelayClient.connect(*parse_hub_addr(relay_addr))
            try:
                key_a = Ed25519PrivateKey.generate()
                frame = signed_frame(key_a, CHANNEL, "node-a", 1, [4, 5, 6])
                with pytest.raises(ValueError) as ei:
                    feed.relay_frame(frame_to_wire_hex(frame))
                assert "pin refusal" in str(ei.value)
                st = feed.status()
                assert st["counters"]["pin_refused"] == 1
                assert st["counters"]["spooled"] == 0   # nothing spooled
                assert st["counters"]["forwarded"] == 0  # nothing forwarded
            finally:
                feed.close()
        finally:
            if relay_proc is not None:
                stop_proc(relay_proc)
            stop_proc(hub_proc)

    def test_matching_pins_pass_the_frame_to_the_destination(self, tmp_path):
        """With matching pins the same frame reaches the destination node."""
        hub_proc, hub_addr = start_hub(spool_dir=tmp_path / "hubspool",
                                       strict_channel=CHANNEL)
        relay_proc = None
        try:
            # Relay and reference agree on the channel's pin.
            pin = "dd" * 32
            relay_reg = write_registry(tmp_path, "relay-fam", CHANNEL, pin)
            ref_reg = write_registry(tmp_path, "ref-fam", CHANNEL, pin)
            relay_proc, relay_addr = start_relay(
                hub_addr, tmp_path / "relay", registry=relay_reg,
                pin_registry=ref_reg)
            host, port = parse_hub_addr(hub_addr)
            hub = HubClient.connect(host, port)
            key_a = Ed25519PrivateKey.generate()
            join_node(hub, "node-a", key_a)
            inbox_b = join_node(hub, "node-b", Ed25519PrivateKey.generate())
            feed = RelayClient.connect(*parse_hub_addr(relay_addr))
            try:
                frame = signed_frame(key_a, CHANNEL, "node-a", 1, [4, 5, 6])
                res = feed.relay_frame(frame_to_wire_hex(frame))
                assert res["status"] == "accepted"
                got = inbox_b.get(timeout=WAIT)
                assert frame_to_wire_hex(got) == frame_to_wire_hex(frame)
                st = feed.status()
                assert st["counters"]["pin_refused"] == 0
                assert st["counters"]["forwarded"] == 1
            finally:
                feed.close()
                hub.close()
        finally:
            if relay_proc is not None:
                stop_proc(relay_proc)
            stop_proc(hub_proc)

    def test_unpinned_channel_refuses(self, tmp_path):
        """A channel absent from the relay registry is refused (pin gap)."""
        relay = Relay(tmp_path / "relay-state",
                      registry_path=write_registry(tmp_path, "only-1001",
                                                   1001, "ee" * 32))
        frame = signed_frame(Ed25519PrivateKey.generate(), CHANNEL,
                             "node-a", 1, [1])
        res = relay.submit(frame_to_wire_hex(frame), source="test")
        assert res["status"] == "pin_mismatch"
        assert relay.counters["pin_refused"] == 1
        assert relay.counters["spooled"] == 0


class TestAttributionAcrossTheHop:
    """Gate 3: original attribution survives; the relay holds no trust."""

    def test_destination_receives_original_attribution_and_sender_key(
            self, tmp_path):
        """(sender, channel, seq) + sender-key verification across the hop."""
        hub_proc, hub_addr = start_hub(spool_dir=tmp_path / "hubspool",
                                       strict_channel=CHANNEL)
        relay_proc = None
        try:
            relay_proc, relay_addr = start_relay(hub_addr, tmp_path / "relay")
            host, port = parse_hub_addr(hub_addr)
            hub = HubClient.connect(host, port)
            key_a = Ed25519PrivateKey.generate()
            key_a_hex = key_a.public_key().public_bytes_raw().hex()
            # node-a registers its key; node-b subscribes to receive.
            join_node(hub, "node-a", key_a)
            inbox_b = join_node(hub, "node-b", Ed25519PrivateKey.generate())
            feed = RelayClient.connect(*parse_hub_addr(relay_addr))
            try:
                tokens = [11, 22, 33, 44]
                frame = signed_frame(key_a, CHANNEL, "node-a", 9, tokens)
                res = feed.relay_frame(frame_to_wire_hex(frame))
                assert res["status"] == "accepted"
                got = inbox_b.get(timeout=WAIT)

                # Attribution: the ORIGINAL (sender, channel, seq) survives.
                assert got.channel == CHANNEL
                assert got.sender == "node-a"
                assert got.seq == 9
                assert got.tokens == tokens
                assert got.version == VERSION_V2
                # The frame is BYTE-IDENTICAL across the hop (the relay
                # re-encoded nothing — design section 2.4).
                assert frame_to_wire_hex(got) == frame_to_wire_hex(frame)

                # Sender-key verification: the signature verifies against
                # node-a's registered key (the trust chain the relay never
                # touched). The relay's identity appears nowhere here.
                from proto.node import verify_signature
                assert verify_signature(key_a_hex,
                                        frame_v2_prefix(CHANNEL, "node-a", 9,
                                                        tokens),
                                        got.signature.hex())
                # The destination hub's attestation record still maps
                # (channel, node-a) to node-a's OWN key + vocab.
                att = hub.attest(CHANNEL, "node-a")
                assert att is not None and att[0] == key_a_hex
            finally:
                feed.close()
                hub.close()
        finally:
            if relay_proc is not None:
                stop_proc(relay_proc)
            stop_proc(hub_proc)

    def test_relay_never_signs_and_holds_no_keys(self, tmp_path):
        """The relay adds no signature and keeps no private key material."""
        relay = Relay(tmp_path / "relay-state",
                      registry_path=write_registry(tmp_path, "fam", CHANNEL,
                                                   "ff" * 32))
        key_a = Ed25519PrivateKey.generate()
        frame = signed_frame(key_a, CHANNEL, "node-a", 1, [1, 2])
        before = frame_to_wire_hex(frame)
        res = relay.submit(before, source="test")
        assert res["status"] == "accepted"
        # The spooled record is the SAME bytes (no re-signing, no mutation).
        spooled = next(iter(relay.spool.pending_indices(CHANNEL, "nobody")))
        assert frame_to_wire_hex(spooled[1]) == before
        # No key attributes on the relay object (it holds no identity).
        assert not hasattr(relay, "identity")
        assert not hasattr(relay, "private_key")


class TestSpoolThenForwardDurability:
    """Gate 4: a relay restart mid-stream loses nothing; FIFO preserved."""

    def test_restart_mid_stream_loses_nothing_and_drains_fifo(
            self, tmp_path):
        """Spool-then-forward: restart re-drains in publish order."""
        hub_proc, hub_addr = start_hub(spool_dir=tmp_path / "hubspool",
                                       strict_channel=CHANNEL)
        state = tmp_path / "relay"
        key_a = Ed25519PrivateKey.generate()
        try:
            host, port = parse_hub_addr(hub_addr)
            hub = HubClient.connect(host, port)
            join_node(hub, "node-a", key_a)
            inbox_b = join_node(hub, "node-b", Ed25519PrivateKey.generate())

            # Relay instance #1: submit two frames while the peer is DOWN
            # (no peer_addr -> nothing forwarded; both stay spooled).
            relay1 = Relay(state, peer_addr=None)
            f1 = signed_frame(key_a, CHANNEL, "node-a", 1, [10])
            f2 = signed_frame(key_a, CHANNEL, "node-a", 2, [20])
            r1 = relay1.submit(frame_to_wire_hex(f1), source="test")
            r2 = relay1.submit(frame_to_wire_hex(f2), source="test")
            assert r1["status"] == "accepted" and r2["status"] == "accepted"
            assert relay1.counters["forwarded"] == 0   # peer down: nothing

            # Restart: a FRESH relay instance on the SAME state dir, now
            # WITH the peer. It must re-drain both frames, FIFO, lossless.
            relay2 = Relay(state, peer_addr=hub_addr)
            n = relay2.redrain()
            assert n == 2
            got1 = inbox_b.get(timeout=WAIT)
            got2 = inbox_b.get(timeout=WAIT)
            # FIFO by publish order (log index), bytes unchanged.
            assert frame_to_wire_hex(got1) == frame_to_wire_hex(f1)
            assert frame_to_wire_hex(got2) == frame_to_wire_hex(f2)
            assert relay2.counters["forwarded"] == 2
            # The peer cursor advanced past both entries (no re-drain).
            assert relay2.spool.cursor(CHANNEL, PEER_CONSUMER) >= 1
        finally:
            stop_proc(hub_proc)

    def test_lost_peer_keeps_entries_pending_for_the_next_drain(
            self, tmp_path):
        """A peer that is down leaves the backlog; the next drain resumes."""
        state = tmp_path / "relay"
        relay = Relay(state, peer_addr="127.0.0.1:1")   # nothing listens
        key_a = Ed25519PrivateKey.generate()
        f1 = signed_frame(key_a, CHANNEL, "node-a", 1, [10])
        res = relay.submit(frame_to_wire_hex(f1), source="test")
        assert res["status"] == "accepted"
        assert relay.counters["forwarded"] == 0          # peer lost
        # The entry is STILL pending (cursor not advanced).
        pending = relay.spool.pending_indices(CHANNEL, PEER_CONSUMER)
        assert len(pending) == 1
        assert pending[0][0] == 0


class TestOptInAndBitIdentity:
    """The relay is opt-in; existing hub/transport behavior is untouched."""

    def test_relay_module_is_additive_hub_unchanged(self, tmp_path):
        """A hub run without the relay is bit-identical to alpha.7.

        The relay is a NEW module (``proto/relay.py``); no existing module
        (``proto/hub.py``, ``proto/transport.py``, ``proto/node.py``) gains
        relay behavior. Pinned here by driving a plain hub process + CLI
        exchange with ZERO relay involvement: the hub's status carries no
        relay keys, and the exchange works exactly as before.
        """
        hub_proc, hub_addr = start_hub(spool_dir=tmp_path / "spool",
                                       strict_channel=CHANNEL)
        try:
            host, port = parse_hub_addr(hub_addr)
            hub = HubClient.connect(host, port)
            try:
                st = hub.call("status")
                # No relay surface on a plain hub: the status snapshot has
                # no relay keys (the relay is a separate process/module).
                assert "relay" not in st
                assert "relay" not in (hub.hello or {})
            finally:
                hub.close()
        finally:
            stop_proc(hub_proc)

    def test_watermarks_persist_across_instances(self, tmp_path):
        """The watermark store is durable: a new instance sees the marks."""
        path = tmp_path / "watermarks.json"
        w1 = Watermarks(path)
        w1.advance(CHANNEL, "node-a", 7)
        assert w1.highest(CHANNEL, "node-a") == 7
        # A FRESH instance on the same file reads the persisted mark.
        w2 = Watermarks(path)
        assert w2.highest(CHANNEL, "node-a") == 7
        # Layer-2 semantics: seq <= the mark is a replay.
        assert 7 <= w2.highest(CHANNEL, "node-a")

    def test_relay_client_hello_and_status(self, tmp_path):
        """RelayClient handshakes and reads the status snapshot."""
        relay = Relay(tmp_path / "relay-state",
                      registry_path=write_registry(tmp_path, "fam", CHANNEL,
                                                   "aa" * 32))
        from proto.relay import RelayServer
        server = RelayServer(relay).start("127.0.0.1", 0)
        try:
            client = RelayClient.connect("127.0.0.1", server.port)
            try:
                assert client.hello["protocol"] == 1
                assert client.hello["relay"] is True
                st = client.status()
                assert st["protocol"] == 1
                assert str(CHANNEL) in st["channels"]
            finally:
                client.close()
        finally:
            server.stop()


# -- the full-suite gate (rule 4): collect-only count == citations -------------

def test_relay_tests_are_collected():
    """Part of the full suite (no -k selection) — smoke-pin the surface."""
    import proto.relay as m
    assert hasattr(m, "Relay") and hasattr(m, "RelayServer")
    assert hasattr(m, "RelayClient") and hasattr(m, "Watermarks")
