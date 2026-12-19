"""Node: the unit that joins the network (spec v0.1 sections 2 and 4).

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

The file is validated by ``proto.config.load_node_config`` (ROADMAP item A2):
closed schema (exactly these three keys), string types, and paths resolved
against the config file — any deviation raises ``ConfigError`` before the
registry or the hub is touched.

Join procedure:
  1. resolve the tokenizer file — the config's path when it exists, else the
     tokenizer BUNDLED in the package for that family (item 2.1: an installed
     wheel joins with no repo clone and no download; the pinned bytes are the
     same, so the pin check below is unchanged)
  2. verify the presented tokenizer file against the registry hash
  3. generate an Ed25519 identity keypair (prototype: in-memory;
     production: key custody is the operator's problem)
  4. register with the hub on the family channel — the registration is
     the spec v0.3 §9.4 attestation record ``(channel, node_id) →
     (public_key_hex, vocab_sha256)``; ``Node.join`` passes the
     family's registry fingerprint through (issue #39)

A node can send either text (tokenized with its family tokenizer) or
raw token ids (the transport primitive — and the rogue's weapon).

Active-node census (owner instruction 7784316117 §2, items 7-15): a node
reports its own version and build at join time. ``Node.join`` reads them
from the environment (``OTTP_NODE_VERSION`` / ``OTTP_NODE_BUILD``) and
passes them through; a node that reports neither is recorded by the hub as
``"unknown"`` (item 12: an old node stays joinable). The report is
census-only — it never changes the frame bytes or the strict-mode gate.

Signing (spec v0.3, ROADMAP A5.2): every node holds the Ed25519 identity
key registered with the hub at join time. ``sign_frame(prefix)`` signs a
frame signature base (spec v0.3 §2.2: the exact transmitted prefix, built
by ``proto.framing.frame_v2_prefix``). ``send(..., signed=True)`` — or a
channel marked "strict" via ``set_channel_mode`` — emits a v0.2
signed-manifest frame; the signature covers exactly the bytes that go on
the wire. Hub-side enforcement of strict channels ships in ROADMAP
A5.3 (``proto/hub.py``: strict channels reject unsigned frames,
unregistered senders, bad signatures, and stale/replayed ``seq`` —
spec v0.3 §8.2/§9); legacy channels keep the v0.1 wire untouched.
"""
from __future__ import annotations

import os
import queue

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from tokenizers import Tokenizer

from .bundled import resolve_tokenizer_file
from .config import load_node_config
from .framing import (VERSION_V2, decode_frame, encode_frame,
                      encode_frame_v2, frame_v2_prefix)
from .registry import Registry
from .ttlog import log_event


class NodeError(RuntimeError):
    """Node-level error type (join/transport failures).

    The prototype code does not raise it directly; the CLI maps it to
    exit code 3 (protocol) and the MCP session layer catches it alongside
    PermissionError/ValueError.
    """


#: Census value for a node that reports no version/build (item 12).
CENSUS_UNKNOWN = "unknown"

#: Environment variables a node build sets to report its version + build.
VERSION_ENV = "OTTP_NODE_VERSION"
BUILD_ENV = "OTTP_NODE_BUILD"

#: Sentinel value of VERSION_ENV that means "this node reports no version"
#: (item 12: an old node stays joinable and the census records unknown).
VERSION_NONE = "none"


def report_disabled(env=None) -> bool:
    """Return True when the operator asked this node to report nothing.

    ``OTTP_NODE_VERSION=none`` is the explicit "no version report" switch
    (item 12): the node still joins, and the hub census records ``unknown``
    for it. Any other value — including an empty one — falls through to the
    normal resolution (environment, then the tree's version of record).
    """
    env = os.environ if env is None else env
    return (env.get(VERSION_ENV) or "").strip().lower() == VERSION_NONE


def resolve_node_version(env=None) -> str:
    """Return the version string this node reports in the hub census.

    Resolution order (item 11): ``OTTP_NODE_VERSION`` first — the build
    system or the operator sets it — then the version of record of this
    tree (``proto.updater.package_version`` reads ``pyproject.toml``, the
    single source under Scheme A). The environment wins, so a build can
    always override the tree.

    Returns ``"unknown"`` when neither source resolves (item 12: an old
    node stays joinable and the hub records it as unknown). The resolver
    never raises: a census field must not break a join.
    """
    env = os.environ if env is None else env
    if report_disabled(env):
        return CENSUS_UNKNOWN
    value = (env.get(VERSION_ENV) or "").strip()
    if value:
        return value
    try:
        from .updater import package_version
        return package_version()
    except Exception:
        return CENSUS_UNKNOWN


