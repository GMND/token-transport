"""Behavior tests for the Stage-3 telemetry aggregator (issue #72).

``bench/stage3/aggregate.py`` is the committed, reproducible ttlog JSONL
aggregation tool of ROADMAP v3 Stage 3; these tests pin its behavior on
SYNTHETIC logs (the real-process numbers live in the committed evidence
under ``bench/stage3/evidence/`` + RESULTS.md):

  * census — records, by_event/by_level, malformed + foreign line counting
  * sessions — connection span pairing (LIFO per addr), node activity spans
  * messages — send/publish/recv counts, tokens, wire bytes, fan-out
  * delivery latency — (channel, sender, seq, receiver) pairing, earliest
    match = live delivery, repeat matches = redeliveries, negative
    latencies excluded, unmatched sends counted
  * rejections — publish_rejected by reason/sender; anomaly event census
  * spool — appends, depth high-water, drains/frames
  * CLI end-to-end — main() over a directory writes stats.json with
    provenance (command + commit + machine + per-input sha256)

The module is loaded by file path (bench/ is not a package — the harness
scripts are run as ``python bench/stage3/...``).
"""
from __future__ import annotations

import importlib.util
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
_AGG = REPO / "bench" / "stage3" / "aggregate.py"


def _load_aggregate():
    """Import bench/stage3/aggregate.py by file path."""
    spec = importlib.util.spec_from_file_location("stage3_aggregate", _AGG)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["stage3_aggregate"] = mod
    spec.loader.exec_module(mod)
    return mod


agg = _load_aggregate()

_T0 = datetime(2026, 12, 15, 12, 0, 0, tzinfo=timezone.utc)


def _ts(offset_s):
    """ttlog-format timestamp at T0 + offset seconds."""
    return (_T0 + timedelta(seconds=offset_s)).isoformat(timespec="milliseconds")


def _rec(offset_s, event, level="INFO", **fields):
    """One synthetic ttlog record."""
    r = {"ts": _ts(offset_s), "event": event, "level": level}
    r.update(fields)
    return r


def _line(obj):
    return json.dumps(obj, separators=(",", ":"))


# ---------------------------------------------------------------- fixtures

def _happy_path_records():
    """Exercise every stat class at once in one hub-generation fixture."""
    recs = [
        _rec(0.0, "hub.server_started", host="127.0.0.1", port=54321),
        # node sessions open (hub-side conn events)
        _rec(0.1, "hub.conn_open", addr="127.0.0.1:50001"),
        _rec(0.2, "hub.conn_open", addr="127.0.0.1:50002"),
        _rec(0.3, "transport.joined", addr="127.0.0.1:54321",
             node_id="alice", channel=1002),
        _rec(0.4, "transport.joined", addr="127.0.0.1:54321",
             node_id="bob", channel=1002),
        # alice sends seq 1 (signed, text); bob receives 50 ms later
        _rec(1.0, "node.send", node_id="alice", channel=1002, seq=1,
             n_tokens=7, frame_bytes=102, mode="text", signed=True),
        _rec(1.01, "hub.publish", sender="alice", channel=1002, seq=1,
             deliveries=1, spool_index=0),
        _rec(1.02, "spool.append", channel=1002, index=0, sender="alice",
             seq=1, bytes=240),
        _rec(1.05, "node.recv", node_id="bob", channel=1002, sender="alice",
             seq=1, n_tokens=7),
        # alice sends seq 2; NOBODY receives it (unmatched)
        _rec(2.0, "node.send", node_id="alice", channel=1002, seq=2,
             n_tokens=5, frame_bytes=100, mode="text", signed=True),
        _rec(2.01, "hub.publish", sender="alice", channel=1002, seq=2,
             deliveries=0, spool_index=1),
        _rec(2.02, "spool.append", channel=1002, index=1, sender="alice",
             seq=2, bytes=236),
        # a rejection (strict: unsigned)
        _rec(3.0, "hub.publish_rejected", level="WARNING", sender="rogue",
             channel=1002, seq=9, reason="unsigned", channel_mode="strict"),
        # bob receives alice seq 1 AGAIN -> redelivery (drain after restart)
        _rec(30.0, "spool.drain", channel=1002, node_id="bob", frames=2),
        _rec(30.1, "node.recv", node_id="bob", channel=1002, sender="alice",
             seq=1, n_tokens=7),
        # bob empty recv -> timeout anomaly
        _rec(31.0, "node.recv_timeout", node_id="bob", channel=1002,
             timeout=0.5),
        # connections close
        _rec(40.0, "hub.conn_close", addr="127.0.0.1:50001"),
        _rec(41.0, "hub.conn_close", addr="127.0.0.1:50002"),
    ]
    return recs


