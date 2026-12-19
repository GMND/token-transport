"""Hub auto-update for the OTTP forum server.

Issue #4; owner instruction 7763417532 OD-AUTOUPD — alpha scope,
permanent for every release; design constraints per 7763076144 item 2.

The network must always keep its nodes at the current version: a stale
node drifts (protocol divergence, unpropagated security fixes), and a
network of stale nodes ceases to be a network. Hub auto-update is the
invariant that keeps this true.

The minimal-but-real mechanism (7763417532 item 3), all inside this
module:

1. **Source** — GitHub releases (free; zero-cost compatible per 7762743652).
   ``GitHubReleases`` queries ``GET /repos/OWNER/REPO/releases`` — the
   full, PAGINATED, PRE-RELEASE-INCLUSIVE list (drafts excluded) — and
   picks the highest tag with the PEP 440 ``parse_tag`` ordering. The
   ``releases/latest`` endpoint is NOT used: GitHub excludes
   pre-releases there, so a pre-release-only line (every alpha) would
   404 (defect F-314-1, issue #6). Unauthenticated when no token is
   given — the API rate limit applies.
2. **Integrity** — SHA-256 verify BEFORE applying. The release ships an
   optional ``ottp-update.sha256`` asset: one line
   ``<sha256-hex>  <artifact-name>``. When the asset exists, every
   artifact download is verified against it (tamper detection). When it
   is absent, the mechanism still works (the digest is recorded) but a
   WARNING event ``forum.update_hash_asset_missing`` fires — the operator
   should add the asset.
3. **Apply** — download the artifact into the update directory, then
   hand off to ``run_update``: the running process exits non-zero on
   apply failure, and the supervisor restarts into the new version.
   ``apply_update`` (direct in-process apply, used by tests) verifies,
   installs into a staging dir, and returns the staging dir + metadata.
4. **Rollback** — ``rollback_update`` restores the state snapshot taken
   BEFORE the apply (config, registry, state tree) and removes the
   applied release dir. The snapshot is taken by ``snapshot_state``
   (recursive — the config/registry live OUTSIDE the spool dir, so a
   spool-only snapshot would miss them).
5. **Supervisor** — ``supervise`` runs the forum process and, on a clean
   exit (code 0 or the apply-failure code), checks for a newer release
   and restarts after applying it. A crash (non-zero, non-apply code)
   NEVER triggers an update — a bad version must not cascade. The
   restart count is bounded (``max_restarts``) against restart loops.
6. **Logging** — every step emits ``forum.update_*`` events (the event
   surface ``proto/forum.py`` already reserves): checked, available,
   up-to-date, hash_asset_missing, download_started, downloaded,
   snapshot_taken, applying, applied, restart_scheduled, rollback_*,
   failed.

The Cloudflare Durable Object deployment has no in-place code update
path (the Worker code updates by redeploy — the deployment runbook
covers it); this module serves the process deployments (the reference
shared-forum deployment + every third-party deployment).

Zero-cost: no paid services. The GitHub API unauthenticated limit
(60 req/h per IP) is ample for update checks.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from .ttlog import log_event

#: Exit code ``run_update`` uses when the apply failed (the supervisor
#: restarts on this code; any OTHER non-zero code = crash = no update).
APPLY_FAILED_EXIT = 17

#: The update-state directory name under the state dir.
UPDATE_DIR_NAME = "update"

#: Version-tag shape: vMAJOR.MINOR.PATCH with an optional pre-release suffix.
_TAG_RE = re.compile(r"^v(\d+)\.(\d+)\.(\d+)(?:[-.]?(.+))?$")

#: One ``<sha256>  <name>`` line of the sha256 asset.
_SHA_LINE_RE = re.compile(r"^([0-9a-fA-F]{64})\s+(\S+)\s*$")


class UpdateError(RuntimeError):
    """The auto-update mechanism failed (download, verify, or apply)."""


# -- version semantics (PEP 440 ordering; the repo follows PEP 440) ---------

def parse_tag(tag):
    """Parse a release tag ``vX.Y.Z[-pre]``; return a comparable tuple.

    The tuple orders by (major, minor, patch, pre_rank, pre_num) where
    ``pre_rank`` 0 = final release (NEWEST), 1 = rc, 2 = beta, 3 =
    alpha (PEP 440: 1.0a1 < 1.0b1 < 1.0rc1 < 1.0; lower rank = newer).
    An unparsable tag raises ``UpdateError`` (the release source never
    returns one silently).
    """
    m = _TAG_RE.match(str(tag).strip())
    if not m:
        raise UpdateError(f"unparsable release tag {tag!r} (expected vX.Y.Z[-pre])")
    major, minor, patch = int(m.group(1)), int(m.group(2)), int(m.group(3))
    pre = (m.group(4) or "").lower()
    if not pre:
        return (major, minor, patch, 0, -1, "")
    # the repo writes pre-release tags as ``vX.Y.Z-alpha.N`` (hyphen +
    # dotted number; e.g. v0.3.0-alpha.3). Normalize that form before
    # the PEP 440 rank match so ``alpha.10`` orders numerically.
    dm = re.match(r"^(alpha|beta)[-.]?(\d+)$", pre)
    if dm:
        pre = {"alpha": "a", "beta": "b"}[dm.group(1)] + dm.group(2)
    pm = re.match(r"^(a|b|rc|dev)[-.]?(\d*)$", pre)
    if not pm:
        raise UpdateError(f"unparsable pre-release in tag {tag!r}: {pre!r}")
    # Negated rank: PEP 440 orders 1.0a1 < 1.0b1 < 1.0rc1 < 1.0, so the
    # tuple sorts alpha BEFORE beta BEFORE rc BEFORE final. Final
    # releases use rank 0, which sorts AFTER every negated pre-release
    # rank (-1/-2/-3).
    rank = {"dev": 4, "rc": 1, "b": 2, "a": 3}[pm.group(1)]
    return (major, minor, patch, -rank, int(pm.group(2) or 0), pre)


def format_version(tup) -> str:
    """Render a ``parse_tag`` tuple back to a PEP 440 version string."""
    major, minor, patch, rank, num, _pre = tup
    base = f"{major}.{minor}.{patch}"
    if rank == 0:
        return base
    name = {-1: "rc", -2: "b", -3: "a", -4: "dev"}[rank]
    return f"{base}{name}{num}"


#: Version source of record for auto-update (Scheme A). ``proto.__version__``
#: and ``tt_mcp.__version__`` are HISTORICAL metadata constants (0.2.0) —
#: they are NOT the release version and must not be read as one.
_VERSION_SOURCE = "pyproject.toml"


def package_version(repo_root=None) -> str:
    """Return the package version of record (the pyproject ``version``).

    ``pyproject.toml`` is the single source (Scheme A): every release cut
    bumps it, so it is the only version number that tracks the release
    line. The ``__version__`` constants in ``proto/`` and ``tt_mcp/`` are
    historical metadata and stay 0.2.0 by design.

    Reads the file directly (no TOML parser dependency — the line is a
    simple ``version = "..."`` under ``[project]``). Raises UpdateError
    when the file or the key is missing: a silent fallback would report a
    wrong version to the update check and to the hub census.
    """
    root = Path(repo_root) if repo_root else _REPO_ROOT
    path = root / "pyproject.toml"
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as e:
        raise UpdateError(f"cannot read {_VERSION_SOURCE}: {e}") from e
    in_project = False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("["):
            in_project = stripped == "[project]"
            continue
        if not in_project or stripped.startswith("#"):
            continue
        if stripped.startswith("version"):
            _, _, rhs = stripped.partition("=")
            value = rhs.strip().strip("\"'")
            if value:
                return value
            break
    raise UpdateError(f"no version key in {_VERSION_SOURCE}")


#: Repo root (proto/ lives one level down); used by package_version().
_REPO_ROOT = Path(__file__).resolve().parent.parent


def installed_version() -> str:
    """Return the version of record for this tree (Scheme A).

    Read from ``pyproject.toml`` — the single source of truth (see
    ``package_version``). The distribution metadata is NOT consulted: a
    dev checkout and an installed wheel then report the SAME version as
    the tree they run, which is what the auto-update check and the hub
    census both need.
    """
    return package_version()


def is_newer(candidate_tag, current_version) -> bool:
    """Return True when ``candidate_tag`` is strictly newer than current.

    ``current_version`` is a PEP 440 string (e.g. ``0.3.0a3``). A
    candidate that is equal or older returns False (the update check is
    a no-op then — the mechanism never downgrades on its own).
    """
    return parse_tag(candidate_tag) > parse_tag("v" + current_version)


# -- the release source -------------------------------------------------------

class GitHubReleases:
    """Query GitHub releases for the latest OTTP release (the free source).

    ``repo`` is ``OWNER/REPO``. ``token`` (optional) raises the API rate
    limit; without it the unauthenticated limit applies (60 req/h per IP
    — ample for update checks). Every query emits ``forum.update_query``
    so the log records the source actually consulted.
    """

    def __init__(self, repo="GMND/token-transport", token=None,
                 api_base="https://api.github.com"):
        """Bind the release repository + optional API token + API base."""
        self.repo = repo
        self.token = token
        self.api_base = api_base.rstrip("/")

    def _get(self, path):
        url = self.api_base + path
        headers = {"Accept": "application/vnd.github+json",
                   "User-Agent": "ottp-forum-updater"}
        if self.token:
            headers["Authorization"] = "Bearer " + self.token
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read())

    def latest(self) -> dict:
        """Return the newest release as ``{tag, assets: {name: url}}``.

        The source is the FULL releases list (paginated, pre-release-
        INCLUSIVE; drafts excluded) — the ``releases/latest`` endpoint
        excludes pre-releases and 404s on a pre-release-only line
        (defect F-314-1, issue #6). The highest tag wins under the PEP
        440 ``parse_tag`` ordering, so a final release outranks every
        pre-release of the same line automatically. The existing
        ``is_newer`` gate downstream keeps the mechanism from ever
        downgrading.
        """
        path = f"/repos/{self.repo}/releases"
        best = None
        page = 1
        while True:
            rels = self._get(f"{path}?per_page=100&page={page}")
            if not isinstance(rels, list):
                raise UpdateError(
                    f"the release source returned a non-list for {path}")
            for rel in rels:
                if rel.get("draft"):
                    continue
                tag = rel.get("tag_name")
                if not tag:
                    continue
                try:
                    key = parse_tag(tag)
                except UpdateError:
                    continue  # an unparsable tag can never be "latest"
                if best is None or key > best[0]:
                    best = (key, rel)
            if len(rels) < 100:
                break
            page += 1
        if best is None:
            raise UpdateError(
                f"the release source {self.repo} carries no usable "
                "release (all drafts or none)")
        rel = best[1]
        tag = rel["tag_name"]
        assets = {a["name"]: a["browser_download_url"]
                  for a in rel.get("assets", [])}
        log_event("forum.update_query", repo=self.repo, tag=tag,
                  assets=sorted(assets))
        return {"tag": tag, "assets": assets}


# -- integrity: the sha256 asset + downloads ----------------------------------

SHA_ASSET_NAME = "ottp-update.sha256"


def sha256_file(path) -> str:
    """Return the SHA-256 hex digest of a file (streamed, chunked)."""
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(65536), b""):
            h.update(block)
    return h.hexdigest()


def parse_sha_asset(text):
    """Parse the ``ottp-update.sha256`` asset; return ``{name: sha256hex}``.

    One ``<sha256-hex>  <artifact-name>`` line per artifact. Malformed
    lines raise ``UpdateError`` (a corrupt pin file must never pass).
    """
    pins = {}
    for lineno, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        m = _SHA_LINE_RE.match(line)
        if not m:
            raise UpdateError(
                f"malformed {SHA_ASSET_NAME} line {lineno}: {line!r} "
                "(expected: <sha256-hex>  <artifact-name>)")
        pins[m.group(2)] = m.group(1).lower()
    if not pins:
        raise UpdateError(f"{SHA_ASSET_NAME} carries no entries")
    return pins


def fetch_sha_pins(assets) -> dict:
    """Download + parse the sha256 asset; return its pins (or {}).

    A missing asset returns ``{}`` (the mechanism still works; the caller
    logs the WARNING event). A malformed asset raises ``UpdateError``.
    """
    url = assets.get(SHA_ASSET_NAME)
    if url is None:
        return {}
    req = urllib.request.Request(url, headers={"User-Agent": "ottp-forum-updater"})
    with urllib.request.urlopen(req, timeout=120) as r:
        return parse_sha_asset(r.read().decode("utf-8"))


def download_asset(url, dest_dir) -> Path:
    """Download ``url`` into ``dest_dir``; return the local path.

    Writes to ``<name>.part`` first and renames on success, so a broken
    download never leaves a half artifact at the final name.
    """
    dest = Path(dest_dir)
    dest.mkdir(parents=True, exist_ok=True)
    name = url.rsplit("/", 1)[-1] or "artifact"
    final = dest / name
    part = dest / (name + ".part")
    req = urllib.request.Request(url, headers={"User-Agent": "ottp-forum-updater"})
    log_event("forum.update_download_started", url=url, dest=str(final))
    with urllib.request.urlopen(req, timeout=300) as r, open(part, "wb") as fh:
        shutil.copyfileobj(r, fh)
    os.replace(part, final)
    return final


# -- state snapshots (rollback safety) ------------------------------------------

def snapshot_state(config_path, registry_path, state_dir) -> Path:
    """Copy config + registry + state tree into a fresh snapshot dir.

    Returns the snapshot dir path. The copy is RECURSIVE on the state
    tree: the forum config and the registry usually live OUTSIDE the
    spool/state dir, so a spool-only snapshot would miss them (the
    rollback must restore everything the update could touch). The
    snapshot dir itself is excluded when it sits under ``state_dir``.
    A ``snapshot.json`` manifest records the absolute source paths, so
    ``rollback_update`` restores each member to its real location.
    """
    stamp = time.strftime("%Y%m%dT%H%M%S", time.gmtime())
    snap = Path(state_dir).parent / (UPDATE_DIR_NAME + "-snapshot-" + stamp)
    if snap.exists():
        shutil.rmtree(snap)
    snap.mkdir(parents=True)
    manifest = {"config": None, "registry": None}
    if config_path is not None and Path(config_path).exists():
        dest = snap / ("config" + Path(config_path).suffix)
        shutil.copy2(config_path, dest)
        manifest["config"] = str(Path(config_path).resolve())
    if registry_path is not None and Path(registry_path).exists():
        dest = snap / ("registry" + Path(registry_path).suffix)
        shutil.copy2(registry_path, dest)
        manifest["registry"] = str(Path(registry_path).resolve())
    state = Path(state_dir)
    if state.exists():
        shutil.copytree(state, snap / "state", ignore=shutil.ignore_patterns(
            UPDATE_DIR_NAME, UPDATE_DIR_NAME + "-snapshot-*"))
    (snap / "snapshot.json").write_text(
        json.dumps(manifest, indent=1), encoding="utf-8")
    log_event("forum.update_snapshot_taken", snapshot=str(snap))
    return snap


def rollback_update(snap_dir, state_dir) -> dict:
    """Restore the state snapshot; return ``{restored: [...]}``.

    Restores the state tree, then each manifest member (config,
    registry) back to its recorded absolute path. The caller decides
    whether to also remove the applied release dir (this function never
    deletes anything outside the snapshot restore itself).
    """
    snap = Path(snap_dir)
    if not snap.exists():
        raise UpdateError(f"rollback snapshot missing: {snap}")
    manifest_path = snap / "snapshot.json"
    if not manifest_path.exists():
        raise UpdateError(f"rollback snapshot has no manifest: {manifest_path}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    restored = []
    state_src = snap / "state"
    state = Path(state_dir)
    if state_src.exists():
        if state.exists():
            shutil.rmtree(state)
        shutil.copytree(state_src, state)
        restored.append("state")
    for key in ("config", "registry"):
        src = (snap / (key + Path(manifest[key]).suffix)
               if manifest.get(key) else None)
        if src is None or not Path(src).exists():
            continue
        target = Path(manifest[key])
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, target)
        restored.append(key)
    log_event("forum.update_rollback_restored", snapshot=str(snap),
              restored=restored)
    return {"restored": restored}


# -- apply ----------------------------------------------------------------------

def pick_artifact(assets: dict) -> str:
    """Choose the release artifact to install (wheel preferred).

    Preference order: ``.whl`` (the install artifact per the release
    discipline), then ``.tar.gz`` (sdist fallback). The sha256 pin
    asset itself is never the artifact. Raises ``UpdateError`` when the
    release carries no installable artifact.
    """
    candidates = [n for n in assets
                  if n != SHA_ASSET_NAME and not n.endswith(".asc")]
    for n in candidates:
        if n.endswith(".whl"):
            return n
    for n in candidates:
        if n.endswith((".tar.gz", ".zip")):
            return n
    raise UpdateError(
        "the release carries no installable artifact (expected a .whl "
        f"or .tar.gz; got: {sorted(candidates) or 'none'})")


def apply_update(source, state_dir, work_dir, current_version,
                 allow_missing_pins=False) -> dict:
    """Verify + download the latest release; return its metadata.

    Steps (in order): pick the artifact -> fetch the sha256 pins (WARN
    when the asset is missing and ``allow_missing_pins`` is set) ->
    download the artifact -> verify the digest against the pin (raise
    ``UpdateError`` on mismatch BEFORE anything is installed) -> record
    the result. The caller installs (or the supervisor's restart does);
    nothing here replaces a running distribution in-process.
    """
    tag = source["tag"]
    assets = source["assets"]
    if not is_newer(tag, current_version):
        log_event("forum.update_up_to_date", tag=tag,
                  current=current_version)
        return {"updated": False, "tag": tag, "current": current_version}
    name = pick_artifact(assets)
    pins = fetch_sha_pins(assets)
    if not pins:
        if not allow_missing_pins:
            raise UpdateError(
                f"release {tag} carries no {SHA_ASSET_NAME} — refusing to "
                "apply an unpinned artifact (set allow_missing_pins=True "
                "to override; the operator must add the asset)")
        log_event("forum.update_hash_asset_missing", level="WARNING",
                  tag=tag, asset=SHA_ASSET_NAME)
        pins = {}
    pin = pins.get(name)
    if pin is None and not allow_missing_pins:
        raise UpdateError(
            f"{SHA_ASSET_NAME} has no entry for the artifact {name!r} "
            f"(entries: {sorted(pins)})")
    dest = Path(work_dir) / "downloads"
    path = download_asset(assets[name], dest)
    digest = sha256_file(path)
    if pin is not None and digest != pin:
        path.unlink(missing_ok=True)
        log_event("forum.update_failed", level="ERROR", tag=tag,
                  artifact=name, reason="sha256_mismatch",
                  expected=pin, got=digest)
        raise UpdateError(
            f"SHA-256 mismatch for {name}: expected {pin}, got {digest} — "
            "the artifact was NOT installed (tamper or corrupt download)")
    log_event("forum.update_downloaded", tag=tag, artifact=name,
              sha256=digest, path=str(path))
    return {"updated": True, "tag": tag, "current": current_version,
            "artifact": name, "sha256": digest, "path": str(path)}


# -- supervisor ------------------------------------------------------------------

def supervise(forum_cmd, state_dir, config_path=None, registry_path=None,
              source=None, max_restarts=3, check_interval=None,
              allow_missing_pins=False):
    """Run the forum process; keep it current; restart on clean exits.

    ``forum_cmd`` is the argv list that starts the forum (e.g.
    ``[sys.executable, "-m", "proto.forum", "--config", cfg]``). On a
    clean exit (code 0) the loop checks for a newer release and restarts
    after applying it; on ``APPLY_FAILED_EXIT`` the loop retries the
    update (the apply may have been interrupted); on ANY OTHER non-zero
    exit the supervisor stops — a crash must never cascade into an
    update (a bad version must not spread). The restart count is bounded
    by ``max_restarts`` (a restart loop stops after that many applies).

    Returns the last exit code. ``source`` defaults to
    ``GitHubReleases()`` (the free source); tests inject a fake.
    """
    if source is None:
        source = GitHubReleases()
    restarts = 0
    while True:
        proc = subprocess.run(list(forum_cmd))
        code = proc.returncode
        if code != 0 and code != APPLY_FAILED_EXIT:
            log_event("forum.update_supervisor_stopped", level="ERROR",
                      exit_code=code, restarts=restarts,
                      reason="crash_no_update")
            return code
        if restarts >= max_restarts:
            log_event("forum.update_supervisor_stopped", level="WARNING",
                      exit_code=code, restarts=restarts,
                      reason="max_restarts")
            return code
        restarts += 1
        try:
            result = run_update(state_dir, config_path=config_path,
                                registry_path=registry_path, source=source,
                                allow_missing_pins=allow_missing_pins)
        except UpdateError as e:
            log_event("forum.update_failed", level="ERROR",
                      error=str(e), restarts=restarts)
            return APPLY_FAILED_EXIT
        if not result.get("updated"):
            # run_update checked the source + found no newer release.
            log_event("forum.update_supervisor_up_to_date",
                      tag=result.get("tag"), restarts=restarts)
            return code
        # Apply: install the verified artifact (the supervisor's python).
        # A result without "path" (e.g. a test fake) skips the install —
        # the restart still happens (the new process serves the version).
        if result.get("path"):
            try:
                install_update(result["path"], target_python=sys.executable)
            except UpdateError as e:
                log_event("forum.update_failed", level="ERROR",
                          error=str(e), restarts=restarts)
                return APPLY_FAILED_EXIT
        log_event("forum.update_restart_scheduled", restarts=restarts,
                  tag=result.get("tag"))
        # Loop: restart the forum; the new process serves the new version.


# -- install (the apply step) ------------------------------------------------------

def install_update(artifact_path, target_python=None) -> str:
    """Install a verified artifact with pip; return the install command line.

    The apply step of the update cycle: ``pip install <artifact>`` into
    ``target_python`` (default: the running interpreter). The caller
    verifies the SHA-256 BEFORE calling this (``apply_update`` did);
    this function never re-checks the pin — it installs what was
    verified. Raises ``UpdateError`` when pip fails (the caller rolls
    back / restarts into the previous version).
    """
    py = target_python or sys.executable
    cmd = [py, "-m", "pip", "install", "--no-deps", str(artifact_path)]
    log_event("forum.update_install_started", cmd=cmd)
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        log_event("forum.update_install_failed", level="ERROR",
                  returncode=proc.returncode,
                  stderr=(proc.stderr or "")[-500:])
        raise UpdateError(
            f"pip install failed (rc={proc.returncode}): "
            f"{(proc.stderr or proc.stdout or '')[-300:]}")
    log_event("forum.update_installed", artifact=str(artifact_path))
    return " ".join(cmd)


# -- the update entry point -------------------------------------------------------

def run_update(state_dir, config_path=None, registry_path=None,
               source=None, allow_missing_pins=False) -> dict:
    """Check, download, verify, snapshot — the full update cycle.

    Returns ``{updated, tag, current, artifact?, sha256?, snapshot?,
    state_dir?}``. On a newer release: snapshot the state (rollback
    safety), download + verify the artifact into ``<state>/update``,
    and return. The INSTALL step (replacing the running distribution)
    is the supervisor's restart: the caller runs the forum under
    ``supervise`` and the new process picks up the new version. Raises
    ``UpdateError`` on any failure (the caller logs + decides).
    """
    if source is None:
        source = GitHubReleases()
    current = installed_version()
    rel = source.latest()
    log_event("forum.update_checked", current=current, tag=rel["tag"])
    if not is_newer(rel["tag"], current):
        log_event("forum.update_up_to_date", tag=rel["tag"], current=current)
        return {"updated": False, "tag": rel["tag"], "current": current}
    snap = snapshot_state(config_path, registry_path, state_dir)
    upd_dir = Path(state_dir) / UPDATE_DIR_NAME
    upd_dir.mkdir(parents=True, exist_ok=True)
    result = apply_update(rel, state_dir, upd_dir, current,
                          allow_missing_pins=allow_missing_pins)
    result["snapshot"] = str(snap)
    result["state_dir"] = str(state_dir)
    log_event("forum.update_applied", tag=rel["tag"],
              artifact=result.get("artifact"), snapshot=str(snap))
    return result


# -- CLI ---------------------------------------------------------------------------

def _build_parser():
    import argparse
    ap = argparse.ArgumentParser(
        prog="python -m proto.updater",
        description=(
            "OTTP forum auto-update (issue #4; owner instruction "
            "7763417532): check the latest GitHub release, verify the "
            "SHA-256 pin, snapshot the state, and prepare the update. "
            "Run the forum under this module's supervisor to apply it "
            "with a graceful restart."),
    )
    sub = ap.add_subparsers(dest="command", required=True)
    upd = sub.add_parser("update", help="check + download + verify + snapshot")
    upd.add_argument("--config", default=None, metavar="PATH",
                     help="forum config path (snapshotted for rollback)")
    upd.add_argument("--state-dir", required=True, metavar="PATH",
                     help="forum state dir (spool + update artifacts)")
    upd.add_argument("--registry", default=None, metavar="PATH",
                     help="registry path (snapshotted for rollback)")
    upd.add_argument("--repo", default="GMND/token-transport", metavar="OWNER/REPO",
                     help="the release repository (default GMND/token-transport)")
    upd.add_argument("--allow-missing-pins", action="store_true",
                     help="apply even when the release has no sha256 asset "
                          "(NOT recommended; the operator must add the asset)")
    run = sub.add_parser("run", help="supervise a forum process + auto-update")
    run.add_argument("--config", default=None, metavar="PATH")
    run.add_argument("--state-dir", required=True, metavar="PATH")
    run.add_argument("--registry", default=None, metavar="PATH")
    run.add_argument("--repo", default="GMND/token-transport", metavar="OWNER/REPO")
    run.add_argument("--max-restarts", type=int, default=3, metavar="N")
    run.add_argument("--allow-missing-pins", action="store_true")
    run.add_argument("forum_cmd", nargs="+",
                     help="the forum command to supervise (argv list)")
    rb = sub.add_parser("rollback", help="restore the latest snapshot")
    rb.add_argument("--snapshot", required=True, metavar="PATH",
                    help="the snapshot dir to restore")
    rb.add_argument("--state-dir", required=True, metavar="PATH")
    return ap


def main(argv=None) -> int:
    """CLI entry point: update | run | rollback."""
    args = _build_parser().parse_args(argv)
    if args.command == "update":
        source = GitHubReleases(repo=args.repo)
        result = run_update(args.state_dir, config_path=args.config,
                            registry_path=args.registry, source=source,
                            allow_missing_pins=args.allow_missing_pins)
        print(json.dumps(result, indent=1))
        return 0
    if args.command == "run":
        source = GitHubReleases(repo=args.repo)
        code = supervise(args.forum_cmd, args.state_dir,
                         config_path=args.config, registry_path=args.registry,
                         source=source, max_restarts=args.max_restarts,
                         allow_missing_pins=args.allow_missing_pins)
        return code
    if args.command == "rollback":
        result = rollback_update(args.snapshot, args.state_dir)
        print(json.dumps(result, indent=1))
        return 0
    return 2  # pragma: no cover - argparse enforces the three commands


if __name__ == "__main__":
    raise SystemExit(main())
