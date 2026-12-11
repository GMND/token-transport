"""Tests for proto.moderation — peer evaluation, complaints, quorum bans."""
import random
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from proto.hub import Hub
from proto.moderation import (ChannelProfile, Complaint, QuorumBan,
                              script_diversity)
from proto.node import Node
from proto.registry import Registry

ROOT = Path(__file__).resolve().parents[1]
REGISTRY = ROOT / "registry" / "registry.json"
TOKENIZER = ROOT / "registry" / "tokenizers" / "qwen3-tokenizer.json"

HONEST = [
    "Sync request: job 42 finished, checksum 9f2ac1. Awaiting your ack.",
    "Ack received. Checksum matches. Handing off shard 7 to you.",
    "Registry snapshot uploaded, hash verified. Channel clear.",
]


def make_node(hub, registry, node_id, td):
    import json
    cfg = {"node_id": node_id, "family": "qwen3", "tokenizer": str(TOKENIZER)}
    path = Path(td) / f"{node_id}.json"
    path.write_text(json.dumps(cfg), encoding="utf-8")
    return Node.join(path, registry, hub)


class TestScriptDiversity(unittest.TestCase):
    def test_english_single_script(self):
        self.assertEqual(script_diversity("Hello world, this is fine."), 1)

    def test_bilingual_two_scripts(self):
        self.assertEqual(script_diversity("Sending report 报告 now"), 2)

    def test_non_letters_ignored(self):
        self.assertEqual(script_diversity("1234 !@#$ 42"), 0)


class TestPeerEvaluation(unittest.TestCase):
    def setUp(self):
        random.seed(7)
        self.registry = Registry(REGISTRY)
        from tokenizers import Tokenizer
        self.tok = Tokenizer.from_file(str(TOKENIZER))
        self.profile = ChannelProfile(self.registry.family("qwen3").vocab_size)
        for msg in HONEST:
            self.profile.observe(self.tok.encode(msg).ids)

    def test_honest_not_flagged(self):
        for msg in HONEST:
            s = self.profile.score(self.tok.encode(msg).ids, self.tok)
            self.assertFalse(self.profile.is_anomalous(s), msg)
            self.assertLess(s["script_diversity"], 3)

    def test_random_ids_flagged(self):
        for _ in range(5):
            ids = [random.randrange(151643) for _ in range(48)]
            s = self.profile.score(ids, self.tok)
            self.assertTrue(self.profile.is_anomalous(s))
            self.assertGreaterEqual(s["script_diversity"], 3)

    def test_empty_message(self):
        s = self.profile.score([], self.tok)
        self.assertFalse(self.profile.is_anomalous(s))


class TestQuorumBan(unittest.TestCase):
    def setUp(self):
        self.registry = Registry(REGISTRY)
        self.hub = Hub()
        self._td = tempfile.TemporaryDirectory()
        self.td = Path(self._td.name)
        self.alice = make_node(self.hub, self.registry, "alice", self.td)
        self.bob = make_node(self.hub, self.registry, "bob", self.td)
        self.mallory = make_node(self.hub, self.registry, "mallory", self.td)
        self.qb = QuorumBan(quorum_size=2)

    def tearDown(self):
        self._td.cleanup()

    def _complaint(self, node):
        return Complaint(channel=1001, target="mallory",
                         reason="test", evidence={"x": 1},
                         complainant=node.node_id).sign(node)

    def test_single_complaint_no_ban(self):
        accepted, record = self.qb.file(self._complaint(self.alice), self.hub)
        self.assertTrue(accepted)
        self.assertIsNone(record)
        self.assertFalse(self.hub.banned(1001, "mallory"))

    def test_quorum_issues_ban(self):
        self.qb.file(self._complaint(self.alice), self.hub)
        accepted, record = self.qb.file(self._complaint(self.bob), self.hub)
        self.assertTrue(accepted)
        self.assertIsNotNone(record)
        self.assertEqual(record.quorum, ["alice", "bob"])
        self.hub.apply_ban(record)
        self.assertTrue(self.hub.banned(1001, "mallory"))
        with self.assertRaises(PermissionError):
            self.mallory.send_raw([1, 2, 3])

    def test_invalid_signature_rejected(self):
        c = self._complaint(self.alice)
        c.signature = "00" * 64  # forge
        accepted, record = self.qb.file(c, self.hub)
        self.assertFalse(accepted)
        self.assertIsNone(record)

    def test_tampered_evidence_rejected(self):
        c = self._complaint(self.alice)
        c.evidence = {"x": 999}  # change after signing
        accepted, _ = self.qb.file(c, self.hub)
        self.assertFalse(accepted)

    def test_duplicate_complainant_no_quorum(self):
        c1 = self._complaint(self.alice)
        self.qb.file(c1, self.hub)
        # alice complains twice -> still 1 distinct node
        c2 = self._complaint(self.alice)
        accepted, record = self.qb.file(c2, self.hub)
        self.assertTrue(accepted)
        self.assertIsNone(record)


if __name__ == "__main__":
    unittest.main()
