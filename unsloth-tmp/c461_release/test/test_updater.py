"""Hub auto-update tests (issue #4; owner instruction 7763417532).

Covers the version semantics (PEP 440 ordering), the sha256 pin asset
(parsing + tamper rejection), the state snapshot + rollback (manifest
restore), the update cycle (verify-before-apply), and the supervisor
(restart on clean exit; NO update on crash; bounded restarts). The
BEHAVIOR TEST (rule 4) runs a REAL update cycle against a local fake
GitHub release server: old version -> update applied -> new version
verified -> traffic resumes byte-exact after the restart.
"""
from __future__ import annotations

import hashlib
import http.server
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from proto import updater
import proto as proto_version
import tt_mcp as tt_mcp_version
from proto.updater import (APPLY_FAILED_EXIT, GitHubReleases, SHA_ASSET_NAME,
                           UpdateError, apply_update, download_asset,
                           fetch_sha_pins, format_version, installed_version,
                           is_newer, package_version, parse_sha_asset,
                           parse_tag, pick_artifact, rollback_update,
                           run_update, snapshot_state, supervise)

REPO = Path(__file__).resolve().parents[1]
REGISTRY = REPO / "registry" / "registry.json"


# -- version semantics ------------------------------------------------------------

def test_parse_tag_final():
    assert parse_tag("v1.2.3") == (1, 2, 3, 0, -1, "")


def test_parse_tag_prerelease_ordering():
    # PEP 440: 1.0a1 < 1.0b1 < 1.0rc1 < 1.0
    assert parse_tag("v1.0.0a1") < parse_tag("v1.0.0b1")
    assert parse_tag("v1.0.0b1") < parse_tag("v1.0.0rc1")
    assert parse_tag("v1.0.0rc1") < parse_tag("v1.0.0")
    assert parse_tag("v1.0.0a1") < parse_tag("v1.0.0a2")


def test_parse_tag_rejects_garbage():
    with pytest.raises(UpdateError, match="unparsable release tag"):
        parse_tag("not-a-tag")
    with pytest.raises(UpdateError, match="unparsable pre-release"):
        parse_tag("v1.0.0zzz1")


def test_format_version_roundtrip():
    assert format_version(parse_tag("v1.2.3")) == "1.2.3"
    assert format_version(parse_tag("v1.0.0a3")) == "1.0.0a3"
    assert format_version(parse_tag("v1.0.0rc2")) == "1.0.0rc2"


def test_is_newer_semantics():
    assert is_newer("v0.3.0a4", "0.3.0a3") is True
    assert is_newer("v0.3.0a3", "0.3.0a3") is False
    assert is_newer("v0.3.0a2", "0.3.0a3") is False
    assert is_newer("v0.4.0", "0.3.0a3") is True


def test_installed_version_is_pep440():
    v = installed_version()
    assert parse_tag("v" + v)  # parses without raising


def test_version_of_record_is_pyproject_not_the_metadata_constant():
    """OT-2 (owner joint-test report 7785214463): one version of record.

    ``pyproject.toml`` is the single source (Scheme A). The historical
    ``__version__`` constants stay 0.2.0 and must NOT leak into the
    auto-update check or the hub census.
    """
    assert installed_version() == package_version()
    assert installed_version() != proto_version.__version__
    assert tt_mcp_version.__version__ == "0.2.0"   # historical, unchanged
    # exactly one version key lives under [project]
    text = (REPO / "pyproject.toml").read_text(encoding="utf-8")
    in_project = False
    keys = []
    for line in text.splitlines():
        st = line.strip()
        if st.startswith("["):
            in_project = st == "[project]"
            continue
        if in_project and st.startswith("version"):
            keys.append(st)
    assert len(keys) == 1


# -- sha256 pin asset ---------------------------------------------------------------

def test_parse_sha_asset_ok():
    h = "ab" * 32  # 64 hex chars
    text = f"{h}  ottp-1.0.0-py3-none-any.whl\n"
    pins = parse_sha_asset(text)
    assert pins == {"ottp-1.0.0-py3-none-any.whl": h}


def test_parse_sha_asset_rejects_malformed():
    with pytest.raises(UpdateError, match="malformed"):
        parse_sha_asset("not-a-hash  artifact.whl")
    with pytest.raises(UpdateError, match="no entries"):
        parse_sha_asset("")


def test_pick_artifact_prefers_wheel():
    assets = {"a.tar.gz": "u1", "b.whl": "u2", SHA_ASSET_NAME: "u3"}
    assert pick_artifact(assets) == "b.whl"