def resolve_build_id(env=None) -> str:
    """Return the build identifier this node reports (``OTTP_NODE_BUILD``).

    Empty (-> the hub records ``"unknown"``) when the environment carries
    no build id: a source checkout has no build to report.
    """
    env = os.environ if env is None else env
    if report_disabled(env):
        return CENSUS_UNKNOWN
    return (env.get(BUILD_ENV) or "").strip() or CENSUS_UNKNOWN


def verify_signature(public_key_hex: str, message: bytes, signature_hex: str) -> bool:
    """Verify an Ed25519 signature (hex). Returns False on any failure."""
    try:
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(public_key_hex)).verify(
            bytes.fromhex(signature_hex), message)
        return True
    except (InvalidSignature, ValueError):
        return False


class Node:
    """A joined participant: identity, tokenizer, and inbox on one channel.

    Build instances only via ``Node.join`` (config file + registry hash
    check + hub registration — the module docstring has the full
    procedure). Send with ``send`` (text) or ``send_raw`` (token ids),
    receive with ``recv``/``drain``. Strict channels (A5.2) sign every
    frame as a v0.2 manifest automatically.
    """

    def __init__(self, node_id, family, tokenizer, identity, hub, channel,
                 seq=0, vocab_sha256="", node_version=None, build_id=None):
        """Create a node and join its hub inbox immediately (prefer ``Node.join``).

        ``vocab_sha256`` (the family's registry fingerprint) is passed
        through to the hub's §9.4 attestation record; empty means a
        fingerprint-free registration.

        ``node_version`` / ``build_id`` feed the hub's active-node census
        (owner instruction 7784316117 §2). ``None`` asks the node to
        resolve them itself (``OTTP_NODE_VERSION`` / ``OTTP_NODE_BUILD``,
        then the installed distribution metadata); pass a string to report
        a specific value. Census-only: the wire bytes are unchanged.
        """
        self.node_id = node_id
        self.family = family
        self.tokenizer = tokenizer
        self.identity = identity          # Ed25519PrivateKey
        self.public_key_hex = identity.public_key().public_bytes_raw().hex()
        self.hub = hub
        self.channel = channel
        self._seq = seq
        self._channel_modes = {}   # channel -> "strict"|"legacy" (A5.2 client view)
        version = resolve_node_version() if node_version is None else node_version
        build = resolve_build_id() if build_id is None else build_id
        self.node_version = version
        self.build_id = build
        _join = getattr(hub, "join", None)
        if _join is not None:
            try:
                # Census-capable hub (both shapes since issue #10).
                self.inbox = _join(node_id, channel, self.public_key_hex,
                                   vocab_sha256 or None,
                                   node_version=version, build_id=build)
            except TypeError:
                # An older hub takes 4 arguments: fall back so the node
                # still joins (the census then records "unknown").
                self.inbox = _join(node_id, channel, self.public_key_hex,
                                   vocab_sha256 or None)
        else:
            self.inbox = hub.join(node_id, channel, self.public_key_hex,
                                  vocab_sha256 or None)
        # The hub carries the channel-mode truth (SPEC.md §9.1): sync the
        # client-side send view at join time so "strict channels sign
        # automatically" (A5.2) is reachable from the plain join paths
        # (CLI, MCP server) — issue #69 finding F-257-1. A rejoin re-syncs
        # (the §10(2) migration path: every member re-joins). Both hub
        # shapes (in-process ``Hub``, transport ``HubClient``) expose
        # ``channel_mode``; a mid-session hub-side flip needs a rejoin to
        # be seen — enforcement stays hub-side either way, so a stale view
        # fails loud (reason ``unsigned``), never silent.
        self.set_channel_mode(channel, hub.channel_mode(channel))

    # -- onboarding -----------------------------------------------------
    @classmethod
    def join(cls, config_path, registry: Registry, hub) -> "Node":
        """Onboard a node from a config file — the only supported join path.

        Loads/validates the config (A2), verifies the presented tokenizer
        against the registry hash, generates a fresh Ed25519 identity, and
        registers with the hub on the family channel — the registration
        records the family's ``vocab_sha256`` in the hub's §9.4 attestation
        record (issue #39). Raises ConfigError on a bad config and
        RegistryError on an unknown family or hash mismatch.
        """
        cfg = load_node_config(config_path)

        # 0. the tokenizer file: the config's value when it exists, otherwise
        #    the baseline shipped inside the package (OD-ALLINONE-01 item 2.1 —
        #    an installed node joins with no repo clone, no download)
        tok_path = resolve_tokenizer_file(cfg.family, cfg.tokenizer_path)

        # 1. registry hash check — first line of defense against crude fakes
        fam = registry.verify_tokenizer(cfg.family, tok_path)

        # 2. identity
        identity = Ed25519PrivateKey.generate()

        # 3. tokenizer + hub registration (§9.4: fam.vocab_sha256 rides along)
        tokenizer = Tokenizer.from_file(str(tok_path))
        return cls(cfg.node_id, fam.name, tokenizer, identity, hub,
                   fam.channel, vocab_sha256=fam.vocab_sha256)

    # -- signing ----------------------------------------------------------
    def sign(self, message: bytes) -> str:
        """Return the hex Ed25519 signature over ``message`` (identity key)."""
        return self.identity.sign(message).hex()

    def sign_frame(self, prefix: bytes) -> str:
        """Sign a frame signature base; returns the hex signature (A5.2).

        Per spec v0.3 §2.2 the signature base is the exact transmitted
        prefix — everything before the trailing ``sig_len`` + signature
        block (``proto.framing.frame_v2_prefix`` builds it). Reuses
        ``sign``; the hub verifies against the key registered at join time
        (enforcement ships in ``proto/hub.py``, ROADMAP A5.3).
        """
        return self.sign(bytes(prefix))

    # -- channel modes (client-side send view; hub side: proto/hub.py, A5.3) --
    def set_channel_mode(self, channel: int, mode: str) -> None:
        """Set the send mode for one channel.

        "strict" (ROADMAP A5.3 wording; spec v0.3 §3.1 calls it "auth" —
        both normalize to "strict") signs every frame on that channel as a
        v0.2 manifest; "legacy" keeps the v0.1 wire. Default: "legacy".
        """
        if mode in ("strict", "auth"):
            self._channel_modes[channel] = "strict"
        elif mode == "legacy":
            self._channel_modes[channel] = "legacy"
        else:
            raise ValueError(
                f"unknown channel mode {mode!r} (expected strict|auth|legacy)")

    def channel_mode(self, channel: int) -> str:
        """Return the send mode for a channel (synced from the hub at join)."""
        return self._channel_modes.get(channel, "legacy")

    # -- transport ----------------------------------------------------------
    def _next_seq(self) -> int:
        self._seq += 1
        return self._seq

    def _encode(self, channel: int, ids: list, do_sign: bool) -> bytes:
        """Wire bytes for (channel, ids): v0.1 by default, v0.2 signed manifest.

        When ``do_sign`` the signature covers the EXACT prefix that goes on
        the wire (frame_v2_prefix == head of encode_frame_v2; pinned
        byte-for-byte in test/test_node_signing.py).
        """
        seq = self._next_seq()
        if not do_sign:
            return encode_frame(channel, self.node_id, seq, ids)
        prefix = frame_v2_prefix(channel, self.node_id, seq, ids)
        return encode_frame_v2(channel, self.node_id, seq, ids,
                               bytes.fromhex(self.sign_frame(prefix)))

    def send(self, text: str, channel: int | None = None,
             signed: bool = False) -> int:
        """Tokenize text with the family tokenizer and publish. Returns frame size.

        ``signed=True`` emits a v0.2 signed-manifest frame; channels in
        "strict" mode sign automatically (A5.2).
        """
        ch = self.channel if channel is None else channel
        ids = self.tokenizer.encode(text).ids
        frame = self._encode(ch, ids, signed or self.channel_mode(ch) == "strict")
        decoded = decode_frame(frame)   # publish the wire bytes, decoded
        self.hub.publish(decoded)
        log_event("node.send", node_id=self.node_id, channel=ch, seq=decoded.seq,
                  n_tokens=len(ids), frame_bytes=len(frame), mode="text",
                  signed=decoded.version == VERSION_V2)
        return len(frame)

    def send_raw(self, token_ids: list, channel: int | None = None,
                 signed: bool = False) -> int:
        """Publish raw token ids (transport primitive; rogue path).

        ``signed=True`` emits a v0.2 signed-manifest frame; channels in
        "strict" mode sign automatically (A5.2).
        """
        ch = self.channel if channel is None else channel
        ids = list(token_ids)
        frame = self._encode(ch, ids, signed or self.channel_mode(ch) == "strict")
        decoded = decode_frame(frame)
        self.hub.publish(decoded)
        log_event("node.send", node_id=self.node_id, channel=ch, seq=decoded.seq,
                  n_tokens=len(ids), frame_bytes=len(frame), mode="raw",
                  signed=decoded.version == VERSION_V2)
        return len(frame)

    def recv(self, timeout: float = 1.0):
        """Receive the next frame from the inbox, or None on timeout."""
        try:
            frame = self.inbox.get(timeout=timeout)
        except queue.Empty:
            log_event("node.recv_timeout", node_id=self.node_id,
                      channel=self.channel, timeout=timeout)
            return None
        except Exception as exc:
            log_event("node.recv_error", level="ERROR", node_id=self.node_id,
                      channel=self.channel, error=str(exc))
            return None
        log_event("node.recv", node_id=self.node_id, channel=self.channel,
                  sender=frame.sender, seq=frame.seq, n_tokens=len(frame.tokens))
        return frame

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
        """Return the frame's tokens decoded back to text (family tokenizer)."""
        return self.tokenizer.decode(frame.tokens)
