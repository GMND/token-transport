"""Behavior tests for the qwen4 test-scope switch (issue #53, ARCH-9).

Complements the qwen4 unit coverage in test_node_hub.py by pinning the DEMO
EXPERIMENT surface to qwen4 (ROADMAP rule 4: every item ships a behavior
test — real byte roundtrips on the qwen4 family): the experiment module's
tokenizer pin + the node configs it generates, and a real
send -> hub -> recv -> decode roundtrip on the qwen4 channel using those
generated configs.
"""
import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from proto.hub import Hub
from proto.node import Node
from proto.registry import Registry

ROOT = Path(__file__).resolve().parents[1]
REGISTRY = ROOT / "registry" / "registry.json"
QWEN4_TOKENIZER = ROOT / "registry" / "tokenizers" / "qwen4-tokenizer.json"


def load_experiment():
    """Import experiment/run_experiment.py as a module (main() is guarded)."""
    path = ROOT / "experiment" / "run_experiment.py"
    spec = importlib.util.spec_from_file_location("run_experiment", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestExperimentSurfaceIsQwen4(unittest.TestCase):
    def setUp(self):
        self.exp = load_experiment()

    def test_tokenizer_path_pins_qwen4(self):
        self.assertEqual(self.exp.TOKENIZER_PATH.resolve(),
                         QWEN4_TOKENIZER.resolve())

    def test_write_node_config_emits_qwen4(self):
        with tempfile.TemporaryDirectory() as td:
            path = self.exp.write_node_config(Path(td), "alice")
            cfg = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(cfg["node_id"], "alice")
            self.assertEqual(cfg["family"], "qwen4")
            self.assertEqual(Path(cfg["tokenizer"]), QWEN4_TOKENIZER)


class TestQwen4RealByteRoundtrip(unittest.TestCase):
    """Join + transport driven by the experiment's own generated configs."""

    def setUp(self):
        self.exp = load_experiment()
        self.registry = Registry(REGISTRY)
        self.hub = Hub()
        self.fam = self.registry.family("qwen4")
        self._td = tempfile.TemporaryDirectory()
        self.td = Path(self._td.name)

    def tearDown(self):
        self._td.cleanup()

    def _join(self, node_id):
        cfg_path = self.exp.write_node_config(self.td, node_id)
        return Node.join(cfg_path, self.registry, self.hub)

    def test_join_lands_on_the_qwen4_registry_channel(self):
        alice = self._join("alice4")
        self.assertEqual(alice.channel, self.fam.channel)
        self.assertIn("alice4", self.hub.channels()[self.fam.channel])

    def test_text_roundtrip_bit_exact_on_qwen4(self):
        alice = self._join("alice4")
        bob = self._join("bob4")
        text = ("qwen4 scope check: real byte roundtrip through the hub "
                "on the experiment's generated config.")
        size = alice.send(text)
        self.assertGreater(size, 0)
        got = bob.recv(timeout=1.0)
        self.assertIsNotNone(got, "no frame delivered")
        self.assertEqual(bob.decode(got), text)
        # the delivered frame carries exactly the sender's token ids
        # on the qwen4 channel (no re-tokenization loss)
        self.assertEqual(got.sender, "alice4")
        self.assertEqual(got.channel, self.fam.channel)
        self.assertEqual(got.tokens, alice.tokenizer.encode(text).ids)


if __name__ == "__main__":
    unittest.main(verbosity=2)
