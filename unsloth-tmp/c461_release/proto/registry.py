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

from . import bundled as _bundled


class RegistryError(ValueError):
    """Raised for unknown families or hash mismatches."""


@dataclass(frozen=True)
class Family:
    """One pinned tokenizer family: name, channel, license, and the SHA-256 pin.

    ``sha256`` is the hash of the official tokenizer file a node must
    present at join time (spec v0.1 §2); ``tokenizer_path`` is resolved
    relative to the registry file's directory. ``vocab_sha256`` is the
    canonical vocab fingerprint of the pinned file (spec v0.2 §2 — on
    every registry entry since ``registry_version`` 0.2); exposed for the
    spec v0.3 §9.4 join-time attestation record (issue #39). It never
    replaces ``sha256`` at join time (§2 semantics).
    """

    name: str
    channel: int
    license: str
    sha256: str
    vocab_size: int
    tokenizer_path: str
    vocab_sha256: str = ""
    source: str = ""
    retrieved: str = ""


class Registry:
    """Loader and verifier for registry.json (spec v0.1 §2).

    Reads the pinned family table once and verifies presented tokenizer
    files against the SHA-256 pins — access control over *which model
    families* may connect, never over what a node says.

    The document itself is resolved by ``bundled.resolve_registry_path``
    (owner directive OD-ALLINONE-01 item 2.1): an explicit path, then
    ``OTTP_REGISTRY``, then ``./registry/registry.json``, then the baseline
    shipped inside the package — so an installed wheel reads the same family
    table with no repo clone and no network.
    """

    def __init__(self, path=None):
        """Load and parse a registry JSON document.

        ``path`` None resolves through ``bundled.resolve_registry_path``
        (explicit -> ``OTTP_REGISTRY`` -> ``./registry/registry.json`` ->
        the shipped baseline). Family ``tokenizer_path`` entries resolve
        relative to the registry file's directory.
        """
        self.path = _bundled.resolve_registry_path(path)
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
                # An absolute entry passes through; a relative one resolves
                # against the registry file's directory (unchanged semantics).
                tokenizer_path=str(Path(entry["tokenizer_file"])
                                   if Path(entry["tokenizer_file"]).is_absolute()
                                   else base / entry["tokenizer_file"]),
                vocab_sha256=str(entry.get("vocab_sha256", "")).lower(),
                source=entry.get("source", ""),
                retrieved=entry.get("retrieved", ""),
            )

    def family(self, name: str) -> Family:
        """Return the Family for ``name``; RegistryError if unknown."""
        try:
            return self._families[name]
        except KeyError:
            raise RegistryError(f"unknown tokenizer family: {name!r}")

    def families(self) -> dict:
        """Return a copy of the full {name: Family} table."""
        return dict(self._families)

    @staticmethod
    def sha256_file(path) -> str:
        """Return the hex SHA-256 of a file (streamed in 1 MiB chunks)."""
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
