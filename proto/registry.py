"""Tokenizer-family registry (spec v0.1 section 2).

The registry pins allowed tokenizer families by the SHA-256 hash of the
official tokenizer file. A node presents its tokenizer file at join time;
the registry verifies the hash before granting access to the family
channel. Only permissively-licensed releases are listed (Qwen Apache-2.0,
DeepSeek MIT, Mistral Apache-2.0, ...); closed-lab tokenizers are excluded
by design because they are not redistributable.

This is access control over *which model family* may connect — never over
*what a node says*. Content moderation is a separate, peer-driven layer
(see moderation.py).
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path


class RegistryError(ValueError):
    """Raised for unknown families or hash mismatches."""


@dataclass(frozen=True)
class Family:
    name: str
    channel: int
    license: str
    sha256: str
    vocab_size: int
    tokenizer_path: str
    source: str = ""
    retrieved: str = ""


class Registry:
    def __init__(self, path):
        self.path = Path(path)
        doc = json.loads(self.path.read_text(encoding="utf-8"))
        self.version = doc.get("registry_version", "0")
        self._families = {}
        base = self.path.parent
        for name, entry in doc.get("families", {}).items():
            self._families[name] = Family(
                name=name,
                channel=int(entry["channel"]),
                license=entry["license"],
                sha256=entry["sha256"].lower(),
                vocab_size=int(entry["vocab_size"]),
                tokenizer_path=str(base / entry["tokenizer_file"]),
                source=entry.get("source", ""),
                retrieved=entry.get("retrieved", ""),
            )

    def family(self, name: str) -> Family:
        try:
            return self._families[name]
        except KeyError:
            raise RegistryError(f"unknown tokenizer family: {name!r}")

    def families(self) -> dict:
        return dict(self._families)

    @staticmethod
    def sha256_file(path) -> str:
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()

    def verify_tokenizer(self, family_name: str, tokenizer_path) -> Family:
        """Verify a presented tokenizer file against the pinned hash."""
        fam = self.family(family_name)
        actual = self.sha256_file(tokenizer_path)
        if actual != fam.sha256:
            raise RegistryError(
                f"tokenizer hash mismatch for family {family_name!r}: "
                f"expected {fam.sha256}, got {actual}"
            )
        return fam