class TestReadRecords:
    def test_counts_malformed_foreign_and_bad_ts(self, tmp_path):
        p = tmp_path / "mix.jsonl"
        p.write_text("\n".join([
            _line(_rec(0.0, "hub.server_started")),
            "{not json",
            _line({"kind": "deliver", "frame_hex": "ab"}),   # foreign JSON
            _line({"ts": "not-a-date", "event": "x", "level": "INFO"}),
            "",                                              # blank: skipped
        ]) + "\n", encoding="utf-8")
        recs, malformed, foreign, bad_ts, lines = agg.read_records(p)
        assert len(recs) == 2
        assert malformed == 1
        assert foreign == 1
        assert bad_ts == 1
        assert lines == 4


class TestCensus:
    def test_event_and_level_census(self):
        stats = agg.aggregate(_happy_path_records())
        cen = stats["census"]
        assert cen["records"] == 18
        assert cen["by_event"]["node.send"] == 2
        assert cen["by_event"]["node.recv"] == 2
        assert cen["by_event"]["hub.publish_rejected"] == 1
        # the only WARNING in the fixture is the publish rejection
        # (node.recv_timeout logs at INFO in the real ttlog wiring)
        assert cen["by_level"]["WARNING"] == 1
        # compare parsed values (isoformat() normalizes ".000" away)
        assert datetime.fromisoformat(cen["time_span"]["first"]) == _T0
        assert datetime.fromisoformat(cen["time_span"]["last"]) == \
            _T0 + timedelta(seconds=41)
        assert cen["time_span"]["seconds"] == pytest.approx(41.0)


class TestSessions:
    def test_connection_spans_paired_lifo(self):
        stats = agg.aggregate(_happy_path_records())
        c = stats["sessions"]["connections"]
        assert c["opened"] == 2 and c["closed"] == 2
        assert c["spans_paired"] == 2
        assert c["unpaired"] == 0
        s = c["span_seconds"]
        assert s["count"] == 2
        assert s["min"] == pytest.approx(39.9)   # 0.1 -> 40.0
        assert s["max"] == pytest.approx(40.8)   # 0.2 -> 41.0

    def test_node_activity_spans(self):
        stats = agg.aggregate(_happy_path_records())
        nodes = stats["sessions"]["nodes"]
        assert set(nodes) == {"alice", "bob"}
        assert nodes["alice"]["sends"] == 2
        assert nodes["alice"]["recvs"] == 0
        assert nodes["bob"]["recvs"] == 2
        assert nodes["bob"]["timeouts"] == 1
        assert nodes["bob"]["span_seconds"] == pytest.approx(29.95)

    def test_hub_generation_and_join_counts(self):
        stats = agg.aggregate(_happy_path_records())
        assert stats["sessions"]["hub_generations"] == 1
        assert stats["sessions"]["joins"] == 2


class TestMessages:
    def test_counts_tokens_and_bytes(self):
        stats = agg.aggregate(_happy_path_records())
        m = stats["messages"]
        ns = m["node_send"]
        assert ns["count"] == 2
        assert ns["signed"] == 2
        assert ns["by_node"]["alice"]["n_tokens"] == 12
        assert ns["by_node"]["alice"]["frame_bytes"] == 202
        assert ns["frame_bytes_mean"] == pytest.approx(101.0)
        assert ns["by_mode"] == {"text": 2}
        assert m["hub_publish"]["count"] == 2
        assert m["hub_publish"]["deliveries_total"] == 1
        assert m["hub_publish"]["spooled"] == 2
        assert m["node_recv"]["count"] == 2
        assert m["node_recv"]["by_node"] == {"bob": 2}
        assert m["node_recv"]["n_tokens_total"] == 14


