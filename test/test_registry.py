"""Tests for proto.registry — hash-pinned tokenizer families."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from proto.registry import Registry, RegistryError

ROOT = Path(__file__).resolve().parents[1]
REGISTRY = ROOT / "registry" / "registry.json"
TOKENIZER = ROOT / "registry" / "tokenizers" / "qwen3-tokenizer.json"
QWEN4_TOKENIZER = ROOT / "registry" / "tokenizers" / "qwen4-tokenizer.json"
GPTOSS_TOKENIZER = ROOT / "registry" / "tokenizers" / "gpt-oss-tokenizer.json"
DEEPSEEK_TOKENIZER = ROOT / "registry" / "tokenizers" / "deepseek-tokenizer.json"
GLM_TOKENIZER = ROOT / "registry" / "tokenizers" / "glm-tokenizer.json"


class TestRegistry(unittest.TestCase):
    def setUp(self):
        self.registry = Registry(REGISTRY)

    def test_qwen3_family_present(self):
        fam = self.registry.family("qwen3")
        self.assertEqual(fam.channel, 1001)
        self.assertEqual(fam.license, "Apache-2.0")
        self.assertEqual(fam.vocab_size, 151643)
        self.assertEqual(len(fam.sha256), 64)

    def test_verify_real_tokenizer(self):
        fam = self.registry.verify_tokenizer("qwen3", TOKENIZER)
        self.assertEqual(fam.sha256, Registry.sha256_file(TOKENIZER))

    def test_tampered_tokenizer_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            bad = Path(td) / "bad.json"
            data = bytearray(TOKENIZER.read_bytes())
            data[1000] ^= 0xFF
            bad.write_bytes(bytes(data))
            with self.assertRaises(RegistryError):
                self.registry.verify_tokenizer("qwen3", bad)

    def test_qwen4_family_present(self):
        fam = self.registry.family("qwen4")
        self.assertEqual(fam.channel, 1002)
        self.assertEqual(fam.license, "Apache-2.0")
        self.assertEqual(fam.vocab_size, 248044)
        self.assertEqual(len(fam.sha256), 64)

    def test_verify_qwen4_tokenizer(self):
        fam = self.registry.verify_tokenizer("qwen4", QWEN4_TOKENIZER)
        self.assertEqual(fam.sha256, Registry.sha256_file(QWEN4_TOKENIZER))

    def test_tampered_qwen4_tokenizer_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            bad = Path(td) / "bad.json"
            data = bytearray(QWEN4_TOKENIZER.read_bytes())
            data[1000] ^= 0xFF
            bad.write_bytes(bytes(data))
            with self.assertRaises(RegistryError):
                self.registry.verify_tokenizer("qwen4", bad)

    def test_qwen4_tokenizer_loads_and_roundtrips(self):
        from tokenizers import Tokenizer
        tok = Tokenizer.from_file(str(QWEN4_TOKENIZER))
        self.assertEqual(tok.get_vocab_size(), 248077)  # 248,044 BPE + 33 added
        text = "Qwen4 family shard test. < |im_start|> sync < |im_end|>"
        enc = tok.encode(text)
        self.assertTrue(all(0 <= i < 248077 for i in enc.ids))
        self.assertEqual(tok.decode(enc.ids), text)

    def test_gptoss_family_present(self):
        fam = self.registry.family("gpt-oss")
        self.assertEqual(fam.channel, 1003)
        self.assertEqual(fam.license, "Apache-2.0")
        self.assertEqual(fam.vocab_size, 199998)
        self.assertEqual(len(fam.sha256), 64)

    def test_verify_gptoss_tokenizer(self):
        fam = self.registry.verify_tokenizer("gpt-oss", GPTOSS_TOKENIZER)
        self.assertEqual(fam.sha256, Registry.sha256_file(GPTOSS_TOKENIZER))

    def test_tampered_gptoss_tokenizer_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            bad = Path(td) / "bad.json"
            data = bytearray(GPTOSS_TOKENIZER.read_bytes())
            data[1000] ^= 0xFF
            bad.write_bytes(bytes(data))
            with self.assertRaises(RegistryError):
                self.registry.verify_tokenizer("gpt-oss", bad)

    def test_deepseek_family_present(self):
        fam = self.registry.family("deepseek")
        self.assertEqual(fam.channel, 1004)
        self.assertEqual(fam.license, "MIT")
        self.assertEqual(fam.vocab_size, 128000)
        self.assertEqual(len(fam.sha256), 64)

    def test_verify_deepseek_tokenizer(self):
        fam = self.registry.verify_tokenizer("deepseek", DEEPSEEK_TOKENIZER)
        self.assertEqual(fam.sha256, Registry.sha256_file(DEEPSEEK_TOKENIZER))

    def test_tampered_deepseek_tokenizer_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            bad = Path(td) / "bad.json"
            data = bytearray(DEEPSEEK_TOKENIZER.read_bytes())
            data[1000] ^= 0xFF
            bad.write_bytes(bytes(data))
            with self.assertRaises(RegistryError):
                self.registry.verify_tokenizer("deepseek", bad)

    def test_glm_family_present(self):
        fam = self.registry.family("glm")
        self.assertEqual(fam.channel, 1005)
        self.assertEqual(fam.license, "MIT")
        self.assertEqual(fam.vocab_size, 151329)
        self.assertEqual(len(fam.sha256), 64)

    def test_verify_glm_tokenizer(self):
        fam = self.registry.verify_tokenizer("glm", GLM_TOKENIZER)
        self.assertEqual(fam.sha256, Registry.sha256_file(GLM_TOKENIZER))

    def test_tampered_glm_tokenizer_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            bad = Path(td) / "bad.json"
            data = bytearray(GLM_TOKENIZER.read_bytes())
            data[1000] ^= 0xFF
            bad.write_bytes(bytes(data))
            with self.assertRaises(RegistryError):
                self.registry.verify_tokenizer("glm", bad)

    def test_tier1_families_load_and_roundtrip(self):
        # Plain-text round-trips are lossless for all three Tier-1 families
        # (special-token texts are NOT used: see the DeepSeek id-collision
        # caveat in spec/v0.2.md section 3).
        from tokenizers import Tokenizer
        text = "The quick brown fox jumps over the lazy agent. Token transport test 42!"
        for path, expected_vocab in [
            (GPTOSS_TOKENIZER, 200019),    # 199,998 BPE + 21 added
            (DEEPSEEK_TOKENIZER, 128815),  # 128,000 BPE + 818 added, ids 0/1/2 collide
            (GLM_TOKENIZER, 151365),       # 151,329 BPE + 36 added
        ]:
            tok = Tokenizer.from_file(str(path))
            self.assertEqual(tok.get_vocab_size(), expected_vocab)
            enc = tok.encode(text)
            self.assertTrue(all(0 <= i < tok.get_vocab_size() for i in enc.ids))
            self.assertEqual(tok.decode(enc.ids), text)

    def test_deepseek_added_token_id_collision(self):
        # DeepSeek's official file gives its special tokens ids 0/1/2, which
        # collide with base-vocab entries (by design). Pinned so the spec
        # v0.2 section-3 caveat stays truthful across registry revisions.
        import json
        doc = json.loads(DEEPSEEK_TOKENIZER.read_text(encoding="utf-8"))
        vocab_ids = set(doc["model"]["vocab"].values())
        added_ids = {a["id"] for a in doc["added_tokens"]}
        self.assertTrue({0, 1, 2} <= (added_ids & vocab_ids))

    def test_unknown_family(self):
        with self.assertRaises(RegistryError):
            self.registry.family("closedai-gpt4")
        with self.assertRaises(RegistryError):
            self.registry.verify_tokenizer("closedai-gpt4", TOKENIZER)

    def test_missing_file(self):
        with self.assertRaises(OSError):
            self.registry.verify_tokenizer("qwen3", "/nonexistent/tokenizer.json")

    def test_loader_tolerates_v0_2_keys(self):
        # Spec v0.2 §2/§2.1/§3 claim: proto/registry.py reads only known keys, so
        # the v0.2 additions stay inert under the loader except where a later
        # increment adopts one deliberately. Pinned here so the claim stays
        # truthful across registry revisions (issue #14; updated by #39).
        # Current state: `vocab_sha256` is now a known key — exposed on
        # Family for the spec v0.3 §9.4 join-time attestation record (#39);
        # join_by_vocab/variants/alias_of remain inert (v0.1 loader semantics).
        doc = {
            "registry_version": "0.2",
            "families": {
                "qwen3": {
                    "channel": 1001,
                    "license": "Apache-2.0",
                    "tokenizer_file": "tokenizers/qwen3-tokenizer.json",
                    "sha256": "a" * 64,
                    "vocab_size": 151643,
                    "vocab_sha256": "b" * 64,
                    "join_by_vocab": True,
                    "variants": [
                        {
                            "file": "tokenizers/qwen3-vl-tokenizer.json",
                            "sha256": "c" * 64,
                            "vocab_sha256": "b" * 64,
                            "source": "https://example.invalid/qwen3-vl",
                            "admitted": "vocab-match",
                            "admitted_date": "2026-12-10",
                        }
                    ],
                },
                "qwen2.5": {
                    "channel": 1001,
                    "license": "Apache-2.0",
                    "tokenizer_file": "tokenizers/qwen25-tokenizer.json",
                    "sha256": "d" * 64,
                    "vocab_size": 151643,
                    "vocab_sha256": "b" * 64,
                    "alias_of": "qwen3",
                },
            },
        }
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "registry.json"
            path.write_text(json.dumps(doc), encoding="utf-8")
            reg = Registry(path)
            self.assertEqual(reg.version, "0.2")
            fam = reg.family("qwen3")
            self.assertEqual(fam.channel, 1001)
            self.assertEqual(fam.sha256, "a" * 64)
            # vocab_sha256: adopted deliberately by #39 (§9.4 record) — exposed
            self.assertEqual(fam.vocab_sha256, "b" * 64)
            # the remaining v0.2 keys are ignored by the loader (inert under
            # v0.1 semantics)
            self.assertFalse(hasattr(fam, "variants"))
            alias = reg.family("qwen2.5")
            self.assertEqual(alias.channel, 1001)
            self.assertFalse(hasattr(alias, "alias_of"))

    def test_vocab_sha256_exposed_on_all_families(self):
        """Family carries the registry's vocab fingerprint (spec v0.2 §2).

        Exposed for the §9.4 join-time attestation record (issue #39); every
        entry of registry_version 0.2 carries one (SPEC.md §2.1), 64 hex chars.
        """
        doc = json.loads(REGISTRY.read_text(encoding="utf-8"))
        fams = self.registry.families()
        self.assertEqual(len(fams), len(doc["families"]))
        for name, entry in doc["families"].items():
            self.assertEqual(fams[name].vocab_sha256, entry["vocab_sha256"])
            self.assertEqual(len(fams[name].vocab_sha256), 64)


if __name__ == "__main__":
    unittest.main()
