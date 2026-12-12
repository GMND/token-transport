"""Primary-statistics benchmarks (ROADMAP item S1, Phase S -- no new features).

Real workloads on real code paths: the real pinned tokenizer, real wire
bytes, real hub instances, a real store-and-forward spool directory on
disk. No mocks, no synthetic timers. Every number is reproducible -- see
``bench/RESULTS.md`` for the committed table (machine, Python version,
date, commit SHA) and the commands that regenerate it:

    python bench/bench.py             # full run: real iteration counts
    python bench/bench.py --smoke     # reduced N + loose bounds (CI job bench-smoke)
    python bench/bench.py --json out.json   # machine-readable results

Measured paths (all in-process, single-threaded -- the prototype hub's
deployment shape; networked relays are out of prototype scope):

  ``bench_throughput()``
      frames/s and tokens/s over two transport paths:
      - "text": ``Node.send`` -- tokenize (pinned qwen3 tokenizer) +
        encode + publish + deliver;
      - "raw": ``Node.send_raw`` -- the transport primitive with seeded,
        reproducible token-id blocks (no tokenization in the loop).
  ``bench_latency()``
      per-frame send -> recv wall time (``time.perf_counter`` around
      ``Node.send``/``Node.send_raw`` + ``Node.recv``): min/p50/p95/p99/
      max/mean. Percentiles are nearest-rank over the sample list.
  ``bench_frame_size()``
      wire-frame bytes (v0.1 and the v0.2 signed manifest) vs the two
      baselines a JSON/text transport would pay for the same payload: a
      compact JSON envelope (sender/channel/seq/tokens) and the raw
      UTF-8 text bytes.
  ``bench_restart_resilience()``
      ROADMAP A1 store-and-forward under a hub restart: a sender
      publishes while the receiver is OFFLINE (never joined), the hub
      instance is destroyed and a fresh ``Hub(spool_dir=...)`` is created
      over the same directory ("restart"), the receiver joins and must
      get every message exactly once, FIFO, token-id-exact. Then: an
      online receiver gets live delivery, a second restart + rejoin must
      yield ZERO duplicates (cursors advanced past live-delivered frames).

"Restart" means hub-instance destruction + recreation over the same
spool directory -- the same bar as ``test/test_spool.py``'s A1
acceptance test (durability is OS-level; for the in-process prototype a
process-level restart adds nothing to delivery semantics).
"""
from __future__ import annotations

import argparse
import gc
import json
import math
import os
import platform
import random
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from proto.framing import encode_frame, encode_frame_v2
from proto.hub import Hub
from proto.node import Node
from proto.registry import Registry

REGISTRY_PATH = ROOT / "registry" / "registry.json"
TOKENIZER_PATH = ROOT / "registry" / "tokenizers" / "qwen3-tokenizer.json"
FAMILY = "qwen3"

# Fixed corpus (committed -> every run measures the same payloads).
MSG_SHORT = "Ack."
MSG_MEDIUM = "Sync request: job 42 finished, checksum 9f2ac1. Awaiting your ack."
MSG_LONG = (
    "The relay network exchanges token identifiers rather than rendered "
    "text, which keeps the wire format small and the receiving agent in "
    "complete control of detokenization. Frames carry only channel, "
    "sender, sequence number and the token ids themselves; nothing else "
    "is parsed, no markup is interpreted, and the hub never touches the "
    "payload beyond routing. A restarted relay picks up its spool log "
    "where it left off, so an offline receiver still gets every message "
    "exactly once, in order, with the token ids bit-exact."
)
CORPUS = [MSG_SHORT, MSG_MEDIUM, MSG_LONG]

# Iteration counts per mode; "full" is the RESULTS.md run.
SIZES = {
    "smoke": {
        "throughput_text": 60, "throughput_raw": 120, "raw_tokens": 32,
        "latency": 25, "restart_offline": 6, "restart_online": 3,
        "restart_tokens": 24,
    },
    "full": {
        "throughput_text": 2000, "throughput_raw": 4000, "raw_tokens": 128,
        "latency": 400, "restart_offline": 200, "restart_online": 50,
        "restart_tokens": 24,
    },
}


class BenchError(RuntimeError):
    """A benchmark measured something outside its correctness contract."""


def percentile(samples, p):
    """Nearest-rank percentile (value at rank ceil(p/100 * n)) of sorted floats."""
    xs = sorted(samples)
    rank = max(1, min(len(xs), math.ceil(p / 100.0 * len(xs))))
    return xs[rank - 1]


