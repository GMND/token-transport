"""Behavior tests for structured JSONL logging (ROADMAP item A3).

Every test exercises the real code path. The acceptance test runs the
REAL demo experiment as a REAL subprocess with ``TT_LOG`` pointed at a
real file, then parses the JSONL that run produced and asserts the
record schema and the event flow. The remaining tests drive real nodes
(real config files, real pinned tokenizer), a real spool directory on
disk, and real signed complaints through the same sinks. "It compiles"
is not acceptance.
"""
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from proto import ttlog
from proto.hub import Hub
from proto.moderation import Complaint, QuorumBan
from proto.node import Node
from proto.registry import Registry

ROOT = Path(__file__).resolve().parents[1]
REGISTRY = ROOT / "registry" / "registry.json"
TOKENIZER = ROOT / "registry" / "tokenizers" / "qwen3-tokenizer.json"
EXPERIMENT = ROOT / "experiment" / "run_experiment.py"
VALID_LEVELS = {"DEBUG", "INFO", "WARNING", "ERROR"}


def parse_jsonl(path):
    """Parse a JSONL file into records; fail loudly on any malformed line."""
    records = []
    text = Path(path).read_text(encoding="utf-8")
    for i, line in enumerate(text.splitlines()):
        if not line.strip():
            continue
        rec = json.loads(line)
        assert isinstance(rec, dict), f"line {i + 1}: not a JSON object"
        records.append(rec)
    return records


def assert_schema(records):
    """A3 schema: ts = ISO-8601 UTC, event = non-empty str, level = known."""
    assert records, "no records to check"
    for rec in records:
        for key in ("ts", "event", "level"):
            assert key in rec, f"record missing {key!r}: {rec}"
        datetime.fromisoformat(rec["ts"])  # raises if not ISO-8601
        assert isinstance(rec["event"], str) and rec["event"], rec
        assert rec["level"] in VALID_LEVELS, rec


def write_node_cfg(td, node_id):
    cfg = {"node_id": node_id, "family": "qwen3", "tokenizer": str(TOKENIZER)}
    path = Path(td) / f"{node_id}.json"
    path.write_text(json.dumps(cfg), encoding="utf-8")
    return path


class TestRealDemoRun(unittest.TestCase):
    """A3 acceptance: the JSONL parsed from a REAL demo-experiment run."""

    @classmethod
    def setUpClass(cls):
        cls._td = tempfile.TemporaryDirectory()
        cls.log_path = Path(cls._td.name) / "demo.jsonl"
        env = dict(os.environ, TT_LOG=str(cls.log_path))
        cls.proc = subprocess.run(
            [sys.executable, str(EXPERIMENT)], cwd=str(ROOT), env=env,
            capture_output=True, text=True, timeout=600)
        cls.records = parse_jsonl(cls.log_path)
        cls.events = [r["event"] for r in cls.records]

    @classmethod
    def tearDownClass(cls):
        cls._td.cleanup()

    def test_demo_still_exits_zero(self):
        self.assertEqual(
            self.proc.returncode, 0,
            f"stdout tail:\n{self.proc.stdout[-2000:]}\n"
            f"stderr tail:\n{self.proc.stderr[-2000:]}")

    def test_every_record_matches_the_schema(self):
        self.assertGreater(len(self.records), 20)  # a real run logs a lot
        assert_schema(self.records)

    def test_expected_event_flow_in_order(self):
        for ev in ("node.send", "hub.publish", "node.recv", "node.recv_timeout",
                   "moderation.complaint_accepted", "moderation.ban_issued",
                   "hub.ban_applied", "hub.publish_rejected"):
            self.assertIn(ev, self.events, f"missing event {ev}")
        i = self.events.index
        # honest phase: the hub records a frame while publishing it; the
        # node records node.send only once publish returned (a rejected
        # send logs no node.send), then the receiver logs node.recv
        self.assertLess(i("hub.publish"), i("node.send"))
        self.assertLess(i("node.send"), i("node.recv"))
        # moderation: complaints accepted -> ban issued -> ban applied ->
        # the banned node's next publish rejected (WARNING)
        self.assertLess(i("moderation.complaint_accepted"),
                        i("moderation.ban_issued"))
        self.assertLess(i("moderation.ban_issued"), i("hub.ban_applied"))
        self.assertLess(i("hub.ban_applied"), i("hub.publish_rejected"))

    def test_real_field_values(self):
        sends = [r for r in self.records if r["event"] == "node.send"]
        self.assertTrue(sends)
        for r in sends:
            self.assertIn(r["node_id"], ("alice", "bob", "mallory"))
            # qwen4 = channel 1002 (ARCH-9 test-scope switch, issue #53)
            self.assertEqual(r["channel"], 1002)
            self.assertGreaterEqual(r["seq"], 1)
            self.assertGreater(r["n_tokens"], 0)
            self.assertGreater(r["frame_bytes"], 0)
            self.assertIn(r["mode"], ("text", "raw"))
        self.assertTrue([r for r in sends if r["mode"] == "raw"],
                        "rogue send_raw frames must be logged")
        pubs = [r for r in self.records if r["event"] == "hub.publish"]
        self.assertTrue(pubs)
        for r in pubs:
            self.assertIn(r["sender"], ("alice", "bob", "mallory"))
            self.assertGreaterEqual(r["deliveries"], 0)
            self.assertIsNone(r["spool_index"])  # demo hub is in-memory
        recvs = [r for r in self.records if r["event"] == "node.recv"]
        self.assertTrue(recvs)
        self.assertTrue(any(r["sender"] == "alice" for r in recvs))
        self.assertTrue([r for r in self.records
                         if r["event"] == "node.recv_timeout"],
                        "inbox drains must log timeouts")
        accepted = [r for r in self.records
                    if r["event"] == "moderation.complaint_accepted"]
        self.assertEqual(sorted(r["complainant"] for r in accepted),
                         ["alice", "bob"])
        issued = [r for r in self.records if r["event"] == "moderation.ban_issued"]
        self.assertEqual(len(issued), 1)
        self.assertEqual(issued[0]["target"], "mallory")
        self.assertEqual(issued[0]["quorum"], ["alice", "bob"])
        applied = [r for r in self.records if r["event"] == "hub.ban_applied"]
        self.assertEqual(applied[0]["target"], "mallory")
        rejected = [r for r in self.records
                    if r["event"] == "hub.publish_rejected"]
        # Phase 4: the banned rogue's post-ban publish. Phase 5 (A5.4): the
        # strict channel then rejects the replay re-injection and the 0x01
        # downgrade smuggle; strict rejections carry channel_mode="strict".
        self.assertEqual(len(rejected), 3)
        self.assertEqual(rejected[0]["level"], "WARNING")
        self.assertEqual(rejected[0]["sender"], "mallory")
        self.assertEqual(rejected[0]["reason"], "banned")
        self.assertNotIn("channel_mode", rejected[0])
        self.assertEqual([r["reason"] for r in rejected[1:]],
                         ["replay", "unsigned"])
        for r in rejected[1:]:
            self.assertEqual(r["level"], "WARNING")
            self.assertEqual(r["channel"], 1002)
            self.assertEqual(r["channel_mode"], "strict")
            self.assertEqual(r["sender"], "alice")