class TestDeliveryLatency:
    def test_pairing_unmatched_and_redelivery(self):
        stats = agg.aggregate(_happy_path_records())
        dl = stats["delivery_latency"]
        # seq 1: bob received it live (1.05-1.0) AND again at 30.1 -> the
        # first match pairs, the repeat counts as a redelivery (drain)
        assert dl["paired"] == 1
        assert dl["unmatched_sends"] == 1        # seq 2 never received
        assert dl["redeliveries"] == 1
        assert dl["negative_excluded"] == 0
        s = dl["seconds"]
        assert s["count"] == 1
        assert s["min"] == pytest.approx(0.05)
        pair = stats["latency_pairs"][0]
        assert pair["sender"] == "alice" and pair["receiver"] == "bob"
        assert pair["seq"] == 1 and pair["channel"] == 1002

    def test_fanout_pairs_each_receiver_once(self):
        recs = [
            _rec(1.0, "node.send", node_id="a", channel=1002, seq=1,
                 n_tokens=3, frame_bytes=90, mode="text", signed=True),
            _rec(1.02, "node.recv", node_id="b", channel=1002, sender="a",
                 seq=1, n_tokens=3),
            _rec(1.05, "node.recv", node_id="c", channel=1002, sender="a",
                 seq=1, n_tokens=3),
        ]
        dl = agg.aggregate(recs)["delivery_latency"]
        assert dl["paired"] == 2
        assert dl["redeliveries"] == 0
        assert dl["unmatched_sends"] == 0
        receivers = {p["receiver"] for p in
                     agg.aggregate(recs)["latency_pairs"]}
        assert receivers == {"b", "c"}

    def test_negative_latency_excluded_not_paired(self):
        # recv ts BEFORE send ts (clock skew guard) -> excluded, not paired
        recs = [
            _rec(10.0, "node.send", node_id="a", channel=1002, seq=1,
                 n_tokens=3, frame_bytes=90, mode="text", signed=True),
            _rec(5.0, "node.recv", node_id="b", channel=1002, sender="a",
                 seq=1, n_tokens=3),
        ]
        dl = agg.aggregate(recs)["delivery_latency"]
        assert dl["paired"] == 0
        assert dl["negative_excluded"] == 1
        assert dl["seconds"]["count"] == 0

    def test_seq_is_per_sender_key(self):
        # same (channel, seq) from two senders must NOT cross-pair
        recs = [
            _rec(1.0, "node.send", node_id="a", channel=1002, seq=1,
                 n_tokens=3, frame_bytes=90, mode="text", signed=True),
            _rec(2.0, "node.send", node_id="b", channel=1002, seq=1,
                 n_tokens=3, frame_bytes=90, mode="text", signed=True),
            _rec(3.0, "node.recv", node_id="c", channel=1002, sender="b",
                 seq=1, n_tokens=3),
        ]
        stats = agg.aggregate(recs)
        dl = stats["delivery_latency"]
        assert dl["paired"] == 1
        assert dl["unmatched_sends"] == 1
        assert stats["latency_pairs"][0]["sender"] == "b"


class TestRejections:
    def test_publish_rejected_by_reason_and_sender(self):
        stats = agg.aggregate(_happy_path_records())
        rj = stats["rejections"]
        assert rj["publish_rejected_total"] == 1
        assert rj["by_reason"] == {"unsigned": 1}
        assert rj["by_sender"] == {"rogue": 1}
        assert rj["node.recv_timeout"] == 1

    def test_all_anomaly_events_censused(self):
        recs = [
            # F-259-2: the hub-side malformed-request-line event is part of
            # the rejection census (it completes the client-side pair).
            _rec(0.5, "hub.bad_request_line", level="WARNING", addr="x"),
            _rec(1.0, "transport.bad_line", level="WARNING", addr="x"),
            _rec(2.0, "transport.bad_frame", level="WARNING", addr="x"),
            _rec(3.0, "transport.reader_end", addr="x"),
            _rec(4.0, "node.recv_error", level="ERROR", node_id="n"),
            _rec(5.0, "moderation.complaint_rejected", level="WARNING",
                 complainant="n", channel=1002, target="t"),
            _rec(6.0, "hub.ban_applied", target="t", channel=1002),
        ]
        rj = agg.aggregate(recs)["rejections"]
        assert rj["hub.bad_request_line"] == 1
        assert rj["transport.bad_line"] == 1
        assert rj["transport.bad_frame"] == 1
        assert rj["transport.reader_end"] == 1
        assert rj["node.recv_error"] == 1
        assert rj["moderation.complaint_rejected"] == 1
        assert rj["hub.ban_applied"] == 1


