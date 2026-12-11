"""Behavior tests for the store-and-forward spool (ROADMAP item A1).

Every test drives the real code path: real ``Node.join`` against the real
pinned tokenizer, real frames on the real wire, hub instances destroyed and
recreated against the same spool directory, and real bytes read back from
disk. "It compiles / it imports" is not acceptance.
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from proto.framing import decode_frame, encode_frame
from proto.hub import BanRecord, Hub
from proto.node import Node
from proto.registry import Registry
from proto.spool import Spool

ROOT = Path(__file__).resolve().parents[1]
REGISTRY = ROOT / "registry" / "registry.json"
TOKENIZER = ROOT / "registry" / "tokenizers" / "qwen3-tokenizer.json"
QWEN4_TOKENIZER = ROOT / "registry" / "tokenizers" / "qwen4-tokenizer.json"


def make_node(hub, registry, node_id, td, family="qwen3", tokenizer=TOKENIZER):
    cfg = {"node_id": node_id, "family": family, "tokenizer": str(tokenizer)}
    path = Path(td) / f"{node_id}.json"
    path.write_text(json.dumps(cfg), encoding="utf-8")
    return Node.join(path, registry, hub)


class TestSpoolRestart(unittest.TestCase):
    """A1 acceptance: real restart — offline receivers get spooled frames."""

    def setUp(self):
        self.registry = Registry(REGISTRY)
        self._td = tempfile.TemporaryDirectory()
        self.td = Path(self._td.name)
        self.spool_dir = self.td / "spool"

    def tearDown(self):
        self._td.cleanup()

    def log_path(self, channel=1001):
        return self.spool_dir / f"channel_{channel}.log"

    def cursor_path(self, channel=1001):
        return self.spool_dir / f"channel_{channel}.cursors.json"

    def log_lines(self, channel=1001):
        p = self.log_path(channel)
        if not p.exists():
            return []
        return [ln for ln in p.read_text(encoding="ascii").splitlines() if ln.strip()]

    def test_acceptance_restart_delivery_exactly_once(self):
        messages = [
            "Sync request: job 42 finished, checksum 9f2ac1. Awaiting your ack.",
            "Ack received. Checksum matches. Handing off shard 7 to you.",
            "Shard 7 accepted. Registry snapshot uploaded, hash verified.",
        ]
        # Phase 1 — hub instance #1: alice publishes; bob never joins (offline).
        hub1 = Hub(spool_dir=self.spool_dir)
        alice = make_node(hub1, self.registry, "alice", self.td)
        for m in messages:
            alice.send(m)
        # The spool is real bytes on disk: one wire record per message.
        lines = self.log_lines(1001)
        self.assertEqual(len(lines), 3)
        for ln in lines:
            decode_frame(bytes.fromhex(ln))  # every record is a valid frame
        # Hub instance destroyed; a fresh Hub loads the same spool directory.
        del alice, hub1
        hub2 = Hub(spool_dir=self.spool_dir)
        # Phase 2 — bob connects to the fresh hub: the drain happens on join.
        bob = make_node(hub2, self.registry, "bob", self.td)
        frames = bob.drain()
        self.assertEqual(len(frames), 3, "bob must receive every spooled frame")
        self.assertEqual([f.seq for f in frames], [1, 2, 3])         # FIFO order
        self.assertEqual([f.sender for f in frames], ["alice"] * 3)
        self.assertEqual([bob.decode(f) for f in frames], messages)  # bit-exact
        # No duplicates: rejoining the same identity gets nothing new.
        bob2 = make_node(hub2, self.registry, "bob", self.td)
        self.assertEqual(bob2.drain(), [])
        self.assertIsNone(bob2.recv(timeout=0.2))
        # Cursor state on disk reflects consumption (last index = 2).
        cursors = json.loads(self.cursor_path(1001).read_text(encoding="utf-8"))
        self.assertEqual(cursors.get("bob"), 2)

    def test_offline_window_after_first_join(self):
        # Messages published while a known receiver is offline are spooled
        # for its next connect — and only those.
        hub1 = Hub(spool_dir=self.spool_dir)
        alice = make_node(hub1, self.registry, "alice", self.td)
        bob = make_node(hub1, self.registry, "bob", self.td)
        alice.send("before-bob")
        bob.drain()                        # bob consumes it live
        del alice, bob, hub1               # offline window starts here
        hub2 = Hub(spool_dir=self.spool_dir)
        alice2 = make_node(hub2, self.registry, "alice", self.td)
        alice2.send("while-bob-offline-1")
        alice2.send("while-bob-offline-2")
        del alice2, hub2
        hub3 = Hub(spool_dir=self.spool_dir)
        bob2 = make_node(hub3, self.registry, "bob", self.td)
        frames = bob2.drain()
        self.assertEqual([bob2.decode(f) for f in frames],
                         ["while-bob-offline-1", "while-bob-offline-2"])

    def test_online_receiver_no_duplicates_after_restart(self):
        hub1 = Hub(spool_dir=self.spool_dir)
        alice = make_node(hub1, self.registry, "alice", self.td)
        carol = make_node(hub1, self.registry, "carol", self.td)
        alice.send("a-one")
        carol.send("c-one")
        alice.send("a-two")
        live = carol.drain()               # carol was subscribed: live delivery
        self.assertEqual([(f.sender, f.seq) for f in live],
                         [("alice", 1), ("alice", 2)])
        del alice, carol, hub1
        hub2 = Hub(spool_dir=self.spool_dir)
        carol2 = make_node(hub2, self.registry, "carol", self.td)
        self.assertEqual(carol2.drain(), [],
                         "rejoin must not duplicate live-delivered frames")
        bob = make_node(hub2, self.registry, "bob", self.td)
        frames = bob.drain()
        self.assertEqual([(f.sender, f.seq) for f in frames],
                         [("alice", 1), ("carol", 1), ("alice", 2)])

    def test_banned_sender_is_not_spooled(self):
        hub = Hub(spool_dir=self.spool_dir)
        alice = make_node(hub, self.registry, "alice", self.td)
        mallory = make_node(hub, self.registry, "mallory", self.td)
        hub.apply_ban(BanRecord(target="mallory", channel=1001,
                                reason="test ban", quorum=[], signatures=[]))
        with self.assertRaises(PermissionError):
            mallory.send("rogue tokens")
        self.assertEqual(self.log_lines(1001), [],
                         "banned traffic must never reach the spool")
        alice.send("legit")
        self.assertEqual(len(self.log_lines(1001)), 1)

    def test_wire_records_are_canonical(self):
        hub = Hub(spool_dir=self.spool_dir)
        alice = make_node(hub, self.registry, "alice", self.td)
        text = "Bit-exact check: unicode and emoji tokens survive."
        alice.send(text)
        wire = bytes.fromhex(self.log_lines(1001)[0])
        frame = decode_frame(wire)
        self.assertEqual((frame.channel, frame.sender, frame.seq),
                         (1001, "alice", 1))
        self.assertEqual(alice.decode(frame), text)
        # Stored record == canonical wire encoding of the frame.
        self.assertEqual(wire, encode_frame(frame.channel, frame.sender,
                                            frame.seq, frame.tokens))

    def test_one_append_only_file_per_channel(self):
        hub1 = Hub(spool_dir=self.spool_dir)
        alice = make_node(hub1, self.registry, "alice", self.td)
        dave = make_node(hub1, self.registry, "dave", self.td,
                         family="qwen4", tokenizer=QWEN4_TOKENIZER)
        alice.send("on-1001")
        dave.send("on-1002")
        self.assertEqual(len(self.log_lines(1001)), 1)
        self.assertEqual(len(self.log_lines(1002)), 1)
        w1001 = decode_frame(bytes.fromhex(self.log_lines(1001)[0]))
        self.assertEqual((w1001.channel, w1001.sender), (1001, "alice"))
        w1002 = decode_frame(bytes.fromhex(self.log_lines(1002)[0]))
        self.assertEqual((w1002.channel, w1002.sender), (1002, "dave"))

    def test_spool_unit_cursor_semantics(self):
        spool = Spool(self.spool_dir)
        hub = Hub(spool_dir=self.spool_dir)
        alice = make_node(hub, self.registry, "alice", self.td)
        alice.send("m1")
        alice.send("m2")
        # A node that never lived on this hub sees both frames, FIFO...
        self.assertEqual([f.seq for f in spool.pending_for(1001, "bob")], [1, 2])
        # ...and only once: the drain advanced bob's cursor.
        self.assertEqual(spool.pending_for(1001, "bob"), [])
        # alice's own frames are never handed back to her.
        self.assertEqual(spool.pending_for(1001, "alice"), [])
        self.assertEqual(spool.cursor(1001, "alice"), 1)

    def test_spool_disabled_by_default(self):
        hub = Hub()
        self.assertIsNone(hub.spool)
        alice = make_node(hub, self.registry, "alice", self.td)
        bob = make_node(hub, self.registry, "bob", self.td)
        alice.send("in-memory only")
        frame = bob.recv(timeout=1.0)
        self.assertEqual(bob.decode(frame), "in-memory only")
        self.assertEqual(list(self.td.rglob("channel_*.log")), [],
                         "default Hub must not write spool files")


if __name__ == "__main__":
    unittest.main()
