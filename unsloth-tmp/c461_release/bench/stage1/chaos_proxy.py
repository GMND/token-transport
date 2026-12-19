"""Seeded chaos proxy for the Stage-1 Tier-1 transport tests (issue #69).

A REAL process between the clients and the hub process: it terminates TCP,
re-originates upstream, and forwards JSONL lines byte-exactly -- but drops
lines per a seeded schedule to inject message loss on localhost (the
Tier-1 "chaos" obligation). Nothing is stubbed or mocked: the hub, the
clients and this proxy are three real processes on real loopback sockets.

Drop policy (deterministic given the seed, recorded for exact assertions):

  * ``hub -> client`` lines carrying a ``deliver`` push may be dropped with
    probability ``--drop-deliver-p``. The hub has ALREADY spooled the frame
    and advanced live-subscriber cursors, so a dropped deliver is a loss the
    receiver can DETECT (a §9.3 seq gap) but NOT recover without delivery
    acks (backlog issue #70) -- the tests pin exactly that boundary.
  * ``client -> hub`` lines carrying ``method == "publish"`` may be dropped
    with probability ``--drop-publish-p``. The hub never sees the request,
    so the client's call fails loud (timeout / TransportError) and a retry
    of the SAME frame recovers (the §9.3 high-water mark was never touched).
  * Every other line (hello/join/mode/status/attest and all responses) is
    NEVER dropped -- sessions establish deterministically.

Each connection's two direction pumps draw from their OWN ``random.Random``
seeded from ``--seed`` plus the connection index (client->hub and
hub->client use different streams), so the realized schedule is
deterministic per seed and line order; every drop is appended to ``--log``
as one JSON object per line (direction, kind, frame hex, request id, seed
tag) -- tests assert against the realized log, not an assumed schedule.

Usage::

    python bench/stage1/chaos_proxy.py --hub 127.0.0.1:8765 \
        --seed 20261215 --drop-deliver-p 0.35 --log drops.jsonl
    # prints one ready line: "chaos proxy listening on 127.0.0.1:PORT"
    # (--listen-port 0 = OS-assigned; the chosen port lands in the ready line)

Stdlib only (argparse/json/random/socket/sys/threading) -- the proxy never
imports ``proto``: it forwards OPAQUE lines and parses a copy only to
classify and log them.
"""
from __future__ import annotations

import argparse
import json
import random
import socket
import sys
import threading

READY_PREFIX = "chaos proxy listening on "


def parse_args(argv=None):
    """Parse the proxy CLI (hub address, seed, drop probabilities, log)."""
    ap = argparse.ArgumentParser(
        prog="python bench/stage1/chaos_proxy.py",
        description="Seeded message-loss injector between ottp CLI clients "
                    "and the hub process (Stage-1 Tier-1 chaos, issue #69).")
    ap.add_argument("--listen-host", default="127.0.0.1", metavar="HOST")
    ap.add_argument("--listen-port", type=int, default=0, metavar="PORT",
                    help="TCP port to accept on (0 = OS-assigned)")
    ap.add_argument("--hub", required=True, metavar="HOST:PORT",
                    help="upstream hub-process address to forward to")
    ap.add_argument("--seed", type=int, default=20261215, metavar="N",
                    help="RNG seed (client->hub draws use seed, hub->client "
                         "seed+1; the realized drops land in --log)")
    ap.add_argument("--drop-deliver-p", type=float, default=0.0, metavar="P",
                    help="probability of dropping a hub->client deliver push")
    ap.add_argument("--drop-publish-p", type=float, default=0.0, metavar="P",
                    help="probability of dropping a client->hub publish request")
    ap.add_argument("--log", default=None, metavar="PATH",
                    help="JSONL drop log (one object per dropped line)")
    return ap.parse_args(argv)


