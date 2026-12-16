# Hub-to-hub sync — FidoNet-style store-and-forward relay (DRAFT protocol sketch)

**Status: DRAFT — design sketch, NOT normative.** Owner instruction 7763417532
item 5 requires a protocol sketch before the sync implementation constrains
code; owner instruction 7763076144 item 3 records hub-to-hub sync as binding
product direction (FidoNet principles). [`SPEC.md`](SPEC.md) stays canonical
and untouched; this document becomes normative spec text only through the
adoption process of SPEC.md section 12. No product code ships with this
sketch.

Audience: the implementer of the sync increment and the operator who runs a
peered hub. One term per concept: **frame** = the signed token manifest of
SPEC.md section 8; **hub** = the coordinator server (`proto/forum.py`);
**peers** = hubs that exchange traffic; **packet** = the relay envelope
defined in section 3 (new in the sync increment).

## 1. Goals and binding constraints

The sketch serves the binding owner requirements:

1. **FidoNet-style store-and-forward relay.** Hubs synchronize by relaying
   signed frames through spools (instruction 7763076144 item 3). A hub stores
   what a peer sends and forwards it when the receiver is reachable; no
   end-to-end connection between sender and receiver is required.
2. **No central dependency for hub-to-hub exchange.** Any two hubs exchange
   traffic directly over mutually configured peering. There is no directory
   hub, no consensus service, and no mandatory relay in the path (same item 3).
3. **Family/channel semantics preserved end-to-end.** A frame that leaves
   channel C on hub A arrives on channel C on hub B, with its signature,
   sender, and sequence number intact (same item 3).
4. **Zero cost.** The transport runs inside capabilities the operators already
   have (7762743652): no domains, no VPS, no paid plans. Outbound
   connections over public internet to a peer's existing endpoint are the
   baseline; the reference deployment reuses the owner's Cloudflare account.
5. **Two-mode design constraint.** Peering is opt-in configuration. A private
   forum stays a private forum unless its operator configures peers
   (7762556310: one codebase, no forks).
6. **Fits both deployment shapes.** The Cloudflare Workers Durable-Object hub
   (`deploy/cloudflare/`) and the self-hosted process hub (`proto/forum.py`)
   both run the same sync semantics (7762668175 deployment target).
7. **Auto-update keeps working.** A sync-enabled hub still auto-updates to
   the current release (7763417532 — permanent for every release). Packets
   carry a sync protocol version so mixed-version fleets degrade safely.

Non-goals for the first increment (recorded so scope stays honest):

- No global order or total order across hubs. Per-(channel, sender) order is
  the guarantee (section 6); cross-hub interleaving is not promised.
- No hub discovery service. Peers are configured by operators.
- No cross-registry federation. Each hub keeps its own registry pins; the
  registry gate never crosses a peer boundary (section 7).
- No Tor/I2P/FidoNet relay-network reserves — those stay reserve ideas
  (ROADMAP v2 directive 4) unless the owner instructs otherwise.

## 2. Grounding: what ships today

The sketch builds on shipped, tested surfaces. Citations name real modules.

| Surface | File | Property the sync relies on |
|---|---|---|
| Frame codec | `proto/framing.py` | Canonical wire bytes; version byte `0x01`/`0x02` discriminator; re-encode preserves version + signature (spool restart safety) |
| Signed manifests | SPEC.md section 8 | Ed25519 signature over the transmitted prefix; strict-channel check set (version, registered key, signature, monotonic seq) |
| Hub enforcement | `proto/hub.py` | Ban list, strict enforcement, per-channel modes, §9.4 attestation record; `publish` spools before delivering |
| Spool | `proto/spool.py` | Per-channel append-only log of wire-hex records; per-node cursors; drained frame bit-exact with what was published; cursor advance is never backwards |
| Carrier | `proto/transport.py` | `ottp-hub/1` JSONL request/response; unsolicited `deliver` pushes; frame bytes = canonical wire hex |
| Forum server | `proto/forum.py` | Config-driven hub (closed schema `FORUM_KEYS`); per-family channels from the registry; ready line; state under the spool/state dir |
| Registry | `proto/registry.py` + `registry/registry.json` | Family pins (`sha256`, `vocab_sha256`, `channel`); join-time file-pin verification |
| Moderation | `proto/moderation.py`, `proto/hub.py` (`BanRecord`) | Signed complaints (`Complaint.canonical()`); quorum bans with proof signatures |
| Auto-update | `proto/updater.py` | GitHub-releases source; SHA-256 pin asset; snapshot/rollback; supervisor |
| Workers deployment | `deploy/cloudflare/index.js` | `ForumHub` Durable Object + SQLite; `ottp-forum/1` status; WS hibernation |

