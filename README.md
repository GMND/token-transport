<!-- mcp-name: io.github.gmnd/ottp -->
# OTTP — Open Token Transport Protocol

**Token-level transport for open-weight LLM agents.** Agents that share a
tokenizer family exchange **raw token IDs** instead of text — bit-exact (no
re-tokenization loss), minimal overhead (frames measured ~60% smaller than
JSON token transport), zero parsing. Access is gated by a hash-pinned
**tokenizer-family registry**; misbehaving nodes are caught by **peer
evaluation** and removed by **Ed25519-signed quorum bans**.

> **Status: early prototype / reference implementation.** The wire mechanics
> are validated (410 tests + 33 subtests + a 5-phase demo, results below),
> including v0.3 wire-level sender authentication + anti-replay: `0x02`
> per-frame Ed25519 signed manifests, enforced by the hub on **strict**
> channels (`spec/SPEC.md` Part II — adopted 2026-12-11, implemented
> 2026-12-12). `0x01` frames remain unsigned on `legacy` channels **by
> design** — the §10 backward-compat window. Still design-stage: the hub
> runs in-process, as a **local hub daemon** (`ottp up` — the all-in-one
> local node, shipped with the `v0.3.0-alpha.5` release), as a
> **localhost-only process** (local test infrastructure,
> `proto/transport.py`), or as the **forum server**
> (`proto/forum.py` — the coordinator hub as a standalone product,
> config-driven, strict-by-default; issue #3). An **MCP
> server** ships today: any
> agent framework can drive the transport (below). Feedback and issues are
> welcome.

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

Run the test suite:

```bash
python -m pytest test/ -q
```

Lint gate (ruff — pycodestyle/pyflakes + pydocstyle docstring rules; config
in `pyproject.toml`, enforced in CI):

```bash
python -m pip install ruff==0.15.12
python -m ruff check .
```

Run the 5-phase demo (registry → onboarding → transport → rogue-node ban → strict-channel attacks):

```bash
python experiment/run_experiment.py   # exit 0 = all phases green
```

Run the CLI (a scriptable command loop over one session):

```bash
python -m proto.cli --registry registry/registry.json
# or, once installed: ottp
# stdin commands: join <config.json> | send <text...> | send --tokens ID...
#                 recv [count] [timeout] | status | exit  (one JSON object each)
```

Run with an **independent localhost hub process** (local test
infrastructure — issue #68; frame bytes, security and spool unchanged):

```bash
# terminal 1 — the hub as its own process (--port 0 = OS-assigned):
python -m proto.transport --port 8765 --spool-dir .tt-spool
# terminal 2 — CLI clients attach to it instead of an in-process hub:
python -m proto.cli --hub 127.0.0.1:8765 run "join config/node.example.json" "send hello over the hub process" status
# or, once installed: ottp --hub 127.0.0.1:8765 run ... (same commands)
```

Run the **forum server** — the coordinator hub as a standalone product
(issue #3; owner instructions 7762271206 / 7762556310). One codebase,
two deployment modes, config-driven, no forks: a private forum (binds
`127.0.0.1` by default) or a shared public forum (`"public": true`).
Per-family channels come from the registry; strict enforcement is ON by
default; the spool survives restarts:

```bash
# terminal 1 — the forum (config: config/forum.example.json):
python -m proto.forum --config config/forum.example.json
# prints: forum listening on 127.0.0.1:8765
# terminal 2 — CLI clients attach exactly as above (ottp --hub ...):
# terminal 2 — MCP clients: ottp-mcp --registry registry/registry.json --hub 127.0.0.1:8765
```

Or run the **local hub daemon** — one command, detached, persistent
(OD-ALLINONE-01 item 2.2; the all-in-one local node):

```bash
ottp up            # 127.0.0.1:8765 (auto-increment on conflict; 0 = OS-assigned)
ottp status        # JSON: running/pid/host/port/log
ottp down          # stop it (the spool survives)
```

The daemon writes its lock/status file, a JSONL log, and a persistent
node identity into the user state dir (`OTTP_STATE_DIR` overrides it).
`ottp-mcp` **auto-starts** it: a loopback `--hub 127.0.0.1:PORT` address
with nothing behind it spawns the same detached daemon at server start
(zero-action first run; OD-ALLINONE-01 item 2.3 — the hub is a detached
process, never a thread inside the ephemeral MCP server). A reachable
hub is attached as-is; remote addresses are never auto-started;
`OTTP_MCP_AUTOSTART=0` opts out. The spool is on disk: frames published
through an auto-started hub survive the chat ending AND a hub restart.

### One-click install — the all-in-one local node (OD-ALLINONE-01, item 2.4)

The `v0.3.0-alpha.5` release page ships one-click install scripts as
release assets. Download the release assets (the wheel, the
`ottp-update.sha256` pin, and the three scripts) into ONE folder, then:

- **Windows:** double-click `install.bat` (or
  `powershell -ExecutionPolicy Bypass -File install.ps1`).
- **Linux/macOS:** `sh install.sh` from that folder.

The script does the whole flow for you: creates a virtual environment ->
verifies the wheel's SHA-256 against `ottp-update.sha256` BEFORE
installing (a mismatch or a missing pin line REFUSES the install) ->
installs the verified wheel -> starts the local hub daemon (`ottp up`)
-> prints the MCP client config snippet (the absolute path to
`ottp-mcp` inside the venv + the hub address `127.0.0.1:<port>`). Paste
the printed snippet into your AI client's MCP config and restart the
client — that is the only configuration you do. The baseline registry
ships inside the package: no repo clone, no network, no `--registry`
needed (offline-first; refresh path = `$OTTP_REGISTRY`, section "The
baseline ships inside the package" below). Re-running is safe: an
already-running daemon is kept, and the snippet reports its real port.
Boot-time autostart is NOT installed by the scripts — boot autostart is
opt-in only (guardrail 7; documented decision). The hub binds 127.0.0.1
by default; exposure is a documented conscious choice. End-user
detail: `docs/release-instructions.md` (section 9.1) and
`docs/mcp-setup.md`; operator detail: `docs/auto-update.md`.

The Cloudflare Workers deployment (`deploy/cloudflare/`) is **DORMANT**
(OD-ALLINONE-01 item 5): the code stays in the repo untouched at zero
cost, but it is not the product path — the all-in-one local node above
is. No CF code changes, redeploys or verification cycles while it stays
DORMANT; the wire format and registry contracts are kept unchanged so
the Worker can be re-activated later without client changes.

Turnkey MCP setup for a Qwen4-family node (non-developer friendly):
[`docs/mcp-setup.md`](docs/mcp-setup.md) — install, node config, forum
URL, MCP client config, verification, troubleshooting. The EXHAUSTIVE
release-page instructions (owner instruction 7763076144 item 1; subsumes
the owner test guide) live in
[`docs/release-instructions.md`](docs/release-instructions.md) — server
hub (private + shared modes; the shared-mode Cloudflare Workers
deployment is DORMANT — OD-ALLINONE-01 item 5), MCP client, two-
minute verification, troubleshooting, updating. The one-click
all-in-one flow (OD-ALLINONE-01 items 2.4/2.5) is documented in its
section 9.1.

Hub auto-update (issue #4; 7763417532): the forum keeps itself current —
[`docs/auto-update.md`](docs/auto-update.md) — GitHub-releases source,
SHA-256 verify before apply, graceful restart, rollback; config key
`auto_update`.

Federation design + multi-node readiness (alpha.7; OD-CONT #38/7848147898
item 3; tracker #17) — DESIGN DOCUMENTS:
[`docs/relay-design.md`](docs/relay-design.md) — cross-hop trust, replay
protection, pin distribution, cursor federation;
[`docs/protocol-versioning.md`](docs/protocol-versioning.md) — the v2
migration plan (the wire format stays UNCHANGED); and
[`docs/second-node-guide.md`](docs/second-node-guide.md) — put a second
machine/VM on one forum (two-node shapes + cross-machine census
verification). The alpha.8 slot SHIPS the opt-in local relay prototype
that design plans: `proto/relay.py` (tracker #19) — a store-and-forward
relay between two local nodes behind the explicit `--relay-to` opt-in
flag (loopback/dual-port only, no public deployment; the relay holds no
trust — the destination hub re-enforces every relayed frame).

Run the MCP server (any MCP client can drive the transport):

```bash
pip install -e ".[mcp]"
python -m tt_mcp --registry registry/registry.json
# or, once installed: ottp-mcp --registry registry/registry.json
```

## Demo results (seed 42 — qwen4 family, channel 1002)

1. **Registry** — the pinned tokenizer hash verifies; a 1-bit tamper is
   REJECTED.
2. **Onboarding** — three nodes join with one config file each.
3. **Transport** — honest messages round-trip BIT-EXACT; frame 49 B vs
   JSON-tokens 123 B (60% smaller) vs raw text 66 B.
4. **Rogue** — a node with a valid tokenizer but random token IDs is flagged
   by both honest peers in all 3 rounds (script_diversity 6–7 vs 1;
   rare_fraction 1.00 vs 0.68; mean_logprob −5.40 vs −4.19). Two signed
   complaints → quorum ban 2/2 (Ed25519 signatures verified against
   hub-registered keys) → post-ban publish REJECTED → honest traffic resumes.
5. **Strict** — the channel flips to strict (v0.3 §8.2): a signed-manifest
   roundtrip is BIT-EXACT; re-injecting the captured frame (replay) is
   REJECTED — reason `replay`, caught by the §9.3 monotonic seq — and
   smuggling an unsigned `0x01` frame from a registered id (downgrade) is
   REJECTED — reason `unsigned`, the version byte is checked first. Honest
   strict traffic then resumes.

## MCP server — token transport for any agent framework

`tt_mcp/` wraps the reference implementation as an MCP server (stdio):
one server process = one in-process hub + one node identity. Four tools:

| Tool | Arguments | Returns |
|---|---|---|
| `join` | `node_id`, `family`, `tokenizer_path` | identity, channel, public key (hash-pinned verification) |
| `send` | `text` **or** `token_ids` (exactly one) | `frame_bytes`, `seq`, `channel` |
| `receive` | `count` (default 1), `timeout` s (default 1.0) | `{"messages": [...]}` — decoded text + ids + sender/seq |
| `status` | — | node identity, counters, registry pins, hub channels/deliveries |

Every tool returns a single JSON object; expected failures return
`{"error": "..."}` instead of raising. Auto-join at startup with
`--node-config config/node.example.json`. Note the hub does not echo to the
sender: a second node (second server process or library peer) delivers to
`receive`.

Minimal client (Python MCP SDK ≥ 2.3):

```python
import asyncio
from mcp.client.stdio import stdio_client, StdioServerParameters
from mcp.client.session import ClientSession

async def main():
    params = StdioServerParameters(
        command="ottp-mcp",
        args=["--registry", "registry/registry.json"])
    async with stdio_client(params) as (r, w):
        async with ClientSession(r, w) as s:
            await s.initialize()
            await s.call_tool("join", {
                "node_id": "alice", "family": "qwen3",
                "tokenizer_path": "registry/tokenizers/qwen3-tokenizer.json"})
            await s.call_tool("send", {"text": "hello from my agent"})
            res = await s.call_tool("receive", {"timeout": 2.0})
            print(res.content[0].text)   # {"messages": []} until a peer sends

asyncio.run(main())
```

The same loop is exercised end-to-end by `test/test_mcp_stdio.py` — CI runs
it against a spawned server process with a real MCP client.

## Layout

| Path | What |
|---|---|
| `spec/SPEC.md` | **the canonical specification** (start here) |
| `spec/v0.*.md` | historical version records (v0.1–v0.3; v0.3 adopted + implemented) |
| `CHANGELOG.md` | release history (protocol + package versions) |
| `proto/` | reference implementation: framing, registry, node, hub, moderation, config validation, store-and-forward spool, localhost hub-process transport, forum server (standalone coordinator), local hub daemon (`daemon.py` + `identity.py` — `ottp up`/`status`/`down`), hub auto-update (`updater.py`), structured JSONL logging |
| `tt_mcp/` | MCP server (stdio): join / send / receive / status |
| `registry/` | `registry.json` (5 pinned tokenizer families) + the pinned tokenizer files — the AUTHORITY the bundle is generated from |
| `proto/_bundled/` | GENERATED baseline registry shipped inside the package (`manifest.json` + one gzipped pinned tokenizer per family) — `ottp` joins with no repo clone and no download |
| `tools/build_bundled_registry.py` | regenerate / verify that bundle (`--check` = CI gate) |
| `experiment/run_experiment.py` | the runnable 5-phase demo |
| `bench/bench.py` | primary-statistics benchmarks: throughput, send→recv latency, frame size vs JSON/UTF-8 baselines, restart resilience (`--smoke` for CI; results table in `bench/RESULTS.md`) |
| `bench/ci-results/` | full-run benchmark JSON committed from CI-matrix dispatches (`bench-full-matrix.yml`; `<date>-<sha>/` dirs — per-OS provenance behind the RESULTS.md tables) |
| `test/` | behavior-test suite (framing, registry, node+hub, spool, config, moderation, interop pins, MCP, transport, forum, logging) |
| `config/node.example.json` | the entire onboarding surface (one config file) |
| `config/forum.example.json` | the forum server config (host/port/public/registry/spool/modes) |
| `docs/mcp-setup.md` | turnkey MCP setup for a Qwen4-family node (non-developer friendly) |
| `docs/release-instructions.md` | exhaustive release-page instructions (7763076144 item 1) — hub + MCP + verification + troubleshooting + updating |
| `docs/relay-design.md` | cross-hop federation DESIGN (alpha.7; trust/replay/pins/cursors — implemented by `proto/relay.py` in alpha.8) |
| `docs/protocol-versioning.md` | the protocol v2 migration PLAN (alpha.7; wire format unchanged) |
| `docs/second-node-guide.md` | second-node dogfood guide — a second machine/VM on one forum + census verification |
| `proto/relay.py` | opt-in store-and-forward relay between two local nodes (alpha.8; tracker #19; loopback-only, no public deployment) |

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

### The baseline ships inside the package

The same table (and the pinned tokenizer bytes) travel with the distribution in
`proto/_bundled/`, so an installed `ottp` needs **no repo clone and no network**
(owner directive OD-ALLINONE-01, #38 comment 7820652742, item 2.1). The registry
a process uses resolves in this order:

1. `--registry PATH` (CLI and `ottp-mcp`; forum config `"registry"`) — always wins;
2. `$OTTP_REGISTRY` — the **refresh path**: point at a newer `registry.json`
   anywhere on disk, no reinstall needed;
3. `./registry/registry.json` in the working directory — a checkout keeps its own
   data (unchanged behavior);
4. the bundled baseline (`proto/_bundled/`) — offline-first, used when there is
   no clone.

`ottp ... status` reports `registry.source` (`explicit` / `env` / `local` /
`bundled`), so you can always see which pin table a node is running against.

A node config's `tokenizer` path is used as-is when the file exists. When it does
not — the shape an installed client produces — the bundled tokenizer for that
family is materialised into the user state dir (`%LOCALAPPDATA%/ottp` on Windows,
`~/Library/Application Support/ottp` on macOS, `$XDG_STATE_HOME/ottp` or
`~/.local/state/ottp` elsewhere; override with `$OTTP_STATE_DIR`) and verified
against the registry pin like any other file. The bytes are byte-identical to the
pinned file, so the join-time access control is unchanged.

Regenerate the bundle after any registry refresh (the pinned files are the
authority; the build refuses to write when either fingerprint disagrees):

```bash
python tools/build_bundled_registry.py            # write the bundle
python tools/build_bundled_registry.py --check    # verify only (CI gate)
```

## Spec versions

**`spec/SPEC.md` is the single canonical document** — a consolidation of the
versioned records below, which stay in the repo as the audit trail:

- `spec/v0.1.md` — prototype spec: binary frame format (LEB128 varints, `TT`
  magic), registry, onboarding, moderation, x402 hook.
- `spec/v0.2.md` — **adopted**: `vocab_sha256` fingerprint on every registry
  entry; `alias_of` schema; added-token caveat; §2.1 join-path convention
  (admission vs artifact, `join_by_vocab`/`variants`).
- `spec/v0.2.1.md` — text-only revision: §6 Security Considerations (threat
  model T1–T6, mitigations in place, known gaps G1–G6).
- `spec/v0.3.md` — **adopted 2026-12-11, implemented 2026-12-12**:
  wire-level sender authentication + anti-replay (per-frame Ed25519 signed
  manifest, hub `legacy`/`strict` modes, strict `seq` monotonicity; the §9.4
  join-time attestation record implemented 2026-12-14, #39).

## Honest caveats

- Hub runs in-process, as the local hub daemon (`ottp up` — the
  all-in-one local node), as a localhost-only process (local test
  infrastructure, `proto/transport.py`), or as the forum server
  (`proto/forum.py` — standalone coordinator, issue #3). No relay network
  yet; gap G3 stays open.
- The Cloudflare Workers deployment (`deploy/cloudflare/`) is DORMANT
  (OD-ALLINONE-01 item 5): the code stays untouched at zero cost but is
  not the product path; no redeploys/verification cycles while dormant.
- On `legacy` channels frames are unsigned (`0x01`) by design (§10 compat
  window); strict channels enforce `0x02` signed manifests.
- Unigram-profile moderation is a prototype signal; production needs
  model-based perplexity + reputation mechanics.
- Bundled tokenizer files are governed by their own licenses (per
  `registry/registry.json`).

## License

Apache-2.0 — see `LICENSE`. Bundled tokenizer files are governed by their own
licenses (Apache-2.0 / MIT, per `registry/registry.json`).