class _Drops:
    """Append-only JSONL drop log (never raises; chaos must not crash)."""

    def __init__(self, path):
        """Open the log file (None path = discard)."""
        self._fh = open(path, "a", encoding="utf-8") if path else None
        self._lock = threading.Lock()

    def record(self, **fields):
        """Append one drop record; flush immediately."""
        if self._fh is None:
            return
        with self._lock:
            try:
                self._fh.write(json.dumps(fields, separators=(",", ":")) + "\n")
                self._fh.flush()
            except OSError:
                pass

    def close(self):
        """Close the log file if open."""
        with self._lock:
            if self._fh is not None:
                try:
                    self._fh.close()
                except OSError:
                    pass
                self._fh = None


def _classify(direction, line):
    """Return (kind, extra) for a line, or None when it must never drop.

    ``kind`` is "deliver" for a hub->client push, "publish" for a
    client->hub publish request; ``extra`` carries the frame hex / request
    id for the log. Unparseable lines classify as None (forward as-is).
    """
    try:
        msg = json.loads(line.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(msg, dict):
        return None
    if direction == "hub->client" and "deliver" in msg:
        return ("deliver", {"frame_hex": msg["deliver"]})
    if direction == "client->hub" and msg.get("method") == "publish":
        params = msg.get("params") or {}
        return ("publish", {"id": msg.get("id"),
                            "frame_hex": params.get("frame_hex")})
    return None


def _pump(src, dst, direction, rng, prob, drops, seed_tag):
    """Forward lines src->dst, dropping per the seeded schedule."""
    try:
        for raw in src:
            classified = _classify(direction, raw)
            if classified is not None and rng.random() < prob:
                kind, extra = classified
                drops.record(dir=direction, kind=kind, seed=seed_tag, **extra)
                continue
            dst.sendall(raw)
    except (OSError, ValueError):
        pass


class _Conn:
    """One client connection: upstream link + two directional pumps."""

    def __init__(self, args):
        """Connect upstream to the hub (raises OSError on failure)."""
        self.args = args
        host, port = args.hub.rsplit(":", 1)
        self.up = socket.create_connection((host, int(port)), timeout=10)

    def serve(self, client, seed_tag, drops):
        """Pump both directions until either side ends; then close both."""
        client.settimeout(None)
        self.up.settimeout(None)
        # the --seed argument mixes into BOTH direction streams, keyed also
        # by the connection index: different --seed values give different
        # realized schedules; the same seed + line order reproduces exactly
        base = (self.args.seed * 1000 + seed_tag) * 7919
        c_rng = random.Random(base + 1)
        h_rng = random.Random(base + 2)
        t1 = threading.Thread(
            target=_pump, daemon=True,
            args=(client.makefile("rb"), self.up, "client->hub", c_rng,
                  self.args.drop_publish_p, drops, seed_tag))
        t2 = threading.Thread(
            target=_pump, daemon=True,
            args=(self.up.makefile("rb"), client, "hub->client", h_rng,
                  self.args.drop_deliver_p, drops, seed_tag))
        t1.start()
        t2.start()
        t1.join()
        t2.join()
        for sock in (client, self.up):
            try:
                sock.close()
            except OSError:
                pass


def main(argv=None) -> int:
    """Proxy entry point: bind, print the ready line, serve until killed."""
    args = parse_args(argv)
    drops = _Drops(args.log)
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((args.listen_host, args.listen_port))
    srv.listen(16)
    port = srv.getsockname()[1]
    print(f"{READY_PREFIX}{args.listen_host}:{port}", flush=True)
    seed_tag = 0
    try:
        while True:
            client, _addr = srv.accept()
            seed_tag += 1
            try:
                conn = _Conn(args)
            except OSError as e:
                print(f"chaos proxy: upstream connect failed: {e}",
                      file=sys.stderr, flush=True)
                client.close()
                continue
            threading.Thread(target=conn.serve, daemon=True,
                             args=(client, seed_tag, drops)).start()
    except KeyboardInterrupt:
        pass
    finally:
        srv.close()
        drops.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