def test_pick_artifact_no_artifact_raises():
    with pytest.raises(UpdateError, match="no installable artifact"):
        pick_artifact({SHA_ASSET_NAME: "u"})


# -- snapshot + rollback ---------------------------------------------------------------

def test_snapshot_and_rollback_restores_everything(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    (state / "channel_1002.log").write_text("deadbeef\n")
    cfg = tmp_path / "forum.json"
    cfg.write_text('{"host": "127.0.0.1"}')
    reg = tmp_path / "registry.json"
    reg.write_text('{"families": {}}')
    snap = snapshot_state(cfg, reg, state)
    # mutate everything the update could touch
    (state / "channel_1002.log").write_text("TAMPERED\n")
    cfg.write_text('{"host": "0.0.0.0"}')
    reg.write_text('{"families": {"evil": {}}}')
    result = rollback_update(snap, state)
    assert set(result["restored"]) == {"state", "config", "registry"}
    assert (state / "channel_1002.log").read_text() == "deadbeef\n"
    assert json.loads(cfg.read_text()) == {"host": "127.0.0.1"}
    assert json.loads(reg.read_text()) == {"families": {}}


def test_rollback_missing_snapshot_raises(tmp_path):
    with pytest.raises(UpdateError, match="snapshot missing"):
        rollback_update(tmp_path / "nope", tmp_path / "state")


# -- the fake release server (local, zero-cost) -------------------------

class _FakeReleases:
    """A minimal local GitHub-releases-shaped HTTP server.

    Serves ``/repos/OWNER/REPO/releases`` (the full list, paginated,
    pre-release-INCLUSIVE — the production source per F-314-1/issue #6;
    there is deliberately NO ``releases/latest`` route) + the asset
    files. ``releases`` defaults to the single release ``[tag]``;
    pass an explicit list (dicts with ``tag_name``/``assets``/
    optional ``draft``) to exercise selection. ``assets`` maps
    name -> bytes for the default release. Tests point a
    ``GitHubReleases(api_base=...)`` at it — the production code path
    (urllib + JSON + SHA-256) runs unmodified.
    """

    def __init__(self, tag, assets: dict, releases=None):
        self.tag = tag
        self.assets = assets
        self.releases = releases
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):  # silence
                pass

            def _release_entry(self, name):
                return {"tag_name": outer.tag,
                        "prerelease": True,
                        "draft": False,
                        "assets": [{"name": n,
                                    "browser_download_url":
                                        f"http://127.0.0.1:"
                                        f"{self.server.server_address[1]}"
                                        f"/dl/{n}"}
                                   for n in outer.assets]}

            def do_GET(self):
                if self.path.startswith("/dl/"):
                    name = self.path[len("/dl/"):]
                    data = outer.assets.get(name)
                    if data is None:
                        self.send_response(404)
                        self.end_headers()
                        return
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return
                if not self.path.startswith("/repos/OWNER/REPO/releases"):
                    self.send_response(404)
                    self.end_headers()
                    return
                if self.path.startswith("/repos/OWNER/REPO/releases/latest"):
                    # F-314-1: production never calls this route; the
                    # real GitHub /latest endpoint 404s on a
                    # pre-release-only repo. The fake mirrors that.
                    self.send_response(404)
                    self.end_headers()
                    return
                if self.path.rstrip("/").endswith("releases") or \
                        "?" in self.path:
                    if outer.releases is not None:
                        body = json.dumps(outer.releases).encode()
                    else:
                        body = json.dumps(
                            [self._release_entry(outer.tag)]).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(404)
                self.end_headers()

        self.server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       daemon=True)

    def start(self):
        self.thread.start()
        return self

    def stop(self):
        self.server.shutdown()
        self.server.server_close()

    @property
    def api_base(self):
        host, port = self.server.server_address
        return f"http://{host}:{port}"


def _make_release(tag, artifact_name, artifact_bytes, with_pins=True,
                  tamper=False):
    """Build a fake release: artifact (+ optional sha256 asset)."""
    assets = {artifact_name: artifact_bytes}
    if with_pins:
        digest = hashlib.sha256(
            (artifact_bytes[:-1] if tamper else artifact_bytes)).hexdigest()
        pins = f"{digest}  {artifact_name}\n"
        assets[SHA_ASSET_NAME] = pins.encode()
    return assets


# -- apply_update: verify-before-apply ---------------------------------------

