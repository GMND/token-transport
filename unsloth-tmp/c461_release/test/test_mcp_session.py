"""TransportSession tests — the MCP server core, driven in-process.

No MCP dependency: a peer proto Node shares the session's hub, so these
tests exercise the real two-party transport (join/send/receive/status)
including bit-exact round-trips. The MCP wire layer itself is covered by
test_mcp_stdio.py (skipped when the SDK is absent).
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from proto.node import Node
from tt_mcp.session import TransportSession

REPO = Path(__file__).resolve().parents[1]
REGISTRY = REPO / "registry" / "registry.json"
QWEN3 = REPO / "registry" / "tokenizers" / "qwen3-tokenizer.json"


@pytest.fixture()
def session():
    return TransportSession(REGISTRY)


def peer_node(session, tmp_path, node_id="peer"):
    """Return a plain proto Node on the SAME hub (the counterparty).

    Joined via the config-file surface — exactly how the experiment/demo
    onboards nodes.
    """
    cfg_path = tmp_path / f"peer-{node_id}.json"
    cfg_path.write_text(json.dumps(
        {"node_id": node_id, "family": "qwen3", "tokenizer": str(QWEN3)}),
        encoding="utf-8")
    return Node.join(cfg_path, session.registry, session.hub)


class TestJoinAndStatus:
    def test_join_returns_identity(self, session):
        info = session.join("mcp-alice", "qwen3", QWEN3)
        assert "error" not in info
        assert info["node_id"] == "mcp-alice"
        assert info["family"] == "qwen3"
        assert info["channel"] == 1001
        assert len(info["public_key"]) == 64  # hex Ed25519
        assert info["license"] == "Apache-2.0"

    def test_status_before_and_after_join(self, session):
        st = session.status()
        assert st["joined"] is False
        assert st["registry"]["registry_version"] == "0.2"
        assert len(st["registry"]["families"]) == 5
        # vocab_sha256 (v0.2 fingerprint) is surfaced in status
        assert "vocab_sha256" in st["registry"]["families"]["qwen3"]
        session.join("mcp-alice", "qwen3", QWEN3)
        st = session.status()
        assert st["joined"] is True
        assert st["node"]["node_id"] == "mcp-alice"
        assert st["node"]["seq"] == 0
        assert "1001" in st["hub"]["channels"]

    def test_join_from_config(self, session, tmp_path):
        cfg = {"node_id": "cfg-node", "family": "qwen3", "tokenizer": str(QWEN3)}
        p = tmp_path / "node.json"
        p.write_text(json.dumps(cfg), encoding="utf-8")
        info = session.join_from_config(p)
        assert "error" not in info
        assert info["node_id"] == "cfg-node"
        assert info["channel"] == 1001

    def test_join_unknown_family(self, session):
        info = session.join("x", "llama3", QWEN3)
        assert "unknown tokenizer family" in info["error"]

    def test_join_missing_file_falls_back_to_the_bundle(self, session,
                                                        tmp_path, monkeypatch):
        """A config path that is not on disk = the bundled baseline (item 2.1).

        An installed package has no repo tree, so a node config written by a
        client carries a path that does not exist. The join must still work:
        the shipped tokenizer for the family is materialised, verified against
        the registry pin, and the node joins.
        """
        monkeypatch.setenv("OTTP_STATE_DIR", str(tmp_path / "state"))
        info = session.join("x", "qwen3",
                            REPO / "registry" / "tokenizers" / "nope.json")
        assert "error" not in info, info
        assert info["family"] == "qwen3" and info["channel"] == 1001
        materialised = tmp_path / "state" / "qwen3-tokenizer.json"
        assert materialised.is_file()
        from proto.bundled import bundled_family
        assert info["tokenizer_sha256"] == bundled_family("qwen3")["sha256"]

    def test_join_missing_file_unknown_family_is_an_error(self, session):
        """No file AND no bundle for the family = a registry error (exit 2)."""
        info = session.join("x", "no-such-family", "/nowhere/tok.json")
        assert info["error"].startswith("RegistryError:")
        assert "no baseline for family" in info["error"]

    def test_join_hash_mismatch_tampered(self, session, tmp_path):
        # Cycle-37 lesson: XOR with 0xFF guarantees a byte difference
        data = bytearray(QWEN3.read_bytes())
        data[len(data) // 2] ^= 0xFF
        bad = tmp_path / "tampered.json"
        bad.write_bytes(bytes(data))
        info = session.join("rogue", "qwen3", bad)
        assert "hash mismatch" in info["error"]


class TestTransport:
    def test_send_before_join(self, session):
        assert "error" in session.send(text="hi")
        assert "error" in session.receive()

    def test_send_requires_exactly_one_payload(self, session):
        session.join("mcp-alice", "qwen3", QWEN3)
        assert "error" in session.send()
        assert "error" in session.send(text="hi", token_ids=[1, 2])
        assert "error" in session.send(token_ids=[1, "x"])

    def test_text_roundtrip_bit_exact(self, session, tmp_path):
        session.join("mcp-alice", "qwen3", QWEN3)
        peer = peer_node(session, tmp_path)
        msg = "the answer is 42 — token-level transport works!"
        assert peer.send(msg) > 0
        got = session.receive(count=1, timeout=2.0)
        assert isinstance(got, list) and len(got) == 1
        assert got[0]["text"] == msg          # bit-exact, no re-tokenization loss
        assert got[0]["sender"] == "peer"
        assert got[0]["channel"] == 1001
        assert got[0]["frame_bytes"] > 0

    def test_reply_roundtrip_and_counters(self, session, tmp_path):
        session.join("mcp-alice", "qwen3", QWEN3)
        peer = peer_node(session, tmp_path)
        r = session.send(text="hi from mcp")
        assert "error" not in r and r["seq"] == 1 and r["mode"] == "text"
        msgs = peer.drain()
        assert len(msgs) == 1
        assert session.node.decode(msgs[0]) == "hi from mcp"
        st = session.status()
        assert st["node"]["sent"] == 1
        assert st["hub"]["delivered"] == 1

    def test_raw_token_ids_roundtrip(self, session, tmp_path):
        session.join("mcp-alice", "qwen3", QWEN3)
        peer = peer_node(session, tmp_path)
        ids = [1, 5223, 419, 220]
        r = session.send(token_ids=ids)
        assert r["mode"] == "token_ids" and r["n_tokens"] == 4
        msgs = peer.drain()
        assert msgs[0].tokens == ids          # raw primitive, exact ids

    def test_receive_empty_timeout(self, session):
        session.join("mcp-alice", "qwen3", QWEN3)
        assert session.receive(count=1, timeout=0.1) == []

    def test_second_join_replaces_node(self, session):
        session.join("first", "qwen3", QWEN3)
        info = session.join("second", "qwen3", QWEN3)
        assert info["node_id"] == "second"
        st = session.status()
        assert st["node"]["node_id"] == "second"
        assert st["node"]["sent"] == 0 and st["node"]["received"] == 0