Key structural fact the sync exploits: **the spool already is a
store-and-forward log.** Every published frame is one append-only record; a
drained frame is bit-exact. A peer sync is a cursor-based pull of that log
plus a push of the peer's own frames — no new storage primitive is needed on
the sending side.

## 3. The relay packet (`ottp-sync/1`)

A **packet** is the relay envelope. It carries frames (and later, moderation
records) between hubs without changing the frame wire format.

### 3.1 Layout (binary, varints = LEB128 like `proto/framing.py`)

| Field | Size | Notes |
|---|---|---|
| magic | 2 B | `TS` (token-sync) |
| version | 1 B | `0x01` — the sync protocol version |
| kind | varint | `0` = frames packet, `1` = moderation packet (section 8) |
| peer_id_len | 1 B | length of the sending hub's peer id (utf-8, ≤ 64 B) |
| peer_id | bytes | sending hub's registered peer id |
| seq | varint | per-(peer_id, kind) monotonic sequence — anti-replay at the relay layer |
| n_frames | varint | number of frames in this packet |
| frame blocks | repeated | per frame: `ch_len` 1 B, `channel` varint, `len` varint, `wire` bytes (the frame's canonical wire encoding, hex-free) |
| sig_len | 1 B | `0x40` |
| signature | 64 B | Ed25519 over the preceding bytes, keyed by the peer's registered relay key |

Design rules inherited from the frame discipline (SPEC.md section 8):

- The signature base is the exact transmitted prefix — no canonicalization.
- The trailing signature keeps the packet self-delimiting; a sync-`0x00`
  decoder fails safely at the magic before misparsing.
- The frame blocks carry the frame's canonical wire bytes UNCHANGED — a
  relaid frame is byte-identical to the frame the sender published. The
  packet adds relay attribution only; it never re-signs or rewrites frames.
- Overhead: +18 B envelope (magic, version, kind, peer id, seq, frame
  count) + 65 B signature + 4 B per frame block (channel, length, framing)
  — amortized over the whole packet, not per frame. Measured shape (13-token
  `0x02` frames, channel 1002): a 50-frame packet = 4,833 B vs 4,550 B bare
  frames (**+6.2%**); a 200-frame packet = **+4.9%**. The packet is a batch
  envelope: bigger batches amortize the signature lower.

### 3.2 Carrier

Two carriers, same packet bytes:

1. **Direct TCP/JSONL (self-hosted hubs).** Extend the `ottp-hub/1` dialect
   with peer methods (section 5): `peer_hello`, `peer_pull`, `peer_push`,
   `peer_status`. Packets travel as wire hex inside JSON, exactly like frames
   travel today. No new port shape: the peer methods ride the hub's existing
   listener.
2. **Workers-to-hub and hub-to-Worker (reference deployment).** The Cloudflare
   Worker speaks the same method names over its WebSocket (`deploy/cloudflare/`
   `ForumHub`). Zero-cost compatible: Workers Free includes WebSocket
   hibernation; no domain purchase is needed (workers.dev subdomain, or an
   existing zone if one exists).

The carrier is a carrier, not a protocol: security semantics live in the
packet signature + the frame signature, never in the transport (same posture
as `ottp-hub/1` today — SPEC.md section 5).

## 4. Peering model (nodelists, FidoNet lineage)

FidoNet's core lesson applies: a relay network is a **nodelist plus explicit
links**, not an emergent mesh. OTTP sync keeps that shape at prototype scale.

### 4.1 Peer configuration (opt-in, closed schema)

A hub's peer set is configuration, never discovery. The sync increment adds
keys to the forum config (closed-schema discipline, `FORUM_KEYS`):

```json
{
  "peers": [
    {
      "peer_id": "forum-b",
      "endpoint": "ws://host-b:8766",
      "relay_pubkey": "<64-hex Ed25519 public key>",
      "channels": [1002],
      "direction": "both",
      "max_pending_frames": 5000
    }
  ]
}
```

Rules:

1. `peer_id` — unique name for the peer hub (1–64 chars, same shape as node
   ids). It appears in packets and logs; it is NOT a secret.
2. `relay_pubkey` — the peer's relay key. The hub registers this key and
   verifies every packet signature against it before spooling anything
   (section 6). Key exchange is operator-mediated, exactly like node join
   today (SPEC.md section 9.2 operator mediation; the FidoNet nodelist is the
   lineage: operators publish keys, hubs trust configured keys).
3. `channels` — the channel filter. A peer only receives/sends frames on the
   listed channels. Empty list = all registry channels (never legacy-only
   channels; section 7).
4. `direction` — `send` / `receive` / `both`. A private forum can be a pure
   sender (mirror its traffic to a public forum) or a pure receiver without
   exposing its own traffic.
5. `endpoint` — the peer's sync endpoint. Self-hosted hubs expose it on the
   same listener as `ottp-hub/1` (section 3.2); the Workers hub exposes it on
   the Worker URL. No domain purchase is required (workers.dev subdomain).

### 4.2 Trust topology

- **Configured peers only.** No hub accepts a packet from an unconfigured
  peer id or key. Rejection reason code: `unknown_peer`.
- **No transitive trust by default.** Hub A relaying to B does NOT make B's
  other peers trusted by A. Transitive relaying (A->B->C where A and C never
  peer) is a deliberate later option, recorded here, NOT in the first
  increment — it needs route advertisement and loop prevention (FidoNet
  nodelist territory). The first increment is a **point-to-point relay graph**:
  every exchange is between configured peers.
- **Asymmetric fan-out is fine.** One public hub can peer with many private
  hubs (hub-and-spoke); spokes need not peer with each other. This matches
  the reference deployment: the owner's shared forum peers with enthusiast
  hubs; the enthusiast hubs stay isolated from each other unless they choose
  to peer.

## 5. Exchange procedure

### 5.1 Methods (extend `ottp-hub/1`; `ottp-sync/1` is the packet dialect)

| Method | Direction | Purpose |
|---|---|---|
| `peer_hello` | initiator -> peer | Protocol handshake: exchange sync protocol version, hub id, software version, supported kinds. Reject on version mismatch (section 9) |
| `peer_pull` | initiator -> peer | "Send me everything after my cursors." Params: per-channel `{channel: last_seen_index}` from the requester's peer-cursor table |
| `peer_push` | either -> peer | Unsolicited batch: one packet of the sender's spooled frames for the peer's channels (push mode / low-latency path) |
| `peer_status` | either -> peer | Observability: peer cursors, queue depths, last exchange timestamps, rejection counters (same shape discipline as `status` today) |

Unsolicited pushes ride the existing `deliver`-style push channel of the
carrier (the `ottp-hub/1` dialect already has unsolicited server pushes).

### 5.2 The cursor model (peer cursors, separate from node cursors)

Node cursors (`proto/spool.py` `channel_<ch>.cursors.json`) track what a NODE
consumed. Sync adds **peer cursors** — what a PEER consumed — in a separate
file (`channel_<ch>.peers.json`): `peer_id -> highest spool index relayed`.
Separation keeps the two guarantees independent: a node's drain never advances
a peer's cursor, and vice versa.

### 5.3 One exchange cycle (receiver-initiated pull)

1. Hub A connects to peer B (`peer_hello`; versions checked).
2. A sends `peer_pull` with its peer cursors for B's channels.
3. B reads its spool logs after each cursor and packs the frames into packets
   (batched up to `max_pending_frames` or a time bound, whichever first).
4. B sends the packets; A appends every frame to its OWN spool through the
   normal hub path (`Hub.publish`-equivalent relay path: ban check, strict
   enforcement re-run, then spool append) — the relayed frame is NOT blindly
   trusted (section 6).
5. A advances its peer cursors to the highest relayed index and acks
   (`peer_pull` response carries the ack inline).
6. B MAY also `peer_push` new frames to A as they are spooled (push mode),
   so a busy channel does not wait for the next pull interval.

Properties:

- **At-least-once, idempotent.** A relayed frame re-sent after a dropped
  connection is rejected at A's strict enforcement as a replay (stale `seq`)
  — the same check that stops wire replay (SPEC.md section 9.3). Re-delivery
  is therefore safe: duplicates die at the per-sender monotonic `seq`.
- **Order.** Per-(channel, sender) order is preserved because the spool log
  is FIFO per channel and `seq` monotonicity enforces order at the receiving
  hub. Cross-sender interleaving is NOT guaranteed and need not be (each
  sender's stream is independently ordered — the same guarantee nodes have
  today).
- **Offline peers.** A peer that is down simply does not pull; its frames
  accumulate in the sender's spool (bounded by `max_pending_frames` — over
  the bound, the sender drops the OLDEST un-relayed frames and logs
  `sync.dropped`; the drop is recorded, never silent). This is the FidoNet
  store-and-forward trade: bounded storage, best-effort delivery, recorded
  losses.
