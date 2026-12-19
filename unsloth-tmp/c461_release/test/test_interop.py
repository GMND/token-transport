"""Cross-family interop tests (issue #11, Cycle 57; adoption pins Cycle 60).

Cycle 57 added these tests under the v0.1 registry schema (fingerprints
computed from the PINNED files, compared against recorded constants). Cycle 60
(issue #12) ADOPTED spec v0.2: registry.json is now registry_version 0.2 with
vocab_sha256 on every entry — TestV02Adoption pins that state end-to-end
(registry value == fingerprint recomputed from the pinned file == SPEC_REFS),
plus the demand-gated deferrals (no alias entries, no variants, no
join_by_vocab). The alias-side files (qwen3.5, qwen2.5, DeepSeek-V3/V3.1) are
still NOT pinned in the repo; their fingerprints were computed 2026-12-10
(Cycle 57) from the official HF releases and are recorded below as constants,
chaining the Cycle 54 vocab-dict-comparison findings to the current pins:

    research/interop-alias-fingerprints-2026-12.md

If a pin is ever replaced, the fingerprint tests fail until the alias chain
is re-verified against the new file.
"""
import hashlib
import json
import random
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from proto.registry import Registry

TOKENIZERS = Path(__file__).resolve().parents[1] / "registry" / "tokenizers"
REGISTRY_PATH = Path(__file__).resolve().parents[1] / "registry" / "registry.json"


# --- spec v0.2 section 2: canonical vocab fingerprint -----------------------

def vocab_sha256(vocab):
    r"""SHA-256 of the canonical serialization of a model.vocab dict.

    Spec v0.2 section 2: sort pairs by id ascending; serialize each as
    compact JSON [token, id] (ensure_ascii=False, separators (",", ":"));
    UTF-8 encode + b"\\n" per line; hash the concatenated byte stream.
    """
    h = hashlib.sha256()
    for token, tid in sorted(vocab.items(), key=lambda kv: kv[1]):
        h.update(
            json.dumps([token, tid], ensure_ascii=False,
                       separators=(",", ":")).encode("utf-8")
            + b"\n"
        )
    return h.hexdigest()


def load_vocab(family):
    path = TOKENIZERS / f"{family}-tokenizer.json"
    doc = json.loads(path.read_text(encoding="utf-8"))
    return doc["model"]["vocab"]


# --- recorded reference values (spec v0.2 section 2 table) -------------------

SPEC_REFS = {
    "qwen3": "2c8b01f54eb1f16e0fb33cd7e38b5c335d870fd98d6c434431aa731e57f84ece",
    "qwen4": "b02c36a79717fe64a09aa2cbb8f3e05c6aa8c0132877ed8d8e9775d8a17f348e",
    "gpt-oss": "b09509e036c44b44d6e0f6c5a1e8a85e84354347999434f75e41caf9aee7ca39",
    "deepseek": "f904c10e19d27b390e445e7566406b0360fbff0de946e214954615d986e79749",
    "glm": "7c8bc2055fcfbdfd263fc4b0a7b48dbde067b6a09d2c24da848ce5067020ce63",
}

