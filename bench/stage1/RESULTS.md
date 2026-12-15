# Stage-1 Tier-1 transport evidence (issue #69)

Session evidence for the ROADMAP v3 Stage-1 acceptance gate (**Tier 1**,
CI-able): real processes on real loopback TCP — hub processes, CLI
processes, and a seeded chaos proxy — with ttlog JSONL attached to every
process via `bench/stage1/ttproc.py`. The same scenarios are ASSERTED in
CI by `test/test_transport_stage1.py` (7 tests); this file + the
committed `evidence/` directory are the record of one canonical run
(ROADMAP A3 evidence discipline: RESULTS.md style — every number below is
from that exact run).

## Provenance of the committed evidence

| | |
|---|---|
| Date (UTC) | 2026-12-15T05:51:11Z |
| Commit measured | `c8d5120` (working tree identical at run time) |
| Machine | Windows 11 (10.0.26300-SP0) — the development host |
| Python | 3.13.13 (CPython) |
| Tokenizer family / channel | qwen4 (pinned, registry-verified at every join — ARCH-9 test scope) / 1002 |
| Topology | one host: hub processes + CLI processes + chaos proxy, all real subprocesses on loopback TCP |
| Command | `python bench/stage1/collect.py` (total 4.526 s) |

Reproduce:

```
git checkout c8d5120
python -m pip install -e .
python bench/stage1/collect.py    # -> evidence/<UTC-date>-<short-sha>/ + prints the tables
```

## Session map (one run, six phases)

| Phase | Processes | What it does |
|---|---|---|
| P1 | hub#1 (`python -m proto.transport`, strict 1002 armed) | control connection establishes the mode truth |
| P2 | CLI repls `ev-alice` ↔ `ev-bob` (real `python -m proto.cli --hub`) | signed v0.2 exchange 5 + 3 frames, zero loss, canonical wire sizes pinned (102 B each) |
| P3 | (mid-session) hub#1 HARD-killed | alice's next send fails loud (`TransportError`); the CLI sessions stop (no auto-reconnect by design) |
| P4 | hub#2 (NEW process, SAME spool dir) + CLI `ev-cara` | strict re-armed; cara joins → the A1 rejoin path drains 5/5 byte-exact FIFO, 0 duplicates |
| P5 | hub#3 + chaos proxy (FRESH spool — isolated) + CLI `ev-dave`/`ev-erin` | seeded deliver-loss injection: 5 of 10 deliver frames dropped |
| P6 | — | `run-summary.json` + the tables below |

## Restart resilience — Tier-1 process-level

| Check | Result |
|---|---|
| Live signed exchange (alice→bob / bob→alice) | 5/5 + 3/3 byte-exact, zero loss |
| Hub kill mid-session → sender probe | `TransportError` envelope (loud; run-summary p3) |
| Hub restart (independent process, same spool dir) | pid 21028 → 22332, new port (54348 → 54352) |
| Delivered after restart + fresh-CLI join (FIFO drain) | 5/5 byte-exact (cara, never subscribed on hub#1) |
| Duplicates after rejoin | 0 |
| Join + drain time after restart | 0.857 s (incl. CLI start + 13 MB tokenizer load + registry pin check) |
| Spool files | `channel_1002.log` + `channel_1002.cursors.json` |

## Chaos loss-injection — Tier-1 (seeded, real proxy process)

| Check | Result |
|---|---|
| Seeded deliver-loss injection (real proxy process) | 5 of 10 deliver lines dropped (seed 20261215, p=0.35) |
| Accounting: received + dropped == published | 5 + 5 == 10 |
| FIFO order among arrivals | exact (ascending seq) |
| Gaps detectable via seq | yes — gaps == the realized drop log |
| Duplicates | 0 |

Realized schedule (from `chaos-drops.jsonl`, the proxy's drop log — the
assertions are made against the realized log, never an assumed schedule):
dropped seqs `[1, 3, 4, 5, 6]`, received seqs `[2, 7, 8, 9, 10]` — every
received frame `ev-dave`-sent, in order, signature-verified hub-side on
the strict channel.

## Acceptance → test mapping (exit gate = ROADMAP Stage-1 items 1–4, verbatim in #69)

| # | Acceptance item | Where pinned (CI) | Evidence (this run) |
|---|---|---|---|
| 1 | ≥2 CLI processes exchange signed tokens through an independent hub process with zero loss | `test_transport_stage1.py::TestSignedExchangeCli` (2 real CLI processes, strict 1002, v0.2 wire-size pins) | P2 (5/5 + 3/3, 102 B frames) |
| 2 | Mid-session hub restart preserves FIFO + exactly-once; spool drain byte-exact | `TestMidSessionHubRestart` (loud kill boundary, byte-exact drain, retry recovery) + B3-(a) `test_transport.py::test_frames_survive_a_full_hub_restart_via_spool` (cross-restart CLI delivery) | P3 + P4 |
| 3 | Strict-mode security over real sockets: replay, tampered-signature, unsigned rejected (reason codes intact); legacy accepts per §10 | `TestSecurityOverSockets` (tampered → `bad_signature` over the wire; §10(3) legacy-compat window + mode switches) + B3-(a) `test_transport.py::TestSecurityUnchanged` (replay/unsigned/unregistered) | P1/P4 (strict re-arm; `unsigned` never seen) |
| 4 | Full suite green in 3-OS CI incl. the new transport tests; ttlog JSONL evidence committed (A3) + restart table | this file + `evidence/20261215-c8d5120/`; CI matrix run on `c8d5120`+ | all phases |
| — | Tier-1 chaos obligation (ROADMAP Stage-1 item) | `TestChaosLossInjection` ×2 (deliver drops detectable/FIFO/dup-free + honest cursor-advance boundary; publish drops fail loud + same-frame retry recovers) | P5 |

## Findings fixed during this work (CHANGELOG [Unreleased] carries the entries)

- **F-257-1** — `Node.set_channel_mode` had ZERO product callers: a CLI
  process on a strict channel sent unsigned v0.1 and the hub rejected it
  (`unsigned`), so "CLI processes exchange SIGNED tokens" was unreachable
  via the plain join paths. Fix: `Node.__init__` syncs the client-side send
  view from the hub's channel mode at join time (the hub carries the mode
  truth, SPEC.md §9.1; rejoin = re-sync, the §10(2) migration path).
  Enforcement stays hub-side, so a stale view fails loud, never silent.
