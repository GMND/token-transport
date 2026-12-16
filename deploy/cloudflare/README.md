# Cloudflare deployment — the OTTP forum server ("the forum")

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
| `wrangler.toml` | the Worker config (name, DO binding, migration) |
| `src/index.js` | the forum Worker: DO hub + WS bridge + frame codec + strict gates |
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
  `src/index.js` and mirrors `registry/registry.json`.
- **Wire format unchanged.** A `publish`/`deliver` payload is the hex of the
  frame's canonical wire encoding — the exact bytes `proto/framing.py` puts
  on any wire. Signing stays client-side; enforcement stays hub-side.
- **Spool = SQLite.** Per-channel logs + per-node cursors live in the DO's
  SQLite storage; offline delivery + restart drain work (ROADMAP A1).
- **Auto-update constraint (7763076144 item 2 / 7763417532).** All product
  state lives in the DO's SQLite storage; update events are logged
  (`forum.update_*`); no design decision precludes replacing the running
  Worker with a new release artifact.

## Zero-cost accounting (7762743652)

$0 spent. The account has no zones and no dispatch-namespace access;
Containers/Sandbox need Workers Paid ($5/mo) and were NOT used. No spending
beyond plan limits (OI-8 item 4d not triggered).

## Reachability caveat

Inbound connections to `*.workers.dev` were blocked from the agent's sandbox
host (TLS handshake to the workers.dev edge times out; the Cloudflare API and
trycloudflare.com are reachable). The deployment is live and its logic is
verified offline (28 local checks). Confirm reachability from an unfiltered
network; if unreachable, the fallback is a Cloudflare Tunnel in front of the
hub (mechanism choice is the agent's per 7762668175).