def latency_stats(samples):
    """min/p50/p95/p99/max/mean (ms) over a list of latency samples."""
    xs = sorted(samples)
    return {
        "n": len(xs),
        "min_ms": round(xs[0], 4),
        "p50_ms": round(percentile(xs, 50), 4),
        "p95_ms": round(percentile(xs, 95), 4),
        "p99_ms": round(percentile(xs, 99), 4),
        "max_ms": round(xs[-1], 4),
        "mean_ms": round(sum(xs) / len(xs), 4),
    }


def machine_info():
    """Provenance for RESULTS.md: machine, OS, CPU count, Python build."""
    return {
        "platform": platform.platform(),
        "os": platform.system(),
        "os_release": platform.release(),
        "machine": platform.machine(),
        "processor": platform.processor() or "n/a",
        "cpus": os.cpu_count(),
        "python": platform.python_version(),
        "python_implementation": platform.python_implementation(),
    }


def git_sha():
    """Short SHA of the checked-out tree ("unknown" outside a git checkout)."""
    try:
        out = subprocess.run(["git", "rev-parse", "--short", "HEAD"],
                             cwd=str(ROOT), capture_output=True, text=True,
                             timeout=10)
        return out.stdout.strip() or "unknown"
    except (OSError, subprocess.SubprocessError):
        return "unknown"


def join_node(hub, td, node_id, registry):
    """Run the real onboarding path: one config file + Node.join (registry-checked)."""
    cfg = {"node_id": node_id, "family": FAMILY, "tokenizer": str(TOKENIZER_PATH)}
    path = Path(td) / f"{node_id}.json"
    path.write_text(json.dumps(cfg), encoding="utf-8")
    return Node.join(path, registry, hub)


def id_blocks(seed, n_blocks, tokens_per_block, vocab_size):
    """Seeded, reproducible raw token-id blocks (transport-primitive load)."""
    rnd = random.Random(seed)
    return [[rnd.randrange(1000, vocab_size - 1000)
             for _ in range(tokens_per_block)] for _ in range(n_blocks)]


# -- the four benchmarks (ROADMAP S1 acceptance list) ----------------------

def bench_throughput(sender, receiver, registry, cfg):
    """frames/s + tokens/s over the text path and the raw transport path."""
    out = {}
    # -- text path: Node.send (tokenize + encode + publish + deliver)
    n = cfg["throughput_text"]
    msgs = [CORPUS[i % len(CORPUS)] for i in range(n)]
    t0 = time.perf_counter()
    for m in msgs:
        sender.send(m)
    t1 = time.perf_counter()
    frames = receiver.drain()
    t2 = time.perf_counter()
    if len(frames) != n:
        raise BenchError(f"throughput(text): delivered {len(frames)}/{n} frames")
    tokens = sum(len(f.tokens) for f in frames)
    send_s, e2e_s = t1 - t0, t2 - t0
    out["text"] = {
        "path": "Node.send: tokenize(pinned qwen3) + encode + hub.publish + deliver",
        "frames": n, "tokens": tokens,
        "send_seconds": round(send_s, 4),
        "send_frames_per_s": round(n / send_s, 1),
        "send_tokens_per_s": round(tokens / send_s, 1),
        "e2e_seconds": round(e2e_s, 4),
        "e2e_frames_per_s": round(n / e2e_s, 1),
        "e2e_tokens_per_s": round(tokens / e2e_s, 1),
    }
    # -- raw path: Node.send_raw with fixed id blocks (no tokenization)
    n_raw = cfg["throughput_raw"]
    blocks = id_blocks(42, n_raw, cfg["raw_tokens"],
                       registry.family(FAMILY).vocab_size)
    t0 = time.perf_counter()
    for ids in blocks:
        sender.send_raw(ids)
    t1 = time.perf_counter()
    frames = receiver.drain()
    t2 = time.perf_counter()
    if len(frames) != n_raw:
        raise BenchError(f"throughput(raw): delivered {len(frames)}/{n_raw} frames")
    tokens = sum(len(f.tokens) for f in frames)
    send_s, e2e_s = t1 - t0, t2 - t0
    out["raw"] = {
        "path": "Node.send_raw: seeded token-id blocks (no tokenization in the loop)",
        "frames": n_raw, "tokens": tokens,
        "send_seconds": round(send_s, 4),
        "send_frames_per_s": round(n_raw / send_s, 1),
        "send_tokens_per_s": round(tokens / send_s, 1),
        "e2e_seconds": round(e2e_s, 4),
        "e2e_frames_per_s": round(n_raw / e2e_s, 1),
        "e2e_tokens_per_s": round(tokens / e2e_s, 1),
    }
    return out