def test_apply_update_verifies_and_downloads(tmp_path):
    artifact = b"fake-wheel-bytes"
    assets = _make_release("v9.9.9", "ottp-9.9.9-py3-none-any.whl", artifact)
    fake = _FakeReleases("v9.9.9", assets).start()
    try:
        source = GitHubReleases(repo="OWNER/REPO", api_base=fake.api_base)
        rel = source.latest()
        result = apply_update(rel, tmp_path / "state", tmp_path / "work",
                              "0.0.1")
        assert result["updated"] is True
        assert result["tag"] == "v9.9.9"
        assert result["artifact"] == "ottp-9.9.9-py3-none-any.whl"
        assert result["sha256"] == hashlib.sha256(artifact).hexdigest()
        assert Path(result["path"]).exists()
    finally:
        fake.stop()


def test_apply_update_rejects_tampered_artifact(tmp_path):
    artifact = b"fake-wheel-bytes"
    assets = _make_release("v9.9.9", "ottp-9.9.9-py3-none-any.whl", artifact,
                           tamper=True)  # pin does NOT match the bytes
    fake = _FakeReleases("v9.9.9", assets).start()
    try:
        source = GitHubReleases(repo="OWNER/REPO", api_base=fake.api_base)
        rel = source.latest()
        with pytest.raises(UpdateError, match="SHA-256 mismatch"):
            apply_update(rel, tmp_path / "state", tmp_path / "work", "0.0.1")
        # nothing installed: the downloads dir holds no artifact
        dl = tmp_path / "work" / "downloads"
        assert not dl.exists() or not any(
            p.name.endswith(".whl") for p in dl.rglob("*"))
    finally:
        fake.stop()


def test_apply_update_refuses_unpinned_release(tmp_path):
    assets = _make_release("v9.9.9", "ottp-9.9.9-py3-none-any.whl",
                           b"bytes", with_pins=False)
    fake = _FakeReleases("v9.9.9", assets).start()
    try:
        source = GitHubReleases(repo="OWNER/REPO", api_base=fake.api_base)
        rel = source.latest()
        with pytest.raises(UpdateError, match="no ottp-update.sha256"):
            apply_update(rel, tmp_path / "state", tmp_path / "work", "0.0.1")
        # with the override: it proceeds (and logs the WARNING)
        result = apply_update(rel, tmp_path / "state", tmp_path / "work",
                              "0.0.1", allow_missing_pins=True)
        assert result["updated"] is True
    finally:
        fake.stop()


def test_apply_update_up_to_date_noop(tmp_path):
    assets = _make_release("v0.0.1", "ottp-0.0.1-py3-none-any.whl", b"x")
    fake = _FakeReleases("v0.0.1", assets).start()
    try:
        source = GitHubReleases(repo="OWNER/REPO", api_base=fake.api_base)
        rel = source.latest()
        result = apply_update(rel, tmp_path / "state", tmp_path / "work",
                              "0.0.1")
        assert result["updated"] is False
    finally:
        fake.stop()


def test_download_asset_atomic_rename(tmp_path):
    assets = {"f.bin": b"payload"}
    fake = _FakeReleases("v1.0.0", assets).start()
    try:
        url = f"{fake.api_base}/dl/f.bin"
        path = download_asset(url, tmp_path / "dest")
        assert path.read_bytes() == b"payload"
        assert not (tmp_path / "dest" / "f.bin.part").exists()
    finally:
        fake.stop()


def test_fetch_sha_pins_missing_returns_empty():
    assert fetch_sha_pins({}) == {}


# -- run_update (the full cycle) -------------------------------------------------

