# token-transport

**Token-level transport for open-weight LLM agents.** Agents that share a
tokenizer family exchange **raw token IDs** instead of text — bit-exact (no
re-tokenization loss), minimal overhead (frames measured ~60% smaller than
JSON token transport), zero parsing. Access is gated by a hash-pinned
**tokenizer-family registry**; misbehaving nodes are caught by **peer
evaluation** and removed by **Ed25519-signed quorum bans**.

> **Status: early prototype / reference implementation.** The wire mechanics
> are validated (71 tests + a 4-phase demo, results below), but this is a
> design-stage project: the hub is in-process only, and frames are not yet
> signed on the wire (the v0.3 draft adds sender authentication +
> anti-replay). Feedback and issues are welcome.

## Why token IDs?

When two agents run the same open-weight model family, exchanging raw token
IDs is the lossless medium: what the sender's model produced is exactly what
the receiver's model consumes. Re-serializing token lists as JSON bloats
payloads and invites drift; re-encoding text loses information. A binary
frame format over token IDs gives you:

- **Bit-exactness** — no re-tokenization loss between agents.
- **Size** — measured 49 B frames vs 123 B for JSON token transport (60%
  smaller) and 66 B for raw UTF-8 text in the demo workload.
- **Gated access** — only nodes whose tokenizer file matches a SHA-256 pin
  in the registry can join a channel.
- **Moderation** — peers profile channel unigrams, flag anomalies, and
  remove rogue nodes via signed quorum bans.

## Quickstart

Requires Python 3.10+ plus:

```bash
pip install tokenizers cryptography pytest
```

Run the test suite (71 tests):

```bash
python -m pytest test/ -q
```

Run the 4-phase demo (registry → onboarding → transport → rogue-node ban):

```bash
python experiment/run_experiment.py   # exit 0 = all phases green
```

## Demo results (seed 42)

1. **Registry** — the pinned tokenizer hash verifies; a 1-bit tamper is
   REJECTED.
2. **Onboarding** — three nodes join with one config file each.
3. **Transport** — honest messages round-trip BIT-EXACT; frame 49 B vs
   JSON-tokens 123 B (60% smaller) vs raw text 66 B.
4. **Rogue** — a node with a valid tokenizer but random token IDs is flagged
   by both honest peers in all 3 rounds (script_diversity 3–6 vs 1;
   rare_fraction 1.00 vs 0.68; mean_logprob −5.18 vs −3.98). Two signed
   complaints → quorum ban 2/2 (Ed25519 signatures verified against
   hub-registered keys) → post-ban publish REJECTED → honest traffic resumes.

## Layout

| Path | What |
|---|---|
| `spec/` | wire format + registry schema + security considerations (v0.1–v0.3) |
| `proto/` | reference implementation: framing, registry, node, hub, moderation |
| `registry/` | `registry.json` (5 pinned tokenizer families) + the pinned tokenizer files |
| `experiment/run_experiment.py` | the runnable 4-phase demo |
| `test/` | 71-test suite (framing, registry, node+hub, moderation, interop pins) |
| `config/node.example.json` | the entire onboarding surface (one config file) |

## Registry (tokenizer families)

| Family | Channel | License | Vocab size |
|---|---|---|---|
| qwen3 | 1001 | Apache-2.0 | 151,643 |
| qwen4 | 1002 | Apache-2.0 | 248,044 |
| gpt-oss | 1003 | Apache-2.0 | 199,998 |
| deepseek | 1004 | MIT | 128,000 |
| glm | 1005 | MIT | 151,329 |

Every entry pins the official tokenizer file by SHA-256 plus a `vocab_sha256`
interop fingerprint. Licenses must permit tokenizer redistribution/use;
closed-lab tokenizers are excluded by design.

## Spec versions

- `spec/v0.1.md` — prototype spec: binary frame format (LEB128 varints, `TT`
  magic), registry, onboarding, moderation, x402 hook.
- `spec/v0.2.md` — **adopted**: `vocab_sha256` fingerprint on every registry
  entry; `alias_of` schema; added-token caveat; §2.1 join-path convention
  (admission vs artifact, `join_by_vocab`/`variants`).
- `spec/v0.2.1.md` — text-only revision: §6 Security Considerations (threat
  model T1–T6, mitigations in place, known gaps G1–G6).
- `spec/v0.3.md` — **draft, not adopted**: wire-level sender authentication +
  anti-replay (per-frame Ed25519 signed manifest, hub `legacy`/`auth` modes,
  strict `seq` monotonicity, join-time attestation records).

## Honest caveats

- In-process hub only — no relay network yet.
- Frames are unsigned on the wire until v0.3 is adopted.
- Unigram-profile moderation is a prototype signal; production needs
  model-based perplexity + reputation mechanics.
- Bundled tokenizer files are governed by their own licenses (per
  `registry/registry.json`).

## Roadmap

- [ ] Adopt v0.3 (sender authentication + anti-replay)
- [ ] MCP packaging — expose the transport as an MCP server for agent frameworks
- [ ] Networked relay hub
- [ ] x402 payment-rail integration for metered transport

## License

Apache-2.0 — see `LICENSE`. Bundled tokenizer files are governed by their own
licenses (Apache-2.0 / MIT, per `registry/registry.json`).
