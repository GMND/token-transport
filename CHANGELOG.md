# Changelog

All notable changes to token-transport are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

Two version tracks move in lockstep: the **protocol** (spec + wire format —
`spec/SPEC.md` is canonical) and the **package** (`pyproject.toml`). The
protocol's `0x02` wire version (spec v0.3, implemented) first ships in
package release `0.3.0-alpha.1`.

## [Unreleased]

## [0.3.0-alpha.1] — 2026-12-12

Alpha release: everything since package `0.2.0` (prototype grade —
in-process hub, no PyPI upload).

### Added

- **v0.3 protocol implemented** (spec Part II — per-frame sender
  authentication + anti-replay):
  - `0x02` frame encoding/decoding with version dispatch and a trailing
    Ed25519 signature block (`proto/framing.py`: `encode_frame_v2`,
    `frame_v2_prefix`, `decode_frame`).
  - Node-side signing and per-channel `legacy`/`strict` modes — strict
    channels sign every frame (`proto/node.py`: `sign_frame`,
    `set_channel_mode`, `signed=` send parameters).
  - Hub enforcement in the spec §8.2 order (version → registered key →
    signature → monotonic `seq`) before spool/delivery, with
    `StrictChannelError` reasons `unsigned` / `unregistered` /
    `bad_signature` / `replay` (`proto/hub.py`).
  - Spool v0.2 re-encode: version + signature survive store-and-forward
    drain — restart delivery is bit-exact (`proto/spool.py`).
  - Demo phase 5: a real replay (captured frame re-injected via the hub)
    and a real `0x01` downgrade (unsigned frame under a registered id) are
    both REJECTED on a live strict channel; honest strict traffic resumes
    (`experiment/run_experiment.py`).
- Store-and-forward spool: per-channel append-only logs + per-node cursors,
  opt-in via `Hub(spool_dir=...)` (`proto/spool.py`).
- Closed-schema node-config validation with one-pass multi-problem
  diagnostics (`proto/config.py`).
- Structured JSONL logging, opt-in via `TT_LOG` (`proto/ttlog.py`), wired
  through node/hub/spool/moderation.
- Scriptable CLI over one transport session, JSONL one-object-per-command
  (`proto/cli.py`, console script `token-transport`).
- MCP Registry artifacts: `server.json` + inert `publish-mcp-registry.yml`
  (dispatch/tag triggers; fires after the first PyPI release).
- Behavior tests grown to 185 tests + 33 subtests, incl. 22 v0.3 security
  tests over the real wire and a spool-restart bit-exactness test.
- `CHANGELOG.md` (this file) + spec/doc status flip (SPEC.md Part II →
  implemented).

### Known gaps (named homes in the spec)

- Hub is in-process only — no relay network; persistence beyond the opt-in
  spool (G3).
- Join-time attestation record — per-registration `vocab_sha256` (spec
  §9.4) — not yet implemented (#39); the §9.5 binding stays transitive.
- `legacy` channels keep unsigned `0x01` frames by §10 design.

## [0.2.0] — 2026-12-11

Protocol: v0.3 **adopted at spec level** (issue #33); canonical
specification consolidation.

### Added

- `spec/SPEC.md` — the single canonical specification consolidating
  `spec/v0.1.md`–`spec/v0.3.md` (Part I normative core / Part II v0.3
  signed manifests / Part III governance).
- `tt_mcp/` — MCP server (stdio): `join` / `send` / `receive` / `status`
  tools; real-MCP-client subprocess test in CI; `[mcp]` extra.

## [0.1.0] — 2026-12-11

Initial public release: the v0.1 prototype.

### Added

- Reference implementation `proto/`: binary frame format (`0x01`, `TT`
  magic, LEB128 varints), hash-pinned tokenizer registry, Ed25519 node
  identities, in-process hub, peer evaluation + signed quorum bans.
- `registry/` — `registry_version` 0.2: five pinned tokenizer families
  (qwen3, qwen4, gpt-oss, deepseek, glm) with `sha256` file pins +
  `vocab_sha256` interop fingerprints.
- `experiment/run_experiment.py` — runnable demo (registry → onboarding →
  transport → rogue-node ban; the strict-channel phase landed post-0.2.0).
- GitHub Actions CI: behavior-test suite + demo (exit 0 required).

### Fixed

- Hash-pinned tokenizer files are stored byte-exact (gitattributes
  precedence).