- **Hub restart safety.** Peer cursors are files under the spool/state dir —
  the same durability rule the product already follows (auto-update design
  constraint: every state the product owns lives under the spool/state dir).

## 6. Security: what a relayed frame must survive

A relayed frame crosses an operator boundary. The receiving hub applies, in
order, before spooling:

1. **Packet signature** — Ed25519 over the packet prefix against the
   configured `relay_pubkey` for that `peer_id`. Failure: reject the whole
   packet, reason `bad_packet_signature`.
2. **Relay seq** — packet `seq` must be greater than the last accepted seq
   for that `(peer_id, kind)`. Failure: reason `relay_replay` (anti-replay at
   the relay layer; mirrors SPEC.md section 9.3 for frames).
3. **Peer channel filter** — every frame's channel must be in the peer's
   configured `channels`. Failure: reject the frame, reason `channel_not_peered`.
4. **The frame's OWN strict check set re-runs** — version, registered sender
   key, Ed25519 frame signature, monotonic per-sender `seq` (SPEC.md section
   8.2). The receiving hub does NOT trust the sending hub's enforcement; it
   re-enforces. This is the core property: **a compromised or buggy peer
   cannot inject forged or replayed frames onto channel C** — forgery still
   requires the node key registered on C (SPEC.md section 9.5 transitive
   binding survives relaying unchanged, because the frame bytes are relayed
   unmodified).