# Alias-side files: official HF releases, downloaded + fingerprinted 2026-12-10
# (Cycle 57). NOT pinned in the repo — recorded constants only. The 64-hex
# sha256 pins stay on ONE line (noqa: E501) so they remain greppable against
# registry.json — splitting the literals would break that verification flow.
ALIAS_FILES = {
    "qwen3.5": {
        "source": "https://huggingface.co/Qwen/Qwen3.5-9B/resolve/main/tokenizer.json",
        "file_sha256": "5f9e4d4901a92b997e463c1f46055088b6cca5ca61a6522d1b9f64c4bb81cb42",  # noqa: E501
        "size": 12807982,
        "vocab_entries": 248044,
        "vocab_sha256": "b02c36a79717fe64a09aa2cbb8f3e05c6aa8c0132877ed8d8e9775d8a17f348e",  # noqa: E501
        "alias_of": "qwen4",
    },
    "qwen2.5": {
        "source": "https://huggingface.co/Qwen/Qwen2.5-7B/resolve/main/tokenizer.json",
        "file_sha256": "c0382117ea329cdf097041132f6d735924b697924d6f6fc3945713e96ce87539",  # noqa: E501
        "size": 7031645,
        "vocab_entries": 151643,
        "vocab_sha256": "2c8b01f54eb1f16e0fb33cd7e38b5c335d870fd98d6c434431aa731e57f84ece",  # noqa: E501
        "alias_of": "qwen3",
    },
    "deepseek-v3": {
        "source": "https://huggingface.co/deepseek-ai/DeepSeek-V3/resolve/main/tokenizer.json",
        "file_sha256": "621ac2e32d0dba658404412318818aaa8ce8cda492e59830109d8da6b517fb41",  # noqa: E501
        "size": 7847652,
        "vocab_entries": 128000,
        "vocab_sha256": "f904c10e19d27b390e445e7566406b0360fbff0de946e214954615d986e79749",  # noqa: E501
        "alias_of": "deepseek",
    },
    "deepseek-v3.1": {
        "source": "https://huggingface.co/deepseek-ai/DeepSeek-V3.1/resolve/main/tokenizer.json",
        "file_sha256": "32b34a41212e92f62e859cbbea121ae705a1fabbf157d9acf22d134ecd8dcf70",  # noqa: E501
        "size": 7847578,
        "vocab_entries": 128000,
        "vocab_sha256": "f904c10e19d27b390e445e7566406b0360fbff0de946e214954615d986e79749",  # noqa: E501
        "alias_of": "deepseek",
    },
}


class TestVocabFingerprint(unittest.TestCase):
    """The spec v0.2 section 2 fingerprint definition, pinned by test."""

    def test_pinned_fingerprints_match_spec_refs(self):
        for family, ref in SPEC_REFS.items():
            with self.subTest(family=family):
                self.assertEqual(vocab_sha256(load_vocab(family)), ref)

    def test_fingerprint_independent_of_insertion_order(self):
        vocab = load_vocab("qwen3")
        ref = vocab_sha256(vocab)
        items = list(vocab.items())
        random.Random(42).shuffle(items)
        self.assertEqual(vocab_sha256(dict(items)), ref)
        self.assertEqual(vocab_sha256(dict(reversed(items))), ref)

    def test_fingerprint_sensitive_to_id_change(self):
        vocab = load_vocab("qwen3")
        ref = vocab_sha256(vocab)
        token = next(iter(vocab))
        tampered = dict(vocab)
        tampered[token] = vocab[token] ^ 0xFF  # XOR guarantees a difference
        self.assertNotEqual(tampered[token], vocab[token])
        self.assertNotEqual(vocab_sha256(tampered), ref)

    def test_fingerprint_sensitive_to_token_change(self):
        vocab = load_vocab("qwen3")
        ref = vocab_sha256(vocab)
        token = next(iter(vocab))
        tampered = dict(vocab)
        del tampered[token]
        tampered[token + "x"] = vocab[token]
        self.assertNotEqual(vocab_sha256(tampered), ref)


class TestAliasEquivalence(unittest.TestCase):
    """Recorded alias-side fingerprints must equal the pinned families'.

    The alias files themselves are not in the repo (not pinned); these tests
    chain the Cycle 54 verification to the CURRENT pins: if a pin is replaced,
    the computed fingerprint changes and the test fails.
    """

    def test_qwen35_alias_of_qwen4(self):
        self.assertEqual(
            vocab_sha256(load_vocab("qwen4")), ALIAS_FILES["qwen3.5"]["vocab_sha256"]
        )

    def test_qwen25_alias_of_qwen3(self):
        self.assertEqual(
            vocab_sha256(load_vocab("qwen3")), ALIAS_FILES["qwen2.5"]["vocab_sha256"]
        )

    def test_deepseek_v3_generation_coverage(self):
        pin = vocab_sha256(load_vocab("deepseek"))
        self.assertEqual(pin, ALIAS_FILES["deepseek-v3"]["vocab_sha256"])
        self.assertEqual(pin, ALIAS_FILES["deepseek-v3.1"]["vocab_sha256"])

    def test_alias_recorded_entry_counts(self):
        for name, rec in ALIAS_FILES.items():
            with self.subTest(alias=name):
                self.assertEqual(rec["vocab_entries"], len(load_vocab(rec["alias_of"])))


