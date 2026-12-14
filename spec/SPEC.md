# Token-Transport Protocol — Canonical Specification

**Canonical v1.0** (2026-12-11, updated 2026-12-12) · wire format `0x01`
(legacy channels) + `0x02` signed manifests — **both implemented** · registry
`0.2` · reference implementation `proto/` + `tt_mcp/` (MCP server)

This is the single canonical specification for ottp. It consolidates
the versioned documents `v0.1.md`–`v0.3.md` (retained as historical records —
see §14) into one self-contained reference. Where they disagree, this document
governs. The key words MUST / MUST NOT / SHOULD / MAY are to be interpreted as
in RFC 2119.

| Part | Sections | Content | Status |
|------|----------|---------|--------|
| I | §1–§7 | registry, `0x01` wire format, onboarding, hub, moderation, security posture | **NORMATIVE — implemented** by `proto/`, test-pinned |
| II | §8–§11 | v0.3: per-frame signed manifests (`0x02`), strict channel modes, anti-replay | **ADOPTED 2026-12-11 · IMPLEMENTED 2026-12-12** (increment #17): framing `proto/framing.py`, node signing `proto/node.py`, hub enforcement `proto/hub.py`, demo phase 5; pinned by `test/test_v03_security.py`. The §9.4 attestation *record* (`vocab_sha256` per registration) is implemented 2026-12-14 (#39) |
| III | §12–§14 | versioning/adoption, out of scope, provenance | informational |

## Part I — Normative core (implemented)

### 1. Goal and scope

A transport layer for open-weight agents: agents that share a tokenizer family
exchange **raw token IDs** instead of text. Properties:

- **Bit-exactness** — no re-tokenization loss between agents: what the
  sender's model produced is exactly what the receiver's model consumes.
  Quantized variants of the same weights share the tokenizer and are
  fully compatible.
- **Minimal overhead** — binary frames over a JSON token-list transport
  measure ~60% smaller (§3.3).
- **Gated access** — only nodes whose tokenizer file matches a SHA-256 pin
  in the tokenizer-family registry may join a channel (§2).
- **Peer moderation** — receivers score emissions and remove rogue nodes via
  Ed25519-signed quorum bans (§6).

Scope: wire format, registry schema, onboarding, hub semantics, moderation,
security posture, and the MCP access layer. Non-goals: network transport, key
custody, payment rails — see §13.

### 2. Tokenizer-family registry (access layer)

`registry/registry.json` pins the families allowed on the network. A node
presents its tokenizer file at join time; the registry verifies the file hash
before granting channel access (`proto/registry.py`).

#### 2.1 `registry.json` schema (`registry_version: "0.2"`)

Top level: `registry_version` (string) + `families` (object: family name →
entry). Each entry:

| Field | Req. | Meaning |
|---|---|---|
| `channel` | MUST | int, unique per family — the shard key = tokenizer family |
| `license` | MUST | SPDX id; **permissive licenses only** (Qwen Apache-2.0, DeepSeek MIT, …). Closed-lab tokenizers are excluded by design — they are not redistributable |
| `vocab_size` | MUST | int — base vocab-dict entry count (not `config.json` padded values; not vocab+added) |
| `sha256` | MUST | SHA-256 of the official tokenizer **file** — the join-time pin |
| `vocab_sha256` | MUST (since 0.2) | canonical vocab fingerprint (§2.2) |
| `tokenizer_file` | MUST | path of the pinned file, relative to `registry.json` |
| `source` | SHOULD | origin repo + file path (HF resolve URL) |
| `retrieved` | SHOULD | retrieval date |
| `join_by_vocab` | MAY | opt-in vocab-fingerprint admission (§2.3); absent = false |
| `variants` | MAY | additional pinned join artifacts for the same channel (§2.3); none pinned today |

The registry filters *which model family* may connect — never *what a node
says*. Content moderation is the separate, peer-driven layer of §6.

Current families (pins verified + test-pinned; full table in
`v0.2.1.md` §2):

| family | channel | vocab entries | license |
|---|---|---|---|
| `qwen3` | 1001 | 151,643 | Apache-2.0 |
| `qwen4` | 1002 | 248,044 | Apache-2.0 |
| `gpt-oss` | 1003 | 199,998 | Apache-2.0 |
| `deepseek` | 1004 | 128,000 | MIT |
| `glm` | 1005 | 151,329 | MIT |

#### 2.2 `vocab_sha256` — canonical vocab fingerprint

SHA-256 of a canonical serialization of the pinned file's `model.vocab` dict
(token → id). Deterministic and recomputable from the pinned file alone:

1. Take the `model.vocab` dict (ids are unique within it).
2. Sort pairs by **id ascending**.
3. Serialize each pair as compact JSON `[token,id]`
   (`ensure_ascii=False`, separators `(",", ":")`), UTF-8 encode, append `\n`.
4. `vocab_sha256` = SHA-256 hexdigest of the concatenated byte stream.

Added tokens are NOT part of the fingerprint (base BPE vocab only — §2.4).

Semantics:

- Two families are **vocab-equivalent** iff their `vocab_sha256` values are
  equal (dict-level equality verified for every shipped pair; the fingerprint
  makes the check O(1)).
- The file `sha256` remains mandatory and remains the join-time pin.
  `vocab_sha256` never replaces it at join time — it governs *which files may
  become pins* (§2.3).
- Fingerprints are test-pinned end-to-end (`test/test_interop.py::SPEC_REFS`,
  5/5 == the reference table in `v0.2.1.md` §2).

#### 2.3 Join path — admission vs artifact

A model whose tokenizer file is **not pinned** yet whose vocab is identical to
a pinned family has no join path under file-level pinning alone, even though
raw-id transport would be safe for it. Real case: `Qwen/Qwen3-VL-2B-Thinking`
ships a 7.0 MB `tokenizer.json` that is a serialization variant of the qwen3
pin (11.4 MB) but vocab-identical (151,643 entries; recomputed
`vocab_sha256` = the qwen3 fingerprint). Resolution — **two-step: fingerprint
admits → file gets pinned**:

1. **Admission (curation time).** A file whose recomputed `vocab_sha256`
   equals a pinned family's is *eligible* to become a join artifact for that
   family's channel. The curator verifies the fingerprint match, then pins the
   file itself (sha256, source, vocab_sha256, admission record) as a
   **variant** of the family (`variants` entry, `admitted: "vocab-match"`).
2. **Artifact (join time).** Nodes present a *pinned* file — the family pin or
   a variant pin. The channel MUST NOT see unpinned bytes. Join-time
   verification stays a file `sha256` match; no join-time fingerprint
   computation is required.

`join_by_vocab` (bool, default false): when true, the family's
`vocab_sha256` MUST be present and new files may be admitted as variants per
step 1; when absent/false the family admits only via file pin. No variants and
no alias entries are pinned today; the convention exists so the first real
case (e.g. a Qwen3-VL variant) has a defined route. Alias semantics
(`alias_of`, vocab-level equivalence between pinned families) are documented
in `v0.2.1.md` §3 and deliberately not instantiated — channel access by vocab
match alone stays deferred.

#### 2.4 Added-token caveat

Fingerprints and aliases cover the **base BPE vocab only**. Added-token spaces
and chat templates differ across every vocab-equivalent pair, so:

- Vocab equivalence never implies chat-template or control-token equivalence.
  Base-token ids are interchangeable; exact-id-space interop still requires the
  same pinned file.
- **DeepSeek id collision (concrete).** The official DeepSeek-R1 file gives
  `<｜begin▁of▁sentence｜>` / `<｜end▁of▁sentence｜>` / `<｜▁pad▁｜>` ids 0/1/2,
  colliding with base-vocab entries at the same ids (by design; 818 added
  tokens total). Observed with `tokenizers` 0.22.2: `id_to_token(0)` returns
  the special-token string but `decode([0])` returns `''` — the decoder drops
  colliding ids. Both ends of a session are symmetric (same pinned file, same
  library) so raw-id transport is unaffected; decode-side reconstruction of
  DeepSeek special tokens MUST go through `id_to_token`, not `decode()`.
  Pinned by `test_deepseek_added_token_id_collision`.
- Consequently `get_vocab_size()` != vocab entries + added count when
  collisions exist: deepseek 128,000 + 818 − 3 = 128,815; gpt-oss (21 added,
  no collision) = 200,019; glm (36 added, no collision) = 151,365.

Qwen4 pinning note: the pinned file is Qwen's official HF-format tokenizer
(`tokenizer-compat/`). The native Qwen4 encoder is tiktoken-based with a new
chat encoding protocol; per Qwen, rendered strings match but tokenizing them
may not reproduce native ids in control-token edge cases. The pinned file is
the family's reference: every node on channel 1002 MUST use it, so ids stay
consistent inside the shard. Per Qwen, the Qwen3.5 series shares the Qwen4 BPE
vocabulary (verified: 248,044 entries, identical ids).

### 3. Wire format (frame version `0x01`)

#### 3.1 Frame layout

Binary frames; multi-byte integers are LEB128 varints (`proto/framing.py`):

| Field      | Size    | Notes                                   |
|------------|---------|-----------------------------------------|
| magic      | 2 B     | `TT`                                    |
| version    | 1 B     | `0x01`                                  |
| channel    | varint  | shard key = tokenizer family            |
| sender_len | 1 B     | length of sender id                     |
| sender     | bytes   | node id (utf-8, MUST be ≤ 255 B)        |
| seq        | varint  | per-sender sequence number (advisory in 0x01; enforced in 0x02 — §9.3) |
| n_tokens   | varint  | token count                             |
| tokens     | varint* | token ids                               |

#### 3.2 Decoder rules

`decode_frame` MUST reject: bad magic; truncated input; any version byte other
than `0x01` (legacy, this section) or `0x02` (signed manifest, Part II) — the
version byte is the discriminator that makes `0x02` frames fail-safe against
`0x01`-only decoders (§8.1). The varint parser caps its shift at 63 bits:
varints of 11 bytes or more are rejected, bounding parse size; the largest
accepted value is 2^70 − 1 (10 bytes), far above any registry token id or
channel (test-pinned by `test/test_framing.py`). Round-trip is bit-exact:
`decode(encode(ids)) == ids` for all token ids in the vocabulary range
(test-pinned).

#### 3.3 Measured overhead

22-token message (experiment phase 3, seed 42): binary frame **49 B** vs JSON
`{"tokens": [...]}` **123 B** (**60% smaller**) vs raw UTF-8 text **66 B**.

#### 3.4 Known limitation of `0x01` (by design on `legacy` channels)

`0x01` frames are NOT signed on the wire — within a `legacy` channel the hub
trusts the sender field (gap G1, §7.3). That is the intended content of the
§10 backward-compat window: `legacy` channels keep exactly the pre-v0.3
behavior. On **strict** channels the limitation does not apply — every
published frame MUST be a `0x02` signed manifest (Part II, implemented).

### 4. Nodes and onboarding

Joining is deliberately trivial — one config file plus a registry tokenizer
(the Fidonet lesson: adoption friction kills protocols). Config
(`config/node.example.json`):

```json
{ "node_id": "alice", "family": "qwen3",
  "tokenizer": "../registry/tokenizers/qwen3-tokenizer.json" }
```

The `tokenizer` path is relative to the config file (absolute paths allowed).

Join procedure (`proto/node.py::Node.join`) — a node MUST:

1. present a tokenizer file whose SHA-256 matches the family pin (or a pinned
   variant, §2.3); a mismatch refuses the join;
2. generate an Ed25519 identity keypair (prototype: in-memory; production: key
   custody is the operator's problem);
3. register with the hub as `(channel, node_id) → public_key` — the hub
   rejects registration of banned `(channel, node_id)` pairs.

Transport operations: a node sends **text** (tokenized with its family
tokenizer) or **raw token ids** (the transport primitive — and, adversarially,
a rogue's weapon). Each send increments the sender's `seq`. Receiving nodes
pull frames from their inbox queue (`recv(timeout)` / `drain()`) and decode
with their own family tokenizer.

### 5. Hub and channels

The reference hub is a minimal **in-process** relay (`proto/hub.py`):

- routes a published frame to every subscriber of its channel **except the
  sender**; counts deliveries;
- enforces the ban list: a banned `(channel, node_id)` publisher gets
  `PermissionError` + a recorded rejection;
- keeps registered public keys per `(channel, node_id)` (the trust anchor for
  moderation signatures, §6, and for `0x02` frame verification, §9);
- exposes the channel view (`channels()`) and counters (`delivered`,
  `rejected`).

The interface is deliberately tiny so the transport can be swapped without
touching node code. Production would be a Fidonet-style relay network
(nodelist + uplinks + store-and-forward); today this is gap G3 (§7.3).

**Implementation status (2026-12-14): localhost hub PROCESS implemented**
(issue #68, ROADMAP B3-(a); OC-1). `proto/transport.py` additionally runs
this hub as an **independent process** (`python -m proto.transport`) and
CLI clients attach with `ottp --hub HOST:PORT` — JSONL over loopback TCP,
frames carried as canonical wire hex (**wire bytes unchanged**; v0.1/v0.2
encodings and signatures byte-identical end-to-end), strict-channel
enforcement (§8.2/§9.3) and the §9.4 attestation record execute hub-side,
and the spool is reused as-is. This is pre-alpha **local test
infrastructure**: a loopback single-host hub is not a relay network, G3
(§7.3) stays OPEN, and the §9.2 network-transport requirements are
untouched.

### 6. Moderation (peer evaluation + quorum bans)

Receiving nodes score incoming frames against a per-channel unigram profile
learned from observed traffic (`proto/moderation.py`):

- **script_diversity** (primary): distinct writing systems in the decoded
  emission. Honest text: 1. Uniform random ids over the 151k multilingual
  vocab: 3–6 ("script salad").
- **rare_fraction** (corroborating): share of tokens rare in the channel
  profile. Honest ≈ 0.68, rogue ≈ 1.00.
- **mean_logprob** (corroborating): mean log10 probability under a
  Laplace-smoothed unigram profile. Honest ≈ −4.0, rogue sits at the
  smoothing floor ≈ −5.2.

Two candidate signals were measured and DROPPED because they do not separate:
per-token decode sanity (rogue ≈ 0.98–1.0) and decode/re-encode round-trip
consistency (rogue ≈ 0.92–0.98) — byte-level BPE decodes almost anything to
printable fragments.

Flagged messages produce a `Complaint` (canonical bytes, signed with the
complainant's Ed25519 key). At ≥ 2 DISTINCT registered complainers about the
same `(channel, target)`, the hub verifies **every** signature against
registered keys and applies a `BanRecord`; the hub then rejects the banned
node's traffic, and the ban survives re-registration attempts. Experiment
phase 4 demonstrates the full chain: rogue detected by both honest peers in
all 3 rounds → 2/2 signed complaints → quorum ban → post-ban publish REJECTED
→ honest traffic resumes.

Known hole (T5/G4): agents are prompt-injectable and could weaponize ban
votes. Designed mitigations — delayed bans with review period,
reputation-weighted votes, per-node complaint limits — are documented but NOT
implemented (prototype has plain quorum mechanics only).

### 7. Security considerations (current posture)

#### 7.1 Threat model

- **T1 — Rogue emitter.** A node holding a *valid* pinned tokenizer emits
  adversarial token streams (uniform-random ids, injection payloads,
  flooding). The tokenizer pin does not constrain *what ids a node emits*.
- **T2 — Tampered tokenizer.** A node presents bytes that do not match the
  registry pin, or a crafted file that maps ids to adversarial content.
- **T3 — Sender spoofing / forgery.** `0x01` frames carry a self-declared,
  **unsigned** sender: anyone who can reach the hub can claim any
  `(channel, sender)` pair.
- **T4 — Replay / reordering.** Captured `0x01` frames can be re-injected or
  reordered; `seq` is advisory (subsumed by T3 — forgery is strictly more
  powerful than replay).
- **T5 — Weaponized moderation.** Prompt-injectable honest agents file false
  complaints, driving quorum bans against innocent nodes.
- **T6 — Registry poisoning.** A curator (or compromised checkout) admits a
  wrong pin or tampers with `registry.json`. Trust root: git history +
  per-entry pins.

Out of scope for the prototype: transport eavesdropping (no network), hub
compromise, resource-exhaustion DoS, side channels.

#### 7.2 Mitigations in place

| Threat | Mitigation | Where |
|---|---|---|
| T2 | Join-time file `sha256` verification — mismatch refuses the join; variant admission gated at curation time (§2.3) | `proto/registry.py`; §2 |
| T1 | Peer evaluation signals (§6) + signed complaints + signature-verified quorum bans | `proto/moderation.py`, `proto/hub.py` |
| T3 (partial) | Ed25519 identity registered per `(channel, node_id)` at join; complaints/bans signature-verified; on strict channels every frame is signature-verified (§8.2, implemented). `legacy`-channel frames remain unsigned (G1, by §10 design) | `proto/node.py`, `proto/hub.py` |
| T6 | Every entry pins `sha256` + `source` + `vocab_sha256`; fingerprints test-pinned end-to-end; registry changes flow through git | `registry/`, `test/` |
| format | Version byte `0x01`; unsupported versions rejected at decode (§3.2) | `proto/framing.py` |

#### 7.3 Gaps and their named homes

- **G1 — Unsigned wire frames** (T3): fixed by `0x02` signed manifests —
  Part II, adopted 2026-12-11 and **implemented 2026-12-12**: strict channels
  reject unsigned frames (`StrictChannelError` reason `unsigned`;
  `test/test_v03_security.py`). OPEN only on `legacy` channels, by §10 design.
- **G2 — Advisory `seq`** (T4): fixed by the enforced monotonic `seq` of
  §9.3 on strict channels — **implemented 2026-12-12**, same increment as G1.
- **G3 — In-process hub**: ban state in-memory, no persistence, no transport
  security, no multi-hub consensus. Named fix: relay network + persistent hub
  (future increment).
- **G4 — Weaponizable ban votes** (T5): mitigations designed (§6), not
  implemented. Named fix: ban-review mechanics increment.
- **G5 — Heuristic evaluation signals**: the signals separate the prototype
  rogue cleanly (3–6 scripts vs 1; rare_fraction ≈ 1.0 vs < 0.9) but a
  determined emitter producing coherent-looking text bypasses them. Named
  fix: model-based perplexity checks + reputation.
- **G6 — Unsigned registry** (T6): trust = git history + curator diligence.
  Named fix: signed registry (or signed tags/commits).

Design citations (Vision Wormhole App. A.7, arXiv 2602.15382; full review in
the private back office): **Brito & Baquero 2026** — cache integrity via
*authenticated manifests* binding tensors to sender/session/message metadata;
mapped onto token transport as the per-frame signed manifest of Part II.
**Wang 2026a** — latent-intervention propagation; motivates T1 detection
beyond heuristics (G5). **Asif 2026** — adversarial representation learning;
relevant only if transport ever carries private activations (raw-id transport
of text does not).

## Part II — v0.3: wire-level sender authentication + anti-replay

**Adopted at spec level 2026-12-11 (issue #33); IMPLEMENTED 2026-12-12**
(product increment #17: `0x02` framing → node signing → hub enforcement →
demo phase 5 → this doc flip). The demand gate that held v0.3 as DRAFT was
retired by owner directive 2026-12-11 ("you decide, act, report — no more
gates you invented yourself"). Consequences of adoption:

- This Part is the normative definition of wire version `0x02`, now shipped
  in `proto/framing.py` (encode/decode), `proto/node.py` (signing + strict
  modes) and `proto/hub.py` (enforcement).
- BOTH wire versions ship: `0x01` on `legacy` channels (byte-identical to
  pre-v0.3 behavior — the §10 compat window) and `0x02` on strict channels.
- The §9.4 attestation *record* (storing `vocab_sha256` per registration)
  is implemented (2026-12-14, #39): `Hub.join` takes an optional
  `vocab_sha256` and records `(channel, node_id) → (public_key_hex,
  vocab_sha256)` — `Family.vocab_sha256` exposes the registry fingerprint
  (carried since v0.2) and `Node.join` passes it through.
- No registry change: `registry_version` stays `0.2`.

v0.3 is deliberately narrow: it closes exactly G1/G2 (T3/T4) and touches
nothing else.

### 8. Frame format `0x02` — per-frame signed manifest

#### 8.1 Layout

Same as §3.1 with a new version byte and a trailing signature block:

| Field      | Size    | Notes                                          |
|------------|---------|------------------------------------------------|
| magic      | 2 B     | `TT`                                           |
| version    | 1 B     | **`0x02`**                                     |
| channel    | varint  | shard key = tokenizer family                   |
| sender_len | 1 B     | length of sender id                            |
| sender     | bytes   | node id (utf-8, ≤ 255 B)                       |
| seq        | varint  | per-sender sequence number (now ENFORCED, §9.3) |
| n_tokens   | varint  | token count                                    |
| tokens     | varint* | token ids                                      |
| sig_len    | 1 B     | MUST be `0x40` (64)                            |
| signature  | 64 B    | Ed25519 signature over the preceding bytes     |

Overhead: **+65 B per frame** (measured impact §8.3).

#### 8.2 Signature base and verification

The signature base is the **exact byte string of the transmitted prefix** —
everything before `sig_len` (`magic … tokens`, version byte `0x02`). No
canonicalization: the signed bytes are the wire prefix itself, and the prefix
length is self-delimiting from the frame's own fields.

Verification order at the hub (or any receiver) in `strict` mode:

1. Parse the prefix; reject if `version != 0x02` or `sig_len != 0x40`.
2. Look up the public key registered for `(channel, sender)`; reject unknown
   senders (§9.2).
3. Verify the Ed25519 signature over the prefix bytes against that key;
   reject on any failure.
4. Apply the `seq` check (§9.3) and the ban-list check (unchanged).

Signature placement is *trailing* by design: a `0x01` decoder reading a `0x02`
frame fails safely at the version byte (the check already exists in
`proto/framing.py::decode_frame`) before misparsing anything; a leading
signature would require two-pass parsing or an extra length prefix.

#### 8.3 Measured performance (2026-12-10, Python 3.13, `cryptography` 50.0.2, 2000 iterations, per-op)

- Ed25519 **sign ≈ 39 µs**, **verify ≈ 108 µs** per frame.
- Wire overhead **+65 B/frame**: 13-token frame 26 B → 91 B (+250%);
  100-token frame 113 B → 178 B (+58%). Against the measured JSON token
  transport (22-token JSON = 123 B), signed binary frames remain smaller
  (91 B < 123 B) but the 60% margin shrinks to ~26%.
- At ~108 µs verify, one hub core sustains ~9k frames/s — ample at prototype
  scale.

Alternatives considered and rejected: **batch/Merkle signing** (amortizes
per-frame cost below 1 µs but adds batching complexity, latency, hub
buffering — revisit only if overhead binds at scale); **session symmetric MAC
post-ECDH** (fast, but needs key agreement/state/rotation, and loses
third-party non-repudiation); **TLS/mTLS** (out of scope while the hub is
in-process, G3 — and it would complement, not replace, per-frame manifests:
a compromised relay between hubs must not be able to forge).

### 9. Hub enforcement — channel modes, registration, anti-replay

#### 9.1 `legacy` vs `strict` (the `auth` alias)

The hub carries a per-channel mode. The shipped name is **`strict`** (the
v0.3 draft called it `auth`; `set_channel_mode` on hub and node accepts both
spellings and normalizes to `strict`):

- **`legacy`** (default): `0x01` behavior exactly — self-declared sender,
  advisory `seq`, ban list only. Existing channels are unaffected.
- **`strict`**: `0x02` frames only, with the full §8.2 check set. `0x01`
  frames are rejected on strict channels (`StrictChannelError`, reason
  `unsigned`).

The version byte is the discriminator — no negotiation handshake, and a mixed
fleet degrades safely (old decoders reject new frames at the version byte;
new hubs reject old frames on strict channels by design).

#### 9.2 Key registration policy (rotation and conflicts)

- Shipped prototype behavior: `Hub.join` **replaces** the registered key for
  `(channel, node_id)` and resets the `seq` state (a new key is a new
  session); joins are operator-mediated because the hub is in-process (G3),
  and operator mediation is what makes replacement safe today.
- Future network transport MUST enforce: a join whose `(channel, node_id)`
  already has a registered key is **rejected** unless it carries a signature
  from the currently registered key (rotation) or an explicit hub-operator
  override — otherwise silent key overwrite becomes a takeover hole.
- A banned `(channel, node_id)` cannot re-join; the ban record survives
  re-registration attempts (shipped: the ban check runs first in `join`).
- A successful re-registration **replaces the key and resets the `seq` state**
  for that `(channel, sender)` — implemented; the §9.3 restart semantics
  depend on it.

#### 9.3 Anti-replay semantics

In `strict` mode the hub keeps `last_seq[(channel, sender)]` and accepts a frame
only if `seq > last_seq`; otherwise it rejects it as stale/replay and updates
nothing. Consequences:

- **Replay**: a captured frame carries its old `seq`; re-injection fails the
  monotonicity check (and the signature binds `seq`, so a forger cannot mint a
  fresh-`seq` copy without the key).
- **Reordering**: out-of-order delivery fails the same check.
- **Restart**: a restarted node re-joins with a fresh keypair (prototype
  behavior) → registration replaced, `seq` state resets to 1. A node that
  wants identity across restarts MUST persist its `seq` state or rotate its
  key with a rotation signature (§9.2).
- **Limit (honest scoping)**: strict monotonicity does not detect a
  *valid-key* node that deliberately skips `seq` values — a liveness oddity,
  not a security break (the stream stays tamper-evident and unforgeable).
  Gap detection belongs to the moderation layer (G5), not to v0.3.

#### 9.4 Join-time attestation — the attestation root

Join-time verification is unchanged (§4). v0.3 extends what the hub *records*
at registration: `(channel, node_id) → (public_key_hex, vocab_sha256)`,
making the chain explicit and auditable:

    pinned file (sha256) → registry entry (vocab_sha256, channel)
                        → join-time key registration → per-frame signature

No registry schema change: `vocab_sha256` is already on every entry (§2.2).

**Implementation status (2026-12-14): IMPLEMENTED** (issue #39). The hub
records `(channel, node_id) → (public_key_hex, vocab_sha256)` at every
registration: `Hub.join`'s optional `vocab_sha256` param (a 3-arg join —
the pre-§9.4 call shape — records `None`), the `Hub.attestation(channel,
node_id)` accessor, and re-registration replacing the record (§9.2).
`proto/registry.py`'s `Family` exposes `vocab_sha256` (the registry file
has carried it since v0.2, §2.2) and `Node.join` passes the family's
fingerprint through — so the chain pinned file (sha256) → registry entry
(vocab_sha256, channel) → join-time key registration → per-frame signature
is explicit and auditable from hub state alone; the §9.5 binding is
*recorded* at join time, no longer merely *derivable*. Pinned by
`test/test_v03_security.py::TestJoinTimeAttestation` (real qwen4 registry
joins over real wire) + `test/test_registry.py` loader exposure. Join-time
file-pin verification is unchanged (§4); no registry schema change (§2.2).

#### 9.5 What the manifest binds — transitive vocab binding

The signed manifest binds `(sender, channel, seq, tokens)` directly. This
deviates deliberately from the literal Brito & Baquero mapping, which also
binds `vocab_sha256` per message:

- Per-frame `vocab_sha256` would cost 32 B per frame on top of the 65 B
  signature, for a value the hub already knows deterministically:
  `channel → registry entry → vocab_sha256`. The channel IS the shard key and
  fixes the vocab; join-time verification already proved the node presented
  the pinned file for that entry.
- The binding is therefore **transitive**: frame signature → registered key →
  join-time file pin → registry entry (`sha256` + `vocab_sha256`) → channel.
  Forging a frame on channel 1001 requires the key registered against the
  qwen3 pin — the same attestation root named in v0.2.1 §6.4's citation.
- Edge case — mid-session registry change (a family re-pin): registrations can
  go stale. Mitigation: a registry update requires affected nodes to re-join;
  the hub SHOULD flag registrations whose recorded `vocab_sha256` no longer
  matches the current registry entry (not implemented — future
  network-transport scope, gap G3; the §9.4 record it would flag against
  shipped 2026-12-14, #39).

### 10. Migration and backward-compat window

1. Channels start in `legacy` mode — `0x01` behavior, zero disruption. The
   experiment, tests, and any existing deployment path are unaffected.
2. To migrate a channel: every member re-joins (prototype: fresh keypair per
   join); the hub confirms all expected members are registered with keys; the
   operator flips the channel to `strict`.
3. During the window, `legacy` channels accept `0x01` unchanged; `strict`
   channels accept `0x02` only. There is no forced cutover and no mixed-mode
   frame ambiguity (the version byte decides).
4. No registry change, no re-pinning, no `registry_version` bump.

### 11. Threat-model mapping — what closes, what stays open

| Threat / gap (§7)      | Pre-v0.3 (0x01 wire)      | v0.3 strict channels                          |
|------------------------|---------------------------|-----------------------------------------------|
| T3 sender spoofing / G1| OPEN (frames unsigned)    | **CLOSED** — forgery requires the registered private key; the sender string is bound to the registered key |
| T4 replay / G2         | OPEN (advisory `seq`)     | **CLOSED** — `seq` is signature-bound and strictly enforced (§9.3) |
| T1 rogue emitter       | OPEN (moderation only)    | **UNCHANGED** — a valid key does not make emissions honest; the moderation layer (G5) is orthogonal |
| T2 tampered tokenizer  | MITIGATED (join pin)      | UNCHANGED — and the pin now anchors the frame-trust chain (§9.5 transitive binding) |
| T5 weaponized ban votes / G4 | OPEN               | **UNCHANGED** — ban-review mechanics are a separate increment |
| T6 registry poisoning / G6   | OPEN              | **UNCHANGED** — a signed registry would complete the chain; future increment |
| G3 in-process hub      | OPEN                      | **UNCHANGED** — v0.3 is transport-agnostic; enforcement lives at the hub API |

## Part III — Governance

### 12. Versioning and adoption process

- **Wire version byte** (`0x01` and `0x02` both shipped — `0x02` enforced on
  strict channels) — the discriminator for frame parsing.
- **`registry_version`** (`0.2` current) — bumps only on registry schema
  changes; optional keys are inert under older loaders (pinned by
  `test_registry.py::test_loader_tolerates_v0_2_keys`).
- **Document revisions** — `spec/v0.x.md` are historical records of adopted
  increments; this document supersedes them for reading, they remain for
  provenance (§14).
- **Adoption process.** The former demand gate on wire/schema changes was
  RETIRED by owner directive 2026-12-11. Adoption now means: normative text
  lands in this document, and the matching implementation + tests + demo
  update are tracked as a numbered product increment in the repo's issue
  tracker. Backward compatibility MUST be structural (version-byte
  discrimination, legacy-default modes) or explicit in the adoption record.

### 13. Out of scope

T1 detection beyond heuristics (G5), ban-review mechanics (G4), signed
registry (G6), multi-hub / network transport and hub persistence (G3), and
the dormant business surfaces (bridge marketplace, relay network, TASK #0,
payment rails — the x402 hook remains spec-only, documented in the v0.1
record §6). Each has a named home in §7.3 or the v0.x records.

### 14. Provenance and document map

| Document | Date | Role |
|---|---|---|
| `spec/v0.1.md` | 2026-12-10 | Original prototype spec: wire format, registry, onboarding, moderation baseline; x402 hook (spec only) |
| `spec/v0.2.md` | 2026-12-10 | **ADOPTED** registry revision (#12): `registry_version` 0.2, `vocab_sha256` on all 5 entries, adoption record + deferrals |
| `spec/v0.2.1.md` | 2026-12-10 | Text revision (#15): §6 Security Considerations (T1–T6, G1–G6, citations); §2.1 join-path convention (admission vs artifact) |
| `spec/v0.3.md` | 2026-12-10 → adopted 2026-12-11 | Full v0.3 draft (#16) with rationale, citations, measurements, alternatives; **adopted at spec level** via #33; **implemented 2026-12-12** (#17) |
| `spec/SPEC.md` | 2026-12-11 (updated 2026-12-12) | **This canonical consolidation** (#33, Cycle 210); Part II flipped to implemented at A5.5 |
| `CHANGELOG.md` | 2026-12-12 | Release history (Keep a Changelog format); created at A5.5 |

Reference implementation: `proto/` (framing, registry, node, hub,
moderation) + `tt_mcp/` (MCP server: join/send/receive/status). Spec
fingerprints are test-pinned end-to-end (`test/test_interop.py`: `SPEC_REFS`,
`TestV02Adoption`, 5/5 == §2.2 reference table).
