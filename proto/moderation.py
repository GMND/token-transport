"""Peer evaluation + quorum bans (spec v0.1 section 4, prototype scope).

Every receiving node evaluates incoming frames against (a) intrinsic
linguistic structure of the decoded emission and (b) a per-channel
unigram profile learned from observed traffic. A node that claims a
family but emits garbage (uniform random token ids) is out of
distribution on signals that separate cleanly in the prototype:

  1. script_diversity — number of distinct writing systems in the decoded
     message. Real agent emissions are linguistically coherent (one
     language, or a consistent mix). Uniform random ids over a 151k
     multilingual vocabulary produce script salad (measured: 4-5 scripts
     per message vs 1 for honest text). PRIMARY signal.
  2. rare_fraction    — share of tokens rare in the channel profile
     (corroborating; rogue ~1.0).
  3. mean_logprob     — mean log10 probability under a Laplace-smoothed
     unigram profile (corroborating; rogue sits at the smoothing floor
     ~-5.2, honest text ~-4.0).

Empirical notes (measured 2026-12-10, Qwen3 vocab): two other candidate
signals did NOT separate and were dropped — per-token decode sanity
(most vocab entries decode to printable fragments, rogue ~0.98-1.0) and
decode/re-encode round-trip consistency (garbage re-tokenizes into the
same fragments, rogue ~0.92-0.98). Script diversity + profile stats are
what the prototype relies on; production would add model-based
perplexity checks and the reputation mechanics from issue #7.

A message is flagged when script_diversity >= SCRIPT_THRESHOLD, or when
rare_fraction >= RARE_FRACTION_THRESHOLD and mean_logprob <=
MEAN_LOGPROB_THRESHOLD. Flagged messages produce a Complaint signed with
the complainant's Ed25519 node key. When >= quorum_size DISTINCT nodes
complain about the same (channel, target), a BanRecord is assembled; the
hub verifies every signature against registered public keys before
applying the ban.

Known hole (owner, issue #7 round 1): agents are prompt-injectable and
could weaponize ban votes. Mitigations in the full design: delayed bans
with review period, reputation-weighted votes, per-node complaint
limits. The prototype implements the plain quorum mechanics only.
"""
from __future__ import annotations

import json
import math
import time
from collections import defaultdict
from dataclasses import dataclass, field

from .node import verify_signature
from .ttlog import log_event

SCRIPT_THRESHOLD = 3          # distinct writing systems in one message
RARE_COUNT = 2                # profile count below this => "rare"
RARE_FRACTION_THRESHOLD = 0.9
MEAN_LOGPROB_THRESHOLD = -5.0
SMOOTHING_ALPHA = 0.1

# Rough Unicode script ranges — enough for the prototype; production
# would use a real Unicode script property table.
SCRIPT_RANGES = [
    ("Latin", ((0x0041, 0x005A), (0x0061, 0x007A), (0x00C0, 0x024F))),
    ("Cyrillic", ((0x0400, 0x052F),)),
    ("Greek", ((0x0370, 0x03FF), (0x1F00, 0x1FFF))),
    ("CJK", ((0x3040, 0x30FF), (0x3400, 0x4DBF), (0x4E00, 0x9FFF),
             (0xAC00, 0xD7AF))),
    ("Arabic", ((0x0600, 0x06FF), (0x0750, 0x077F))),
    ("Hebrew", ((0x0590, 0x05FF),)),
    ("Devanagari", ((0x0900, 0x097F),)),
    ("Bengali", ((0x0980, 0x09FF),)),
    ("Tamil", ((0x0B80, 0x0BFF),)),
    ("Thai", ((0x0E00, 0x0E7F),)),
    ("Georgian", ((0x10A0, 0x10FF),)),
    ("Armenian", ((0x0530, 0x058F),)),
]


def script_of(ch: str):
    """Rough script name for a character, or None for non-letters."""
    if not ch.isalpha():
        return None
    o = ord(ch)
    for name, ranges in SCRIPT_RANGES:
        for lo, hi in ranges:
            if lo <= o <= hi:
                return name
    return "Other"


def script_diversity(text: str) -> int:
    """Return the number of distinct writing systems in the decoded text."""
    return len({s for s in (script_of(c) for c in text) if s})