class TestSpool:
    def test_appends_depth_high_water_and_drains(self):
        stats = agg.aggregate(_happy_path_records())
        sp = stats["spool"]
        assert sp["appends"] == 2
        assert sp["by_channel"] == {"1002": 2}
        assert sp["depth_high_water"] == {"1002": 2}
        assert sp["bytes_total"] == 240 + 236
        assert sp["drains"] == 1
        assert sp["drain_frames"] == 2
        assert sp["drain_by_node"] == {"bob": 1}


class TestForum:
    """Forum-surface census (issue #73): started/stopped/policy events."""

    def test_forum_census_counts(self):
        recs = _happy_path_records() + [
            _rec(50.0, "forum.config_loaded", path="forum.json",
                 host="127.0.0.1", port=8765, public=False,
                 default_mode="strict"),
            _rec(50.1, "forum.policy_applied", default_mode="strict",
                 legacy=[], strict=[], registry_channels=[1001, 1002, 1003,
                                                          1004, 1005]),
            _rec(50.2, "hub.server_started", host="127.0.0.1", port=8765),
            _rec(50.3, "forum.started", host="127.0.0.1", port=8765,
                 public=False, default_mode="strict"),
            _rec(90.0, "forum.stopped", host="127.0.0.1", port=8765),
        ]
        stats = agg.aggregate(recs)
        fo = stats["forum"]
        assert fo["starts"] == 1
        assert fo["stops"] == 1
        assert fo["policy_events_by_mode"] == {"strict": 1}
        # the forum event carries int channel ids; the census keeps them
        assert fo["registry_channels_seen"] == {1001: 1, 1002: 1, 1003: 1,
                                                1004: 1, 1005: 1}
        # the forum generation counts as a hub generation too (server_started)
        assert stats["sessions"]["hub_generations"] == 2

    def test_forum_census_zero_without_forum_processes(self):
        stats = agg.aggregate(_happy_path_records())
        fo = stats["forum"]
        assert fo["starts"] == 0
        assert fo["stops"] == 0
        assert fo["policy_events_by_mode"] == {}
        assert fo["registry_channels_seen"] == {}
        # the report skips the Forum surface section when empty
        report = agg.render_report(stats)
        assert "## Forum surface" not in report

    def test_forum_report_section_renders(self):
        recs = _happy_path_records() + [
            _rec(50.1, "forum.policy_applied", default_mode="legacy",
                 legacy=[1003], strict=[], registry_channels=[1001, 1003]),
            _rec(50.3, "forum.started", host="127.0.0.1", port=8766,
                 public=False, default_mode="legacy"),
        ]
        report = agg.render_report(agg.aggregate(recs))
        assert "## Forum surface" in report
        assert "forum started 1x / stopped 0x" in report
        assert "{'legacy': 1}" in report


