"""The persistent node identity for the local daemon (item 2.2).

``ottp up`` generates the node identity on first run and reuses it on
every later start: one node config per user state dir, one hub
registration per daemon start. The identity shape is the node-config
schema (proto.config: node_id / family / tokenizer), so the same file
drives both the daemon's own registration and any client that wants to
join as the daemon's node.

Three pieces:

* ``load_or_create_identity(path, family=...)`` — load the node config
  at ``path``; generate it on first run (``node-`` + 16 hex chars; the
  tokenizer value is the bundled marker ``"<bundled:family>"`` — the
  baseline ships inside the package, item 2.1, so no repo clone and no
  download are needed).
* ``load_or_create_key(state_dir)`` — the daemon's registration key
  (Ed25519, persisted at ``<state>/ottp-daemon.key`` with owner-only
  permissions; the file holds the raw PRIVATE key, 64 hex chars —
  credentials never leave the state dir, guardrail 7): the daemon
  registers with this REAL key so the strict gates stay intact and the
  census lists the node.
* ``register_identity(ident, hub, key_hex, registry=None)`` —
  materialise the tokenizer (bundled marker -> shipped file, sha256-
  verified), verify it against the registry pin, and ``hub.join`` with
  the family's ``vocab_sha256`` (§9.4 attestation) + the census
  version/build fields. The wire bytes and the strict-mode gate are
  unchanged — registration is the existing hub join, nothing new.
* ``key_public_hex(key_hex)`` — the public half of a private key hex
  (what the hub registers at join).
"""
from __future__ import annotations

import json
import os
import secrets
from pathlib import Path

from .bundled import resolve_registry_path, resolve_tokenizer_file
from .config import load_node_config
from .registry import Registry
from .ttlog import log_event

#: The bundled-tokenizer marker: "<bundled:family>" in a node config's
#: ``tokenizer`` value means "the shipped baseline for this family"
#: (item 2.1 offline-first; an operator may replace it with a path).
BUNDLED_MARKER = "<bundled:{family}>"


class IdentityError(ValueError):
    """The identity config is missing, unreadable, or violates the shape."""


def identity_tokenizer(ident: dict) -> str:
    """Return the tokenizer value an identity must present at join.

    The bundled marker resolves to the shipped file for the family
    (materialised + sha256-verified in the user state dir). Any other
    value is kept verbatim — an operator-chosen pinned file wins, and a
    missing path selects the bundle at join time (the documented
    onboarding surface is unchanged).
    """
    tok = ident.get("tokenizer")
    if not isinstance(tok, str) or not tok:
        raise IdentityError("identity tokenizer must be a non-empty string")
    if tok.startswith("<bundled:") and tok.endswith(">"):
        fam = tok[len("<bundled:"):-1]
        if fam != ident.get("family"):
            raise IdentityError(
                f"identity family {ident.get('family')!r} disagrees with the "
                f"bundled marker {fam!r}")
        return str(resolve_tokenizer_file(ident["family"], ""))
    return tok


def load_or_create_identity(path, family: str = "qwen4") -> dict:
    """Load the node-config identity at ``path``; create it on first run.

    Returns the validated identity dict (node_id / family / tokenizer).
    A corrupt existing file raises ``IdentityError`` — the identity is
    persistent state, never silently replaced.
    """
    p = Path(path)
    if p.is_file():
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            raise IdentityError(f"identity config {p} is unreadable: {e}")
        if not isinstance(data, dict):
            raise IdentityError(f"identity config {p} is not a JSON object")
        for key in ("node_id", "family", "tokenizer"):
            if not isinstance(data.get(key), str) or not data.get(key):
                raise IdentityError(
                    f"identity config {p} lacks a valid {key!r}")
        return data
    ident = {"node_id": f"node-{secrets.token_hex(8)}",
             "family": family,
             "tokenizer": BUNDLED_MARKER.format(family=family)}
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(ident, indent=1) + "\n", encoding="utf-8")
    os.replace(tmp, p)  # atomic on Windows and POSIX
    log_event("daemon.identity_created", path=str(p),
              node_id=ident["node_id"], family=family)
    return ident


def write_identity(ident: dict, path) -> Path:
    """Write an identity dict as the node-config file at ``path``."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(ident, indent=1) + "\n", encoding="utf-8")
    os.replace(tmp, p)
    return p


def validate_node_config(path):
    """Validate a node-config file (the daemon node config schema)."""
    return load_node_config(path)


def load_or_create_key(state_dir) -> str:
    """Return the daemon's registration key hex; generate it on first run.

    The key is an Ed25519 PRIVATE key (64 raw bytes hex) persisted at
    ``<state>/ottp-daemon.key`` with owner-only permissions where the
    platform supports them. The daemon registers with this REAL key:
    the strict gates stay intact and the hub census lists the node
    (item 2.2 clause 4 — persistent identity). Credentials never leave
    the state dir (guardrail 7); the public half is derived at join
    (``key_public_hex``) and rides the registration, never the wire.
    """
    from cryptography.hazmat.primitives.asymmetric.ed25519 import (
        Ed25519PrivateKey,
    )
    p = Path(state_dir) / "ottp-daemon.key"
    if p.is_file():
        try:
            raw = bytes.fromhex(p.read_text(encoding="utf-8").strip())
        except (OSError, ValueError) as e:
            raise IdentityError(f"daemon key {p} is unreadable: {e}")
        if len(raw) != 32:
            raise IdentityError(
                f"daemon key {p} is not a 32-byte Ed25519 private key")
        return raw.hex()
    identity = Ed25519PrivateKey.generate()
    key_hex = identity.private_bytes_raw().hex()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(key_hex + "\n", encoding="utf-8")
    try:
        os.chmod(p, 0o600)  # owner-only where the platform allows it
    except OSError:
        pass
    log_event("daemon.key_created", path=str(p))
    return key_hex


def key_public_hex(key_hex: str) -> str:
    """Return the public half of an Ed25519 private key hex."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import (
        Ed25519PrivateKey,
    )
    try:
        priv = Ed25519PrivateKey.from_private_bytes(bytes.fromhex(key_hex))
    except (ValueError, TypeError) as e:
        raise IdentityError(f"not a valid Ed25519 private key: {e}")
    return priv.public_key().public_bytes_raw().hex()


def register_identity(ident: dict, hub, key_hex: str, registry=None) -> dict:
    """Register the identity on ``hub`` and return the registration record.

    Materialises the tokenizer (bundled marker -> shipped file),
    verifies it against the registry pin, and joins with the family's
    ``vocab_sha256`` (§9.4 attestation) + the daemon key + the census
    version/build fields (7784316117 §2). ``registry`` defaults to the
    resolved baseline (item 2.1: the daemon needs no repo clone).
    Returns the registration record (node_id, channel, family,
    version, build) — informational; the hub holds the truth.
    """
    from .node import resolve_build_id, resolve_node_version
    reg = registry if registry is not None else Registry(
        resolve_registry_path(None))
    tok = identity_tokenizer(ident)
    fam = reg.verify_tokenizer(ident["family"], tok)
    version = resolve_node_version()
    build = resolve_build_id()
    hub.join(ident["node_id"], fam.channel, key_public_hex(key_hex),
             vocab_sha256=fam.vocab_sha256,
             node_version=version, build_id=build)
    log_event("daemon.identity_registered", node_id=ident["node_id"],
              channel=fam.channel, family=fam.name)
    return {"node_id": ident["node_id"], "channel": fam.channel,
            "family": fam.name, "version": version, "build": build}
