# Relay design — cross-hop federation of local hubs (implemented in alpha.8)

**Status: IMPLEMENTED (alpha.8, `proto/relay.py`, tracker #19).** This
document planned the alpha.8 relay increment (owner instruction OD-CONT
#38/7848147898 item 3: "alpha.8 — relay prototype, opt-in only"); the
prototype SHIPPED in v0.3.0-alpha.8 as a passthrough (`proto/relay.py` —
watermark + pin admission + spool + forward to the egress peer `--relay-to`).
The wire format and every on-wire contract are UNCHANGED (see
[`protocol-versioning.md`](protocol-versioning.md)). It is a companion to
[`../spec/sync-draft.md`](../spec/sync-draft.md) (the hub-to-hub packet sketch,
normative only via the SPEC.md section 12 adoption process) and it supersedes
nothing there. Audience: the alpha.8 implementer and the owner who reviews the
prototype.

One term per concept: **node** = a joining agent (`proto/node.py`); **hub**
= the coordinator (`proto/hub.py`, product surface `proto/forum.py`); **relay**
= a store-and-forward process that passes frames between hubs WITHOUT enforcing
them; **peer** = a hub that exchanges traffic with another hub.

## 1. Scope and binding constraints

The alpha.8 prototype is bounded by the owner instruction that authorizes it
(OD-CONT item 3, verbatim: "store-and-forward relay between two local nodes;
explicit opt-in flag; loopback/dual-port only; no public deployment; tests
incl. replay rejection + pin verification across hops"):

1. **Two local nodes, two local ports.** The prototype wires node A → relay →
   node B on one machine (loopback, two ports). There is no public deployment,
   no domain, no VPS, no Cloudflare work (the CF track stays DORMANT).
2. **Explicit opt-in flag only.** A hub that is not told to relay behaves
   exactly as today. One codebase; configuration, not forks
   (7762556310).
3. **The relay is NOT a trust boundary for content.** It stores and forwards;
   it never signs content and never vouches for it (section 3).
4. **The frame trust chain survives relaying unchanged** (section 2.4) — this
   is the property the prototype's tests must pin.
5. **Zero cost.** Everything runs inside capabilities the owner already has
   (OD-CONT item 1 guardrails).

The hub-to-hub sync increment (sync-draft.md sections 4-6: peer nodelists,
`ottp-sync/1` packets, peer cursors, moderation relay) stays DEFERRED
(7784316117; OD-CONT item 3 keeps "no sync implementation" standing for this
slot). This document plans the SMALLER relay first. When sync is authorized
later, section 6 maps how this design feeds it.

## 2. Trust model across hops

### 2.1 What the relay holds and cannot forge

The relay sees frame bytes and node identity public keys. It holds NO private
keys: node signing stays client-side and hub enforcement stays hub-side — the
same split that ships today. A compromised relay can DROP, REORDER (across
senders), and DUPLICATE frames; it cannot FORGE a frame (forgery needs the
node key registered on the channel — SPEC.md section 9.5 transitive binding) or
REPLAY one (the per-sender monotonic `seq` check of SPEC.md section 9.3
rejects it at the destination hub). Attribution is unchanged across the hop:
a relayed frame keeps its original `(sender, channel, seq)` and signature.

### 2.2 Cross-hop channel admission — same pin, two registries

A node joins through ITS OWN local hub; both hubs pin the tokenizer-family
registry (`registry/registry.json` schema `0.2`, SPEC.md section 2.1; shipped
as the bundled baseline inside the package). The relay admits a frame on a
channel only if the relay's own registry has an entry for that channel AND
the entry's `vocab_sha256` equals the destination hub's entry for the same
channel. A registry mismatch is refused at the relay (reason `pin_mismatch`)
and logged. This is the cross-hop form of the join-time pin check: the relay
never carries traffic for a channel it cannot verify locally.

### 2.3 Registry pin distribution

Pin distribution across the federation is **file-distribution, not a new
protocol** (G6 — signed registry — stays open, SPEC.md section 7.3):

1. Both hubs pin the SAME `registry_version` and the same per-entry pins
   (today: the bundled baseline manifest `ottp-registry-bundle/1` — the
   alpha.5/alpha.6 product path, no repo clone, no download).
2. A family re-pin is an OPERATOR event on BOTH machines: re-pin, then the
   affected nodes re-join (SPEC.md section 9.5 mid-session rule). The relay
   must be re-pinned BEFORE the destination hub flips, or it refuses the
   transition window (`pin_mismatch` is the safe direction: refuse, never
   forward across a pin gap).
3. Alpha.8 prototype scope: BOTH local hubs run the same installed package,
   so the pins are identical by construction; the `pin_mismatch` refusal is
   still exercised by test (a deliberately divergent relay pin must refuse).
   The tt#16 name-casing finding (`io.github.GMND/*` vs lowercase marker)
   does NOT touch this path — it blocks only the MCP Registry listing at B2,
   not pin distribution.
4. A SIGNED registry (git-signed tags or a signed manifest) would let a
   remote peer verify pins without trusting the operator out-of-band. That is
   the G6 increment, out of alpha.8 scope; the relay design must not assume
   it exists.

### 2.4 Why the chain survives

    pinned file (sha256) → registry entry (vocab_sha256, channel)
                        → join-time key registration → per-frame signature

The relay hop inserts nothing into that chain (SPEC.md section 9.5). The
frame bytes are relayed unmodified; the destination hub re-runs its FULL
check set (version, registered sender key, Ed25519 signature, monotonic
`seq` — SPEC.md section 8.2) on every relayed frame, exactly as it does on a
locally published one. The destination hub never trusts the sender's
enforcement — it re-enforces (sync-draft.md section 6, item 4, is the hub-to-
hub form of the same rule).

## 3. Replay protection across hops

Three layers, in the order a relayed frame meets them at the destination:

1. **Frame-level (already shipped).** The `0x02` manifest binds `seq` into
   the signature; the hub keeps `last_seq[(channel, sender)]` and rejects
   `seq <= last_seq` (SPEC.md section 9.3). A captured relayed frame
   re-injected later fails this check — replay is dead at the per-sender
   sequence, and reordering fails the same check.
2. **Relay-level (alpha.8 adds).** The relay records `(channel, node_id) ->
   highest seq spooled` in its state dir (same durability rule as the spool:
   files under the state dir, `proto/spool.py` lineage). A frame carrying a
   seq at or below that high-water mark is dropped at the relay
   (`relay_replay`) BEFORE it is spooled or forwarded. Effect: bounded work,
   no duplicate forwarding after a relay restart.
3. **Node-level (unchanged).** A node's spool cursor advances on delivery;
   a node never redelivers what it already drained (the alpha.6 O-1/O-2
   verification: cursor keyed by `node_id` only — see section 4).

The relay-level watermark is an OPTIMIZATION and a bound, NOT a security
control: even if it is wiped, layer 1 still rejects the replay. Tests must pin
BOTH: a captured frame re-injected at the relay is dropped by layer 2, and
after deleting the relay watermark it is still rejected by the destination hub
(layer 1). Honest scoping (mirrors SPEC.md section 9.3): a valid-key node that
DELIBERATELY skips seq values stays a liveness oddity for the moderation
layer (G5), not a replay hole.

## 4. Cursor federation (building on the alpha.6 O-1/O-2 outcome)

The alpha.6 verification fixed the cursor semantics the federation builds on
(tracker #14 outcome): the spool delivery cursor is keyed by `node_id` ONLY
(`channel_<ch>.cursors.json`); a fresh ephemeral signing key under the same
`node_id` drains the offline backlog; on strict channels a fresh-key
re-registration resets `seq` (SPEC.md section 9.2) and the drain stays FIFO by
log index; a live-delivered frame advances the cursor at publish and is never
redelivered. The acceptance report's empty-backlog sighting is a join-timing
artifact (the hub drains INTO the inbox at join), pinned by two behavior tests
in `test/test_spool.py`.

Federation consequences:

- **Node cursors stay local.** The relay does not read, write, or advance any
  node's cursor. A node's backlog is a function of its own hub's spool and its
  own `node_id` — relaying changes WHEN frames arrive, never WHAT a cursor
  means.
- **Cross-machine drain works by composition.** Node B on hub A publishes
  while node C (same `node_id`, fresh key) drains on rejoin: the FIFO
  drain-by-`node_id` semantics of the verification carry over unchanged when
  the frames reached A by relay, because the relayed bytes ARE the spooled
  bytes (append-then-forward at the relay; spool-then-drain at the hub).
- **No peer cursors in alpha.8.** The `peer_pull`/`peer_pull ack` cursor
  model (sync-draft.md section 5.2: `channel_<ch>.peers.json`, `peer_id ->
  highest spool index`) is the hub-to-hub increment's business. The alpha.8
  relay needs no peer cursor: it forwards what it spools, immediately; a
  destination-hub restart re-drains through its OWN node cursors. Section 6
  maps the delta.

## 5. The alpha.8 prototype (shapes, tests, gates)

Candidate shapes (the implementer picks ONE and records the choice on the
alpha.8 tracker issue):

| Shape | What it is | Trade |
|---|---|---|
| A — relay as hub mode | the relay is a `proto/forum.py` process with an explicit `--relay-to HOST:PORT` flag; it spools, re-enforces, then forwards | reuses the tested hub path; "not a trust boundary" needs care (it re-enforces as the sync design mandates) |
| B — relay as passthrough | a minimal process: TCP line reader, spool append, watermark, forward; the destination is a normal `ottp up` hub | cleanest demonstration of "the relay holds no trust"; duplicates a little carrier code |

Both shapes stay loopback/dual-port, opt-in-flag-only, and ship behind the
existing exit-code and ttlog conventions (`relay.*` event names).

Required behavior tests (OD-CONT item 3 gates, verbatim):

1. **Replay rejection:** capture a published frame; re-inject it at the relay
   after the original delivered — rejected at the relay watermark (layer 2)
   AND, with the watermark deleted, at the destination hub (layer 1).
2. **Pin verification across hops:** a relay whose registry pin for the
   channel diverges from the destination hub's refuses the frame
   (`pin_mismatch`); with matching pins the same frame passes.
3. **Attribution across the hop:** the destination node receives the original
   `(sender, channel, seq)` and the frame verifies with the SENDER's key —
   the relay's identity appears nowhere in the trust path.
4. **Spool-then-forward durability:** a relay restart mid-stream loses nothing
   spooled; the destination drains in publish order (FIFO by log index).

Gates (same discipline as every increment): full suite green + ruff + 3-OS CI;
`pytest --collect-only` count == the README status line + CHANGELOG citation
(rule: the full suite is the gate, never `-k`); no wire-format change; the
relay is off unless its flag is set (a config-absent run is bit-identical to
alpha.7 behavior).

## 6. Delta to full hub-to-hub sync (later, when authorized)

sync-draft.md sections 4-6 stay the plan for the hub-to-hub increment; the
alpha.8 prototype feeds it without pre-committing any of it:

| sync-draft concept | alpha.8 prototype | full sync increment |
|---|---|---|
| trust (section 6) | re-enforcement at the destination hub + relay watermark | + signed relay packets (`relay_pubkey`, `ottp-sync/1`) |
| cursors (section 5.2) | none (node cursors only, local) | + peer cursors (`peers.json`) |
| peering (section 4) | one hardcoded `--relay-to` pair, config-flag | + nodelists, lineage, channel filters |
| moderation relay (section 8) | out of scope | complaints/bans relay, signature-verified |

The relay design must not require any of the right-hand column: every alpha.8
behavior holds when the sync increment lands later.

## 7. What this design does NOT do

- No public deployment, no Cloudflare work (DORMANT track; OD-ALLINONE-01
  item 5) — the Workers hub sketch stays in sync-draft.md section 10.2.
- No implementation in this release (OD-CONT item 3 reserves it for alpha.8).
- No new on-wire contract: `ottp-hub/1` JSONL and the `0x02` manifest are
  unchanged (see [`protocol-versioning.md`](protocol-versioning.md)).
- No signed registry (G6), no ban-review mechanics (G4), no content-level T1
  detection beyond heuristics (G5) — each keeps its named home
  (SPEC.md section 7.3).

## 8. Provenance

Owner instruction OD-CONT #38/7848147898 item 3 (alpha.7 + alpha.8 slots);
tracker GMND/token-transport#17 (this document); tracker #14 + outcome
comment 7850254929 (the O-1/O-2 cursor verification); tt#16 (pin name-casing,
B2-only); `spec/SPEC.md` sections 2.1, 8.2, 9.2-9.5, 12; `spec/sync-draft.md`
(the hub-to-hub sketch); `docs/release-instructions.md` (Spool section, the
user-facing cursor semantics).