- **F-257-2** — `HubClient` kept the 10 s connect timeout on the lifetime
  socket: an idle reader thread died at 10 s and a healthy session reported
  "connection closed". Fix: the timeout applies to the connection attempt
  only (`sock.settimeout(None)` before the reader starts); the hello
  handshake and per-call waits stay bounded by the queue timeouts. Pinned
  by `TestClientLiveness::test_idle_beyond_connect_timeout_stays_connected`.
- **collect.py P5 isolation** (found while producing this evidence; fixed
  in `c8d5120`): the chaos phase must run on a FRESH spool — on a spool
  that already carries history, a fresh receiver drains that history into
  the live stream and the single-sender accounting cannot hold.

## Evidence files (evidence/20261215-c8d5120/)

| File | Content |
|---|---|
| `hub.jsonl` · `hub2.jsonl` · `hub3.jsonl` | ttlog of the three real hub processes (`python -m proto.transport` via the wrapper) |
| `alice/bob/cara/dave/erin.jsonl` | ttlog of the five CLI processes (`node.send`/`node.recv`/`transport.joined` …) |
| `collector.jsonl` | orchestrator ttlog (phase markers + control-connection events) |
| `chaos-drops.jsonl` | the proxy's realized drop log (5 deliver drops, seed 20261215, p=0.35) |
| `ev-*.json` | the qwen4 node configs (family pin — ARCH-9) |
| `spool/` | hub#1→hub#2 spool: `channel_1002.log` + `channel_1002.cursors.json` (the byte-exact drain source) |
| `spool-chaos/` | the isolated chaos spool |
| `run-summary.json` | machine-readable results, provenance, and both tables |

## Boundaries (honest notes)

- **No auto-reconnect (B3-(a) design):** a CLI process cannot survive a hub
  kill (one join per connection). The mid-session client side is exercised
  at the `HubClient` level (real sockets, real hub processes, real spool);
  cross-restart CLI delivery stays pinned by B3-(a)'s spool test.
  Post-restart sessions are fresh CLI processes — the documented A1 rejoin
  path. Delivery acknowledgements are NOT in the exit gate.
- **Delivery acks = backlog issue #70** (owner-created): a dropped `deliver`
  is DETECTABLE (§9.3 seq gap) but not recoverable without acks — the
  cursor-advance boundary is pinned honestly by the chaos tests
  (`received + dropped == published`, gaps == drop log).
- **Tier 2 (≥2 real hosts) = [OWNER-PENDING]** (rule 2 — never blocks):
  the runbook is the same harness against provisioned hosts; the §9.2
  network join-rotation requirements get audited at that point.
- **Tier-1 topology caveat:** all processes share one host/loopback —
  Tier 2 exists to prove true network semantics.
