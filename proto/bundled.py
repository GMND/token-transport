"""Baseline registry bundle: the registry table + tokenizer data SHIPPED IN THE PACKAGE.

Owner directive OD-ALLINONE-01 (#38 comment 7820652742) item 2.1 — alpha.5 is an
all-in-one local node: one install command must give a user a fully working node
with **no repo clone**. Before this module every entry point resolved the registry
against the working directory (``./registry/registry.json``) and every node config
carried an explicit path to a tokenizer file that only existed in a checkout — so
an installed wheel could not join anything.

What ships
----------
``proto/_bundled/`` is package data, generated from the pinned files by
``tools/build_bundled_registry.py`` (repo build-time tool; the pinned files under
``registry/`` stay the authority):

* ``manifest.json`` — the baseline registry table (families, channels, licenses,
  the ``sha256`` file pin and the ``vocab_sha256`` interop fingerprint) plus, per
  family, a sha256 of the gzipped tokenizer payload it carries.
* ``<family>.vocab.json.gz`` — a **byte-identical gzip of the pinned tokenizer
  file** for that family. Byte-identical is the point: the materialised file
  verifies against the registry's own ``sha256`` pin, so join-time verification
  keeps its exact spec v0.1 §2 semantics (no new bypass path, no re-based pin).

Resolution order (``proto.registry.resolve_registry_path``)
----------------------------------------------------------
1. an explicit path (CLI ``--registry``, forum config ``registry``) — always wins;
2. ``OTTP_REGISTRY`` environment variable — the documented refresh path for newer
   registry data (a newer registry tree can be dropped anywhere and pointed at,
   no reinstall);
3. ``./registry/registry.json`` in the working directory — a checkout keeps its
   own data;
4. the bundled baseline (offline-first: no network, no download, no clone).

The refresh fallback: when a node's config names a tokenizer file that does not
exist, ``proto.config`` leaves the path untouched and ``Node.join``
(``resolve_tokenizer_path``) materialises the bundled tokenizer for that family
into the user state dir first. A tampered file still fails — the pin check is
unchanged.
"""
from __future__ import annotations

import gzip
import hashlib
import json
import os
from pathlib import Path

#: Environment variable = the documented registry refresh path (item 2.1).
REGISTRY_ENV = "OTTP_REGISTRY"

#: The working-directory default a checkout resolves to (unchanged behavior).
DEFAULT_REGISTRY_REL = ("registry", "registry.json")

#: Package-data directory holding the bundle (generated; see the module docstring).
BUNDLE_DIRNAME = "_bundled"

MANIFEST_NAME = "manifest.json"


class BundleError(RuntimeError):
    """The bundled baseline is missing, corrupt, or has no entry for a family."""


def bundle_dir() -> Path:
    """Return the directory holding the shipped baseline bundle."""
    return Path(__file__).resolve().parent / BUNDLE_DIRNAME


def manifest_path() -> Path:
    """Return the path of the shipped bundle manifest."""
    return bundle_dir() / MANIFEST_NAME


def load_manifest() -> dict:
    """Parse and return the shipped bundle manifest (raises BundleError)."""
    path = manifest_path()
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as e:
        raise BundleError(f"bundled registry manifest unreadable: {path} ({e})") from e
    try:
        doc = json.loads(raw)
    except ValueError as e:
        raise BundleError(f"bundled registry manifest is not valid JSON: {e}") from e
    if not isinstance(doc, dict) or not isinstance(doc.get("families"), dict):
        raise BundleError(f"bundled registry manifest malformed: {path}")
    return doc


def bundled_family(name: str) -> dict:
    """Return the manifest entry for family ``name`` (BundleError if absent)."""
    fams = load_manifest().get("families", {})
    if name not in fams:
        raise BundleError(
            f"family {name!r} has no bundled baseline (the bundle ships "
            f"{sorted(fams)}); point OTTP_REGISTRY or --registry at a registry "
            "that carries it")
    return dict(fams[name])