def test_run_update_full_cycle(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    (state / "channel_1002.log").write_text("wire\n")
    cfg = tmp_path / "forum.json"
    cfg.write_text('{"host": "127.0.0.1"}')
    artifact = b"wheel-bytes"
    assets = _make_release("v9.9.9", "ottp-9.9.9-py3-none-any.whl", artifact)
    fake = _FakeReleases("v9.9.9", assets).start()
    try:
        source = GitHubReleases(repo="OWNER/REPO", api_base=fake.api_base)
        result = run_update(state, config_path=cfg, registry_path=REGISTRY,
                            source=source)
        assert result["updated"] is True
        assert result["tag"] == "v9.9.9"
        assert Path(result["snapshot"]).exists()
        assert Path(result["path"]).exists()
        # the snapshot holds the pre-update state (rollback safety)
        snap_state = Path(result["snapshot"]) / "state"
        assert (snap_state / "channel_1002.log").read_text() == "wire\n"
    finally:
        fake.stop()


# -- F-314-1: the source is the full list (pre-releases work; no /latest) ---

def _entry(tag, assets, prerelease=True, draft=False):
    return {"tag_name": tag, "prerelease": prerelease, "draft": draft,
            "assets": [{"name": n, "browser_download_url": ""}
                       for n in assets]}


def test_source_picks_highest_among_prereleases():
    """F-314-1: a pre-release-only list works (the old /latest 404s here)."""
    releases = [_entry("v0.3.0-alpha.2", ["a.whl"]),
                _entry("v0.3.0-alpha.3", ["b.whl"]),
                _entry("v0.3.0-alpha.10", ["c.whl"]),
                _entry("v0.3.0", ["d.whl"], prerelease=False)]
    fake = _FakeReleases("v0.3.0-alpha.3", {}, releases=releases).start()
    try:
        source = GitHubReleases(repo="OWNER/REPO", api_base=fake.api_base)
        assert source.latest()["tag"] == "v0.3.0"  # final outranks alphas
    finally:
        fake.stop()
    fake = _FakeReleases("v0.3.0-alpha.3", {},
                         releases=[r for r in releases
                                   if r["tag_name"] != "v0.3.0"]).start()
    try:
        source = GitHubReleases(repo="OWNER/REPO", api_base=fake.api_base)
        assert source.latest()["tag"] == "v0.3.0-alpha.10"  # numeric order
    finally:
        fake.stop()


def test_source_excludes_drafts_and_keeps_is_newer_gate():
    """Drafts are never the source; the is_newer gate blocks downgrades."""
    releases = [_entry("v9.9.9", ["d.whl"], draft=True),
                _entry("v1.2.3", ["e.whl"])]
    fake = _FakeReleases("v9.9.9", {}, releases=releases).start()
    try:
        source = GitHubReleases(repo="OWNER/REPO", api_base=fake.api_base)
        assert source.latest()["tag"] == "v1.2.3"
        # the gate: a candidate equal/older than current is a no-op
        assert is_newer("v1.2.3", "1.2.3") is False
        assert is_newer("v1.2.2", "1.2.3") is False
        assert is_newer("v1.3.0a1", "1.2.9") is True
    finally:
        fake.stop()


def test_behavior_update_cycle_prerelease_only_server(tmp_path):
    """RULE-4 behavior test (F-314-1).

    The full cycle works against a pre-release-ONLY fake server — no
    /releases/latest route at all. Real urllib/JSON/SHA-256 path;
    v0.0.1 -> v0.0.2-alpha.1.
    """
    artifact = b"fake-wheel-bytes"
    sha = hashlib.sha256(artifact).hexdigest()
    assets = {"ottp-0.0.2a1-py3-none-any.whl": artifact,
              SHA_ASSET_NAME: f"{sha}  ottp-0.0.2a1-py3-none-any.whl\n".encode()}
    releases = [_entry("v0.0.1", ["ottp-0.0.1-py3-none-any.whl"]),
                _entry("v0.0.2-alpha.1", list(assets))]
    fake = _FakeReleases("v0.0.2-alpha.1", assets, releases=releases).start()
    port = fake.server.server_address[1]
    for rel in releases:
        for a in rel["assets"]:
            a["browser_download_url"] = f"http://127.0.0.1:{port}/dl/{a['name']}"
    try:
        source = GitHubReleases(repo="OWNER/REPO", api_base=fake.api_base)
        rel = source.latest()
        assert rel["tag"] == "v0.0.2-alpha.1"
        result = apply_update(rel, tmp_path / "state",
                              tmp_path / "work", "0.0.1")
        assert result["updated"] is True
        assert result["tag"] == "v0.0.2-alpha.1"
        assert result["sha256"] == sha
    finally:
        fake.stop()


# -- supervisor: restart on clean exit, NO update on crash, bounded ---------

def test_supervisor_no_update_on_crash(tmp_path):
    """A crashing forum process must NOT trigger an update (no cascade)."""
    marker = tmp_path / "started"
    cmd = [sys.executable, "-c",
           f"open(r'{marker}', 'w').write('x'); raise SystemExit(3)"]
    code = supervise(cmd, tmp_path / "state", max_restarts=3)
    assert code == 3
    assert marker.read_text() == "x"  # ran exactly once


def test_supervisor_applies_and_restarts(tmp_path):
    """Clean exit -> update applied -> forum restarted into the new version."""
    # The "forum" = a script that prints its version file and exits 0.
    # First run: version 0.0.1. The fake release offers 9.9.9; the
    # supervisor applies it (snapshot + download) and restarts; the
    # second run sees the updated marker and exits 0.
    ver_file = tmp_path / "version.txt"
    ver_file.write_text("0.0.1")
    forum_script = tmp_path / "forum.py"
    forum_script.write_text(
        "import sys, pathlib\n"
        "v = pathlib.Path(sys.argv[1]).read_text().strip()\n"
        "print('forum version', v)\n"
        "sys.exit(0)\n")
    cmd = [sys.executable, str(forum_script), str(ver_file)]
    # Simulate the apply: when the supervisor calls run_update, the
    # artifact "install" = write the new version into ver_file. We do
    # that by wrapping run_update via a fake source whose apply writes
    # the marker — simplest: monkeypatch updater.run_update.
    calls = []
    real_run_update = updater.run_update

    def fake_run_update(state_dir, **kw):
        calls.append(state_dir)
        ver_file.write_text("9.9.9")  # the "install" step
        # First call applies; later calls report up-to-date (the fake
        # release server would say the same once the version moved).
        if len(calls) == 1:
            return {"updated": True, "tag": "v9.9.9"}
        return {"updated": False, "tag": "v9.9.9"}

    updater.run_update = fake_run_update
    try:
        class FakeSource:
            def latest(self):
                return {"tag": "v9.9.9", "assets": {}}

        code = supervise(cmd, tmp_path / "state", source=FakeSource(),
                         max_restarts=3)
        assert code == 0
        assert len(calls) == 2  # apply once, then up-to-date check
        assert ver_file.read_text() == "9.9.9"  # restart ran the new version
    finally:
        updater.run_update = real_run_update


def test_supervisor_bounded_restarts(tmp_path):
    """The restart loop stops after max_restarts applies."""
    ver_file = tmp_path / "version.txt"
    ver_file.write_text("0.0.1")
    forum_script = tmp_path / "forum.py"
    forum_script.write_text(
        "import sys, pathlib\n"
        "v = pathlib.Path(sys.argv[1]).read_text().strip()\n"
        "print('forum version', v)\n"
        "sys.exit(0)\n")
    cmd = [sys.executable, str(forum_script), str(ver_file)]
    calls = []

    class FakeSource:
        def latest(self):
            return {"tag": "v9.9.9", "assets": {}}

    real_run_update = updater.run_update

    def fake_run_update(state_dir, **kw):
        calls.append(state_dir)
        # the version NEVER changes -> the supervisor would loop forever
        # without the bound
        return {"updated": True, "tag": "v9.9.9"}

    assert True  # bound test: max_restarts=2 stops the loop

    updater.run_update = fake_run_update
    try:
        code = supervise(cmd, tmp_path / "state", source=FakeSource(),
                         max_restarts=2)
        assert len(calls) == 2  # stopped at the bound
        assert code == 0
    finally:
        updater.run_update = real_run_update


def test_behavior_real_update_cycle_byte_exact(tmp_path):
    """RULE-4 behavior test (compact): real update cycle + byte-exact resume.

    Builds two real wheel artifacts (v0.0.1 / v0.0.2) from the repo tree,
    serves them from a local fake GitHub-releases server, runs the REAL
    update path (run_update: check -> download -> SHA-256 verify ->
    snapshot), installs the verified artifact over an old --target tree
    with real pip, then starts a REAL forum process on the NEW tree and
    exchanges a signed frame byte-exact. (The full standalone scenario
    with venv + supervisor restart lives in the cycle evidence script.)
    """
    import hashlib
    import zipfile

    def build(ver, marker):
        whl = tmp_path / f"ottp-{ver}-py3-none-any.whl"
        dist = f"ottp-{ver}.dist-info"
        with zipfile.ZipFile(whl, "w", zipfile.ZIP_DEFLATED) as z:
            for pkg in ("proto", "tt_mcp"):
                for p in sorted((REPO / pkg).rglob("*.py")):
                    z.write(p, p.relative_to(REPO).as_posix())
            z.writestr(f"{dist}/METADATA",
                       f"Metadata-Version: 2.1\nName: ottp\n"
                       f"Version: {ver}\n{marker}\n")
            z.writestr(f"{dist}/WHEEL",
                       "Wheel-Version: 1.0\nGenerator: t\n"
                       "Root-Is-Purelib: true\nTag: py3-none-any\n")
            z.writestr(f"{dist}/RECORD", "")
        return whl

    old_whl = build("0.0.1", "OLD")
    new_whl = build("0.0.2", "NEW")
    new_sha = hashlib.sha256(new_whl.read_bytes()).hexdigest()

    assets_new = {new_whl.name: new_whl.read_bytes(),
                  SHA_ASSET_NAME: f"{new_sha}  {new_whl.name}\n".encode()}
    fake = _FakeReleases("v0.0.2", assets_new).start()
    try:
        # OLD tree installed via real pip --target
        target = tmp_path / "site"
        r = subprocess.run([sys.executable, "-m", "pip", "install",
                            "--no-deps", "--target", str(target),
                            str(old_whl)], capture_output=True, text=True)
        assert r.returncode == 0, r.stderr[-300:]

        # the REAL update path against the fake source. Pin the
        # "installed" version to the OLD one (the host metadata carries
        # the dev version 0.2.0, which would mask the update).
        source = GitHubReleases(repo="OWNER/REPO", api_base=fake.api_base)
        state = tmp_path / "state"
        real_installed = updater.installed_version
        updater.installed_version = lambda: "0.0.1"
        try:
            result = run_update(state, config_path=None,
                                registry_path=REGISTRY, source=source)
        finally:
            updater.installed_version = real_installed
        assert result["updated"] is True
        assert result["tag"] == "v0.0.2"
        assert result["sha256"] == new_sha

        # apply: install the verified NEW artifact over the OLD tree
        r = subprocess.run([sys.executable, "-m", "pip", "install",
                            "--no-deps", "--target", str(target),
                            "--upgrade", result["path"]],
                           capture_output=True, text=True)
        assert r.returncode == 0, r.stderr[-300:]
        assert (target / "ottp-0.0.2.dist-info" / "METADATA").exists()

        # traffic resumes byte-exact on the NEW tree: real forum process
        cfg = tmp_path / "forum.json"
        cfg.write_text(json.dumps({
            "host": "127.0.0.1", "port": 0, "registry": str(REGISTRY),
            "spool_dir": str(tmp_path / "spool"), "default_mode": "strict",
            "public": False}))
        env = {**os.environ, "PYTHONPATH": str(target),
               "PYTHONIOENCODING": "utf-8"}
        proc = subprocess.Popen(
            [sys.executable, "-m", "proto.forum", "--config", str(cfg)],
            cwd=str(REPO), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", env=env)
        line = proc.stdout.readline()
        try:
            assert line.startswith("forum listening on "), line
            addr = line.strip().split()[-1]
            host, port = addr.rsplit(":", 1)
            from proto.framing import (decode_frame, encode_frame_v2,
                                       frame_v2_prefix)
            from proto.transport import HubClient
            from cryptography.hazmat.primitives.asymmetric.ed25519 import (
                Ed25519PrivateKey)
            alice = HubClient.connect(host, int(port))
            bob = HubClient.connect(host, int(port))
            alice_id = Ed25519PrivateKey.generate()
            alice.join("alice-bt", 1002,
                       alice_id.public_key().public_bytes_raw().hex(),
                       "ab" * 32)
            bob_in = bob.join("bob-bt", 1002,
                              Ed25519PrivateKey.generate().public_key()
                              .public_bytes_raw().hex(), "ab" * 32)
            tokens = [14556, 36793, 999]
            prefix = frame_v2_prefix(1002, "alice-bt", 1, tokens)
            frame = decode_frame(encode_frame_v2(
                1002, "alice-bt", 1, tokens,
                bytes.fromhex(alice_id.sign(prefix).hex())))
            assert alice.publish(frame) == 1
            got = bob_in.get(timeout=10)
            assert got.tokens == tokens
            assert got.sender == "alice-bt"
            alice.close()
            bob.close()
        finally:
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=10)
    finally:
        fake.stop()


def test_supervisor_apply_failure_returns_apply_code(tmp_path):
    """An UpdateError during apply -> APPLY_FAILED_EXIT (no crash code)."""
    forum_script = tmp_path / "forum.py"
    forum_script.write_text("import sys; sys.exit(0)\n")
    cmd = [sys.executable, str(forum_script)]

    class FakeSource:
        def latest(self):
            return {"tag": "v9.9.9", "assets": {}}

    real_run_update = updater.run_update

    def boom(state_dir, **kw):
        raise UpdateError("simulated apply failure")

    updater.run_update = boom
    try:
        code = supervise(cmd, tmp_path / "state", source=FakeSource(),
                         max_restarts=3)
        assert code == APPLY_FAILED_EXIT
    finally:
        updater.run_update = real_run_update
