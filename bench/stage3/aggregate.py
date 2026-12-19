"""ttlog JSONL telemetry aggregation — Stage-3 usage statistics (issue #72).

Reads ttlog JSONL logs from dogfooding runs (``bench/stage3/dogfood.py`` or
any process run with ``proto.ttlog`` attached) and aggregates the Stage-3
statistic classes of ROADMAP v3 Stage 3 (OC-4) WITH provenance:

  * sessions         — hub generations, connection open/close spans, node
                       activity spans (first/last event per node_id)
  * messages         — node.send / hub.publish / node.recv counts, token
                       counts, wire bytes, fan-out deliveries
  * delivery latency — node.send -> node.recv pairing per
                       (channel, sender, seq, receiver); the EARLIEST match
                       for a pair is the live delivery latency; repeat
                       matches count as redeliveries (spool recovery)
  * rejections       — hub.publish_rejected by reason/sender, moderation
                       complaint rejections, hub.bad_request_line (F-259-2),
                       transport bad_line/bad_frame, node recv errors/timeouts
  * spool            — append counts, per-channel depth high-water, drain
                       counts/frames
  * node census      — hub.node_join / hub.node_leave / hub.census: joins
                       and leaves per channel, the reported version/build
                       of every node (owner instruction 7784316117 §2;
                       "unknown" = a node that reported neither)
  * relay            — the alpha.8 relay surface (proto/relay.py): servers
                       started, ingress client connections, spooled /
                       forwarded / replay-dropped / pin-refused /
                       peer-rejected / peer-lost events, redrained frames,
                       and the relay's OWN spool (spool.append events from
                       the relay process — a SEPARATE spool dir, counted
                       separately from the hub spools; its peer-link drains
                       log no spool.drain event by design, relay.forwarded
                       is the drain counter)

Discipline (ROADMAP A3 / RESULTS.md): every number printed comes from the
input files, and the ``--json`` record carries provenance — command, commit
SHA, machine, Python version, UTC date, and each input file's sha256 +
line/record counts. The tool never mutates its inputs and never raises on
bad lines: malformed lines are counted (``census.malformed_lines``) and
skipped; valid JSON that is not a ttlog record (missing ``ts``/``event``)
is counted separately (``census.foreign_json_lines`` — e.g. a chaos drop
log).

Latency caveat: pairing compares the wall clocks of two processes on ONE
host (the dogfood topology). Cross-host aggregation would need a clock-sync
caveat; this tool documents the assumption instead of hiding it.

Usage::

    python bench/stage3/aggregate.py EVIDENCE_DIR             # tables
    python bench/stage3/aggregate.py a.jsonl b.jsonl --json S  # + machine JSON
    python bench/stage3/aggregate.py --out-dir DIR EVIDENCE_DIR  # stats.json
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import platform
import subprocess
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]

#: ttlog record fingerprint: the three fixed leading keys (proto/ttlog.py)
_RECORD_KEYS = ("ts", "event", "level")


def _sha256(path: Path) -> str:
    """sha256 hex digest of a file (input provenance)."""
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _git_sha() -> str:
    """Short SHA of the measured commit (RESULTS.md provenance discipline)."""
    out = subprocess.run(["git", "-C", str(_REPO), "rev-parse", "--short",
                          "HEAD"], capture_output=True, text=True,
                         encoding="utf-8")
    return out.stdout.strip() or "unknown"


def _parse_ts(value):
    """Parse a ttlog ``ts`` (ISO-8601 UTC); None when unusable."""
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def read_records(path: Path):
    """Return (records, malformed, foreign) for one JSONL file.

    ``records`` = dicts carrying the ttlog fingerprint (ts/event/level);
    ``malformed`` = lines that are not valid JSON; ``foreign`` = valid JSON
    without the fingerprint (a different log format sharing the directory).
    A record with an unusable ``ts`` is kept (event census still counts it)
    but lands in ``bad_ts`` — time-based stats skip it.
    """
    records, malformed, foreign, bad_ts = [], 0, 0, 0
    lines = 0
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            lines += 1
            try:
                obj = json.loads(line)
            except ValueError:
                malformed += 1
                continue
            if not isinstance(obj, dict) or not all(
                    k in obj for k in _RECORD_KEYS):
                foreign += 1
                continue
            if _parse_ts(obj["ts"]) is None:
                bad_ts += 1
            records.append(obj)
    return records, malformed, foreign, bad_ts, lines


def _percentile(sorted_vals, p):
    """Nearest-rank percentile of a sorted list (p in 0..100)."""
    if not sorted_vals:
        return None
    idx = max(0, math.ceil(p / 100.0 * len(sorted_vals)) - 1)
    return sorted_vals[min(idx, len(sorted_vals) - 1)]


def _stats(vals):
    """min/p50/mean/p90/p95/max of a list of floats (None when empty)."""
    if not vals:
        return {"count": 0}
    s = sorted(vals)
    n = len(s)
    return {
        "count": n,
        "min": round(s[0], 6),
        "p50": round(_percentile(s, 50), 6),
        "mean": round(sum(s) / n, 6),
        "p90": round(_percentile(s, 90), 6),
        "p95": round(_percentile(s, 95), 6),
        "max": round(s[-1], 6),
    }


def aggregate(records):
    """Aggregate ttlog records into the Stage-3 statistics dict.

    Pure function over parsed records (order-insensitive); the caller adds
    provenance. Every counter is a census of WHAT THE LOG CONTAINS — zero
    is a real measurement, never a guess.
    """
    stats = {
        "census": {"records": len(records)},
        "sessions": {},
        "messages": {},
        "delivery_latency": {},
        "rejections": {},
        "spool": {},
        "node_census": {},
        "relay": {},
    }
    by_event = Counter()
    by_level = Counter()
    first_ts = last_ts = None
    sends = []          # (ts, rec) for node.send
    recvs = []          # (ts, rec) for node.recv
    nodes = defaultdict(lambda: {"first_ts": None, "last_ts": None,
                                 "sends": 0, "recvs": 0, "timeouts": 0})
    conn_spans = defaultdict(list)   # addr -> [("open"|"close", ts)]
    reject_reasons = Counter()
    reject_senders = Counter()
    lat_pairs = []                 # (latency_s, channel, sender, receiver, seq)
    redeliveries = 0
    unmatched = 0
    negative = 0
    by_node_send = defaultdict(lambda: {"count": 0, "n_tokens": 0,
                                        "frame_bytes": 0})
    by_channel_send = Counter()
    by_mode = Counter()
    signed = 0
    deliveries_total = 0
    publishes = 0
    spooled_publishes = 0
    by_node_recv = Counter()
    recv_tokens = 0
    spool_appends = Counter()
    spool_bytes = 0
    depth_hw = Counter()           # channel -> max(index)+1
    drains = 0
    drain_frames = 0
    drain_by_node = Counter()
    census_joins = Counter()        # channel -> hub.node_join count
    census_leaves = Counter()       # channel -> hub.node_leave count
    census_versions = {}            # node_id -> {"version","build","channel"}
    census_active_hw = Counter()    # channel -> max "active" seen on a join
    forum_starts = 0
    forum_stops = 0
    policy_events = Counter()      # default_mode -> count
    forum_channels = Counter()     # registry channel -> count
    relay_server_started = 0
    relay_conn_open = 0
    relay_conn_close = 0
    relay_spooled = 0
    relay_forwarded = 0
    relay_replay_drop = 0
    relay_pin_refused = Counter()   # reason -> count
    relay_peer_rejected = Counter()  # reason -> count
    relay_peer_lost = 0
    relay_redrained_frames = 0
    relay_spool_appends = Counter()  # channel -> relay-side appends
    relay_spool_bytes = 0
    relay_depth_hw = Counter()       # channel -> max(index)+1 (relay spool)

    for rec in records:
        ev = rec.get("event")
        by_event[ev] += 1
        by_level[rec.get("level")] += 1
        ts = _parse_ts(rec.get("ts"))
        if ts is not None:
            if first_ts is None or ts < first_ts:
                first_ts = ts
            if last_ts is None or ts > last_ts:
                last_ts = ts

        # -- sessions ------------------------------------------------------
        if ev == "hub.server_started":
            stats["sessions"]["hub_generations"] = \
                stats["sessions"].get("hub_generations", 0) + 1
        elif ev in ("hub.conn_open", "hub.conn_close"):
            conn_spans[rec.get("addr")].append((ev, ts))
        elif ev == "transport.joined":
            stats["sessions"]["joins"] = \
                stats["sessions"].get("joins", 0) + 1
        node_id = rec.get("node_id")
        if node_id and ev.startswith("node."):
            n = nodes[node_id]
            if ts is not None:
                if n["first_ts"] is None or ts < n["first_ts"]:
                    n["first_ts"] = ts
                if n["last_ts"] is None or ts > n["last_ts"]:
                    n["last_ts"] = ts
            if ev == "node.send":
                n["sends"] += 1
            elif ev == "node.recv":
                n["recvs"] += 1
            elif ev == "node.recv_timeout":
                n["timeouts"] += 1

        # -- messages ------------------------------------------------------
        if ev == "node.send":
            sends.append((ts, rec))
            nid = rec.get("node_id")
            by_node_send[nid]["count"] += 1
            by_node_send[nid]["n_tokens"] += int(rec.get("n_tokens", 0))
            by_node_send[nid]["frame_bytes"] += int(rec.get("frame_bytes", 0))
            by_channel_send[rec.get("channel")] += 1
            by_mode[rec.get("mode")] += 1
            if rec.get("signed"):
                signed += 1
        elif ev == "node.recv":
            recvs.append((ts, rec))
            by_node_recv[rec.get("node_id")] += 1
            recv_tokens += int(rec.get("n_tokens", 0))
        elif ev == "hub.publish":
            publishes += 1
            deliveries_total += int(rec.get("deliveries", 0))
            if rec.get("spool_index") is not None:
                spooled_publishes += 1

        # -- rejections ----------------------------------------------------
        elif ev == "hub.publish_rejected":
            reject_reasons[rec.get("reason")] += 1
            reject_senders[rec.get("sender")] += 1
        elif ev in ("moderation.complaint_rejected",
                    "moderation.complaint_accepted",
                    "moderation.ban_issued", "hub.ban_applied",
                    # F-259-2: the hub-side malformed-request-line event
                    # completes the rejection census (the client-side
                    # transport.bad_line already counted here).
                    "hub.bad_request_line",
                    "transport.bad_line", "transport.bad_frame",
                    "transport.reader_end", "node.recv_error",
                    "node.recv_timeout"):
            r = stats["rejections"]
            r[ev] = r.get(ev, 0) + 1

        # -- spool ---------------------------------------------------------
        elif ev == "spool.append" and rec.get("relay") is not True:
            ch = rec.get("channel")
            spool_appends[ch] += 1
            spool_bytes += int(rec.get("bytes", 0))
            idx = rec.get("index")
            if isinstance(idx, int):
                depth_hw[ch] = max(depth_hw[ch], idx + 1)
        elif ev == "spool.drain" and rec.get("relay") is not True:
            drains += 1
            drain_frames += int(rec.get("frames", 0))
            drain_by_node[rec.get("node_id")] += 1
        elif ev == "hub.node_join":
            ch = rec.get("channel")
            census_joins[ch] += 1
            if node_id:
                census_versions[node_id] = {
                    "version": rec.get("version"), "build": rec.get("build"),
                    "channel": ch}
            active = rec.get("active")
            if isinstance(active, int):
                census_active_hw[ch] = max(census_active_hw[ch], active)
        elif ev == "hub.node_leave":
            census_leaves[rec.get("channel")] += 1
        elif ev == "forum.started":
            forum_starts += 1
        elif ev == "forum.stopped":
            forum_stops += 1
        elif ev == "forum.policy_applied":
            policy_events[rec.get("default_mode")] += 1
            for ch in rec.get("registry_channels") or []:
                forum_channels[ch] += 1

        # -- relay surface (alpha.8 proto/relay.py telemetry) --------------
        if ev == "relay.server_started":
            relay_server_started += 1
        elif ev == "relay.conn_open":
            relay_conn_open += 1
        elif ev == "relay.conn_close":
            relay_conn_close += 1
        elif ev == "relay.spooled":
            relay_spooled += 1
        elif ev == "relay.forwarded":
            relay_forwarded += 1
        elif ev == "relay.replay_drop":
            relay_replay_drop += 1
        elif ev == "relay.pin_refused":
            relay_pin_refused[rec.get("reason")] += 1
        elif ev == "relay.peer_rejected":
            relay_peer_rejected[rec.get("reason")] += 1
        elif ev == "relay.peer_lost":
            relay_peer_lost += 1
        elif ev == "relay.redrained":
            relay_redrained_frames += int(rec.get("frames", 0))
        elif ev == "spool.append" and rec.get("relay") is True:
            # The relay's OWN spool (proto/relay.py tags its appends
            # relay=True) — a SEPARATE spool dir from the hub spools, so
            # its appends/depth are counted apart from the hub census.
            ch = rec.get("channel")
            relay_spool_appends[ch] += 1
            relay_spool_bytes += int(rec.get("bytes", 0))
            idx = rec.get("index")
            if isinstance(idx, int):
                relay_depth_hw[ch] = max(relay_depth_hw[ch], idx + 1)

    stats["census"]["by_event"] = dict(sorted(by_event.items()))
    stats["census"]["by_level"] = dict(sorted(by_level.items()))
    stats["census"]["time_span"] = {
        "first": first_ts.isoformat() if first_ts else None,
        "last": last_ts.isoformat() if last_ts else None,
        "seconds": round((last_ts - first_ts).total_seconds(), 3)
        if first_ts and last_ts else None,
    }

    # sessions: connection spans (LIFO pairing per addr) + node activity
    durations = []
    unpaired = 0
    for addr, events in sorted(conn_spans.items(), key=lambda kv: str(kv[0])):
        stack = []
        for kind, ts in events:
            if ts is None:
                continue
            if kind == "hub.conn_open":
                stack.append(ts)
            elif stack:
                durations.append((ts - stack.pop()).total_seconds())
            else:
                unpaired += 1
        unpaired += len(stack)
    stats["sessions"]["connections"] = {
        "opened": sum(1 for a in conn_spans.values()
                      for k, _ in a if k == "hub.conn_open"),
        "closed": sum(1 for a in conn_spans.values()
                      for k, _ in a if k == "hub.conn_close"),
        "spans_paired": len(durations),
        "span_seconds": _stats(durations),
        "unpaired": unpaired,
    }
    stats["sessions"]["nodes"] = {
        nid: {
            "first_ts": n["first_ts"].isoformat() if n["first_ts"] else None,
            "last_ts": n["last_ts"].isoformat() if n["last_ts"] else None,
            "span_seconds": round((n["last_ts"] - n["first_ts"]).total_seconds(), 3)
            if n["first_ts"] and n["last_ts"] else None,
            "sends": n["sends"], "recvs": n["recvs"],
            "timeouts": n["timeouts"],
        }
        for nid, n in sorted(nodes.items(), key=lambda kv: str(kv[0]))
    }
    stats["sessions"].setdefault("hub_generations", 0)
    stats["sessions"].setdefault("joins", 0)

    # messages
    sends_all = [int(r.get("frame_bytes", 0)) for _, r in sends]
    stats["messages"] = {
        "node_send": {
            "count": len(sends),
            "by_node": {k: dict(v) for k, v in sorted(
                by_node_send.items(), key=lambda kv: str(kv[0]))},
            "by_channel": {str(k): v for k, v in sorted(
                by_channel_send.items(), key=lambda kv: str(kv[0]))},
            "by_mode": dict(sorted(by_mode.items(), key=lambda kv: str(kv[0]))),
            "signed": signed,
            "n_tokens_total": sum(v["n_tokens"] for v in by_node_send.values()),
            "frame_bytes_total": sum(sends_all),
            "frame_bytes_mean": round(sum(sends_all) / len(sends_all), 1)
            if sends_all else None,
        },
        "hub_publish": {
            "count": publishes,
            "deliveries_total": deliveries_total,
            "deliveries_mean": round(deliveries_total / publishes, 3)
            if publishes else None,
            "spooled": spooled_publishes,
        },
        "node_recv": {
            "count": len(recvs),
            "by_node": {k: v for k, v in sorted(by_node_recv.items(),
                                                key=lambda kv: str(kv[0]))},
            "n_tokens_total": recv_tokens,
        },
    }

    # -- delivery latency: pair sends with the EARLIEST unconsumed recv
    #    per (channel, sender, seq, receiver); repeats = redeliveries -------
    recv_index = defaultdict(lambda: defaultdict(list))
    for ts, rec in recvs:
        if ts is None:
            continue
        key = (rec.get("channel"), rec.get("sender"), rec.get("seq"))
        recv_index[key][rec.get("node_id")].append((ts, rec))
    for key in recv_index:
        for nid in recv_index[key]:
            recv_index[key][nid].sort(key=lambda tr: tr[0])
    consumed = defaultdict(int)     # (key, receiver) -> how many used
    for ts, rec in sorted(sends, key=lambda tr: (tr[0] is None, tr[0])):
        if ts is None:
            continue
        # node.send records carry the SENDER as "node_id" (not "sender"),
        # so the pairing key mirrors the recv side: (channel, sender, seq).
        key = (rec.get("channel"), rec.get("node_id"), rec.get("seq"))
        per_recv = recv_index.get(key, {})
        if not per_recv:
            unmatched += 1
            continue
        for receiver, lst in per_recv.items():
            c = consumed[(key, receiver)]
            if c >= len(lst):
                continue
            rts, rrec = lst[c]
            consumed[(key, receiver)] = c + 1
            lat = (rts - ts).total_seconds()
            if lat < 0:
                negative += 1
                continue
            if c == 0:
                lat_pairs.append((lat, key[0], key[1], receiver, key[2],
                                  ts.isoformat()))
    # redeliveries: surplus recvs of a (key, receiver) beyond the first
    # consumed one (a drain re-delivering a live-received frame lands here)
    for (key, receiver), c in consumed.items():
        if c > 0:
            redeliveries += len(recv_index[key][receiver]) - c
    lats = [p[0] for p in lat_pairs]
    stats["delivery_latency"] = {
        "paired": len(lat_pairs),
        "unmatched_sends": unmatched,
        "redeliveries": redeliveries,
        "negative_excluded": negative,
        "seconds": _stats(lats),
        "note": ("pairing key (channel, sender, seq, receiver); earliest "
                 "match = live delivery; same-host wall clocks; repeat "
                 "matches counted as redeliveries (spool recovery)"),
    }
    stats["latency_pairs"] = [
        {"latency_s": round(p[0], 6), "channel": p[1], "sender": p[2],
         "receiver": p[3], "seq": p[4], "send_ts": p[5]}
        for p in sorted(lat_pairs, key=lambda p: p[0])
    ]

    stats["rejections"].setdefault("publish_rejected_total",
                                   sum(reject_reasons.values()))
    stats["rejections"]["by_reason"] = dict(sorted(
        reject_reasons.items(), key=lambda kv: str(kv[0])))
    stats["rejections"]["by_sender"] = dict(sorted(
        reject_senders.items(), key=lambda kv: str(kv[0])))
    stats["forum"] = {
        "starts": forum_starts,
        "stops": forum_stops,
        "policy_events_by_mode": dict(sorted(policy_events.items(),
                                             key=lambda kv: str(kv[0]))),
        "registry_channels_seen": dict(sorted(forum_channels.items(),
                                              key=lambda kv: str(kv[0]))),
        "note": ("forum.started/forum.stopped/forum.policy_applied census "
                 "(forum-surface dogfooding, issue #73); zero on a run "
                 "without forum processes"),
    }
    stats["relay"] = {
        "servers_started": relay_server_started,
        "ingress_conns": {"opened": relay_conn_open,
                          "closed": relay_conn_close},
        "spooled": relay_spooled,
        "forwarded": relay_forwarded,
        "replay_dropped": relay_replay_drop,
        "pin_refused_by_reason": dict(sorted(
            relay_pin_refused.items(), key=lambda kv: str(kv[0]))),
        "peer_rejected_by_reason": dict(sorted(
            relay_peer_rejected.items(), key=lambda kv: str(kv[0]))),
        "peer_lost": relay_peer_lost,
        "redrained_frames": relay_redrained_frames,
        "spool": {
            "appends": sum(relay_spool_appends.values()),
            "by_channel": {str(k): v for k, v in sorted(
                relay_spool_appends.items(), key=lambda kv: str(kv[0]))},
            "depth_high_water": {str(k): v for k, v in sorted(
                relay_depth_hw.items(), key=lambda kv: str(kv[0]))},
            "bytes_total": relay_spool_bytes,
        },
        "note": ("relay.* event census (alpha.8 relay surface, proto/"
                 "relay.py); the relay's OWN spool is counted apart from "
                 "the hub spools (spool.append relay=True records only); "
                 "zero on a run without relay processes"),
    }
    stats["spool"] = {
        "appends": sum(spool_appends.values()),
        "by_channel": {str(k): v for k, v in sorted(
            spool_appends.items(), key=lambda kv: str(kv[0]))},
        "depth_high_water": {str(k): v for k, v in sorted(
            depth_hw.items(), key=lambda kv: str(kv[0]))},
        "bytes_total": spool_bytes,
        "drains": drains,
        "drain_frames": drain_frames,
        "drain_by_node": {k: v for k, v in sorted(
            drain_by_node.items(), key=lambda kv: str(kv[0]))},
    }
    # -- node census (owner instruction 7784316117 §2, items 8-10) ---------
    # A census of WHAT THE LOG CONTAINS: joins, leaves, the active-count
    # high-water per channel, and the version/build each node reported.
    stats["node_census"] = {
        "joins": sum(census_joins.values()),
        "joins_by_channel": {str(k): v for k, v in sorted(
            census_joins.items(), key=lambda kv: str(kv[0]))},
        "leaves": sum(census_leaves.values()),
        "leaves_by_channel": {str(k): v for k, v in sorted(
            census_leaves.items(), key=lambda kv: str(kv[0]))},
        "active_high_water": {str(k): v for k, v in sorted(
            census_active_hw.items(), key=lambda kv: str(kv[0]))},
        "nodes": {str(k): dict(v) for k, v in sorted(
            census_versions.items(), key=lambda kv: str(kv[0]))},
        "versions_reported": dict(sorted(Counter(
            v["version"] for v in census_versions.values()).items(),
            key=lambda kv: str(kv[0]))),
        "note": ("hub.node_join/hub.node_leave census (owner instruction "
                 "7784316117 section 2); a version/build of 'unknown' = "
                 "the node reported neither (an old node stays joinable)"),
    }
    return stats


def _fmt_stats(d):
    """One-line rendering of a _stats() dict (or 'n/a')."""
    if not d or not d.get("count"):
        return "n/a (no samples)"
    return (f"n={d['count']} min={d['min']}s p50={d['p50']}s "
            f"mean={d['mean']}s p90={d['p90']}s p95={d['p95']}s "
            f"max={d['max']}s")


def render_report(stats):
    """Render the human-readable Stage-3 tables (RESULTS.md style)."""
    out = []
    add = out.append
    cen = stats["census"]
    add("## ttlog telemetry census")
    add("")
    add(f"- records: {cen['records']}   time span: {cen['time_span']['first']}"
        f" -> {cen['time_span']['last']}"
        f" ({cen['time_span']['seconds']} s)")
    add(f"- malformed lines: {cen.get('malformed_lines', 0)}"
        f"   foreign JSON lines: {cen.get('foreign_json_lines', 0)}"
        f"   bad ts: {cen.get('bad_ts', 0)}")
    add("- events by type: " + ", ".join(f"{k}={v}"
                                         for k, v in cen["by_event"].items()))
    add("")
    ses = stats["sessions"]
    add("## Sessions")
    add("")
    add(f"- hub generations (server_started): {ses.get('hub_generations', 0)}")
    add(f"- client joins (transport.joined): {ses.get('joins', 0)}")
    c = ses["connections"]
    add(f"- hub connections: {c['opened']} opened / {c['closed']} closed"
        f" / {c['spans_paired']} spans paired")
    add(f"- connection span seconds: {_fmt_stats(c['span_seconds'])}")
    for nid, n in ses["nodes"].items():
        add(f"- node {nid}: sends={n['sends']} recvs={n['recvs']}"
            f" timeouts={n['timeouts']} span={n['span_seconds']}s"
            f" ({n['first_ts']} -> {n['last_ts']})")
    add("")
    m = stats["messages"]
    add("## Messages")
    add("")
    ns = m["node_send"]
    add(f"- node.send: {ns['count']} frames"
        f" (signed={ns['signed']}; modes={ns['by_mode']};"
        f" tokens={ns['n_tokens_total']};"
        f" wire bytes={ns['frame_bytes_total']}"
        f" mean={ns['frame_bytes_mean']})")
    hp = m["hub_publish"]
    add(f"- hub.publish: {hp['count']} (deliveries total={hp['deliveries_total']}"
        f" mean={hp['deliveries_mean']}; spooled={hp['spooled']})")
    nr = m["node_recv"]
    add(f"- node.recv: {nr['count']} (tokens={nr['n_tokens_total']})"
        f" by_node={nr['by_node']}")
    add("")
    dl = stats["delivery_latency"]
    add("## Delivery latency (node.send -> node.recv, same-host clocks)")
    add("")
    add(f"- paired: {dl['paired']}   unmatched sends: {dl['unmatched_sends']}"
        f"   redeliveries: {dl['redeliveries']}"
        f"   negative excluded: {dl['negative_excluded']}")
    add(f"- latency seconds: {_fmt_stats(dl['seconds'])}")
    add("")
    rj = stats["rejections"]
    add("## Rejections / anomalies")
    add("")
    add(f"- hub.publish_rejected: {rj['publish_rejected_total']}"
        f" by_reason={rj['by_reason']} by_sender={rj['by_sender']}")
    for k in sorted(rj):
        if k in ("publish_rejected_total", "by_reason", "by_sender"):
            continue
        add(f"- {k}: {rj[k]}")
    add("")
    sp = stats["spool"]
    add("## Spool")
    add("")
    add(f"- appends: {sp['appends']} by_channel={sp['by_channel']}"
        f" bytes={sp['bytes_total']}")
    add(f"- depth high-water: {sp['depth_high_water']}")
    add(f"- drains: {sp['drains']} (frames={sp['drain_frames']}"
        f" by_node={sp['drain_by_node']})")
    nc = stats.get("node_census")
    if nc and (nc["joins"] or nc["leaves"]):
        add("")
        add("## Node census (hub active-node census)")
        add("")
        add(f"- node joins: {nc['joins']} by_channel={nc['joins_by_channel']}")
        add(f"- node leaves: {nc['leaves']} by_channel={nc['leaves_by_channel']}")
        add(f"- active high-water per channel: {nc['active_high_water']}")
        add(f"- versions reported: {nc['versions_reported']}")
        for nid, info in nc["nodes"].items():
            add(f"- node {nid}: version={info['version']} "
                f"build={info['build']} channel={info['channel']}")
    fo = stats.get("forum")
    if fo and (fo["starts"] or fo["stops"] or fo["policy_events_by_mode"]):
        add("")
        add("## Forum surface")
        add("")
        add(f"- forum started {fo['starts']}x / stopped {fo['stops']}x")
        add(f"- policy events by default_mode: {fo['policy_events_by_mode']}")
        add(f"- registry channels seen: {fo['registry_channels_seen']}")
    rl = stats.get("relay")
    if rl and (rl["servers_started"] or rl["spooled"] or rl["forwarded"]
               or rl["replay_dropped"] or rl["peer_rejected_by_reason"]
               or rl["pin_refused_by_reason"]):
        add("")
        add("## Relay surface (alpha.8)")
        add("")
        add(f"- relay servers started: {rl['servers_started']}")
        ic = rl["ingress_conns"]
        add(f"- ingress connections: {ic['opened']} opened /"
            f" {ic['closed']} closed")
        add(f"- spooled: {rl['spooled']}   forwarded: {rl['forwarded']}")
        add(f"- replay drops (layer 2): {rl['replay_dropped']}")
        add(f"- pin refusals: {rl['pin_refused_by_reason']}")
        add(f"- peer rejections (destination re-enforcement):"
            f" {rl['peer_rejected_by_reason']}")
        add(f"- peer losses (unreachable egress): {rl['peer_lost']}")
        add(f"- redrained frames: {rl['redrained_frames']}")
        rs = rl["spool"]
        add(f"- relay spool: appends={rs['appends']}"
            f" by_channel={rs['by_channel']}"
            f" depth high-water={rs['depth_high_water']}"
            f" bytes={rs['bytes_total']}")
    return "\n".join(out)


def collect_inputs(paths):
    """Expand CLI path args into JSONL files (dirs contribute *.jsonl)."""
    files = []
    for p in paths:
        p = Path(p)
        if p.is_dir():
            files.extend(sorted(p.glob("*.jsonl")))
        elif p.is_file():
            files.append(p)
        else:
            raise SystemExit(f"aggregate: no such file or directory: {p}")
    return files


def main(argv=None):
    """CLI: aggregate JSONL logs; print tables; optionally write JSON."""
    ap = argparse.ArgumentParser(
        description="Stage-3 ttlog JSONL telemetry aggregation (issue #72)")
    ap.add_argument("paths", nargs="+",
                    help="JSONL files and/or directories containing them")
    ap.add_argument("--json", default=None,
                    help="also write the machine-readable stats to PATH")
    ap.add_argument("--out-dir", default=None,
                    help="write stats.json into DIR (default: no write)")
    args = ap.parse_args(argv)

    files = collect_inputs(args.paths)
    if not files:
        raise SystemExit("aggregate: no .jsonl inputs found")

    all_records = []
    inputs = []
    for path in files:
        recs, malformed, foreign, bad_ts, lines = read_records(path)
        all_records.extend(recs)
        inputs.append({
            "file": path.name,
            "sha256": _sha256(path),
            "lines": lines,
            "records": len(recs),
            "malformed_lines": malformed,
            "foreign_json_lines": foreign,
            "bad_ts": bad_ts,
        })

    stats = aggregate(all_records)
    stats["census"]["malformed_lines"] = sum(i["malformed_lines"]
                                             for i in inputs)
    stats["census"]["foreign_json_lines"] = sum(i["foreign_json_lines"]
                                                for i in inputs)
    stats["census"]["bad_ts"] = sum(i["bad_ts"] for i in inputs)
    stats["provenance"] = {
        "date_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "commit_measured": _git_sha(),
        "machine": platform.platform(),
        "python": sys.version.split()[0],
        "command": " ".join(["python bench/stage3/aggregate.py", *argv]),
        "inputs": inputs,
    }

    print(render_report(stats))
    payload = json.dumps(stats, indent=1)
    dest = None
    if args.json:
        dest = Path(args.json)
    if args.out_dir:
        d = Path(args.out_dir)
        d.mkdir(parents=True, exist_ok=True)
        dest = d / "stats.json"
    if dest is not None:
        dest.write_text(payload + "\n", encoding="utf-8")
        print(f"\nstats JSON written to {dest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