class TestInProcessSinks(unittest.TestCase):
    """Real nodes, real spool dir, real complaints — through real sinks."""

    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.log_path = Path(self._td.name) / "events.jsonl"

    def tearDown(self):
        ttlog.configure("INFO", enabled=False)

    def _hub_nodes(self, spool=True, extra=()):
        registry = Registry(REGISTRY)
        hub = Hub(spool_dir=self._td.name if spool else None)
        nodes = {}
        for node_id in ("alice", "bob", "mallory") + tuple(extra):
            nodes[node_id] = Node.join(
                write_node_cfg(self._td.name, node_id), registry, hub)
        return registry, hub, nodes

    def test_full_flow_events_on_real_spool(self):
        ttlog.configure("DEBUG", self.log_path)
        registry, hub, nodes = self._hub_nodes(spool=True)
        # honest send while bob is subscribed: spool append + live delivery
        nodes["alice"].send("sync request: job 42 finished")
        # a LATE joiner drains the spool (the A1 path) -> spool.drain event
        carol = Node.join(write_node_cfg(self._td.name, "carol"), registry, hub)
        got = carol.recv(timeout=1.0)
        self.assertIsNotNone(got)
        self.assertEqual(carol.decode(got), "sync request: job 42 finished")
        self.assertIsNone(carol.recv(timeout=0.05))  # real Queue timeout
        # moderation decisions: unregistered + bad-signature complaints (WARNING)
        qb = QuorumBan(quorum_size=2)
        eve = Complaint(channel=1001, target="mallory", reason="noise",
                        evidence={}, complainant="eve").sign(nodes["alice"])
        accepted, _ = qb.file(eve, hub)
        self.assertFalse(accepted)
        bad = Complaint(channel=1001, target="mallory", reason="noise",
                        evidence={}, complainant="alice").sign(nodes["alice"])
        first = "00" if bad.signature[:2] != "00" else "11"
        bad.signature = first + bad.signature[2:]
        accepted, _ = qb.file(bad, hub)
        self.assertFalse(accepted)
        # quorum ban: alice + bob complain for real -> ban issued + applied
        record = None
        for evaluator in ("alice", "bob"):
            comp = Complaint(channel=1001, target="mallory",
                             reason="out-of-distribution token emission",
                             evidence={"rounds": 3},
                             complainant=evaluator).sign(nodes[evaluator])
            accepted, record = qb.file(comp, hub)
            self.assertTrue(accepted)
        self.assertIsNotNone(record)
        hub.apply_ban(record)
        with self.assertRaises(PermissionError):
            nodes["mallory"].send_raw([1, 2, 3])
        # -- now parse what the real run wrote --------------------------
        records = parse_jsonl(self.log_path)
        assert_schema(records)
        events = [r["event"] for r in records]
        for ev in ("node.send", "hub.publish", "spool.append", "spool.drain",
                   "node.recv", "node.recv_timeout",
                   "moderation.complaint_rejected", "moderation.complaint_accepted",
                   "moderation.ban_issued", "hub.ban_applied",
                   "hub.publish_rejected"):
            self.assertIn(ev, events, f"missing event {ev}")
        appends = [r for r in records if r["event"] == "spool.append"]
        self.assertEqual(appends[0]["sender"], "alice")
        self.assertEqual(appends[0]["index"], 0)
        self.assertGreater(appends[0]["bytes"], 0)
        drains = [r for r in records if r["event"] == "spool.drain"]
        self.assertEqual(drains[0]["node_id"], "carol")
        self.assertEqual(drains[0]["frames"], 1)
        rej = [r for r in records
               if r["event"] == "moderation.complaint_rejected"]
        self.assertEqual(len(rej), 2)
        self.assertEqual({r["reason"] for r in rej},
                         {"complainant not registered on channel",
                          "signature verification failed"})
        issued = [r for r in records if r["event"] == "moderation.ban_issued"][0]
        self.assertEqual(issued["quorum"], ["alice", "bob"])
        self.assertEqual(issued["target"], "mallory")
        rejected = [r for r in records if r["event"] == "hub.publish_rejected"][0]
        self.assertEqual(rejected["level"], "WARNING")
        self.assertEqual(rejected["sender"], "mallory")
        # the banned node's rejected attempt must NOT log a node.send
        self.assertFalse([r for r in records
                          if r["event"] == "node.send" and r["node_id"] == "mallory"],
                         "rejected sends must not log node.send")

    def test_level_threshold_filters_info_events(self):
        ttlog.configure("WARNING", self.log_path)
        registry, hub, nodes = self._hub_nodes(spool=False)
        nodes["alice"].send("should not be logged at WARNING")  # INFO: dropped
        complaint = Complaint(channel=1001, target="bob", reason="x",
                              evidence={}, complainant="eve").sign(nodes["alice"])
        accepted, _ = QuorumBan(quorum_size=2).file(complaint, hub)
        self.assertFalse(accepted)  # eve not registered -> WARNING rejected
        records = parse_jsonl(self.log_path)
        self.assertEqual({r["level"] for r in records}, {"WARNING"})
        self.assertFalse(any(r["event"] == "node.send" for r in records))
        self.assertTrue(any(r["event"] == "moderation.complaint_rejected"
                            for r in records))

    def test_disabled_sink_writes_nothing(self):
        ttlog.configure("INFO", self.log_path)
        ttlog.log_event("before.disable")
        ttlog.configure("INFO", enabled=False)
        ttlog.log_event("after.disable")
        records = parse_jsonl(self.log_path)
        self.assertEqual([r["event"] for r in records], ["before.disable"])

    def test_reconfigure_switches_sink(self):
        other = Path(self._td.name) / "other.jsonl"
        ttlog.configure("INFO", self.log_path)
        ttlog.log_event("to.first")
        ttlog.configure("INFO", other)
        ttlog.log_event("to.second")
        self.assertEqual([r["event"] for r in parse_jsonl(self.log_path)],
                         ["to.first"])
        self.assertEqual([r["event"] for r in parse_jsonl(other)],
                         ["to.second"])

    def test_stderr_sink_emits_valid_jsonl(self):
        buf = io.StringIO()
        old = sys.stderr
        sys.stderr = buf
        try:
            ttlog.configure("INFO")  # path=None -> stderr
            ttlog.log_event("to.stderr", node_id="alice", channel=1001)
        finally:
            sys.stderr = old
            ttlog.configure("INFO", enabled=False)
        rec = json.loads(buf.getvalue())
        self.assertEqual(rec["event"], "to.stderr")
        self.assertEqual(rec["node_id"], "alice")
        assert_schema([rec])

    def test_unknown_level_rejected_loudly(self):
        with self.assertRaises(ValueError):
            ttlog.configure("TRACE")
        with self.assertRaises(ValueError):
            ttlog.configure(25)

    def test_exotic_fields_fall_back_to_str(self):
        class Thing:
            def __str__(self):
                return "THING!"

        ttlog.configure("INFO", self.log_path)
        ttlog.log_event("to.exotic", obj=Thing(), pair=(1, 2))
        rec = parse_jsonl(self.log_path)[0]
        self.assertEqual(rec["obj"], "THING!")
        self.assertEqual(rec["pair"], [1, 2])


if __name__ == "__main__":
    unittest.main()