class TestIdSpaceOverlap(unittest.TestCase):
    """Cross-family id-space overlap sanity bounds.

    Full 10-pair measurement matrix: research/interop-alias-fingerprints-2026-12.md.
    Bounds are deliberately loose — they pin the CHARACTER of the id spaces
    (isolation across families), not exact counts, so legitimate future
    registry changes do not break them.
    """

    @staticmethod
    def _overlap(a, b):
        va, vb = load_vocab(a), load_vocab(b)
        common_tokens = set(va) & set(vb)
        exact = sum(1 for t in common_tokens if va[t] == vb[t])
        common_ids = set(va.values()) & set(vb.values())
        return exact, len(common_ids), len(va), len(vb)

    def test_all_five_fingerprints_distinct(self):
        fps = [vocab_sha256(load_vocab(f)) for f in SPEC_REFS]
        self.assertEqual(len(set(fps)), 5)

    def test_qwen3_id_space_subset_of_qwen4(self):
        _exact, common_ids, n_qwen3, n_qwen4 = self._overlap("qwen3", "qwen4")
        self.assertEqual(common_ids, n_qwen3)  # every qwen3 id exists in qwen4
        self.assertLess(n_qwen3, n_qwen4)

    def test_qwen_generation_ids_reassigned(self):
        exact, _common_ids, _a, _b = self._overlap("qwen3", "qwen4")
        self.assertLess(exact, 1000)  # raw-id transport qwen3<->qwen4 is UNSAFE

    def test_glm_closest_to_qwen3(self):
        exact, _common_ids, _a, _b = self._overlap("qwen3", "glm")
        self.assertGreater(exact, 1000)  # glm shares the most exact ids with qwen3

    def test_deepseek_cross_family_overlap_tiny(self):
        for other in ("qwen3", "qwen4", "gpt-oss", "glm"):
            with self.subTest(other=other):
                exact, _common_ids, _a, _b = self._overlap("deepseek", other)
                self.assertLessEqual(exact, 100)


class TestV02Adoption(unittest.TestCase):
    """Spec v0.2 adoption pins (issue #12, Cycle 60).

    registry.json is now registry_version 0.2 with vocab_sha256 on every
    entry. These tests pin the adoption state end-to-end: registry values
    must equal the fingerprints recomputed from the PINNED files (which
    TestVocabFingerprint already pins to SPEC_REFS). The deferral pins (no
    alias entries, no variants, no join_by_vocab) record the demand-gated
    decisions of the adoption (spec/v0.2.md sections 3 and 5) — if a future
    cycle adds any of them, these tests fail until the adoption decision is
    deliberately re-verified and the tests updated.
    """

    def setUp(self):
        self.doc = json.loads(REGISTRY_PATH.read_text(encoding="utf-8"))

    def test_registry_version_is_0_2(self):
        self.assertEqual(self.doc["registry_version"], "0.2")
        # The real loader reads the real v0.2 registry file without change.
        self.assertEqual(Registry(REGISTRY_PATH).version, "0.2")

    def test_every_entry_carries_vocab_sha256(self):
        self.assertEqual(set(self.doc["families"]), set(SPEC_REFS))
        for name, entry in self.doc["families"].items():
            with self.subTest(family=name):
                self.assertRegex(entry["vocab_sha256"], r"^[0-9a-f]{64}$")
                self.assertEqual(entry["vocab_sha256"], SPEC_REFS[name])

    def test_registry_fingerprints_match_pinned_files(self):
        # End-to-end adoption pin: registry value == fingerprint recomputed
        # from the pinned file. Fails if a pin is replaced without
        # re-verification (same guard as TestVocabFingerprint, one level up).
        for name in SPEC_REFS:
            with self.subTest(family=name):
                self.assertEqual(
                    self.doc["families"][name]["vocab_sha256"],
                    vocab_sha256(load_vocab(name)),
                )

    def test_no_alias_entries_at_adoption(self):
        # Spec v0.2 section 3 adoption decision: alias entries deferred
        # (demand-gated). Equivalence lives in ALIAS_FILES above, not the
        # registry.
        for name, entry in self.doc["families"].items():
            with self.subTest(family=name):
                self.assertNotIn("alias_of", entry)

    def test_no_variants_or_join_by_vocab_at_adoption(self):
        # Spec v0.2 section 2.1: no variants pinned at adoption; join_by_vocab
        # absent = false = v0.1 admission behavior. Both are demand-gated.
        for name, entry in self.doc["families"].items():
            with self.subTest(family=name):
                self.assertNotIn("variants", entry)
                self.assertNotIn("join_by_vocab", entry)


if __name__ == "__main__":
    unittest.main()
