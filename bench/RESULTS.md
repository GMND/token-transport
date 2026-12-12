# Benchmarks — primary statistics (ROADMAP S1)

Real measurements from `bench/bench.py` on real code paths: the pinned
qwen3 tokenizer, real wire bytes, real hub instances, a real
store-and-forward spool directory on disk. No mocks, no synthetic
loaders. `bench/bench.py --smoke` (reduced iterations + loose sanity
bounds) runs in CI as the `bench-smoke` job.

## Provenance of the committed numbers

| | |
|---|---|
| Date (UTC) | 2026-12-12T04:31:15Z |
| Commit measured | `faa33c1` (bench/bench.py as committed; working tree identical) |
| Machine | Windows 11 (10.0.26200-SP0), x86-64, 32 CPUs — the development host |
| Python | 3.13.13 (CPython) |
| Tokenizer family / channel | qwen3 (pinned, registry-verified at every join) / 1001 |
| Topology | in-process hub, single-threaded (the prototype's deployment shape) |
| Iterations | throughput text 2,000 frames; raw 4,000 frames × 128 tokens; latency 400 samples per path; restart 200 offline + 50 online messages |

Reproduce:

```
git checkout faa33c1
python -m pip install -e .
python bench/bench.py --json results.json   # full run, prints the table below
python bench/bench.py --smoke               # CI-equivalent quick check
```

All figures below are from that exact run (machine-readable copy of the
run is reproducible via `--json`). Measured run-to-run variance — five
consecutive full runs on this host, 2026-12-12, commit `faa33c1`:
throughput and latency p50/mean stay within ~3% of the five-run median
(p95 within ~4%), but tail statistics are much noisier — p99 swung up to
~15% (raw path; ~10% text) and the single-sample max up to ~22%. Frame
sizes were byte-identical across all five runs; the durability contract
held 5/5. Treat timings as order-of-magnitude + ratios, not constants.

## Throughput

| Path | frames | tokens | send frames/s | send tokens/s | e2e frames/s* | e2e tokens/s* |
|---|---|---|---|---|---|---|
| text (`Node.send`: tokenize + encode + publish + deliver) | 2,000 | 82,608 | 8,031.5 | 331,731 | 6,487.9 | 267,975 |
| raw (`Node.send_raw`: seeded 128-token id blocks, no tokenization) | 4,000 | 512,000 | 8,182.9 | **1,047,406** | 7,134.5 | 913,219 |

\* e2e = send loop + receiver drain (wall time from first send to last
received frame). The raw path moves **~1.05M token-ids/s** through the
transport primitive on one core; the text path's ceiling is dominated by
tokenization + the small per-frame corpus (2/22/100 tokens), not by the
wire.

## Latency — send → recv, per frame (ms, n=400 per path)

| Path | p50 | p95 | p99 | min | max | mean |
|---|---|---|---|---|---|---|
| text (corpus cycles 2/22/100-token messages) | 0.072 | 0.285 | 0.317 | 0.024 | 0.429 | 0.127 |
| raw (fixed 128-token blocks) | 0.125 | 0.130 | 0.131 | 0.122 | 0.155 | 0.126 |

Percentiles are nearest-rank. The raw path's median is higher because
every sample encodes/decodes 128 varint token ids, while the text median
is dominated by the short corpus messages; its spread is correspondingly
tighter (max/p50 = 1.24 vs 5.96). Both are in-process queue hops — a
networked relay adds wire time on top (out of prototype scope).

## Frame size — wire bytes vs JSON / UTF-8 baselines

| Payload | tokens | v0.1 frame | v0.2 signed | JSON envelope* | raw UTF-8 | JSON/frame | UTF-8/frame | B/token (v0.1) |
|---|---|---|---|---|---|---|---|---|
| short ("Ack.") | 2 | 22 | 87 | 66 | 4 | 3.00× | 0.18× | 11.00 |
| medium (sync request) | 22 | 54 | 119 | 146 | 66 | 2.70× | 1.22× | 2.45 |
| long (relay paragraph) | 100 | 220 | 285 | 528 | 516 | 2.40× | 2.35× | 2.20 |

\* compact JSON envelope `{"sender":…,"channel":…,"seq":…,"tokens":[…]}`
with `separators=(",",":")` — the smallest reasonable JSON transport for
the same fields. Mean v0.1 frame: 98.7 B; mean JSON/frame ratio 2.70×.

Reading the table honestly:

- The frame beats the JSON baseline **2.4–3.0×** at every payload size;
  the gap narrows as payloads grow (varint token ids ~2.2–2.5 B/token
  vs ~5–7 JSON chars/token), and the fixed ~20 B header dominates tiny
  payloads (B/token 11.0 at 2 tokens).
- Against raw UTF-8 text the frame is **larger for short messages**
  (0.18×) and smaller only from ~22 tokens up (1.22×, 2.35×) — the wire
  carries token ids, not text, so "beats UTF-8" is the wrong frame for
  tiny payloads; the honest claim is the JSON ratio and the bit-exact
  token transport, not universal byte shrinkage.
- v0.2 signed manifests add exactly **65 B** (sig_len + 64 B Ed25519).

## Restart resilience (ROADMAP A1 store-and-forward)

| Check | Result |
|---|---|
| Messages published while receiver OFFLINE | 200 |
| Live deliveries before restart (must be 0) | 0 |
| Delivered after hub restart + receiver join | **200/200** |
| FIFO order + token-id bit-exactness | exact (all 200) |
| Online phase: live delivery | 50/50 token-exact |
| Duplicates after second restart + rejoin | **0** |
| Join + drain time after restart | 0.482 s (incl. tokenizer load + registry hash check) |
| Spool files | `channel_1001.log`, `channel_1001.cursors.json` |

"Restart" = hub instance destroyed and a fresh `Hub(spool_dir=...)`
created over the same directory — the same bar as
`test/test_spool.py`'s A1 acceptance test (durability is OS-level;
for the in-process prototype a process-level restart adds nothing to
delivery semantics).

