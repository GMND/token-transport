# Stage-3 usage statistics — extended dogfood evidence (issue #72)

The ROADMAP v3 Stage-3 agent-executable record (OC-4; sources (a) extended
dogfooding runs + (b) instrumented telemetry aggregation). One canonical run
of `bench/stage3/dogfood.py` on the Stage-0/1 infrastructure — REAL
processes on loopback TCP (hub processes, CLI processes, an `ottp-mcp`
server process) — aggregated by `bench/stage3/aggregate.py` with
RESULTS.md discipline: every number below is from that exact run, with
provenance. The runner cross-checks the aggregated census against the
phase structure (15 checks, all GREEN) — the evidence is true by
construction or the run dies loud.

**Acceptance is OWNER-GATED** (rule 2): the agent layer ships here; issue
#72 stays the stage tracker at `status:review` until the owner declares
sufficient real-usage data. pypistats stays N/A under Scheme A until beta.
C-2 reconciliation (D5): the Phase S lab benchmarks remain VALID
prototype-stage evidence — this run is the real-usage layer the paper and
alpha notes will eventually cite, not a replacement.

## Provenance of the committed evidence

| | |
|---|---|
| Date (UTC) | 2026-12-15T09:03:32Z |
| Commit measured | `5035628` (working tree identical at run time) |
| Machine | Windows 11 (10.0.26300-SP0) — the development host |
| Python | 3.13.13 (CPython) |
| Tokenizer family / channel | qwen4 (pinned, registry-verified at every join — ARCH-9 test scope) / 1002 |
| Topology | one host: 2 hub-process generations + 6 CLI/MCP node processes + 1 control/orchestrator process, all real subprocesses on loopback TCP, ttlog JSONL on every process |
| Command | `python bench/stage3/dogfood.py` (total 8.1 s; telemetry span 7.702 s) |
| Evidence set | `evidence/20261215-5035628/` (9 JSONL inputs, 206 records, 0 malformed / 0 foreign lines; `stats.json` = the aggregation with per-input sha256; `run-summary.json` = phase results + the 15 cross-checks) |

Reproduce:

```
git checkout 5035628
python -m pip install -e ".[test,mcp]"
python bench/stage3/dogfood.py        # -> evidence/<UTC-date>-<short-sha>/ + prints the tables
python bench/stage3/aggregate.py bench/stage3/evidence/<dir>   # re-aggregate any time
```

## Session map (one run, six phases)

