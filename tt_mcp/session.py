"""TransportSession — the stateful core behind the token-transport MCP server.

Wraps the proto/ reference implementation into ONE node identity with four
operations (join / send / receive / status). Deliberately free of any MCP
dependency so it can be unit-tested and embedded directly; `tt_mcp.server`
is a thin MCP wire layer on top.

Result contract (uniform across all four operations):
  * success -> a tool-specific dict (never contains an "error" key)
  * failure -> {"error": "<message>"} (expected failures never raise)

The session owns the in-process Hub (prototype scope, spec gap G3): the MCP
server process IS the hub host, and the joined node is one of its subscribers.
"""
from __future__ import annotations

import json
import time
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from tokenizers import Tokenizer

from proto.hub import Hub
from proto.node import Node, NodeError
from proto.registry import Registry, RegistryError


class TransportSession:
    """One hub + at most one joined node, keyed by registry family."""

    MAX_DRAIN = 100  # cap for receive(count=...)

    def __init__(self, registry_path):
        """Load the registry, create the in-process hub, join no node yet."""
        self.registry_path = Path(registry_path)
        self.registry = Registry(self.registry_path)
        # raw registry document (Family dataclass omits vocab_sha256; status
        # surfaces it — v0.2 fingerprint, see spec v0.2 §2)
        self._doc = json.loads(self.registry_path.read_text(encoding="utf-8"))
        self.hub = Hub()
        self.node: Node | None = None
        self.joined_at: float | None = None
        self.sent = 0
        self.received = 0

    # -- join -------------------------------------------------------------
    def join(self, node_id: str, family: str, tokenizer_path) -> dict:
        """Join programmatically, without a config file.

        Verifies the tokenizer file against the registry pin, generates an
        Ed25519 identity, and registers with the hub — the same procedure
        as Node.join.
        """
        tok_path = Path(tokenizer_path)
        if not tok_path.exists():
            return {"error": f"tokenizer file not found: {tok_path}"}
        try:
            fam = self.registry.verify_tokenizer(family, tok_path)
        except RegistryError as e:
            return {"error": str(e)}
        tokenizer = Tokenizer.from_file(str(tok_path))
        identity = Ed25519PrivateKey.generate()
        try:
            self.node = Node(node_id, fam.name, tokenizer, identity,
                             self.hub, fam.channel)
        except PermissionError as e:  # banned on this channel
            return {"error": str(e)}
        self.joined_at = time.time()
        self.sent = 0
        self.received = 0
        return {
            "node_id": node_id,
            "family": fam.name,
            "channel": fam.channel,
            "public_key": self.node.public_key_hex,
            "tokenizer_sha256": Registry.sha256_file(tok_path),
            "license": fam.license,
            "vocab_size": fam.vocab_size,
        }

    def join_from_config(self, config_path) -> dict:
        """Join via a node config file (the experiment/demo onboarding surface).

        Same validation path as Node.join: the config/node.example.json shape.
        """
        config_path = Path(config_path)
        try:
            cfg = json.loads(config_path.read_text(encoding="utf-8"))
            node = Node.join(config_path, self.registry, self.hub)
        except (RegistryError, PermissionError, ValueError, KeyError, OSError) as e:
            return {"error": f"{type(e).__name__}: {e}"}
        self.node = node
        self.joined_at = time.time()
        self.sent = 0
        self.received = 0
        return {
            "node_id": node.node_id,
            "family": node.family,
            "channel": node.channel,
            "public_key": node.public_key_hex,
            "config": str(cfg.get("tokenizer", "")) and str(config_path),
        }

    # -- send ---------------------------------------------------------------
    def send(self, text: str | None = None, token_ids: list | None = None) -> dict:
        """Publish text or raw token ids; exactly one of the two is required.

        Text is tokenized with the family tokenizer; raw ids are the
        transport primitive.
        """
        if self.node is None:
            return {"error": "not joined — call join first"}
        if (text is None) == (token_ids is None):
            return {"error": "provide exactly one of: text, token_ids"}
        try:
            if text is not None:
                if not isinstance(text, str):
                    return {"error": "text must be a string"}
                size = self.node.send(text)
                mode = {"mode": "text", "chars": len(text)}
            else:
                if (not isinstance(token_ids, list)
                        or not all(isinstance(t, int) for t in token_ids)):
                    return {"error": "token_ids must be a list of ints"}
                size = self.node.send_raw(token_ids)
                mode = {"mode": "token_ids", "n_tokens": len(token_ids)}
        except (NodeError, PermissionError, ValueError) as e:
            return {"error": f"{type(e).__name__}: {e}"}
        self.sent += 1
        return {
            "frame_bytes": size,
            "seq": self.node._seq,  # per-sender sequence number (advisory in 0x01)
            "channel": self.node.channel,
            **mode,
        }

    # -- receive --------------------------------------------------------------
    def receive(self, count: int = 1, timeout: float = 1.0) -> list | dict:
        """Wait for incoming frames, then drain up to `count` of them.

        Waits up to `timeout` seconds for the first frame, then polls
        quickly (0.05 s) for the rest. Decodes text with the family
        tokenizer. Empty list = nothing arrived.
        """
        if self.node is None:
            return {"error": "not joined — call join first"}
        try:
            count = max(1, min(int(count), self.MAX_DRAIN))
            timeout = max(0.0, float(timeout))
        except (TypeError, ValueError):
            return {"error": "count/timeout must be numbers"}
        out = []
        for i in range(count):
            frame = self.node.recv(timeout=timeout if i == 0 else 0.05)
            if frame is None:
                break
            out.append({
                "sender": frame.sender,
                "channel": frame.channel,
                "seq": frame.seq,
                "n_tokens": len(frame.tokens),
                "tokens": frame.tokens,
                "text": self.node.decode(frame),
                "frame_bytes": frame.size(),
            })
        self.received += len(out)
        return out

    # -- status ----------------------------------------------------------------
    def status(self) -> dict:
        """Return the full session state: node identity, registry, hub counters."""
        fams = {}
        raw_fams = self._doc.get("families", {})
        for name, fam in self.registry.families().items():
            entry = {
                "channel": fam.channel,
                "license": fam.license,
                "vocab_size": fam.vocab_size,
                "sha256": fam.sha256,
            }
            vs = raw_fams.get(name, {}).get("vocab_sha256")
            if vs:
                entry["vocab_sha256"] = vs
            fams[name] = entry
        st = {
            "joined": self.node is not None,
            "registry": {
                "path": str(self.registry_path),
                "registry_version": self.registry.version,
                "families": fams,
            },
            "hub": {
                "channels": {str(ch): subs for ch, subs in self.hub.channels().items()},
                "delivered": self.hub.delivered,
                "rejected": [list(r) for r in self.hub.rejected],
            },
        }
        if self.node is not None:
            st["node"] = {
                "node_id": self.node.node_id,
                "family": self.node.family,
                "channel": self.node.channel,
                "public_key": self.node.public_key_hex,
                "seq": self.node._seq,
                "sent": self.sent,
                "received": self.received,
                "inbox_depth": self.node.inbox.qsize(),
                "uptime_s": round(time.time() - self.joined_at, 1),
            }
        return st