def bench_latency(sender, receiver, registry, cfg):
    """Send -> recv wall time per frame: min/p50/p95/p99/max/mean (ms)."""
    n = cfg["latency"]
    text_samples = []
    for i in range(n):
        m = CORPUS[i % len(CORPUS)]
        t0 = time.perf_counter()
        sender.send(m)
        f = receiver.recv(timeout=10.0)
        t1 = time.perf_counter()
        if f is None:
            raise BenchError("latency(text): recv timed out "
                             "(in-process frames are queued synchronously)")
        text_samples.append((t1 - t0) * 1000.0)
    blocks = id_blocks(43, n, cfg["raw_tokens"],
                       registry.family(FAMILY).vocab_size)
    raw_samples = []
    for ids in blocks:
        t0 = time.perf_counter()
        sender.send_raw(ids)
        f = receiver.recv(timeout=10.0)
        t1 = time.perf_counter()
        if f is None:
            raise BenchError("latency(raw): recv timed out")
        raw_samples.append((t1 - t0) * 1000.0)
    return {
        "text": latency_stats(text_samples),
        "raw": latency_stats(raw_samples),
        "measurement": "perf_counter around send + recv (in-process queue hop)",
    }


def bench_frame_size(sender, channel):
    """Wire-frame bytes vs compact-JSON and raw-UTF-8 baselines, per payload."""
    tok = sender.tokenizer
    rows = []
    for i, (label, text) in enumerate((("short", MSG_SHORT),
                                       ("medium", MSG_MEDIUM),
                                       ("long", MSG_LONG))):
        ids = tok.encode(text).ids
        seq = i + 1
        f1 = encode_frame(channel, "bench-node", seq, ids)
        f2 = encode_frame_v2(channel, "bench-node", seq, ids, b"\x00" * 64)
        js = json.dumps({"sender": "bench-node", "channel": channel,
                         "seq": seq, "tokens": ids},
                        separators=(",", ":")).encode("utf-8")
        raw = text.encode("utf-8")
        if len(f2) != len(f1) + 65:
            raise BenchError("frame size: v0.2 must be v0.1 + 65 bytes "
                             "(sig_len + signature)")
        rows.append({
            "payload": label, "tokens": len(ids),
            "frame_v1_bytes": len(f1), "frame_v2_bytes": len(f2),
            "json_bytes": len(js), "utf8_bytes": len(raw),
            "json_over_frame": round(len(js) / len(f1), 2),
            "utf8_over_frame": round(len(raw) / len(f1), 2),
            "bytes_per_token_v1": round(len(f1) / len(ids), 2),
        })
    summary = {
        "frame_v1_bytes_mean": round(
            sum(r["frame_v1_bytes"] for r in rows) / len(rows), 1),
        "json_over_frame_mean": round(
            sum(r["json_over_frame"] for r in rows) / len(rows), 2),
        "utf8_over_frame_mean": round(
            sum(r["utf8_over_frame"] for r in rows) / len(rows), 2),
        "v2_signed_overhead_bytes": 65,
    }
    return {
        "rows": rows, "summary": summary,
        "baselines": ("json = compact envelope {sender,channel,seq,tokens} "
                      "(separators=(',',':')); "
                      "utf8 = the plaintext's own byte length"),
    }


