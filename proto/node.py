"""Node: the unit that joins the network (spec v0.1 sections 2 and 5).

Onboarding is deliberately trivial — the Fidonet lesson from issue #7
(round 3): "joining a node must be trivial — one config file plus a
tokenizer from the registry."

    node = Node.join("config/node.example.json", registry, hub)

Config file (JSON):
    {
      "node_id":   "alice",
      "family":    "qwen3",
      "tokenizer": "<path to tokenizer.json>"   # relative to the config file
    }

Join procedure:
  1. verify the presented tokenizer file against the registry hash
  2. generate an Ed25519 identity keypair (prototype: in-memory;
     production: key custody is the operator's problem)
  3. register with the hub on the family channel

A node can send either text (tokenized with its family tokenizer) or
raw token ids (the transport primitive — and the rogue's weapon).
"""
from __future__ import annotations

import json
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from tokenizers import Tokenizer

from .framing import encode_frame, decode_frame
from .registry import Registry, RegistryError


class NodeError(RuntimeError):
    pass


def verify_signature(public_key_hex: str, message: bytes, signature_hex: str) -> bool:
    """Verify an Ed25519 signature (hex). Returns False on any failure."""
    try:
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(public_key_hex)).verify(
            bytes.fromhex(signature_hex), message)
        return True
    except (InvalidSignature, ValueError):
        return False


class Node:
    def __init__(self, node_id, family, tokenizer, identity, hub, channel, seq=0):
        self.node_id = node_id
        self.family = family
        self.tokenizer = tokenizer
        self.identity = identity          # Ed25519PrivateKey
        self.public_key_hex = identity.public_key().public_bytes_raw().hex()
        self.hub = hub
        self.channel = channel
        self._seq = seq
        self.inbox = hub.join(node_id, channel, self.public_key_hex)

    # -- onboarding -----------------------------------------------------
    @classmethod
    def join(cls, config_path, registry: Registry, hub) -> "Node":
        config_path = Path(config_path)
        cfg = json.loads(config_path.read_text(encoding="utf-8"))
        node_id = cfg["node_id"]
        family_name = cfg["family"]
        tokenizer_path = Path(cfg["tokenizer"])
        if not tokenizer_path.is_absolute():
            tokenizer_path = config_path.parent / tokenizer_path

        # 1. registry hash check — first line of defense against crude fakes
        fam = registry.verify_tokenizer(family_name, tokenizer_path)

        # 2. identity
        identity = Ed25519PrivateKey.generate()

        # 3. tokenizer + hub registration
        tokenizer = Tokenizer.from_file(str(tokenizer_path))
        return cls(node_id, fam.name, tokenizer, identity, hub, fam.channel)

    # -- signing ----------------------------------------------------------
    def sign(self, message: bytes) -> str:
        return self.identity.sign(message).hex()

    # -- transport ----------------------------------------------------------
    def _next_seq(self) -> int:
        self._seq += 1
        return self._seq

    def send(self, text: str, channel: int | None = None) -> int:
        """Tokenize text with the family tokenizer and publish. Returns frame size."""
        ch = self.channel if channel is None else channel
        ids = self.tokenizer.encode(text).ids
        frame = encode_frame(ch, self.node_id, self._next_seq(), ids)
        self.hub.publish(decode_frame(frame))   # publish the wire bytes, decoded
        return len(frame)

    def send_raw(self, token_ids: list, channel: int | None = None) -> int:
        """Publish raw token ids (transport primitive; rogue path)."""
        ch = self.channel if channel is None else channel
        frame = encode_frame(ch, self.node_id, self._next_seq(), list(token_ids))
        self.hub.publish(decode_frame(frame))
        return len(frame)

    def recv(self, timeout: float = 1.0):
        """Receive the next frame from the inbox, or None on timeout."""
        try:
            return self.inbox.get(timeout=timeout)
        except Exception:
            return None

    def drain(self):
        """Receive all currently-queued frames."""
        out = []
        while True:
            f = self.recv(timeout=0.05)
            if f is None:
                return out
            out.append(f)

    # -- decode -------------------------------------------------------------
    def decode(self, frame) -> str:
        return self.tokenizer.decode(frame.tokens)