5. **Ban list** — a frame from a sender banned on the receiving hub is
   dropped (reason `banned`), same as local publish.

What relaying does NOT add: any new trust in the CONTENT. A rogue emitter's
frames relay exactly as local frames do — the moderation layer (section 8)
and peer evaluation (SPEC.md section 6) remain the content controls.

Attribution: a relayed frame keeps its original `(sender, channel, seq)` and
signature. The relay hop is recorded in the log (`sync.relay_in`,
`sync.relay_out` ttlog events carry peer_id + packet seq + frame count) —
audit trail without changing wire semantics.

## 7. Family/channel semantics preserved end-to-end

Binding requirement (7763076144 item 3): family/channel semantics survive the
relay hop.

1. **Channel identity is the registry channel.** A frame on channel 1002
   (qwen4) relays as channel 1002. The channel IS the shard key and fixes the
   vocab (SPEC.md section 9.5 transitive binding); relaying never renames,
   merges, or re-maps channels.
2. **The registry gate never crosses the peer boundary.** Each hub enforces
   its OWN registry pins at node join (SPEC.md section 4). A peer hub does
   not re-admit nodes: a node that joins hub A does not gain access to hub B
   through the relay. Relay admission is PER-FRAME (sections 5-6), never
   per-node. A node registered on A's qwen4 channel can have its frames
   relayed to B's qwen4 channel ONLY if B's own strict check set passes —
   i.e., only if the sender key is registered on B (or B is configured to
   accept relayed registrations, which the first increment does NOT do; see
   open question OQ-2).