def user_state_dir() -> Path:
    """Return the per-user directory the bundle materialises files into.

    Windows ``%LOCALAPPDATA%/ottp``, macOS ``~/Library/Application Support/ottp``,
    POSIX ``$XDG_STATE_HOME/ottp`` or ``~/.local/state/ottp``. Override with
    ``OTTP_STATE_DIR`` (tests and unusual layouts). Never inside a repo, never
    next to a config file: it is user state, created on first materialisation.
    """
    override = (os.environ.get("OTTP_STATE_DIR") or "").strip()
    if override:
        return Path(override).expanduser()
    home = Path.home()
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA") or (home / "AppData" / "Local"))
    else:
        xdg = (os.environ.get("XDG_STATE_HOME") or "").strip()
        base = Path(xdg).expanduser() if xdg else (home / ".local" / "state")
    return base / "ottp"


def bundled_tokenizer_bytes(name: str) -> bytes:
    """Return the pinned tokenizer file bytes for ``name`` from the bundle.

    Verifies the payload's sha256 against the manifest before returning it — the
    bundle is data the process trusts, so it gets the same treatment as a
    downloaded artifact (integrity first, then use).
    """
    entry = bundled_family(name)
    fn = entry.get("bundle_file")
    want = entry.get("bundle_sha256")
    if not fn or not want:
        raise BundleError(f"bundle entry for {name!r} names no tokenizer payload")
    path = bundle_dir() / fn
    try:
        blob = path.read_bytes()
    except OSError as e:
        raise BundleError(f"bundled tokenizer payload unreadable: {path} ({e})") from e
    actual = hashlib.sha256(blob).hexdigest()
    if actual != want:
        raise BundleError(
            f"bundled tokenizer payload hash mismatch for family {name!r}: "
            f"expected {want}, got {actual}")
    try:
        return gzip.decompress(blob)
    except (OSError, EOFError, ValueError) as e:
        raise BundleError(
            f"bundled tokenizer payload is not valid gzip: {path} ({e})") from e


def bundled_tokenizer_path(name: str) -> Path:
    """Materialise the bundled tokenizer for ``name``; return its path.

    Writes the decompressed pinned file into the user state dir and returns that
    path. An existing file is reused only when it matches the registry's own
    ``sha256`` pin (so a stale or corrupted cache file is refreshed, never
    trusted). Atomic-ish: the bytes land via a ``.part`` rename, so a reader never
    sees a half-written file.
    """
    entry = bundled_family(name)
    pin = entry.get("sha256")
    dest = user_state_dir() / f"{name}-tokenizer.json"
    if pin and dest.is_file():
        try:
            if hashlib.sha256(dest.read_bytes()).hexdigest() == pin:
                return dest
        except OSError:
            pass                      # unreadable cache -> rewrite below
    data = bundled_tokenizer_bytes(name)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    tmp.write_bytes(data)
    tmp.replace(dest)
    return dest


def bundled_families() -> dict:
    """Return {family: manifest entry} for the shipped baseline."""
    return dict(load_manifest().get("families", {}))


def has_bundle(name: str) -> bool:
    """Return True when the shipped baseline carries a tokenizer for ``name``."""
    try:
        return bool(bundled_family(name).get("bundle_file"))
    except BundleError:
        return False


def resolve_tokenizer_file(family: str, path) -> Path:
    """Return the tokenizer file a node must present for ``family``.

    The config's ``tokenizer`` value wins when it names a file that exists (the
    documented onboarding surface is unchanged: one config file plus a tokenizer
    file). When it does not — the shape an INSTALLED package produces, with no
    repo clone on disk — the shipped baseline for that family is materialised
    into the user state dir and its path returned, so the join proceeds offline
    with the exact pinned bytes.

    Raises ``ValueError`` when neither source has the family (the family is
    unknown to the registry or absent from the baseline). The message keeps the
    ``RegistryError:`` prefix that ``proto.cli`` classifies as exit code 2, and
    this module deliberately does NOT import ``proto.registry`` (registry.py
    imports this module — a top-level import back would be circular), so the
    failure is a plain ValueError with the classifier-visible prefix.
    """
    p = Path(path)
    if p.is_file():
        return p
    if not has_bundle(family):
        raise ValueError(
            f"RegistryError: tokenizer file not found: {p} — and the "
            f"bundled package data has no baseline for family {family!r} "
            f"(the baseline ships {sorted(bundled_families())})")
    return bundled_tokenizer_path(family)