| Phase | Processes | What it does |
|---|---|---|
| D0 | hub#1 (`python -m proto.transport`, `--port 0`, spool dir) + control connection | strict mode armed on 1002 via the control protocol (mode truth = hub memory) |
| D1 | CLI repls `df-alice` ↔ `df-bob` ↔ `df-cara` (real `python -m proto.cli --hub`) | 3-node strict-channel conversation: 6 + 4 + 3 signed frames, fan-out to both peers per send (26 deliveries), every drain byte-exact (tokens + wire sizes), 0 duplicates; one deliberate empty `recv` → exit-4 timeout probe |
| D2 | `ottp-mcp` server process (real MCP SDK client, `--hub` = hub#1) as node `df-mcp` | cross-surface interop: the join DRAINED the 13-frame D1 backlog (A1 recovery at the MCP surface — `receive()` returned it byte-exact), then sent 4 frames that alice/bob/cara each received byte-exact; empty `receive` → timeout event |
| D3 | control connection + one raw socket | four wire-level rejections onto strict 1002 (unsigned / unregistered / bad_signature / replay — each raised client-side AND logged hub-side); a garbage non-JSON line drew the malformed-JSON error response and the hub survived it (status call after) |
| D4 | hub#1 HARD-killed mid-session; hub#2 (NEW process, SAME spool dir) + CLI `df-erin`/`df-frank` | loud sender probe after the kill (TransportError envelope); mode state observed reset (`{}`) → strict re-armed; both fresh nodes drained the full 17-frame backlog byte-exact FIFO (0 duplicates), then a live 2+2 exchange over the restarted hub |
| D5 | — | `aggregate.py` over the whole evidence set → `stats.json`; 15 cross-checks of census vs phase structure; `run-summary.json` |

## Usage statistics (the Stage-3 classes, measured)

### Sessions

| Metric | Value |
|---|---|
| Hub generations | 2 (hub#1 killed mid-session; hub#2 over the same spool) |
| Node joins (`transport.joined`) | 6 (df-alice, df-bob, df-cara, df-mcp, df-erin, df-frank) |
| Connections opened / closed / spans paired | 10 / 7 / 7 (3 unpaired = the three CLI connections killed WITH hub#1 in D4 — honest accounting, not a loss) |
| Connection span (paired, s) | min 0.001 · p50 1.261 · max 6.095 |
| Node activity | alice: 6 sends / 11 recvs / 1 timeout · bob: 4 / 13 / 0 · cara: 3 / 14 / 0 · df-mcp: 4 / 13 / 1 · erin: 2 / 19 / 0 · frank: 2 / 19 / 0 |

Note on the 10th connection: D3 uses a DEDICATED control connection for the
rogue publishes (plus one raw garbage socket) — the census accounts for both.

### Messages

| Metric | Value |
|---|---|
| `node.send` | 21 (all `text` mode, all v0.2 signed — strict 1002; 239 tokens, 2139 wire bytes, mean frame 101.9 B) |
| `hub.publish` | 21 → 42 deliveries (fan-out: D1 13×2, D2 4×3, D4 4×1), all spooled |
| `node.recv` | 89 (live 42 + spool-recovery 47), 1043 tokens decoded |
| Per-node sends | alice 6 · bob 4 · cara 3 · df-mcp 4 · erin 2 · frank 2 |

### Delivery latency (node.send → node.recv pairing, same-host wall clocks)

| Window | n | min | p50 | mean | p90 | p95 | max |
|---|---|---|---|---|---|---|---|
| **Live delivery** (pump, subscribed receivers) | 42 | 0.000 | **0.049** | 0.249 | 0.568 | 0.581 | 0.612 |
| **Spool recovery** (backlog drained at join) | 47 | 2.023 | **5.045** | 4.230 | 5.736 | 5.752 | 5.767 |

Accounting is exact: paired 89 = live 42 (= `deliveries_total`) + recovery
47 (= `drain_frames`); unmatched sends 0; redeliveries 0; negative-latency
anomalies 0. The recovery window measures time-to-recovery (send sat in the
spool across the D4 kill/restart until a fresh node joined), not wire
latency — the two are reported separately on purpose.

## Cross-checks (D5 — every number above cross-checked, 15/15 GREEN)

The runner re-aggregates the committed logs and asserts the census against
the phase structure; the evidence is only written when every number
reproduces exactly (the run dies loud otherwise):

| Check | Result |
|---|---|
| node_send == plan | GREEN — 21 == 21 |
| hub_publish == plan | GREEN — 21 == 21 |
| deliveries_total == plan | GREEN — 42 == 42 |
| node_recv == plan | GREEN — 89 == 89 |
| spool appends == plan | GREEN — 21 == 21 |
| depth high-water == plan | GREEN — {'1002': 21} |
| drains == plan | GREEN — 3/47 == 3/47 |
| rejection reasons exact | GREEN — {bad_signature: 1, replay: 1, unregistered: 1, unsigned: 1} |
| recv timeouts == plan | GREEN — 2 == 2 |
| hub generations == 2 | GREEN — 2 |
| node set exact | GREEN — 6 nodes |
| latency accounting exact | GREEN — paired=89 unmatched=0 redeliveries=0 negative=0 |
| live pairs == deliveries | GREEN — 42 == 42 |
| recovery pairs == drain_frames | GREEN — 47 == 47 |
| live deliveries fast | GREEN — p95=0.581 s (< 30 s bound) |

Machine-readable: `evidence/20261215-5035628/run-summary.json` (phases +
provenance + checks) and `stats.json` (full aggregation + per-input sha256).

## Findings (OC-4 protocol debugging against real behavior)

- **F-259-1 (FIXED this cycle):** `ottp-mcp` could not attach to an
  independent hub process — `TransportSession` supported `hub_addr` since
  #68/B3-(a), but the server entry point never exposed it, so the MCP
  surface could not participate in Stage-0/1-infrastructure workflows at
  all. Fix: `--hub HOST:PORT` (`tt_mcp/server.py`, `5f4ac2c`) + behavior
  test with hub-side observer proof.
- **F-259-2 (observation, no code change):** the hub server answers a
  malformed request line with a `{"ok": false, "exc": "ValueError",
  "message": "malformed JSON request line"}` response and survives (proven
  by the post-garbage `status` call), but emits NO telemetry event. D3
  asserts the response directly. A `hub.bad_request_line` event could be
  added in a later cycle if the owner wants the hub-side census complete.
- **Connection-census explanation (not an anomaly):** hub#1 logged 7
  conn_open — orchestrator control connection, alice/bob/cara, df-mcp, the
  D3 dedicated control connection (rogue publishes go over their own
  connection, by design), and the garbage socket; 3 spans are unpaired
  because alice/bob/cara died WITH hub#1 (the mid-session hard kill), and
  a killed process logs no conn_close. The D3 control connection's 1 ms
  lifespan and the garbage socket's are real and expected.

## Rejection coverage matrix (this topology)

| Rejection class | Exercised | Path |
|---|---|---|
| strict `unsigned` / `unregistered` / `bad_signature` / `replay` | YES (1 each) | D3 control-connection publishes |
| `banned` | NO — in-process only | moderation has no wire flow (transport.py header, by design); needs an in-hub ban, out of process-level scope |
| `transport.bad_frame` (client side) | NO | needs corruption of a pushed deliver line mid-flight; not injectable without a proxy between hub and client (Stage-1 chaos proxy drops whole lines instead) |
| `node.recv_error` | NO | queue-level failure injection has no real-behavior path on loopback |
| garbage request line (server resilience) | YES (F-259-2) | raw socket, D3 |

The aggregator counts whatever the logs contain (zeros included) — the
census never invents coverage.

## Stage-3 context

- **C-2 reconciliation (D5-confirmed, proposal §7.2):** the Phase S lab
  benchmarks (`bench/RESULTS.md`) remain VALID prototype-stage evidence,
  quoted with provenance; this run ADDS the real-usage layer (multi-process
  dogfooding telemetry) they are complemented by — nothing is replaced or
  invalidated.
- **pypistats (source c):** N/A under Scheme A until beta (OI-5); stays
  optional.
- **Acceptance is OWNER-GATED:** the agent-executable layer (tooling +
  runs + recorded statistics) ships with this evidence; issue #72 stays
  open as the stage tracker at `status:review` until the owner declares
  sufficient real-usage data (rule 2 — `[OWNER]` never blocks).
- **D3 paper revisit trigger** (proposal §7.3) is evaluated at the stage
  level, not by this run; Phase D stays FROZEN (OI-2).

---

# Cycle-316 addendum — FORUM-SURFACE dogfood run (issue #73)

The Cycle-259 run above covered the Stage-0/1 infrastructure
(`proto.transport` hubs). The forum server (`proto/forum.py`, Cycle-312)
is the alpha PRODUCT surface the owner installs and tests (alpha.4) —
this addendum records the first dogfood run of THAT surface: real
`python -m proto.forum` processes under the ttproc wrapper, real CLI
repls, the forum's own strict-by-default policy, the wire rejection
gates, store-and-forward offline frames, a mid-session HARD kill, and a
restart recovery over the SAME spool with the legacy-policy forum#2
(the config-driven two-mode shape: same binary, different config).

## Provenance of the committed evidence

| | |
|---|---|
| Date (UTC) | 2026-12-16T19:35:42Z |
| Commit measured | `01df1ce` (forum phases + census; `21bab55` = the cosmetic note fix, no behavior change) |
| Machine | Windows 11 (10.0.26300-SP0) — the development host |
| Python | 3.13.13 (CPython) |
| Tokenizer family / channel | qwen4 (pinned, registry-verified at every join — ARCH-9 test scope) / 1002 |
| Topology | one host: 2 forum-process generations + 5 CLI node processes (forum#1) + 2 CLI node processes (forum#2) + the D-phase hub/CLI/MCP processes, all real subprocesses on loopback TCP, ttlog JSONL on every process |
| Command | `python bench/stage3/dogfood.py` (total 11.758 s) |
| Evidence set | `evidence/20261216-01df1ce/` (16 JSONL inputs, 318 records, 0 malformed / 0 foreign lines; `stats.json` = the aggregation with per-input sha256; `run-summary.json` = phase results + the 24 cross-checks) |

Reproduce:

```
git checkout 01df1ce
python -m pip install -e ".[test,mcp]"
python bench/stage3/dogfood.py        # -> evidence/<UTC-date>-<short-sha>/ + prints the tables
python bench/stage3/aggregate.py bench/stage3/evidence/<dir>   # re-aggregate any time
```

## Forum phase map (F0-F4 + the D5 census)

| Phase | Processes | What it does |
|---|---|---|
| F0 | forum#1 (`python -m proto.forum --config forum1.json`, spool dir) | the forum applies its OWN policy: strict-by-default on all 5 registry family channels (no control setup) |
| F1 | CLI repls `df-fa` ↔ `df-fb` ↔ `df-fc` (real `python -m proto.cli --hub`) | 3-node conversation on the forum surface: 4 + 2 signed frames, fan-out to both peers per send (12 deliveries), every drain byte-exact (tokens + wire sizes), 0 duplicates |
| F2 | control connection | the forum's strict gates on the wire: a replayed frame (stale seq → `replay`) + an unsigned frame (`unsigned`), each raised forum-side AND logged `hub.publish_rejected` |
| F3 | forum#1 HARD-killed mid-session | fa's 2 frames spool with no live subscribers (store-and-forward while the forum lives); a timeout probe (exit 4); then the kill — fa's next send fails loud (TransportError envelope — the B3-(a) contract) |
| F4 | forum#2 (NEW process, SAME spool dir, LEGACY policy) + CLI `df-fb2`/`df-fa2` | fb2's join drains the full 8-frame backlog byte-exact FIFO (0 duplicates); fa2's rejoin drains the SAME backlog (fresh cursor — `pending_for` excludes only the drainer's own frames); then a live 2+2 exchange over forum#2 (legacy wire — v0.1 unsigned frames accepted, the §10 compatibility window) |
| D5 | — | `aggregate.py` over the whole evidence set → `stats.json`; 24 cross-checks of census vs phase structure; `run-summary.json` |

## Forum-surface usage statistics (the measured additions)

| Metric | Value |
|---|---|
| Forum generations | 2 (forum#1 strict-by-default; forum#2 legacy — same binary, different config) |
| Forum sends (F1+F3+F4) | 12 (fa 6 + fb 2 + fa2 2 + fb2 2) |
| Forum deliveries | 20 (F1 12 + F3 dead-queue 4 + F4 4) |
| Forum spool appends | 12 (separate spool dir; depth high-water 12 in its own index space) |
| Forum drains | 2 (fb2 + fa2 join-drains), 16 frames total, byte-exact FIFO, 0 duplicates |
| Forum rejections (F2) | 2 (`replay` 1 + `unsigned` 1 — the forum's strict gates on the wire) |
| Forum timeouts (F3) | 1 (empty-recv probe → exit 4) |
| Node set (forum) | df-fa, df-fb, df-fc, df-fb2, df-fa2 (5 new nodes; 11 total across the run) |

### Latency (the full-run pairing, forum included)

| Window | n | min | p50 | mean | p90 | p95 | max |
|---|---|---|---|---|---|---|---|
| **Live delivery** (pump, subscribed receivers) | 58 | 0.000 | **0.032** | 0.174 | 0.529 | 0.568 | 0.596 |
| **Spool recovery** (backlog drained at join) | 63 | 1.144 | **3.495** | 3.450 | 5.531 | 5.558 | 5.573 |

Accounting is exact: paired 121 = live 58 (= `deliveries_total` minus the
4 dead-queue deliveries that reach no CLI) + recovery 63 (= `drain_frames`);
unmatched sends 0; redeliveries 0; negative-latency anomalies 0.

### Cross-checks (D5 — 24/24 GREEN)

The runner re-aggregates the committed logs and asserts the census against
the phase structure (the D-phase checks + the forum-phase checks); the
evidence is only written when every number reproduces exactly (the run
dies loud otherwise). Machine-readable:
`evidence/20261216-01df1ce/run-summary.json` + `stats.json`.

## Finding F-316-1 (observation, NO code change)

The hub does not clean up subscriptions when a node's connection closes:
frames published after a subscriber's disconnect still count as deliveries
into the dead queue. F3 measures this exactly — fa's 2 offline frames
deliver to fb's + fc's dead queues (4 deliveries, no `node.recv`, no
latency pair). It is a memory leak + a telemetry distortion, not a
correctness bug (the frames are spooled; a rejoining node drains them).
The fix is a product change (subscription cleanup on `conn_close`) — a
candidate for a later cycle if the owner wants it. Recorded here per the
OC-4 protocol-debugging discipline (findings against real behavior).

**FIXED (Cycle-317, issue #74):** `Hub.leave` + `_ServerConn` conn_close
cleanup shipped (identity-guarded; the `status` snapshot is live-only;
`Hub.publish` in-process counting unchanged; wire format unchanged). The
dead-queue numbers in the F3 row + the delivery counts in this addendum
stay as MEASURED at `01df1ce` (point-in-time evidence, not re-run); a
fresh dogfood run after this fix would show 0 dead-queue deliveries in
the F3 shape. The Cloudflare Worker deployment is structurally immune
(subscriptions ride live WebSocket attachments; a closed socket leaves
`getWebSockets()`).

## Node census (owner instruction 7784316117 section 2 — issue #10)

The hub now records the active nodes per channel together with the version
and build each node reported at join time, and it exposes that census in the
forum status output and in the ttlog telemetry (items 8-10). A node reports
through `OTTP_NODE_VERSION` / `OTTP_NODE_BUILD`; `OTTP_NODE_VERSION=none`
switches the report off and the hub records `unknown` (item 12 — an old node
stays joinable). The extension is compatible: `PROTOCOL` stays 1 and the
frame wire bytes are unchanged (item 24).

Measured behavior tests (19 new; suite 303 -> **322 tests + 33 subtests**,
`pytest --collect-only` verified; full suite green; `ruff check` clean):

| Surface | What the test pins |
|---|---|
| in-process `Hub` | version + build recorded per live node; a short (3-arg) join still works and reports `unknown`; leave drops the node; a rejoin re-registers; a stale cleanup never drops the current entry (the F-316-1 identity guard covers the census record too) |
| forum over real sockets | the census counts LIVE nodes only — a disconnect removes the node; the forum `snapshot()` and the hub `status` response both carry the census; `hub.node_join` / `hub.node_leave` land in ttlog with the reported version/build |
| hub transport over real CLI processes | a real CLI node reports its version + build in the hub census; a node with the `none` switch joins and reports `unknown`; a CLI process that exits leaves the census |
| node resolvers | `OTTP_NODE_VERSION` wins; the tree's version of record is the fallback; `none` and a missing version of record both yield `unknown` |
| aggregator | `hub.node_join` / `hub.node_leave` census per channel, the active-count high-water, and the reported versions; the report section renders only when the run has census events |

The census is a measurement surface, not a policy surface: it changes no
routing, no gate, and no counter that the delivery statistics depend on.
`Hub.publish` keeps its counting semantics; the new `active` field on
`hub.publish` is additive telemetry.

## Acceptance (unchanged)

The stage acceptance stays OWNER-GATED (rule 2): issue #72 stays the
stage tracker at `status:review` until the owner declares sufficient
real-usage data. This addendum EXTENDS the agent-executable layer (the
forum product surface is now dogfooded with telemetry); it does not move
the gate.

---

# Cycle-319 addendum — fresh full dogfood run on the CENSUS CARRIER (issue #11; OD-CENSUS item 26)

A fresh full Stage-3 dogfood run on the census carrier (`eea1731` + the
plan update `eb3c43d`), re-measuring the delivery counts after the
F-316-1 fix (`58538c0`, issue #74) and exercising the hub active-node
census surface end-to-end on real processes (owner instruction
7784316117 §2; item 26: "update the dogfood cross-checks to the new
counts; keep the RESULTS.md provenance discipline"). This is
re-measurement, NOT re-audit: the committed `01df1ce` evidence stays as
point-in-time evidence at that commit; the numbers below move to the
post-fix carrier.

## Provenance of the committed evidence

| | |
|---|---|
| Date (UTC) | 2026-12-16T22:24:18Z |
| Commit measured | `eb3c43d` (the census-carrier plan update on top of `eea1731`; working tree identical at run time) |
| Machine | Windows 11 (10.0.26300-SP0) — the development host |
| Python | 3.13.13 (CPython) |
| Tokenizer family / channel | qwen4 (pinned, registry-verified at every join — ARCH-9 test scope) / 1002 |
| Topology | one host: 2 hub-process generations + 2 forum-process generations + 9 CLI node processes + 1 MCP server process + the orchestrator, all real subprocesses on loopback TCP, ttlog JSONL on every process |
| Command | `python bench/stage3/dogfood.py` (total 22.823 s; telemetry span 22.214 s) |
| Evidence set | `evidence/20261216-eb3c43d/` (16 JSONL inputs, 355 records, 0 malformed / 0 foreign lines; `stats.json` = the aggregation with per-input sha256; `run-summary.json` = phase results + the 30 cross-checks) |
| Census report | every node of the run reported `version=0.3.0a4` / `build=c319-dogfood` (`OTTP_NODE_VERSION`/`OTTP_NODE_BUILD` pinned in the runner env; item 11) |

Reproduce:

```
git checkout eb3c43d
python -m pip install -e ".[test,mcp]"
python bench/stage3/dogfood.py        # -> evidence/<UTC-date>-<short-sha>/ + prints the tables
python bench/stage3/aggregate.py bench/stage3/evidence/<dir>   # re-aggregate any time
```

## Usage statistics (measured on the census carrier)

| Metric | Value |
|---|---|
| Node sends | 33 (D 21 + F 12; 29 signed v0.2 + 4 legacy v0.1) |
| Hub publishes | 33 (all spooled; 367 tokens; 3071 wire bytes) |
| Deliveries total | **58** (D 42 + F 16) — was 62 at `01df1ce`; the 4 dead-queue deliveries are gone (F-316-1) |
| Node recvs | 121 (live 58 + recovery 63; every recv pairs with a send) |
| Latency pairs | 121 paired / 0 unmatched / 0 redeliveries / 0 negative |
| Live delivery latency | n=58 p50 0.136 s / p95 1.673 s / max 1.763 s |
| Spool recovery latency | n=63 p50 7.688 s / max 10.164 s (includes the restart + rejoin wait) |
| Spool appends | 33 (21 main + 12 forum; separate spool dirs; depth high-water 21 in the main index space) |
| Spool drains | 5 (mcp + erin + frank + fb2 + fa2), 63 frames, byte-exact FIFO, 0 duplicates |
| Rejections | 6 (`bad_signature` 1, `replay` 2, `unregistered` 1, `unsigned` 2) |
| Recv timeouts | 3 (D1 empty-recv, D2 empty-receive, F3 empty-recv probes) |
| Hub generations | 4 (hub#1, hub#2, forum#1, forum#2) |
| Node set | 11 nodes (df-alice/bob/cara/mcp/erin/frank + df-fa/fb/fc/fb2/fa2) |

## The F-316-1 re-measurement (item 26 — the counts that moved)

| Metric | `01df1ce` (pre-fix carrier) | `eb3c43d` (census carrier) |
|---|---|---|
| F3 dead-queue deliveries | 4 (2 offline frames × 2 dead subscribers) | **0** (the fix removed fb/fc's subscriptions on disconnect) |
| Forum deliveries | 20 (F1 12 + F3 4 + F4 4) | **16** (F1 12 + F3 0 + F4 4) |
| Deliveries total | 62 | **58** |
| Live latency pairs | 58 (= 62 − 4 dead-queue) | **58** (= 58 — every delivery now pairs) |
| Recovery pairs | 63 | 63 (unchanged) |
| Paired total | 121 | 121 (unchanged) |

The item-21/22 invariant is now exact by construction: `paired (121) ==
deliveries_total (58) + drain_frames (63)` — a delivery counts ONLY at a
live handoff to a receiver, and there are ZERO dead-queue deliveries. The
F3 frames still spool (store-and-forward intact) and F4 still drains them
byte-exact FIFO (8 frames × 2 fresh nodes, 0 duplicates).

## Hub active-node census on real processes (items 8-12)

The census telemetry of the run is exact and asserted (6 new D5
cross-checks): joins `{1002: 11}`, leaves `7`, active high-water `4`
(hub#1 with df-mcp), every node reported `version=0.3.0a4` /
`build=c319-dogfood`. The 4 nodes WITHOUT a leave event are exactly the
nodes of the HARD-killed generations (df-alice/bob/cara on hub#1; df-fa
on forum#1) — a dead process logs nothing, and the census counts live
nodes only. The control connections (D3/F2) never join, so they leave no
census record.

## Cross-checks (D5 — 30/30 GREEN)

The runner re-aggregates the committed logs and asserts the census against
the phase structure: the 24 Cycle-316 checks + 6 new checks (census
joins/leaves per channel, active high-water, reported versions, the
pinned build, and the item-21/22 zero-dead-queue invariant). The evidence
is only written when every number reproduces exactly (the run dies loud
otherwise). Machine-readable:
`evidence/20261216-eb3c43d/run-summary.json` + `stats.json`.

## Acceptance (unchanged)

The stage acceptance stays OWNER-GATED (rule 2): issue #72 stays the
stage tracker at `status:review` until the owner declares sufficient
real-usage data. This addendum MOVES the evidence to the census carrier;
it does not move the gate. The alpha.5 release decision stays the
owner's (7785214463 §6.4).

# Cycle-461 addendum — alpha.9 RELAY-SURFACE dogfood run (ROADMAP alpha-series item 4; tracker agent-system #72)

The alpha.8 relay surface (`proto/relay.py`, tracker tt#19) gets its
first dogfood run with REAL processes: the Stage-3 harness (`bench/
stage3/dogfood.py`) gains the R phases, and the telemetry aggregator
(`bench/stage3/aggregate.py`) gains the relay-surface census. Owner
instruction OD-CONT (#38/7848147898) item 3 = the Stage-3 declaration;
this run is the agent-executable layer of that stage (the acceptance
stays OWNER-GATED — rule 2; #72 stays the stage tracker).

## Provenance of the committed evidence

| | |
|---|---|
| Date (UTC) | 2026-12-19T03:18:35Z |
| Commit measured | `bc154b4` (the alpha.9 release-metadata commit; working tree identical at run time) |
| Machine | Windows 11 (10.0.26300-SP0) — the development host |
| Python | 3.13.13 (CPython) |
| Tokenizer family / channel | qwen4 (pinned, registry-verified at every join — ARCH-9 test scope) / 1002 |
| Topology | one host: 2 hub-process generations + 2 forum-process generations + 1 relay-process generation + 11 CLI/node processes + 1 MCP server process + the orchestrator, all real subprocesses on loopback TCP, ttlog JSONL on every process |
| Command | `python bench/stage3/dogfood.py` (total 21.566 s) |
| Evidence set | `evidence/20261219-bc154b4/` (19 JSONL inputs, 413 records, 0 malformed / 0 foreign lines; `stats.json` = the aggregation with per-input sha256; `run-summary.json` = phase results + the 38 cross-checks) |
| Census report | every node of the run reported `version=0.3.0a4` / `build=c319-dogfood` |

Reproduce:

```
git checkout bc154b4
python -m pip install -e ".[test,mcp]"
python bench/stage3/dogfood.py        # -> evidence/<UTC-date>-<short-sha>/ + prints the tables
python bench/stage3/aggregate.py bench/stage3/evidence/<dir>   # re-aggregate any time
```

## Relay phase map (R0-R3 — the alpha.8 surface, real processes)

| Phase | Processes | What it does |
|---|---|---|
| R0 | destination hub (`python -m proto.transport`, strict 1002 armed) + relay (`python -m proto.relay --relay-to <dest>`) | the Shape B passthrough topology: a real relay process between the orchestrator feed and a FRESH destination hub; both under the ttproc wrapper |
| R1 | `RelayFeed` (in-process real `Node`, publish routed through the relay via `_RelayHubAdapter`) | the feed's 2 frames spool at the destination (no live subscriber yet — the relay holds no subscriptions, design §2.4): relay spool appends 2, forwards 2, destination spool 2 lines |
| R2 | `df-rx` real CLI repl joins the destination hub | the A1 join drain delivers the 2 relayed frames RECOVERY-style, byte-exact FIFO with the feed's attribution + signature (cross-hop latency pairs) |
| R3 | — | the layer-2 replay probe: a CAPTURED frame re-injected at the relay is refused at the relay watermark BEFORE spooling (`relay_replay`); the destination spool is unchanged |

## Relay-surface usage statistics (the measured additions)

| Metric | Value |
|---|---|
| Relay servers started | 1 |
| Ingress connections | 1 opened / 1 closed |
| Relay spooled | 2 |
| Relay forwarded | 2 |
| Relay replay drops (layer 2) | 1 (the R3 probe) |
| Relay redrained frames | 2 |
| Relay's OWN spool | appends 2, by_channel {1002: 2}, depth high-water {1002: 2}, bytes 400 — counted APART from the hub spools |
| Pin refusals / peer rejections / peer losses | 0 / 0 / 0 (zeros are real measurements — the topology pins match and the peer is up) |

## Cross-hop delivery accounting (the run's census, exact)

| Metric | Value |
|---|---|
| node.send | 35 (21 D + 12 F + 2 R) |
| hub.publish | 35 → 58 deliveries (fan-out; the R frames deliver 0 live — no subscriber at forward) |
| node.recv | 123 (live 58 + recovery 65) |
| spool appends | 35 (hub spools) + 2 (relay spool, separate dir) |
| drains / drain frames | 6 / 65 (the R drain: df-rx joins + 2 frames) |
| paired latency | 123 = 58 live + 65 recovery; unmatched 0; redeliveries 0; negative 0 |
| hub generations | 5 (hub#1 killed, hub#2, forum#1, forum#2, the R destination hub) |
| census joins / leaves | 13 / 9 (the R feed + df-rx join AND leave cleanly) |
| rejections | {bad_signature: 1, replay: 2, unregistered: 1, unsigned: 2} (unchanged — the R replay probe is refused at the RELAY, not the destination) |

The item-21/22 invariant holds with the R phases: `paired (123) ==
deliveries_total (58) + drain_frames (65)`. The cross-hop latency pairs
are RECOVERY deliveries by construction (the receiver joins after the
frames spool), so every relayed delivery is a deterministic recovery
pair — the evidence is true by construction or the run dies loud.

## Findings (OC-4 — protocol debugging against real behavior)

- **No new protocol defects found.** The alpha.8 relay behaved exactly
  as designed across the hop: watermark (layer 2) refused the re-injected
  frame before spooling; the destination re-enforced with its full check
  set (attribution + sender-key verification passed byte-exact); the
  relay's own spool + cursor (PEER_CONSUMER) preserved FIFO order.
- **Telemetry-separation observation (fixed in this cycle, additive):**
  the relay's own spool appends (`spool.append`) were indistinguishable
  from hub-spool appends in one evidence set — a real aggregation hazard
  (the alpha.8 relay dogfood would have polluted the hub depth
  high-water). Fix: `proto/spool.py` gains an optional `telemetry_tag`
  and the relay tags its own spool `relay=True`; the aggregator counts
  the relay spool apart (pinned by `test/test_aggregate_stage3.py`).
  This is a tooling-observability fix, NOT a wire/behavior change.

## Acceptance (unchanged)

The stage acceptance stays OWNER-GATED (rule 2): issue #72 stays the
stage tracker until the owner declares sufficient real-usage data. This
addendum adds the relay-surface layer to the real-usage evidence; it does
not move the gate.