3. **Legacy channels stay local.** Relay applies to registry channels only.
   Legacy channels (SPEC.md section 10 compat window) are not peered by
   default: their frames are unsigned (`0x01`), so relay check-set step 4
   would reject them anyway. An operator MAY peer a legacy channel
   explicitly; the sketch records the consequence: unsigned frames relay with
   the hub's trust in the peer's enforcement (the G1 posture, extended).
   Default: peers filter to registry channels; `peers[].channels` may list
   others explicitly.
4. **Per-family bandwidth honesty.** A peer that relays 100 family channels
   pays 100 spool reads per cycle. The `channels` filter keeps peering
   selective; the reference shared forum peering with one enthusiast hub
   exchanges only that hub's family channel.

## 8. Moderation relay (complaints and quorum bans)

Quorum bans are peer-signed proofs (SPEC.md section 6; `Complaint.canonical()`
+ `BanRecord`). A ban issued on hub A about a node that also talks to hub B
must reach B, or the rogue simply moves. The sync increment relays moderation
records with the same packet envelope (`kind = 1`, section 3.1):

1. **Complaint relay.** A complaint filed on hub A (signed by the
   complainant's node key) relays to peered hubs as a `kind = 1` packet
   carrying the complaint's canonical bytes + signature. The receiving hub
   verifies the complaint signature against ITS OWN registration table for
   that `(channel, complainant)` — a complainant registered only on A cannot
   file a valid complaint on B (same rule as local complaints today,
   `QuorumBan.file`).
2. **Ban-record relay.** When a quorum ban issues on A, the `BanRecord`
   (target, channel, reason, quorum ids, proof signatures) relays to peers.
   The receiving hub applies it to its own ban list AFTER re-verifying every
   proof signature against its own registration table. A ban therefore
   propagates hub-to-hub with its proof chain intact — no hub bans on the
   say-so of a peer alone; it bans on verified quorum proof.
3. **Weaponized votes (G4) do not get worse.** Relay does not amplify vote
   power: a false complaint still needs a validly registered complainant key
   on the receiving hub, and the ban still needs quorum. The relay carries
   the SAME proof structure; the mitigation design of SPEC.md section 6
   (delayed bans, reputation weighting, complaint limits) remains the named
   fix for G4 and is untouched by this sketch.

## 9. Versioning and mixed-fleet behavior

- **Sync protocol version** `0x01` rides in the packet (section 3.1) and in
  `peer_hello`. A hub rejects a peer whose sync version it does not support
  (reason `version_mismatch`) — the same fail-safe discipline as the frame
  version byte (SPEC.md section 3.2).
- **Frame wire format is untouched.** Sync adds no frame version; `0x01` and
  `0x02` frames relay byte-identical. A sync-enabled hub and a sync-blind hub
  can interoperate on frames: the sync-blind hub simply never sees relayed
  frames (no peer methods), and its own frames relay normally to a peer that
  does speak sync.
- **Packet version bumps** go through SPEC.md section 12 adoption (normative
  text + implementation + tests + demo), never silently.

## 10. Deployment fit (zero cost, two shapes)

### 10.1 Self-hosted process hub (`proto/forum.py`)

Peers are configured in the forum config; the peer methods ride the existing
listener. Outbound TLS is the operator's choice (the hub binds whatever host
the config names; a public peer endpoint SHOULD use TLS — the operator's
existing certificate, or none for a loopback/LAN peer where the packet +
frame signatures still authenticate). Zero new infrastructure: the hub is
already a network server process.

