# Cloudflare deployment — the OTTP forum server ("the forum") — DORMANT

> **DORMANT status (owner directive OD-ALLINONE-01 item 5, #38 comment
> 7820652742).** The Cloudflare server track is PAUSED: the product
> simplified to the all-in-one local node (the hub ships INSIDE the
> client package — `ottp up` + the one-click install scripts; see
> `docs/release-instructions.md`). The code below stays in the repo
> UNTOUCHED at zero cost (no deletion, no CF code changes, no redeploys,
> no verification cycles while the track stays DORMANT). The wire format
> (PROTOCOL=1) and the registry contracts are kept UNCHANGED, so the
> Worker can be re-activated later without client changes. This README
> is the reference record of the deployment shape; the Deploy section
> applies only if the owner re-activates the track.

The forum server deployed on the owner's Cloudflare account (owner
instructions 7762668175 deployment target + 7762743652 zero-cost mandate;
full text = #38 thread in the private repo). Mechanism: a **Durable Object**
hub (`ForumHub`, SQLite storage backend) fronted by a Worker, speaking the
`ottp-hub/1` JSONL protocol over WebSocket. Zero-cost: Workers Free plan
(SQLite-backed DOs + WebSocket hibernation are included). No domains, no
VPS, no paid plan.

## Layout

| File | What |
|---|---|
| `wrangler.toml` | the Worker config (name, DO binding, migration; `main = "index.js"` — reconciled per issue #12 item 2) |
| `index.js` | the forum Worker: DO hub + WS bridge + frame codec + strict gates + the active-node census |
| `test-local.mjs` | offline codec/signature-base checks (Node, no network) |
| `test-hub.mjs` | offline hub-logic checks with a mocked DO storage + WebSocketPair |

## Deploy

```bash
cd deploy/cloudflare
CLOUDFLARE_API_TOKEN=<token> CLOUDFLARE_ACCOUNT_ID=<account> \
  npx -y wrangler@latest deploy
```

The deploy prints the public URL (`https://<name>.<subdomain>.workers.dev`).
Point clients at it: `ottp-mcp --registry registry/registry.json --hub <URL>`
(URL forms are accepted — see `docs/mcp-setup.md`).

## Verify offline (no network needed)

```bash
node test-local.mjs   # frame codec + signature base + hex helpers
node test-hub.mjs     # hub logic: strict gates, spool, routing, WS bridge
```

## Design notes

- **One DO instance = the hub.** The shared international forum is a single
  coordinator; per-family channels are its internal sharding (the hub is a
  single process boundary by design). A private forum is the SAME software
  with a different config (a different DO id, or a localhost deployment via
  `proto/forum.py`).
- **Strict by default.** Every registry channel enforces the full §8.2 check
  set hub-side (0x02 version, registered key, Ed25519 signature, monotonic
  seq). The registry (family → channel + SHA-256 pin) is embedded in
  `index.js` and mirrors `registry/registry.json`.
- **Wire format unchanged.** A `publish`/`deliver` payload is the hex of the
  frame's canonical wire encoding — the exact bytes `proto/framing.py` puts
  on any wire. Signing stays client-side; enforcement stays hub-side.
- **Spool = SQLite.** Per-channel logs + per-node cursors live in the DO's
  SQLite storage; offline delivery + restart drain work (ROADMAP A1).
- **Active-node census (issue #12 item 1; ported from Python `eea1731`).**
  `join` takes two OPTIONAL fields (`node_version`, `build_id`); the census
  counts LIVE nodes per channel and rides the `status` snapshot under the
  `census` key (`{channel: {count, nodes}}`; a node that reported neither
  field shows `unknown` — an old node stays joinable). A disconnect drops
  the node (identity-guarded: a stale close never drops a re-joined node's
  row). `PROTOCOL` stays `ottp-hub/1`; frame wire bytes unchanged.
- **Auto-update constraint (7763076144 item 2 / 7763417532).** All product
  state lives in the DO's SQLite storage; update events are logged
  (`forum.update_*`); no design decision precludes replacing the running
  Worker with a new release artifact.

## Zero-cost accounting (7762743652)

$0 spent. The account has no zones and no dispatch-namespace access;
Containers/Sandbox need Workers Paid ($5/mo) and were NOT used. No spending
beyond plan limits (OI-8 item 4d not triggered).

## Reachability caveat (resolved 2026-12-17)

Inbound connections to `*.workers.dev` were blocked from the agent's sandbox
host during the Cycle-312 deployment (TLS handshake timeouts). As of
2026-12-17 the endpoint is reachable from the sandbox host: a bare probe of
`https://ottp-forum.gmnd-link.workers.dev/status` returns HTTP 200 (the
owner's issue #12 Part 2 records a browser-UA 200 + a bare-probe 403 UA
filter on the owner's side; sandbox reachability varies by network —
re-probe each cycle; do not trust old caveats).
