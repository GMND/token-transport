"""Tests for proto.config — node config validation (ROADMAP item A2).

Every test exercises the real code path (ROADMAP v2 rule: "it compiles" is
never acceptance): real files written to disk and loaded through
``load_node_config``, and the integration class drives the refactored
``Node.join`` against the real registry tokenizer with a real transport
roundtrip.
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from proto.config import ConfigError, NodeConfig, load_node_config
from proto.hub import Hub
from proto.node import Node
from proto.registry import Registry

ROOT = Path(__file__).resolve().parents[1]
REGISTRY = ROOT / "registry" / "registry.json"
TOKENIZER = ROOT / "registry" / "tokenizers" / "qwen3-tokenizer.json"

VALID = {"node_id": "alice", "family": "qwen3", "tokenizer": str(TOKENIZER)}


class TestLoadNodeConfig(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.td = Path(self._td.name)

    def tearDown(self):
        self._td.cleanup()

    def write(self, name, content):
        """Write a REAL file to disk (dict -> JSON, str -> verbatim)."""
        p = self.td / name
        p.write_text(
            content if isinstance(content, str) else json.dumps(content),
            encoding="utf-8",
        )
        return p

    # -- valid ------------------------------------------------------------
    def test_valid_config_loads(self):
        p = self.write("node.json", VALID)
        cfg = load_node_config(p)
        self.assertIsInstance(cfg, NodeConfig)
        self.assertEqual(cfg.node_id, "alice")
        self.assertEqual(cfg.family, "qwen3")
        self.assertEqual(cfg.tokenizer, str(TOKENIZER))
        self.assertEqual(cfg.config_path, p.resolve())
        # absolute tokenizer path passes through unchanged
        self.assertEqual(cfg.tokenizer_path, Path(str(TOKENIZER)))

    def test_relative_tokenizer_resolves_against_config_file(self):
        # the shipped example config uses a relative tokenizer path; loading
        # must resolve it against the config file's directory (real layout:
        # config/node.example.json -> ../registry/tokenizers/...)
        sub = self.td / "cfg"
        sub.mkdir()
        (sub / "tok.json").write_text("{}", encoding="utf-8")
        p = self.write("cfg/node.json", {
            "node_id": "alice", "family": "qwen3", "tokenizer": "tok.json"})
        cfg = load_node_config(p)
        self.assertEqual(cfg.tokenizer, "tok.json")
        self.assertEqual(cfg.tokenizer_path, (sub / "tok.json").resolve())
        self.assertTrue(cfg.tokenizer_path.is_file())

    # -- invalid fixture 1: missing file ------------------------------------
    def test_missing_file_raises(self):
        with self.assertRaises(ConfigError) as cm:
            load_node_config(self.td / "nope.json")
        self.assertIn("file not found", str(cm.exception))

    # -- invalid fixture 2: malformed JSON ----------------------------------
    def test_malformed_json_raises(self):
        p = self.write("bad.json", '{"node_id": "alice",}')  # trailing comma
        with self.assertRaises(ConfigError) as cm:
            load_node_config(p)
        msg = str(cm.exception)
        self.assertIn("invalid JSON", msg)
        self.assertIn("line 1", msg)

    # -- invalid fixture 3: top level is not an object -----------------------
    def test_top_level_not_object_raises(self):
        p = self.write("arr.json", [VALID])
        with self.assertRaises(ConfigError) as cm:
            load_node_config(p)
        self.assertIn("must be an object", str(cm.exception))
        self.assertIn("list", str(cm.exception))

    # -- invalid fixture 4: missing required key -----------------------------
    def test_missing_required_key_raises(self):
        cfg = {k: v for k, v in VALID.items() if k != "family"}
        p = self.write("missing.json", cfg)
        with self.assertRaises(ConfigError) as cm:
            load_node_config(p)
        self.assertIn("missing required key 'family'", str(cm.exception))

    # -- invalid fixture 5: wrong value type ---------------------------------
    def test_wrong_type_raises(self):
        p = self.write("type.json", {**VALID, "family": 7})
        with self.assertRaises(ConfigError) as cm:
            load_node_config(p)
        msg = str(cm.exception)
        self.assertIn("key 'family' must be a string", msg)
        self.assertIn("got int", msg)

    def test_null_value_is_wrong_type(self):
        p = self.write("null.json", {**VALID, "tokenizer": None})
        with self.assertRaises(ConfigError) as cm:
            load_node_config(p)
        self.assertIn("must be a string", str(cm.exception))
        self.assertIn("NoneType", str(cm.exception))

    # -- invalid fixture 6: unknown key (closed schema) ----------------------
    def test_unknown_key_raises(self):
        p = self.write("extra.json", {**VALID, "nickname": "ali"})
        with self.assertRaises(ConfigError) as cm:
            load_node_config(p)
        msg = str(cm.exception)
        self.assertIn("unknown key(s) 'nickname'", msg)
        # the message lists the allowed keys so the fix is obvious
        self.assertIn("node_id", msg)

    # -- all problems reported in ONE pass (operator fixes the file once) ----
    def test_all_problems_reported_together(self):
        p = self.write("multi.json", {"node_id": 5, "nickname": "x"})
        with self.assertRaises(ConfigError) as cm:
            load_node_config(p)
        msg = str(cm.exception)
        for frag in ("missing required key 'family'",
                     "missing required key 'tokenizer'",
                     "key 'node_id' must be a string",
                     "unknown key(s) 'nickname'"):
            self.assertIn(frag, msg)

    # -- ConfigError is catchable as ValueError (session.py contract) --------
    def test_config_error_is_value_error(self):
        p = self.write("t.json", {"node_id": "a"})
        with self.assertRaises(ValueError):
            load_node_config(p)


class TestNodeJoinUsesConfig(unittest.TestCase):
    """Integration: the refactored Node.join goes through proto.config."""

    def setUp(self):
        self.registry = Registry(REGISTRY)
        self.hub = Hub()
        self._td = tempfile.TemporaryDirectory()
        self.td = Path(self._td.name)

    def tearDown(self):
        self._td.cleanup()

    def _write_cfg(self, name, **overrides):
        p = self.td / name
        p.write_text(json.dumps({**VALID, **overrides}), encoding="utf-8")
        return p

    def test_join_with_valid_config_end_to_end(self):
        # real join + real transport roundtrip through the validated config
        alice = Node.join(self._write_cfg("alice.json"), self.registry, self.hub)
        bob = Node.join(self._write_cfg("bob.json", node_id="bob"),
                        self.registry, self.hub)
        self.assertEqual(alice.node_id, "alice")
        self.assertEqual(alice.family, "qwen3")
        text = "A2: config validation, end to end."
        alice.send(text)
        frame = bob.recv(timeout=1.0)
        self.assertIsNotNone(frame)
        self.assertEqual(bob.decode(frame), text)
        self.assertEqual(frame.sender, "alice")

    def test_join_rejects_invalid_config(self):
        # wrong type: must fail with ConfigError, not KeyError/JSONDecodeError
        p = self._write_cfg("bad.json", family=7)
        with self.assertRaises(ConfigError):
            Node.join(p, self.registry, self.hub)

    def test_join_rejects_missing_file(self):
        with self.assertRaises(ConfigError):
            Node.join(self.td / "ghost.json", self.registry, self.hub)

    def test_shipped_example_config_is_valid(self):
        # config/node.example.json (the documented onboarding surface) must
        # load against the real registry tokenizer — a real file in the repo
        cfg = load_node_config(ROOT / "config" / "node.example.json")
        self.assertEqual(cfg.node_id, "alice")
        self.assertEqual(cfg.family, "qwen3")
        self.assertTrue(cfg.tokenizer_path.is_file())


if __name__ == "__main__":
    unittest.main(verbosity=2)