## Caveats (honest ones)

- In-process, single-threaded, one host: these are transport-primitive
  numbers, not network numbers. No socket, no relay chain, no fsync
  knob yet (spool is append+flush; a fsync-per-append option can come
  if it earns its cost).
- One machine, one run per table; run-to-run variance measured over five
  consecutive runs (2026-12-12): within ~3% for throughput and p50/mean,
  up to ~15% at p99 and ~22% for the single-sample max (note above).
  Phase D (paper evaluation) should re-run on the CI matrix
  and report per-OS rows before quoting anything as canonical.
- Latency includes Python interpreter + queue overhead, which for
  sub-0.1 ms samples is the dominant term.

## CI matrix re-run (Phase D / paper item D2) — 2026-12-12

This section discharges the Phase D caveat above ("re-run on the CI matrix
and report per-OS rows before quoting anything as canonical"). The FULL bench
(real iteration counts, `--json`) ran on the GitHub-hosted runner matrix via
`.github/workflows/bench-full-matrix.yml`; the raw per-OS JSON is committed
under `bench/ci-results/2026-12-12-c891232/` (bot commit `91582cc`).

| | |
|---|---|
| Workflow run | bench-full-matrix run 48955412073 (workflow_dispatch, 2026-12-12T09:01Z) |
| Commit measured | `c891232` — bench hot paths functionally identical to `faa33c1`: the only changes since are docstring/lint edits plus a decoder error-path hardening (malformed UTF-8 sender now raises `FrameError`); no hot-path or wire-format change — wire bytes identical (determinism check below), full test suite green on all three OSes at `c891232` |
| Runners | ubuntu-latest: Linux 7.0.0-1018-aws x86-64, 4 CPUs, Python 3.13.18 · macos-latest: macOS 26.7.3 arm64, 3 CPUs, Python 3.13.17 · windows-latest: Windows Server 2025 (10.0.26100), 4 CPUs, Python 3.13.17 |
| Command | `python bench/bench.py --json bench-<os>.json` (full mode — same iteration counts as the tables above) |

Reproduce: dispatch `bench-full-matrix.yml` (Actions tab → Run workflow) —
a dispatch runs at the selected branch's HEAD and the results directory
records the measured SHA — or run the command above per OS locally at the
commit of interest; results commit back to `bench/ci-results/`.

### Throughput per OS (send path)

| OS | path | send frames/s | send tokens/s | e2e frames/s | e2e tokens/s |
|---|---|---|---|---|---|
| ubuntu-latest | text | 15,207.6 | 628,135.3 | 10,839.7 | 447,724.8 |
| ubuntu-latest | raw | 15,647.1 | 2,002,825.3 | 12,785.5 | 1,636,549.0 |
| macos-latest | text | 11,369.7 | 469,615.5 | 7,018.0 | 289,872.3 |
| macos-latest | raw | 11,217.7 | 1,435,860.9 | 8,336.0 | 1,067,014.0 |
| windows-latest | text | 10,312.9 | 425,962.6 | 8,075.6 | 333,554.3 |
| windows-latest | raw | 9,797.5 | 1,254,078.5 | 8,544.3 | 1,093,670.1 |

### Latency per OS (ms, send → recv, n=400 per path)

| OS | path | p50 | p95 | p99 | min | max | mean |
|---|---|---|---|---|---|---|---|
| ubuntu-latest | text | 0.037 | 0.171 | 0.188 | 0.011 | 0.632 | 0.072 |
| ubuntu-latest | raw | 0.062 | 0.073 | 0.075 | 0.060 | 0.104 | 0.063 |
| macos-latest | text | 0.040 | 0.273 | 0.413 | 0.011 | 0.586 | 0.094 |
| macos-latest | raw | 0.079 | 0.189 | 0.221 | 0.076 | 0.970 | 0.091 |
| windows-latest | text | 0.051 | 0.235 | 0.253 | 0.015 | 0.411 | 0.099 |
| windows-latest | raw | 0.101 | 0.114 | 0.130 | 0.097 | 0.220 | 0.103 |

### Determinism + contract checks (all three OSes)

- Frame-size byte counts identical across all three OSes and equal to the
  tables above (the encoding is deterministic; verified field-by-field
  against the committed JSON).
- Restart-resilience contract holds on all three OSes: 200/200 delivered
  across restart, FIFO token-exact, 0 live deliveries while the receiver was
  offline, 50/50 live token-exact, 0 duplicates after a second restart +
  rejoin. Join+drain after restart: 0.268 s (ubuntu), 0.252 s (macos),
  0.414 s (windows).
- The correctness contract (`check_results`) passed on every run — a
  violation fails the bench with a non-zero exit.

Reading honestly: timing numbers are host-dependent — the CI runners outpace
the development host here, and the spread between hosts is larger than the
measured run-to-run variance on one machine (≤4% throughput spread across
five consecutive runs). Treat them as
order-of-magnitude + ratios, not constants — the same rule as the tables
above. Byte counts and delivery contracts are deterministic and
OS-independent.