def bench_restart_resilience(registry, cfg):
    """A1 store-and-forward under a hub restart: exactly-once FIFO delivery."""
    n_off, n_on = cfg["restart_offline"], cfg["restart_online"]
    vocab = registry.family(FAMILY).vocab_size
    offline_ids = id_blocks(7, n_off, cfg["restart_tokens"], vocab)
    online_ids = id_blocks(8, n_on, cfg["restart_tokens"], vocab)
    with tempfile.TemporaryDirectory(prefix="tt-bench-spool-") as td:
        spool_dir = Path(td) / "spool"
        # Phase 1: sender online, receiver OFFLINE (never joined) -> spool only.
        hub1 = Hub(spool_dir=spool_dir)
        alice = join_node(hub1, td, "bench-alice", registry)
        for ids in offline_ids:
            alice.send_raw(ids)
        delivered_before = hub1.delivered  # 0: no subscriber existed
        del hub1, alice
        gc.collect()
        # "restart": fresh hub over the same spool directory; receiver joins.
        hub2 = Hub(spool_dir=spool_dir)
        t0 = time.perf_counter()
        bob = join_node(hub2, td, "bench-bob", registry)  # spool drains on join
        frames = bob.drain()
        join_drain_s = time.perf_counter() - t0
        got = [f.tokens for f in frames]
        ok_count = len(frames) == n_off
        ok_fifo_exact = got == offline_ids
        # Phase 2: receiver online (live delivery), sender restarts too.
        alice2 = join_node(hub2, td, "bench-alice", registry)  # rejoin: new key/session
        for ids in online_ids:
            alice2.send_raw(ids)
        live = bob.drain()
        ok_live = [f.tokens for f in live] == online_ids
        del hub2, bob, alice2
        gc.collect()
        # Second restart + rejoin: cursors past live-delivered frames -> zero dupes.
        hub3 = Hub(spool_dir=spool_dir)
        bob2 = join_node(hub3, td, "bench-bob", registry)
        extra = bob2.drain()
        files = sorted(p.name for p in spool_dir.iterdir())
    return {
        "offline_messages": n_off, "delivered_after_restart": len(frames),
        "all_delivered": ok_count, "fifo_token_exact": ok_fifo_exact,
        "delivered_before_restart": delivered_before,
        "online_messages": n_on, "live_delivered": len(live),
        "live_token_exact": ok_live,
        "rejoin_duplicates": len(extra),
        "no_duplicates_on_rejoin": len(extra) == 0,
        "join_plus_drain_seconds": round(join_drain_s, 4),
        "spool_dir_files": files,
        "restart_semantics": ("hub instance destroyed + fresh Hub(spool_dir) over the "
                              "same directory (A1 bar, as in test/test_spool.py)"),
    }


# -- checks + report ---------------------------------------------------------

def check_results(res):
    """Correctness contract (both modes) + loose sanity bounds (smoke mode).

    Full mode deliberately sets NO performance floors: Phase S reports
    real numbers; it does not invent gates. Smoke mode adds loose floors
    (frames/s > 1, p95 < 60 s) that catch a broken/hung bench, not slow CI.
    """
    problems = []
    t, lat, fs, rr = (res["throughput"], res["latency"],
                      res["frame_size"], res["restart_resilience"])
    for path in ("text", "raw"):
        tp, ls = t[path], lat[path]
        if tp["tokens"] <= 0 or tp["frames"] <= 0:
            problems.append(f"throughput[{path}]: non-positive tokens/frames")
        if tp["send_frames_per_s"] <= 0:
            problems.append(f"throughput[{path}]: non-positive frames/s")
        if not (0.0 <= ls["p50_ms"] <= ls["p95_ms"] <= ls["p99_ms"] <= ls["max_ms"]):
            problems.append(f"latency[{path}]: percentile ordering broken")
        if ls["p95_ms"] >= 60000.0:
            problems.append(f"latency[{path}]: p95 >= 60 s (hang?)")
        if res["mode"] == "smoke" and tp["send_frames_per_s"] <= 1.0:
            problems.append(f"smoke floor: throughput[{path}] <= 1 frame/s")
    medium = next(r for r in fs["rows"] if r["payload"] == "medium")
    if medium["json_bytes"] <= medium["frame_v1_bytes"]:
        problems.append("frame size: JSON baseline not larger than the "
                        "frame (medium payload)")
    if fs["summary"]["v2_signed_overhead_bytes"] != 65:
        problems.append("frame size: v0.2 overhead must be 65 bytes")
    if not (rr["all_delivered"] and rr["fifo_token_exact"]
            and rr["live_token_exact"] and rr["no_duplicates_on_rejoin"]):
        problems.append("restart resilience: delivery contract violated")
    if rr["delivered_before_restart"] != 0:
        problems.append("restart resilience: offline receiver got live deliveries")
    if problems:
        raise BenchError("; ".join(problems))


