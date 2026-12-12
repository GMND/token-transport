"""Tests for proto.node + proto.hub — join, transport, ban enforcement."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from proto.hub import Hub
from proto.node import Node, verify_signature
from proto.registry import Registry

ROOT = Path(__file__).resolve().parents[1]
REGISTRY = ROOT / "registry" / "registry.json"
TOKENIZER = ROOT / "registry" / "tokenizers" / "qwen3-tokenizer.json"


QWEN4_TOKENIZER = ROOT / "registry" / "tokenizers" / "qwen4-tokenizer.json"


def make_node(hub, registry, node_id, td):
    cfg = {"node_id": node_id, "family": "qwen3", "tokenizer": str(TOKENIZER)}
    path = Path(td) / f"{node_id}.json"
    path.write_text(json.dumps(cfg), encoding="utf-8")
    return Node.join(path, registry, hub)


def make_qwen4_node(hub, registry, node_id, td):
    cfg = {"node_id": node_id, "family": "qwen4", "tokenizer": str(QWEN4_TOKENIZER)}
    path = Path(td) / f"{node_id}.json"
    path.write_text(json.dumps(cfg), encoding="utf-8")
    return Node.join(path, registry, hub)


class TestNodeHub(unittest.TestCase):
    def setUp(self):
        self.registry = Registry(REGISTRY)
        self.hub = Hub()
        self._td = tempfile.TemporaryDirectory()
        self.td = Path(self._td.name)

    def tearDown(self):
        self._td.cleanup()

    def test_join_registers_identity_and_inbox(self):
        alice = make_node(self.hub, self.registry, "alice", self.td)
        self.assertIn("alice", self.hub.channels()[1001])
        self.assertIsNotNone(self.hub.public_key(1001, "alice"))
        self.assertEqual(len(alice.public_key_hex), 64)

    def test_text_roundtrip(self):
        alice = make_node(self.hub, self.registry, "alice", self.td)
        bob = make_node(self.hub, self.registry, "bob", self.td)
        text = "Sync request: job 42 finished. Awaiting your ack."
        alice.send(text)
        frame = bob.recv(timeout=1.0)
        self.assertIsNotNone(frame)
        self.assertEqual(bob.decode(frame), text)
        self.assertEqual(frame.sender, "alice")
        self.assertEqual(frame.channel, 1001)

    def test_sender_does_not_receive_own_message(self):
        alice = make_node(self.hub, self.registry, "alice", self.td)
        alice.send("echo test")
        self.assertIsNone(alice.recv(timeout=0.2))

    def test_seq_increments(self):
        alice = make_node(self.hub, self.registry, "alice", self.td)
        bob = make_node(self.hub, self.registry, "bob", self.td)
        alice.send("one")
        alice.send("two")
        frames = bob.drain()
        self.assertEqual([f.seq for f in frames], [1, 2])

    def test_banned_node_rejected_on_publish(self):
        from proto.hub import BanRecord
        alice = make_node(self.hub, self.registry, "alice", self.td)
        bob = make_node(self.hub, self.registry, "bob", self.td)
        mallory = make_node(self.hub, self.registry, "mallory", self.td)
        self.hub.apply_ban(BanRecord(target="mallory", channel=1001,
                                     reason="test", quorum=["alice"],
                                     signatures=[]))
        with self.assertRaises(PermissionError):
            mallory.send_raw([1, 2, 3])
        self.assertEqual(len(self.hub.rejected), 1)
        # honest traffic unaffected: alice -> bob still works
        alice.send("still working")
        frame = bob.recv(timeout=1.0)
        self.assertIsNotNone(frame)
        self.assertEqual(bob.decode(frame), "still working")

    def test_banned_node_cannot_rejoin(self):
        from proto.hub import BanRecord
        self.hub.apply_ban(BanRecord(target="mallory", channel=1001,
                                     reason="test", quorum=["alice"],
                                     signatures=[]))
        with self.assertRaises(PermissionError):
            make_node(self.hub, self.registry, "mallory", self.td)

    def test_channel_isolation(self):
        # traffic framed for another channel is not delivered to channel-1001 nodes
        from proto.framing import decode_frame, encode_frame
        alice = make_node(self.hub, self.registry, "alice", self.td)
        wire = encode_frame(2002, "ghost", 1, [5, 6, 7])
        deliveries = self.hub.publish(decode_frame(wire))
        self.assertEqual(deliveries, 0)  # no subscribers on channel 2002
        self.assertIsNone(alice.recv(timeout=0.2))

    def test_signature_verify(self):
        alice = make_node(self.hub, self.registry, "alice", self.td)
        sig = alice.sign(b"hello")
        self.assertTrue(verify_signature(alice.public_key_hex, b"hello", sig))
        self.assertFalse(verify_signature(alice.public_key_hex, b"hellO", sig))
        # tamper the last signature byte (XOR 0xFF guarantees a different
        # byte — blind "00" substitution is a no-op 1/256 of the time)
        tampered = sig[:-2] + f"{int(sig[-2:], 16) ^ 0xFF:02x}"
        self.assertFalse(verify_signature(alice.public_key_hex, b"hello", tampered))


class TestQwen4Family(unittest.TestCase):
    """Qwen4 family (channel 1002) — added Cycle 39 per owner hint on issue #7."""

    def setUp(self):
        self.registry = Registry(REGISTRY)
        self.hub = Hub()
        self._td = tempfile.TemporaryDirectory()
        self.td = Path(self._td.name)

    def tearDown(self):
        self._td.cleanup()

    def test_qwen4_node_joins_channel_1002(self):
        alice = make_qwen4_node(self.hub, self.registry, "alice4", self.td)
        self.assertIn("alice4", self.hub.channels()[1002])
        self.assertEqual(alice.channel, 1002)
        self.assertIsNotNone(self.hub.public_key(1002, "alice4"))

    def test_qwen4_text_roundtrip(self):
        alice = make_qwen4_node(self.hub, self.registry, "alice4", self.td)
        bob = make_qwen4_node(self.hub, self.registry, "bob4", self.td)
        text = "Qwen4 shard sync: shard 9 accepted, hash verified."
        alice.send(text)
        frame = bob.recv(timeout=1.0)
        self.assertIsNotNone(frame)
        self.assertEqual(frame.channel, 1002)
        self.assertEqual(bob.decode(frame), text)

    def test_qwen3_and_qwen4_traffic_is_separated(self):
        alice3 = make_node(self.hub, self.registry, "alice3", self.td)
        bob4 = make_qwen4_node(self.hub, self.registry, "bob4", self.td)
        alice3.send("qwen3-only message")
        self.assertIsNone(bob4.recv(timeout=0.2))
        bob4.send("qwen4-only message")
        self.assertIsNone(alice3.recv(timeout=0.2))


if __name__ == "__main__":
    unittest.main()
