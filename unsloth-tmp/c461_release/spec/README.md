# spec/

**Start here: [`SPEC.md`](SPEC.md) is the single canonical specification**
(canonical v1.0, 2026-12-11). It consolidates everything below into one
self-contained normative document; where they disagree, SPEC.md wins.

The versioned files are kept as historical records (audit trail + full
rationale/citations/measurements):

| File | What it is |
|---|---|
| `v0.1.md` | Original prototype spec (wire format `0x01`, registry, moderation baseline) |
| `v0.2.md` | Registry revision, **adopted** 2026-12-10 (`registry_version` 0.2, `vocab_sha256` on all entries) |
| `v0.2.1.md` | Text revision: security considerations (T1–T6, G1–G6) + join-path convention |
| `v0.3.md` | Wire-level sender auth + anti-replay (`0x02`) — full draft with rationale; **adopted 2026-12-11, implemented 2026-12-12** (increment #17; §9.4 attestation record added 2026-12-14, #39) |
| `sync-draft.md` | **DRAFT** — hub-to-hub sync (FidoNet-style store-and-forward relay) protocol sketch; required before the sync implementation constrains code (owner instruction 7763417532 item 5; direction per 7763076144 item 3). Not normative; SPEC.md stays canonical. |

Status snapshot: **implemented today** = wire `0x01` + wire `0x02` signed
manifests on strict channels + registry `0.2` + peer-evaluated quorum bans +
MCP access layer (`tt_mcp/`) + the §9.4 join-time attestation record
(per-registration `vocab_sha256`, #39 — 2026-12-14) + the standalone
localhost hub-process transport (`proto/transport.py` + `ottp --hub`, #68
— 2026-12-14; local test infrastructure — G3 stays open).