def print_report(res):
    """Human-readable ASCII table of the whole run."""
    m = res["machine"]
    line = "=" * 76
    print(line)
    print(f"token-transport benchmarks -- mode={res['mode']}  {res['timestamp_utc']}")
    print(f"commit {res['commit']} | {m['platform']} | {m['cpus']} CPUs | "
          f"Python {m['python']} ({m['python_implementation']})")
    print(f"family {res['family']} channel {res['channel']} | "
          f"iterations {res['iteration_counts']}")
    print(line)
    t, lat, fs, rr = (res["throughput"], res["latency"],
                      res["frame_size"], res["restart_resilience"])
    for path in ("text", "raw"):
        tp, ls = t[path], lat[path]
        print(f"throughput [{path}]  {tp['path']}")
        print(f"  frames {tp['frames']:,} | tokens {tp['tokens']:,} | "
              f"send {tp['send_seconds']:.3f} s | e2e {tp['e2e_seconds']:.3f} s")
        print(f"  send: {tp['send_frames_per_s']:>12,.1f} frames/s  "
              f"{tp['send_tokens_per_s']:>12,.1f} tokens/s")
        print(f"  e2e : {tp['e2e_frames_per_s']:>12,.1f} frames/s  "
              f"{tp['e2e_tokens_per_s']:>12,.1f} tokens/s")
        print(f"latency send->recv [{path}] (ms, n={ls['n']}): "
              f"p50 {ls['p50_ms']:.3f} | p95 {ls['p95_ms']:.3f} | "
              f"p99 {ls['p99_ms']:.3f} | min {ls['min_ms']:.3f} | "
              f"max {ls['max_ms']:.3f} | mean {ls['mean_ms']:.3f}")
    print("frame size (bytes):")
    for r in fs["rows"]:
        print(f"  {r['payload']:<6} tokens {r['tokens']:>4} | "
              f"v0.1 frame {r['frame_v1_bytes']:>5} | "
              f"v0.2 {r['frame_v2_bytes']:>5} | JSON {r['json_bytes']:>5} | "
              f"UTF-8 {r['utf8_bytes']:>5} | "
              f"JSON/frame {r['json_over_frame']:>5.2f}x | "
              f"UTF-8/frame {r['utf8_over_frame']:>5.2f}x | "
              f"B/token {r['bytes_per_token_v1']:.2f}")
    s = fs["summary"]
    print(f"  mean: v0.1 frame {s['frame_v1_bytes_mean']:.1f} B | "
          f"JSON/frame {s['json_over_frame_mean']:.2f}x | "
          f"v0.2 signed overhead +{s['v2_signed_overhead_bytes']} B")
    print(f"restart resilience: {rr['delivered_after_restart']}/"
          f"{rr['offline_messages']} delivered across restart | "
          f"FIFO token-exact {rr['fifo_token_exact']} | "
          f"live {rr['live_delivered']}/{rr['online_messages']} "
          f"token-exact {rr['live_token_exact']} | "
          f"rejoin duplicates {rr['rejoin_duplicates']}")
    print(f"  join+drain after restart: {rr['join_plus_drain_seconds']:.3f} s | "
          f"live deliveries before restart "
          f"(receiver offline): {rr['delivered_before_restart']} | "
          f"spool files: {', '.join(rr['spool_dir_files'])}")
    print(line)
    print("ALL CHECKS PASSED")


def main(argv=None):
    """CLI entry point. Returns the process exit code (0 = green)."""
    ap = argparse.ArgumentParser(
        description="token-transport primary-statistics benchmarks (ROADMAP S1)")
    ap.add_argument("--smoke", action="store_true",
                    help="reduced iterations + loose bounds (CI job bench-smoke)")
    ap.add_argument("--json", metavar="PATH",
                    help="write machine-readable results JSON to PATH")
    args = ap.parse_args(argv)
    mode = "smoke" if args.smoke else "full"
    cfg = dict(SIZES[mode])
    registry = Registry(REGISTRY_PATH)
    channel = registry.family(FAMILY).channel
    res = {
        "mode": mode,
        "timestamp_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "machine": machine_info(),
        "commit": git_sha(),
        "iteration_counts": cfg,
        "family": FAMILY,
        "channel": channel,
    }
    with tempfile.TemporaryDirectory(prefix="tt-bench-") as td:
        hub = Hub()
        sender = join_node(hub, td, "bench-sender", registry)
        receiver = join_node(hub, td, "bench-receiver", registry)
        res["throughput"] = bench_throughput(sender, receiver, registry, cfg)
        res["latency"] = bench_latency(sender, receiver, registry, cfg)
        res["frame_size"] = bench_frame_size(sender, channel)
    res["restart_resilience"] = bench_restart_resilience(registry, cfg)
    check_results(res)
    print_report(res)
    if args.json:
        Path(args.json).write_text(json.dumps(res, indent=2) + "\n",
                                   encoding="utf-8")
        print(f"\nresults JSON written to {args.json}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