class TestRelayCensus:
    """Relay-surface census (alpha.9, ROADMAP alpha-series item 4).

    The aggregator censuses the alpha.8 relay telemetry (``relay.*``
    events + the relay's OWN spool appends, tagged ``relay=True``): the
    relay's spool is counted APART from the hub spools (a separate
    directory), and every counter is zero on a run without relay
    processes.
    """

    RELAY_RECORDS = [
        _rec(60.0, "relay.server_started", host="127.0.0.1", port=9001),
        _rec(60.1, "relay.conn_open", addr="127.0.0.1:51000"),
        _rec(60.2, "relay.spooled", channel=1002, sender="feed", seq=1,
             index=0, source="client"),
        _rec(60.3, "spool.append", channel=1002, index=0, sender="feed",
             seq=1, bytes=200, relay=True),
        _rec(60.4, "relay.forwarded", channel=1002, sender="feed", seq=1,
             index=0),
        _rec(60.5, "relay.spooled", channel=1002, sender="feed", seq=2,
             index=1, source="client"),
        _rec(60.6, "spool.append", channel=1002, index=1, sender="feed",
             seq=2, bytes=200, relay=True),
        _rec(60.7, "relay.forwarded", channel=1002, sender="feed", seq=2,
             index=1),
        _rec(60.8, "relay.replay_drop", level="WARNING", channel=1002,
             sender="feed", seq=1, source="client", watermark=2),
        _rec(60.9, "relay.redrained", frames=2),
        _rec(61.0, "relay.conn_close", addr="127.0.0.1:51000"),
    ]

    def test_relay_census_counts(self):
        stats = agg.aggregate(self.RELAY_RECORDS)
        rl = stats["relay"]
        assert rl["servers_started"] == 1
        assert rl["ingress_conns"] == {"opened": 1, "closed": 1}
        assert rl["spooled"] == 2
        assert rl["forwarded"] == 2
        assert rl["replay_dropped"] == 1
        assert rl["redrained_frames"] == 2
        assert rl["peer_lost"] == 0
        assert rl["pin_refused_by_reason"] == {}
        assert rl["peer_rejected_by_reason"] == {}
        # the relay's OWN spool is counted apart from the hub spools
        assert rl["spool"]["appends"] == 2
        assert rl["spool"]["by_channel"] == {"1002": 2}
        assert rl["spool"]["depth_high_water"] == {"1002": 2}
        assert rl["spool"]["bytes_total"] == 400

    def test_relay_spool_appends_do_not_pollute_the_hub_census(self):
        # the fixture carries TWO hub spool appends (happy path) + TWO
        # relay-tagged ones; the hub census must see only the hub two
        stats = agg.aggregate(_happy_path_records() + self.RELAY_RECORDS)
        assert stats["spool"]["appends"] == 2
        assert stats["spool"]["bytes_total"] == 240 + 236
        assert stats["relay"]["spool"]["appends"] == 2
        # a relay-tagged DRAIN (none in the fixture) would also stay out
        assert stats["spool"]["drains"] == 1

    def test_relay_census_zero_without_relay_processes(self):
        stats = agg.aggregate(_happy_path_records())
        rl = stats["relay"]
        assert rl["servers_started"] == 0
        assert rl["ingress_conns"] == {"opened": 0, "closed": 0}
        assert rl["spooled"] == 0
        assert rl["forwarded"] == 0
        assert rl["replay_dropped"] == 0
        assert rl["spool"]["appends"] == 0
        # the report skips the relay section when empty
        assert "## Relay surface" not in agg.render_report(stats)

    def test_relay_report_section_renders(self):
        report = agg.render_report(agg.aggregate(self.RELAY_RECORDS))
        assert "## Relay surface (alpha.8)" in report
        assert "relay servers started: 1" in report
        assert "spooled: 2   forwarded: 2" in report
        assert "replay drops (layer 2): 1" in report
        assert "redrained frames: 2" in report


