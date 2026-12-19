#!/usr/bin/env python3
"""Regenerate ``proto/_bundled/`` — the registry baseline shipped in the wheel.

Owner directive OD-ALLINONE-01 (#38 comment 7820652742) item 2.1: alpha.5 is an
all-in-one local node, so the baseline registry (family table + hash pins +
vocab fingerprints + the pinned tokenizer files) must travel INSIDE the package
and a node must join with no repo clone and no download.

The pinned tokenizer files under ``registry/`` stay the AUTHORITY — this script
only derives the bundle from them. Run it whenever ``registry/registry.json`` or
any pinned tokenizer file changes (a registry refresh), then commit the result:

    python tools/build_bundled_registry.py            # write the bundle
    python tools/build_bundled_registry.py --check     # verify only (CI/offline)
    python tools/build_bundled_registry.py --registry PATH

Each family payload is a **byte-identical gzip** of the pinned file, so the
materialised tokenizer verifies against the registry's own ``sha256`` pin — the
join-time access control keeps its exact spec v0.1 §2 semantics. The manifest
recomputes both fingerprints from the file it bundles and refuses to build when
either disagrees with ``registry.json`` (a stale bundle can never ship).
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from proto import bundled  # noqa: E402  (path bootstrap above, like bench/)

MANIFEST_SCHEMA = "ottp-registry-bundle/1"


def canon_vocab_sha256(vocab: dict) -> str:
    """Return the spec v0.2 §2 canonical vocab fingerprint of a vocab dict."""
    h = hashlib.sha256()
    for token, idx in sorted(vocab.items(), key=lambda kv: kv[1]):
        line = json.dumps([token, idx], ensure_ascii=False,
                          separators=(",", ":")) + "\n"
        h.update(line.encode("utf-8"))
    return h.hexdigest()


def build(registry_path: Path, write: bool) -> list:
    """Build (and optionally write) the bundle; return the problem list."""
    registry = json.loads(registry_path.read_text(encoding="utf-8"))
    families = registry.get("families") or {}
    if not families:
        return [f"{registry_path}: registry carries no families"]
    problems = []
    manifest = {
        "schema": MANIFEST_SCHEMA,
        "generated_from": str(registry_path.relative_to(ROOT)).replace("\\", "/"),
        "registry_version": registry.get("registry_version", ""),
        "updated": registry.get("updated", ""),
        "note": (
            "GENERATED ARTIFACT - never edit by hand. Rebuild with "
            "'python tools/build_bundled_registry.py' from the pinned tokenizer "
            "files in the source tree (they stay the authority). This is the "
            "BASELINE registry shipped inside the package so `ottp` works with no "
            "repo clone and no download (owner directive OD-ALLINONE-01, #38 "
            "comment 7820652742, item 2.1): the family table + both fingerprints "
            "(sha256 file pin, vocab_sha256 interop fingerprint per "
            "spec/v0.2.md section 2) and, per family, a byte-identical gzip of "
            "that family's pinned tokenizer file. Refresh path for newer registry "
            "data: set OTTP_REGISTRY=/path/to/registry.json, pass --registry, or "
            "keep a ./registry/registry.json in the working directory - any of "
            "the three wins over this baseline."),
        "families": {},
    }
    out_dir = bundled.bundle_dir()
    for name, entry in sorted(families.items()):
        src = (registry_path.parent / entry["tokenizer_file"]).resolve()
        if not src.is_file():
            problems.append(f"{name}: pinned file missing: {src}")
            continue
        raw = src.read_bytes()
        file_sha = hashlib.sha256(raw).hexdigest()
        if file_sha != entry["sha256"].lower():
            problems.append(
                f"{name}: pinned file sha256 mismatch — registry says "
                f"{entry['sha256']}, file is {file_sha}")
            continue
        doc = json.loads(raw.decode("utf-8"))
        vocab = doc.get("model", {}).get("vocab") or {}
        vocab_sha = canon_vocab_sha256(vocab)
        if vocab_sha != str(entry.get("vocab_sha256", "")).lower():
            problems.append(
                f"{name}: vocab_sha256 mismatch — registry says "
                f"{entry.get('vocab_sha256')}, recomputed {vocab_sha}")
            continue
        blob = gzip.compress(raw, 9, mtime=0)
        fn = f"{name}.tokenizer.json.gz"
        if write:
            (out_dir / fn).write_bytes(blob)
        manifest["families"][name] = {
            "channel": entry["channel"],
            "license": entry["license"],
            "sha256": file_sha,
            "vocab_sha256": vocab_sha,
            "vocab_size": len(vocab),
            "source": entry.get("source", ""),
            "retrieved": entry.get("retrieved", ""),
            "upstream_tokenizer_file": entry["tokenizer_file"],
            "bundle_file": fn,
            "bundle_sha256": hashlib.sha256(blob).hexdigest(),
            "bundle_uncompressed_bytes": len(raw),
        }
        print(f"  {name:<10} channel {entry['channel']}  "
              f"{len(vocab):>7} vocab  -> {fn} "
              f"({len(blob) / 1e6:.2f} MB gz)")
    if problems:
        return problems
    manifest["totals"] = {
        "families": len(manifest["families"]),
        "uncompressed_bytes": sum(f["bundle_uncompressed_bytes"]
                                  for f in manifest["families"].values()),
        "gzipped_bytes": sum(
            (out_dir / f["bundle_file"]).stat().st_size
            for f in manifest["families"].values()
            if (out_dir / f["bundle_file"]).is_file()),
    }
    text = json.dumps(manifest, indent=1, ensure_ascii=False) + "\n"
    if write:
        (out_dir / bundled.MANIFEST_NAME).write_text(text, encoding="utf-8")
        stale = [p.name for p in out_dir.iterdir()
                 if p.name not in {bundled.MANIFEST_NAME} |
                 {f["bundle_file"] for f in manifest["families"].values()}]
        for name in stale:
            (out_dir / name).unlink()
            print(f"  removed stale bundle file: {name}")
    return problems


def check(registry_path: Path) -> list:
    """Verify the committed bundle against the registry; return problems."""
    problems = []
    if not bundled.manifest_path().is_file():
        return [f"bundle manifest missing: {bundled.manifest_path()}"]
    manifest = bundled.load_manifest()
    shipped = manifest.get("families") or {}
    registry = json.loads(registry_path.read_text(encoding="utf-8"))
    want = registry.get("families") or {}
    if sorted(shipped) != sorted(want):
        problems.append(
            f"bundle families {sorted(shipped)} != registry families "
            f"{sorted(want)}")
    if str(manifest.get("registry_version", "")) != str(
            registry.get("registry_version", "")):
        problems.append(
            f"bundle registry_version {manifest.get('registry_version')} != "
            f"registry {registry.get('registry_version')}")
    for name, entry in sorted(shipped.items()):
        ref = want.get(name) or {}
        for key in ("channel", "sha256", "vocab_sha256"):
            if str(entry.get(key, "")).lower() != str(ref.get(key, "")).lower():
                problems.append(f"{name}: bundle {key}={entry.get(key)} != "
                                f"registry {ref.get(key)}")
        payload = bundled.bundle_dir() / entry.get("bundle_file", "")
        if not payload.is_file():
            problems.append(f"{name}: bundle payload missing: {payload}")
            continue
        blob = payload.read_bytes()
        if hashlib.sha256(blob).hexdigest() != entry.get("bundle_sha256"):
            problems.append(f"{name}: bundle payload hash mismatch")
        raw = gzip.decompress(blob)
        if hashlib.sha256(raw).hexdigest() != entry.get("sha256"):
            problems.append(f"{name}: bundled tokenizer is not the pinned file")
        if canon_vocab_sha256(json.loads(raw.decode("utf-8"))["model"]["vocab"]) \
                != entry.get("vocab_sha256"):
            problems.append(f"{name}: bundled vocab fingerprint mismatch")
    return problems


def main(argv=None) -> int:
    """CLI entry point; 0 = ok, 1 = problems found."""
    ap = argparse.ArgumentParser(
        prog="build_bundled_registry",
        description="Regenerate/verify proto/_bundled — the shipped registry baseline.")
    ap.add_argument("--registry", default=str(ROOT / "registry" / "registry.json"),
                    help="registry.json to derive from (default: the repo's)")
    ap.add_argument("--check", action="store_true",
                    help="verify the committed bundle instead of writing it")
    args = ap.parse_args(argv)
    registry_path = Path(args.registry).resolve()
    if args.check:
        problems = check(registry_path)
        print("bundle check: " + ("OK" if not problems else "FAILED"))
    else:
        print(f"building bundle from {registry_path}")
        problems = build(registry_path, write=True)
        print("bundle build: " + ("OK" if not problems else "FAILED"))
    for p in problems:
        print(f"  ! {p}")
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