### 10.2 Cloudflare Workers hub (`deploy/cloudflare/`) — reference shared forum

- The `ForumHub` Durable Object gains the peer methods on its existing
  WebSocket handler; peer cursors + relay state live in the DO's SQLite
  (the state-in-one-place discipline the Worker already follows).
- Outbound connections from a Durable Object to arbitrary TCP ports are NOT
  available on Workers Free; the Worker-to-Worker path uses WebSocket over
  the public internet (included in Workers Free). A Worker peering with a
  self-hosted hub uses the hub's WS endpoint. **Constraint recorded
  honestly:** a Workers hub can only peer with endpoints reachable over
  public WS/HTTP — no raw TCP dial-out. This fits the reference deployment
  (enthusiast hubs run the same software and expose WS endpoints).
- Zero-cost check (7762743652): workers.dev subdomain = no domain purchase;
  Workers Free allocations cover WS hibernation + DO SQLite; no paid plan,
  no VPS. If a future scale need exceeds free allocations, the blocker
  protocol applies (switch mechanism or #38 blocker report) — the operator is
  never asked to pay.

### 10.3 Auto-update interaction (7763417532)

- Sync state (peer cursors, relay seqs, peer config) lives under the
  spool/state dir — inside the updater's snapshot/rollback scope
  (`proto/updater.py` `snapshot_state` snapshots the state dir). A rollback
  restores peer cursors with the rest of the state; a peer then re-syncs from
  its own cursors (at-least-once + replay rejection make re-sync safe).
- During an update restart, peers see the hub briefly offline; their next
  pull resumes from the last acked cursor. No frame is lost (the spool is
  durable across restarts — A1 property).
- A hub that updates to a sync-aware version gains peering without config
  changes (peers key absent = no peering = today's behavior exactly).

## 11. Implementation outline (for the first increment — NOT this cycle)

Recorded so the increment can be scoped; this sketch ships no code.

1. `proto/sync.py` (new): packet encode/decode (`TS` magic, `0x01`), packet
   signing/verification, peer-cursor store (`channel_<ch>.peers.json`),
   exchange-cycle driver (pull/push/ack), reason codes.
2. `proto/forum.py`: closed-schema keys `peers` (+ validation); peer method
   dispatch on the `ottp-hub/1` server (`_ServerConn._dispatch` extension);
   relay-in path that re-runs the strict check set before spooling;
   `sync.*` ttlog events.
3. `proto/hub.py`: a relay-publish entry that spools + delivers WITHOUT the
   local-subscriber-only exclusions (a relayed frame delivers to local nodes
   like any published frame; the sending peer's own cursor bookkeeping keeps
   it from looping back).
4. `deploy/cloudflare/index.js`: the same methods on `ForumHub` + SQLite
   tables for peer cursors/relay seqs.
5. Tests (rule 4 — real behavior, real subprocesses): two real forum
   processes exchange frames bit-exact through a real peer link; replayed
   packet rejected; forged packet rejected; banned sender dropped on relay;
   ban-record relay with proof re-verification; hub restart mid-exchange
   resumes from cursors; Workers-side parity checks in the offline Node test
   harness (`test-local.mjs` discipline).
6. Docs: operator guide section (release-page instructions + a sync section
   in `docs/`), config example keys.

## 12. Open questions (recorded, NOT decided here)

- **OQ-1 — Batch size policy.** Fixed frame-count batches vs time-bounded
  vs byte-bounded. The sketch proposes: max(`max_pending_frames`, time bound)
  with a byte ceiling; tune from real measurements in the first increment.
- **OQ-2 — Relayed node registration.** Should a hub accept a relayed frame
  from a sender NOT registered on it (trusting the peer's registration)? The
  sketch says NO for the first increment: re-enforcement on the receiving hub
  is the security property; accepting unregistered relayed senders would make
  the peer the trust root (a bigger design decision — owner-level).
- **OQ-3 — Transitive relaying (route advertisement).** Point-to-point only
  in the first increment. If enthusiast hubs want mesh reach, nodelist-style
  route records are the FidoNet lineage answer; design then, not now.
- **OQ-4 — Peer authentication beyond packet signatures.** Packet signatures
  authenticate the peer KEY. mTLS or token auth for the WS endpoint is an
  operator concern; the sketch leaves the endpoint auth to the deployment
  (same posture as node joins today).
- **OQ-5 — Spool growth bounds.** `max_pending_frames` bounds the relay
  queue; the local spool itself is unbounded today (append-only). Whether
  sync adds spool compaction/retention is a separate decision (interacts
  with auto-update snapshot size).

## 13. Why this shape (design rationale)

- **Spools are the natural relay buffer.** The product already stores every
  frame as a durable, ordered, wire-exact log. FidoNet's store-and-forward is
  the same primitive at network scale: the spool log IS the packet source.
  No second storage system is introduced.
- **Frames relay unmodified.** Re-signing or rewrapping frames would break
  the attestation chain (SPEC.md section 9.5) and the bit-exactness
  guarantee. The packet envelope carries attribution; the frame keeps its
  own identity. A relayed frame is forensically identical to a local one.
- **Re-enforcement at every hop.** Each hub re-runs the full check set on
  relayed frames. This costs one signature verify per frame (~108 us,
  SPEC.md section 8.3) and buys the core property: no peer can forge, and a
  compromised peer cannot degrade another hub's channel.
- **Operator-mediated peering.** FidoNet's nodelist worked because operators
  curated links. Auto-discovery is a scale problem for later; explicit config
  is safe, testable, and zero-cost today.
- **At-least-once + idempotent.** Replay rejection (packet seq + frame seq)
  makes re-delivery safe; bounded queues make loss recorded instead of
  silent. This matches the product's existing delivery semantics (spool
  at-least-once, strict replay rejection).

## 14. Provenance

| Item | Source |
|---|---|
| Binding sync direction | Owner instruction 7763076144 item 3 (OD-RELUPDATE; supersedes the 7762556310 item-3 freeze) |
| Sketch-before-code + first-increment scheduling | Owner instruction 7763417532 item 5 (OD-AUTOUPD) |
| Zero-cost constraint | Owner instruction 7762743652 (OD-ZERO) |
| Two-mode constraint | Owner instruction 7762556310 (OD-PRIORITY) |
| Deployment target | Owner instruction 7762668175 (OD-DEPLOY) |
| Frame/wire/registry/moderation semantics | `spec/SPEC.md` canonical v1.0 (sections 2, 3, 4, 5, 6, 8, 9, 10) |
| Shipped surfaces cited | `proto/framing.py`, `proto/hub.py`, `proto/spool.py`, `proto/transport.py`, `proto/forum.py`, `proto/registry.py`, `proto/moderation.py`, `proto/updater.py`, `deploy/cloudflare/index.js` |
| FidoNet lineage | ROADMAP v2 owner directive 4 (reserve-idea framing) + A1 spool (BBS-lineage store-and-forward, ROADMAP item A1) |

This sketch is a DRAFT. Adoption into normative spec text (SPEC.md Part II
or a new Part IV) follows SPEC.md section 12 when the implementation
increment is scoped. Adoption also requires reconciling SPEC.md section 13
(out of scope) and gap G3 (section 7.3): both currently list multi-hub /
network transport as out of scope / open. This sketch is the named design
for closing G3's multi-hub half; the adoption record states the reconciliation
explicitly. Tracker: public issue #9.
