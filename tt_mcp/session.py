"""TransportSession — the stateful core behind the ottp MCP server.

Wraps the proto/ reference implementation into ONE node identity with four
operations (join / send / receive / status). Deliberately free of any MCP
dependency so it can be unit-tested and embedded directly; `tt_mcp.server`
is a thin MCP wire layer on top.

Result contract (uniform across all four operations):
  * success -> a tool-specific dict (never contains an "error" key)
  * failure -> {"error": "<message>"} (expected failures never raise)

The session owns the hub: by default an in-process Hub (prototype scope,
spec gap G3 — the MCP server process IS the hub host), or — via the
``hub_addr`` option (issue #68, ROADMAP B3-(a)) — an INDEPENDENT localhost
hub process reached over the loopback JSONL transport (``proto.transport``),
the shape the CLI's ``--hub`` flag drives. Either way the joined node is
one of its subscribers and the code paths are the same.
"""
from __future__ import annotations

import json
import time
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from tokenizers import Tokenizer

from proto.bundled import resolve_tokenizer_file
from proto.hub import Hub
from proto.node import Node, NodeError
from proto.registry import Registry, RegistryError
from proto.transport import HubClient, TransportError, parse_hub_addr


class TransportSession:
    """One hub + at most one joined node, keyed by registry family."""

    MAX_DRAIN = 100  # cap for receive(count=...)

    def __init__(self, registry_path, hub_addr=None, hub=None):
        """Load the registry, attach the hub, join no node yet.

        ``hub_addr`` ("HOST:PORT") attaches the session to an INDEPENDENT
        localhost hub process over the loopback JSONL transport (issue
        #68, ROADMAP B3-(a)); ``None`` (the default) keeps the in-process
        hub (prototype scope, spec gap G3) — the MCP server's shape.
        ``hub`` accepts a pre-built hub object (any HubClient/Hub): when
        given it wins over ``hub_addr`` — the auto-start hook
        (proto.autostart, OD-ALLINONE-01 item 2.3) builds the hub that
        way; ``hub_addr`` is kept on the session for the status surface.
        """
        self.registry_path = Path(registry_path)
        self.registry = Registry(self.registry_path)
        self.hub_addr = hub_addr
        if hub is not None:
            self.hub = hub
        elif hub_addr is not None:
            host, port = parse_hub_addr(hub_addr)
            self.hub = HubClient.connect(host, port)
        else:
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
        as Node.join. A ``tokenizer_path`` that names no file on disk selects
        the tokenizer BUNDLED in the package for ``family`` (OD-ALLINONE-01
        item 2.1): the MCP tool surface stays usable from an installed wheel
        with no repo clone, and the pin check is unchanged.
        """
        try:
            # ValueError covers the no-bundle-for-family case (the resolver
            # avoids a circular import with proto.registry and raises a
            # ValueError carrying the "RegistryError:" classifier prefix).
            tok_path = resolve_tokenizer_file(family, tokenizer_path)
        except (RegistryError, ValueError) as e:
            return {"error": str(e)}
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
        except TransportError as e:   # hub-process connection failed
            return {"error": f"{type(e).__name__}: {e}"}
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
        except (RegistryError, PermissionError, ValueError, KeyError,
                OSError, TransportError) as e:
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
        except (NodeError, PermissionError, ValueError, TransportError) as e:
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
        for name, fam in self.registry.families().items():
            entry = {
                "channel": fam.channel,
                "license": fam.license,
                "vocab_size": fam.vocab_size,
                "sha256": fam.sha256,
            }
            # v0.2 fingerprint (spec v0.2 §2), exposed on Family since #39
            # and recorded in the hub's §9.4 attestation at join time
            if fam.vocab_sha256:
                entry["vocab_sha256"] = fam.vocab_sha256
            fams[name] = entry
        try:
            channels = {str(ch): subs
                        for ch, subs in self.hub.channels().items()}
            channels_error = None
        except TransportError as e:
            # a hub-process session whose hub died: report, don't crash
            channels = {}
            channels_error = f"TransportError: {e}"
        # Active-node census (owner instruction 7784316117 §2 items 8-10):
        # the hub's per-channel live-node count + reported version/build.
        # Best-effort like ``channels``: a dead hub reports, not crashes.
        census, census_error = {}, None
        try:
            census = {str(ch): rec for ch, rec in self.hub.census().items()}
        except (TransportError, AttributeError) as e:
            census_error = f"{type(e).__name__}: {e}"
        hub_view = {
            "channels": channels,
            "census": census,
            "delivered": self.hub.delivered,
            "rejected": [list(r) for r in self.hub.rejected],
        }
        if channels_error is not None:
            hub_view["channels_error"] = channels_error
        if census_error is not None:
            hub_view["census_error"] = census_error
        st = {
            "joined": self.node is not None,
            "registry": {
                "path": str(self.registry_path),
                "registry_version": self.registry.version,
                "families": fams,
            },
            "hub": hub_view,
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