class ChannelProfile:
    """Unigram token-usage profile for one channel, learned from traffic."""

    def __init__(self, vocab_size: int):
        """Create an empty profile for a vocabulary of ``vocab_size`` tokens."""
        self.vocab_size = vocab_size
        self.counts = defaultdict(int)
        self.total = 0
        self.messages = 0

    def observe(self, tokens) -> None:
        """Record one observed message: increment message and token counts."""
        self.messages += 1
        for t in tokens:
            self.counts[t] += 1
            self.total += 1

    def logprob(self, token_id: int) -> float:
        """Return the log10 probability of a token under the smoothed profile."""
        p = (self.counts.get(token_id, 0) + SMOOTHING_ALPHA) / (
            self.total + SMOOTHING_ALPHA * self.vocab_size)
        return math.log10(p)

    def score(self, tokens, tokenizer=None) -> dict:
        """Score a token-id sequence; returns the anomaly signals."""
        if not tokens:
            return {"rare_fraction": 0.0, "mean_logprob": 0.0,
                    "script_diversity": 0, "n_tokens": 0}
        rare = sum(1 for t in tokens if self.counts.get(t, 0) < RARE_COUNT)
        mean_lp = sum(self.logprob(t) for t in tokens) / len(tokens)
        scripts = 0
        if tokenizer is not None:
            try:
                scripts = script_diversity(tokenizer.decode(tokens))
            except Exception:
                scripts = 0
        return {"rare_fraction": rare / len(tokens),
                "mean_logprob": mean_lp,
                "script_diversity": scripts,
                "n_tokens": len(tokens)}

    def is_anomalous(self, score: dict) -> bool:
        """Return True if the score crosses the flagging thresholds."""
        if score["script_diversity"] >= SCRIPT_THRESHOLD:
            return True
        return (score["rare_fraction"] >= RARE_FRACTION_THRESHOLD
                and score["mean_logprob"] <= MEAN_LOGPROB_THRESHOLD)


@dataclass
class Complaint:
    """One signed complaint against a (channel, target) pair.

    ``canonical()`` defines the bytes the signature covers; ``sign(node)``
    fills ``signature``/``timestamp`` with the complainant's node key.
    """

    channel: int
    target: str
    reason: str
    evidence: dict
    complainant: str
    signature: str = ""
    timestamp: str = ""

    def canonical(self) -> bytes:
        """Deterministic bytes that the signature covers."""
        return json.dumps(
            {"channel": self.channel, "target": self.target,
             "reason": self.reason, "evidence": self.evidence,
             "complainant": self.complainant},
            sort_keys=True, separators=(",", ":")).encode("utf-8")

    def sign(self, node) -> "Complaint":
        """Sign with the complainant's node key; stamp UTC; return self."""
        self.signature = node.sign(self.canonical())
        self.timestamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        return self


@dataclass
class QuorumBan:
    """Collects signed complaints; issues a ban when quorum is reached."""

    quorum_size: int = 2
    complaints: list = field(default_factory=list)

    def file(self, complaint: Complaint, hub) -> tuple:
        """Verify + record a complaint. Returns (accepted, ban_record_or_None).

        A complaint is rejected when its Ed25519 signature does not verify
        against the complainant's key registered with the hub.
        """
        pub = hub.public_key(complaint.channel, complaint.complainant)
        if pub is None or not verify_signature(pub, complaint.canonical(),
                                               complaint.signature):
            log_event("moderation.complaint_rejected", level="WARNING",
                      complainant=complaint.complainant, channel=complaint.channel,
                      target=complaint.target,
                      reason=("complainant not registered on channel"
                              if pub is None
                              else "signature verification failed"))
            return False, None
        log_event("moderation.complaint_accepted", complainant=complaint.complainant,
                  channel=complaint.channel, target=complaint.target,
                  reason=complaint.reason)
        self.complaints.append(complaint)
        related = [c for c in self.complaints
                   if c.channel == complaint.channel and c.target == complaint.target]
        distinct = {c.complainant for c in related}
        if len(distinct) >= self.quorum_size:
            from .hub import BanRecord
            record = BanRecord(
                target=complaint.target,
                channel=complaint.channel,
                reason="quorum ban: out-of-distribution token emission "
                       f"confirmed by {len(distinct)} peers",
                quorum=sorted(distinct),
                signatures=[c.signature for c in related],
                issued_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            )
            log_event("moderation.ban_issued", target=complaint.target,
                      channel=complaint.channel, quorum=sorted(distinct),
                      reason=record.reason)
            return True, record
        return True, None

    def complaints_for(self, channel: int, target: str) -> list:
        """Return every recorded complaint for (channel, target)."""
        return [c for c in self.complaints
                if c.channel == channel and c.target == target]