class TestNodeCensusAggregation:
    """Node-census aggregation (owner instruction 7784316117 §2, items 8-10).

    The aggregator censuses ``hub.node_join`` / ``hub.node_leave`` records:
    joins and leaves per channel, the active-count high-water, and the
    version/build every node reported (``unknown`` = the node reported
    neither — an old node stays joinable).
    """

    CENSUS_RECORDS = [
        _rec(0.0, "hub.node_join", channel=1002, node_id="n1",
             version="0.3.0a4", build="b1", active=1),
        _rec(0.1, "hub.node_join", channel=1002, node_id="n2",
             version="unknown", build="unknown", active=2),
        _rec(0.2, "hub.node_join", channel=1001, node_id="n3",
             version="0.3.0a3", build="b0", active=1),
        _rec(5.0, "hub.node_leave", channel=1002, node_id="n2", active=1),
    ]

    def test_census_counts_joins_leaves_and_versions(self):
        stats = agg.aggregate(self.CENSUS_RECORDS)
        nc = stats["node_census"]
        assert nc["joins"] == 3
        assert nc["joins_by_channel"] == {"1001": 1, "1002": 2}
        assert nc["leaves"] == 1
        assert nc["leaves_by_channel"] == {"1002": 1}
        assert nc["active_high_water"] == {"1001": 1, "1002": 2}
        assert nc["versions_reported"] == {"0.3.0a3": 1, "0.3.0a4": 1,
                                           "unknown": 1}
        assert nc["nodes"]["n2"]["version"] == "unknown"
        assert nc["nodes"]["n1"]["build"] == "b1"
        assert nc["nodes"]["n3"]["channel"] == 1001

    def test_census_zero_without_census_events(self):
        stats = agg.aggregate(_happy_path_records())
        nc = stats["node_census"]
        assert nc["joins"] == 0
        assert nc["leaves"] == 0
        assert nc["joins_by_channel"] == {}
        assert nc["nodes"] == {}
        # the report skips the census section when the run has none
        assert "## Node census" not in agg.render_report(stats)

    def test_census_report_section_renders(self):
        report = agg.render_report(agg.aggregate(self.CENSUS_RECORDS))
        assert "## Node census (hub active-node census)" in report
        assert "node joins: 3" in report
        assert "node leaves: 1" in report
        assert "version=0.3.0a4" in report
        assert "version=unknown" in report


class TestHelpers:
    def test_percentile_nearest_rank(self):
        vals = list(range(1, 101))     # 1..100
        assert agg._percentile(vals, 50) == 50
        assert agg._percentile(vals, 95) == 95
        assert agg._percentile(vals, 100) == 100
        assert agg._percentile([], 50) is None

    def test_stats_empty_and_full(self):
        assert agg._stats([]) == {"count": 0}
        s = agg._stats([1.0, 2.0, 3.0])
        assert s["count"] == 3
        assert s["min"] == 1.0 and s["max"] == 3.0
        assert s["p50"] == pytest.approx(2.0)

    def test_render_report_contains_key_rows(self):
        stats = agg.aggregate(_happy_path_records())
        txt = agg.render_report(stats)
        assert "## ttlog telemetry census" in txt
        assert "## Delivery latency" in txt
        assert "## Spool" in txt
        assert "hub.publish_rejected: 1" in txt


class TestCliEndToEnd:
    def test_main_over_directory_writes_stats_json(self, tmp_path, capsys):
        ev = tmp_path / "evidence"
        ev.mkdir()
        (ev / "hub.jsonl").write_text(
            "\n".join(_line(r) for r in _happy_path_records()
                       if r["event"].startswith(("hub.", "spool.",
                                                 "transport."))) + "\n",
            encoding="utf-8")
        (ev / "node.jsonl").write_text(
            "\n".join(_line(r) for r in _happy_path_records()
                       if r["event"].startswith("node.")) + "\n",
            encoding="utf-8")
        (ev / "foreign.jsonl").write_text(
            _line({"kind": "deliver", "frame_hex": "00"}) + "\n",
            encoding="utf-8")
        out = tmp_path / "stats.json"
        rc = agg.main([str(ev), "--json", str(out)])
        assert rc == 0
        captured = capsys.readouterr()
        assert "## Sessions" in captured.out
        data = json.loads(out.read_text(encoding="utf-8"))
        # provenance block (RESULTS.md discipline)
        prov = data["provenance"]
        assert prov["command"].startswith("python bench/stage3/aggregate.py")
        assert prov["machine"] and prov["python"]
        assert {i["file"] for i in prov["inputs"]} == {
            "hub.jsonl", "node.jsonl", "foreign.jsonl"}
        by_file = {i["file"]: i for i in prov["inputs"]}
        assert by_file["foreign.jsonl"]["foreign_json_lines"] == 1
        assert len(by_file["hub.jsonl"]["sha256"]) == 64
        # cross-file aggregation: the exchange still pairs
        assert data["delivery_latency"]["paired"] == 1
        assert data["messages"]["node_send"]["count"] == 2
        assert data["census"]["foreign_json_lines"] == 1

    def test_main_raises_on_missing_path(self):
        with pytest.raises(SystemExit):
            agg.main(["/nonexistent/xyz.jsonl"])
