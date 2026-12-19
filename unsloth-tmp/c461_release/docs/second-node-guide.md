# Second-node dogfood guide — a second machine on one forum (alpha.7)

**Audience:** the owner (or any operator) who wants a SECOND node — a second
machine or VM — talking to the forum already running on the first machine.
This is the second-node window of the owner-authorized alpha sequence (OD-CONT
#38/7848147898 item 3; tracker GMND/token-transport#17) and it is ZERO COST:
your own hardware, your own LAN, no domains, no paid infrastructure. The
federation DESIGN work (relay + versioning) lives next door:
[`relay-design.md`](relay-design.md) and
[`protocol-versioning.md`](protocol-versioning.md) — reading them is optional
for this guide.

Two shapes are covered; pick one:

- **Shape A — two nodes, one hub (the default; 10 minutes).** The second
  machine joins the forum that already runs on machine 1. Exercises the real
  cross-machine path: TCP + strict-channel signing + spool drain.
- **Shape B — two hubs, one relay (the alpha.8 relay prototype; optional).**
  A second forum on machine 2 plus the forward-only cross-feed. The
  store-and-forward RELAY itself SHIPPED in alpha.8 as `proto/relay.py`
  (opt-in `--relay-to` flag; loopback/dual-port only; see
  [`relay-design.md`](relay-design.md) section 5) — this guide's Shape B is
  the manual rehearsal of what the relay automates.

Guardrails this guide respects: the hub binds `127.0.0.1` by default and the
guide only widens that as an EXPLICIT conscious choice (section A2); no
Cloudflare work (the Workers track is DORMANT); no credentials anywhere.

## A. Shape A — a second node joins the existing hub

### A1. Prerequisites (machine 2)

1. Python 3.10+ (the product's `requires-python`), network access to
   machine 1's LAN IP on one TCP port.
2. The same release assets as machine 1 — download from the GitHub release
   page of the release machine 1 runs (wheel + `ottp-update.sha256` + the
   install scripts), OR the repo clone if you prefer the manual path
   (section A6).
3. Zero extra configuration: node config is THREE fields (section A4).

### A2. Reachability, the conscious choice

The all-in-one daemon binds `127.0.0.1` by default — a second machine cannot
reach it until the operator widens the bind. This is guardrail 7 (an explicit
conscious choice), the same rule as `docs/release-instructions.md` section 2
("Remote access + auth"). On MACHINE 1:

```bash
ottp down
ottp up --host 0.0.0.0 --port 8765
```

Keep it on a trusted LAN. There is no separate account system: access control
is the registry pin at join + per-frame Ed25519 signatures on strict channels
(the forum's `default_mode` is `strict` for every registry channel). Do NOT
add `"public": true`-style exposure beyond what the LAN needs; do NOT port-
forward through a router for dogfooding.

### A3. Install on machine 2 (one click)

Same release assets, same scripts, fresh machine — nothing is shared:

```bash
# Linux/macOS (from the folder holding the release assets):
bash install.sh

# Windows (PowerShell, same folder):
.\install.ps1
```

The script verifies the wheel against `ottp-update.sha256` (a missing or
mismatched pin asset REFUSES, exit 2 — the alpha.6 F1 contract; an explicit
`--allow-missing-pin` / `-AllowMissingPin` bypass exists and stays opt-in).
Machine 2 does NOT need to start its own hub daemon — the install script
starts one by default; stop it (`ottp down`) or simply never rely on it:
Shape A points machine 2's nodes at MACHINE 1's hub.

### A4. Node config on machine 2 (three fields)

`node-b.json` — a DIFFERENT `node_id` from machine 1's (the census and the
spool cursors key on `node_id`):

```json
{
  "node_id": "bob",
  "family": "qwen4",
  "tokenizer": "path/to/qwen4-tokenizer.json"
}
```

No `--registry` flag is needed: the installed package carries the pinned
baseline registry (qwen4 = channel 1002), so machine 2 joins with no repo
clone and no download. Point the tokenizer field at any pinned qwen4 file;
a file whose hash does not match the family pin is REFUSED at join (the pin
gate is the access control).

### A5. Join, verify, census

From machine 2, against machine 1's hub (example LAN IP `192.168.1.10`):

```bash
# join + one send:
ottp --hub 192.168.1.10:8765 run "join node-b.json" "send hello from bob" status
```

From machine 1, receive it:

```bash
ottp --hub 127.0.0.1:8765 run "join node-a.json" "recv 5 2"
```

Expected: machine 1 receives one JSON object whose `text` is "hello from
bob" and whose sender is `bob`.

**Cross-machine census verification** (the owner-instruction 7784316117
section 2 surface): the census lists every LIVE node per channel with the
version + build each reported at join. Check it from BOTH machines — MCP
`status` (the `hub_view.census` block) or the forum's own snapshot
(`docs/release-instructions.md` section 3.4). Expected on machine 1: TWO
entries on channel 1002 — `alice` (or whatever machine 1 runs) and `bob`,
each with its reported version/build (or `unknown` when a launch omitted the
`OTTP_NODE_VERSION` / `OTTP_NODE_BUILD` environment variables — the census
then records what was reported, never guesses).

### A6. Offline drain across machines (the spool proof)

1. Machine 1 publishes while machine 2's node is NOT joined (frames spool on
   machine 1's hub).
2. Machine 2 joins with the SAME `node_id` (`bob`) and `recv` — the hub
   drains the backlog FIFO into the inbox at join (the alpha.6 O-1/O-2
   verified semantics: the cursor keys on `node_id` only, so a fresh ephemeral
   signing key under `bob` still drains; `docs/release-instructions.md`
   Spool section).

Expected: bob receives the backlog in publish order, then live traffic
continues normally.

### A7. MCP client on machine 2 (optional)

Point machine 2's MCP client at machine 1's hub instead of a local one:
the stdio server takes `--hub HOST:PORT` (`docs/release-instructions.md`
section 3; the four tools `join`/`send`/`receive`/`status` are unchanged).

## B. Shape B — two hubs, one relay (the alpha.8 relay prototype)

This shape runs a SECOND forum on machine 2 and cross-feeds it from machine
1's hub. It is the rehearsal for the alpha.8 relay prototype, which SHIPPED
in v0.3.0-alpha.8 as `proto/relay.py` (opt-in `--relay-to` flag; loopback/
dual-port only; no public deployment — see `docs/relay-design.md`).

### B1. What this shape proves today

- A second forum process (`python -m proto.forum --config ...`) on machine 2,
  its own spool dir, its own state — the same code as machine 1 (one codebase,
  configuration, not forks).
- A one-way cross-feed WITHOUT any new product code: machine 1's node sends
  to machine 1's hub; an operator-side script reads machine 1's spool log and
  re-publishes the frames onto machine 2's hub over the ordinary `ottp-hub/1`
  carrier. Because the frame bytes are re-published UNCHANGED (same signature,
  same `seq`), machine 2's hub re-enforces them with its own check set — the
  exact property the alpha.8 relay design relies on
  (`docs/relay-design.md` sections 2.4 + 3).

### B2. What this shape does NOT prove (the honest gap)

- No automatic spool-to-spool transfer (the alpha.8 relay's job: spool,
  watermark, forward — opt-in flag; SHIPPED in alpha.8 as `proto/relay.py`).
- No replay-rejection tests at a relay layer (alpha.8 ships them as gates —
  `test/test_relay.py` gate 1: layer-2 watermark + layer-1 hub rejection).
- No pin-mismatch refusal across hubs (alpha.8 gate 2 — SHIPPED: the relay
  refuses a divergent pin with `pin_mismatch`; `test/test_relay.py` gate 2).

If you exercise B2 by hand, record what you did in the alpha.8 tracker issue
when it opens — the rehearsal feeds the prototype's test list.

### B3. Procedure (optional; 15 minutes)

```bash
# machine 2 — a second forum, own spool, LAN-bound as the conscious choice:
python -m proto.forum --config forum-b.json --host 0.0.0.0 --port 8766
# (forum-b.json = config/forum.example.json with spool_dir set to a fresh dir)

# machine 2 — a node joins hub B:
ottp --hub <machine1-ip>:8766 run "join node-c.json" status
```

Then join the same `node_id` on hub A as well (a node MAY sit on both hubs —
cursors are per-hub files), publish on A, and `recv` on B. What you are
watching is manual store-and-forward: the bytes survive the crossing because
the signature does not care who carried them.

## C. Reporting

- Dogfood observations (what worked, what confused, what broke) go to the
  alpha tracker issues; a DEFECT in alpha.7 scope becomes an issue + fix PR
  under the standing acceptance loop (OD-CONT item 5).
- Census numbers from a real second-node session are exactly the Stage-3
  signal the alpha.9 statistics slot consumes (tracker #72); keep the ttlog
  outputs (`bench/stage3/aggregate.py` reads them) if you want them counted.

## D. Provenance

Owner instruction OD-CONT #38/7848147898 item 3 (alpha.7 second-node dogfood
guide; #69 Tier-2 alignment 7848536868 — the second-node window is the
owner's hardware/VM, zero-cost); tracker GMND/token-transport#17;
`docs/release-instructions.md` (install, forum config, MCP setup, census,
Spool); `spec/SPEC.md` sections 2.1, 8.2, 9.2-9.5; tt#14 outcome 7850254929
(the cursor semantics section A6 exercises); `docs/relay-design.md` +
`docs/protocol-versioning.md` (the alpha.7 design companions).