def registry_document_path() -> Path:
    """Return a registry-document view of the shipped baseline.

    ``registry/registry.json`` maps each family to ``tokenizer_file``; the
    baseline's equivalent points at the bundled payload and lets ``Registry``
    resolve it through ``bundled_tokenizer_path`` (materialise + verify). The
    document is generated on demand from the manifest and cached in the user
    state dir, so ``Registry()`` with no argument works from any directory.
    """
    man = load_manifest()
    doc = {
        "registry_version": man.get("registry_version", ""),
        "updated": man.get("updated", ""),
        "note": ("Generated view of the registry baseline bundled in this "
                 "package (proto/_bundled). Refresh path: set OTTP_REGISTRY, "
                 "pass --registry, or keep ./registry/registry.json."),
        "families": {},
    }
    for name, entry in sorted((man.get("families") or {}).items()):
        doc["families"][name] = {
            "channel": entry["channel"],
            "license": entry["license"],
            "sha256": entry["sha256"],
            "vocab_sha256": entry.get("vocab_sha256", ""),
            "vocab_size": entry["vocab_size"],
            "tokenizer_file": bundled_tokenizer_path(name).as_posix(),
            "source": entry.get("source", ""),
            "retrieved": entry.get("retrieved", ""),
        }
    cache = user_state_dir() / "registry-bundled.json"
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps(doc, indent=1, ensure_ascii=False),
                     encoding="utf-8")
    return cache


def bundled_registry_version() -> str:
    """Return the registry_version string the baseline bundle carries."""
    return str(load_manifest().get("registry_version", ""))


def resolve_registry_path(explicit=None) -> Path:
    """Resolve the registry document path for this process (item 2.1).

    Order: ``explicit`` (the CLI / forum-config argument) -> ``OTTP_REGISTRY`` ->
    ``./registry/registry.json`` (a checkout keeps its own data) -> the bundled
    baseline manifest (``proto/_bundled/manifest.json``), which ``Registry``
    reads with the same loader as a registry document.
    """
    if explicit:
        return Path(explicit)
    env = (os.environ.get(REGISTRY_ENV) or "").strip()
    if env:
        return Path(env).expanduser()
    local = Path.cwd().joinpath(*DEFAULT_REGISTRY_REL)
    if local.is_file():
        return local
    # No clone on disk: read the BASELINE as a registry document, not as the
    # manifest — the loader then resolves tokenizer_file paths to the shipped
    # payloads (registry_tokenizer_path below), exactly like a real registry.
    return registry_document_path()


def registry_source(path) -> str:
    """Return a short label for where a resolved registry came from.

    ``bundled`` when the path is the shipped package data, ``env`` when it came
    from ``OTTP_REGISTRY``, ``local`` for a working-directory registry, and
    ``explicit`` otherwise. Surfaced on the session/CLI ``status`` output so an
    operator can always tell which registry a node is pinned to.
    """
    p = Path(path).resolve()
    bdir = bundle_dir()
    try:
        if bdir in p.parents or p == bdir:
            return "bundled"
        # the generated registry-document view of the baseline also counts as
        # "bundled" — it is derived from the manifest, not operator data
        if p == registry_document_path().resolve():
            return "bundled"
    except (OSError, BundleError):
        pass
    env = (os.environ.get(REGISTRY_ENV) or "").strip()
    if env and p == Path(env).expanduser().resolve():
        return "env"
    try:
        if p == Path.cwd().joinpath(*DEFAULT_REGISTRY_REL).resolve():
            return "local"
    except OSError:
        pass
    return "explicit"
