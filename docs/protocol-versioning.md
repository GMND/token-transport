# Protocol versioning plan — the path from v0.3 to v2 (PLAN; no change in this release)

**Status: PLAN ONLY.** This document is the alpha.7 "protocol versioning plan"
(owner instruction OD-CONT #38/7848147898 item 3: "v2 migration
considerations; the wire format stays UNCHANGED in this release"). It commits to
no code and no spec text. The canonical governance process is SPEC.md
section 12; this plan is advice FOR that process, not an amendment to it.
Audience: whoever implements protocol v2, and the owner who reviews it.

## 1. What is versioned today (the shipped state)

Four version surfaces exist; they move independently (SPEC.md section 12):

| Surface | Current value | Where | Bumps when |
|---|---|---|---|
| Frame wire version byte | `0x01` (legacy) and `0x02` (signed manifest) — BOTH shipped; `0x02` enforced on strict channels | `proto/framing.py`; SPEC.md sections 3 + 8 | a frame layout change (a v2 discriminator) |
| Carrier protocol name | `ottp-hub/1` (JSONL between node/CLI and hub) | `proto/transport.py` (`PROTOCOL = 1`) | the carrier message shape changes |
| `registry_version` | `0.2` | `registry/registry.json`; SPEC.md section 2.1 | registry SCHEMA changes only (optional keys are inert under older loaders — test-pinned) |
| Package version | `0.3.0a6` (PEP 440) | `pyproject.toml` | every release (tracks the release line since alpha.2, Scheme A) |

The attestation root is a chain of CONTENT hashes, not versions: pinned file
(sha256) → registry entry (`vocab_sha256`) → join-time key registration →
per-frame signature (SPEC.md section 9.5). Version bumps do not touch it.

**In this release (alpha.7): NOTHING above moves.** No wire change, no
registry schema change, no carrier change — alpha.7 is design documents and
guides only (tracker #17).

## 2. What would force a protocol v2 (candidate triggers)

Recorded here so a future change is weighed against a written list instead of
re-deriving it. Each trigger is a class of change that CANNOT be expressed in
the current surfaces:

1. **Frame layout change.** A new mandatory per-frame field (e.g. per-frame
   `vocab_sha256` — deliberately rejected in SPEC.md section 9.5 for cost), a
   different signature scheme, or a varint change. The version byte is the
   structural discriminator SPEC.md section 12 requires; a v2 wire takes a
   NEW byte (e.g. `0x03`), never a redefinition of `0x01`/`0x02`.
2. **Identity model change.** Persistent node identity across restarts with
   rotation signatures as the NORMAL path (today: fresh keypair per join is
   prototype behavior — SPEC.md section 9.2; §9.2 already names the network
   rule: re-registration needs a rotation signature or operator override).
   If alpha.8/alpha.9 dogfooding shows fresh-key-per-join breaks a real
   workflow, v2 is the home for the fix.
3. **Multi-hop semantics that need on-wire support.** The alpha.8 relay works
   WITHOUT wire changes (relayed bytes are the spooled bytes); full hub-to-hub
   sync (`ottp-sync/1` packets, peer cursors — sync-draft.md sections 3, 5.2)
   adds a NEW packet dialect rather than changing `0x02`, but the PEERING
   config and attestation story may still force a carrier-version bump
   (`ottp-hub/2`).
4. **Registry schema v0.3.** Only if entries gain mandatory fields (older
   loaders must not silently mis-admit). Optional keys stay the compatibility
   tool (the `test_loader_tolerates_v0_2_keys` pattern).

Explicitly NOT v2 triggers (they have named homes and must not inflate the
version): content-level rogue detection (G5 — moderation increment),
weaponized-ban mechanics (G4), signed registry (G6 — can land inside v0.2 or
v0.3 registry terms), relay/sync implementation (its own increments; see
[`relay-design.md`](relay-design.md) and sync-draft.md).

## 3. Migration plan shape (when a v2 is authorized)

The product already runs a proven migration template — the `0x01` → `0x02`
window (SPEC.md section 10). v2 migration MUST reuse its shape, adapted:

1. **Dual acceptance, version-byte discrimination.** A v2-era stack accepts
   `0x01`/`0x02` unchanged while it learns the new surface; new frames carry
   the new discriminator. No mixed-mode ambiguity: the version byte decides
   (the section 10 property).
2. **Legacy default, strict opt-in.** Channels keep their current mode during
   the window; `legacy` keeps old behavior, the new surface lands on channels
   whose operators flip it (the section 10 item 2 procedure: all members
   re-join, hub confirms registrations, operator flips).
3. **Structural backward compatibility** (SPEC.md section 12 requirement):
   old peers must never mis-parse new traffic — they reject the unknown
   version at decode (the section 3.2 rule already rejects unsupported
   versions) instead of misreading it.
4. **No forced cutover; no re-pin for the wire change itself.** A wire v2
   moves no registry entry (the section 10 item 4 rule). A registry schema
   v0.3, if it ever ships, moves pins separately with its own re-pin +
   re-join procedure (SPEC.md section 9.5 mid-session rule).
5. **Fleet reality check before the flip.** The active-node census
   (7784316117 section 2 — version/build per node, `docs/release-instructions.md`
   section 3.4) is the tool that tells an operator the fleet is ready:
   every live node reports a v2-capable build, or the window stays open.
   For the alpha fleet (one owner node) the census is trivially green; the
   plan records the mechanism because a public beta will need it.
6. **Adoption record.** Normative text lands in SPEC.md; the matching
   implementation + tests + demo land as a numbered product increment
   (SPEC.md section 12); `spec/v0.x.md` history stays verbatim.

## 4. Version reporting and the auto-update tie-in

- Nodes report version + build at join (census fields, `OTTP_NODE_VERSION` /
  `OTTP_NODE_BUILD`) — read-only observability, no gate. A v2 window uses it
  for readiness (section 3 item 5), never silently.
- The hub auto-update (7763417532 — binding; `docs/auto-update.md`) moves the
  PACKAGE version, and the package tracks the release line (Scheme A). A wire
  or carrier bump ships INSIDE a package version bump the same way `0x02`
  first shipped in `0.3.0-alpha.1` — one version track, two locks (README:
  "Two version tracks move in lockstep").
- Update safety is unchanged by any of this: pin-asset SHA-256 verify before
  apply, rollback on failure (the alpha.6 F1 hardening: a missing pin FILE
  refuses, exit 2, opt-in bypass only).

## 5. Decision rules (short form for future cycles)

1. A change expressible in optional registry keys ships WITHOUT a version
   bump (inert under older loaders).
2. A change expressible in config or a new opt-in flag ships WITHOUT a wire
   change (the alpha.8 relay is the first proof).
3. A change to frame bytes, the carrier, or mandatory registry schema takes
   the section 3 migration template — new discriminator, dual acceptance,
   legacy default, census-gated flip, adoption record.
4. The wire format changes ONLY through owner-authorized instruction (OD-CONT
   item 3 pins "wire format UNCHANGED" for the alpha.6-alpha.10 sequence).

## 6. Provenance

Owner instruction OD-CONT #38/7848147898 item 3 (alpha.7 protocol-versioning
plan); tracker GMND/token-transport#17; `spec/SPEC.md` sections 3.2, 9.2,
9.3, 9.5, 10, 12; `spec/sync-draft.md` (the hub-to-hub sketch); tracker #16
(MCP Registry name-casing — a naming fix, NOT a version event); tt#14 outcome
(the cursor semantics this plan builds on).
