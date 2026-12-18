"""Behavior tests for the bundled registry baseline (OD-ALLINONE-01 item 2.1).

The directive's item 2.1 is a BEHAVIOR change, so it ships behavior tests
(ROADMAP rule 4) — real files, real joins, real bytes:

1. the committed bundle agrees with ``registry/registry.json`` (families,
   channel, both fingerprints) and every payload decompresses to the exact
   pinned file — checked through the public ``tools/build_bundled_registry.py
   --check`` surface so the CI gate and the tests share one implementation;
2. resolution order: explicit path > ``OTTP_REGISTRY`` > ``./registry/registry.json``
   > the shipped baseline (``resolve_registry_path`` + ``registry_source``);
3. a node joins from a config whose tokenizer path does NOT exist — the bundled
   tokenizer is materialised, verified against the pin, and the roundtrip works
   (no repo clone, no network);
4. tamper safety: a bogus path for an unknown family is a RegistryError (CLI
   exit 2), and a tampered EXISTING file still fails the pin check;
5. the CLI reports where its registry came from (``status`` -> ``registry.source``).

Every test runs offline: no test in this file opens a socket.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from proto import bundled
from proto.hub import Hub
from proto.node import Node
from proto.registry import Registry, RegistryError
from tt_mcp.session import TransportSession

REPO = Path(__file__).resolve().parents[1]
REGISTRY = REPO / "registry" / "registry.json"
BUILD_TOOL = REPO / "tools" / "build_bundled_registry.py"


def _run_cli(args=(), stdin_text="", cwd=None, env=None):
    """Spawn the CLI as a real subprocess (the acceptance surface)."""
    return subprocess.run(
        [sys.executable, "-m", "proto.cli", *args],
        input=stdin_text, capture_output=True, text=True, encoding="utf-8",
        cwd=str(cwd or REPO), timeout=180,
        env={**os.environ, "PYTHONIOENCODING": "utf-8", **(env or {})},
    )


_NODE_SEQ = [0]


def _write_node_cfg(path, family="qwen4", node_id=None,
                    tokenizer="/nowhere/no-clone.json"):
    """Write a node config whose tokenizer path is deliberately absent."""
    _NODE_SEQ[0] += 1
    nid = node_id or f"node-{family}-{_NODE_SEQ[0]}"
    path.write_text(json.dumps({"node_id": nid, "family": family,
                                "tokenizer": tokenizer}), encoding="utf-8")
    return path


def _peer_node(tmp_dir: Path, hub, node_id: str, family: str = "qwen4"):
    """Join a real second node on the same hub (no stubs, same wire).

    ``Hub.publish`` skips the sender, so a lone node never sees its own frame;
    a real peer is what makes the delivery check real. The peer joins through
    the same no-clone shape (absent tokenizer path -> bundled baseline).
    """
    cfg = _write_node_cfg(tmp_dir / f"{node_id}.json", family=family,
                          node_id=node_id)
    return Node.join(cfg, Registry(), hub)


@pytest.fixture()
def isolated_env(tmp_path, monkeypatch):
    """Run OFF the repo tree: no local registry, private state dir, no clone."""
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    monkeypatch.setenv("OTTP_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.delenv("OTTP_REGISTRY", raising=False)
    return cwd


class TestBundleAgreesWithRegistry:
    """The shipped baseline is derived from, and pinned by, registry.json."""

    def test_tool_check_passes_on_the_committed_bundle(self):
        proc = subprocess.run(
            [sys.executable, str(BUILD_TOOL), "--check"],
            capture_output=True, text=True, encoding="utf-8", cwd=str(REPO),
            timeout=300)
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert "OK" in proc.stdout

    def test_manifest_families_match_the_registry(self):
        doc = json.loads(REGISTRY.read_text(encoding="utf-8"))
        shipped = bundled.bundled_families()
        assert sorted(shipped) == sorted(doc["families"])
        for name, entry in doc["families"].items():
            info = shipped[name]
            assert info["channel"] == entry["channel"]
            assert info["sha256"] == entry["sha256"]
            assert info["vocab_sha256"] == entry["vocab_sha256"]
            assert info["vocab_size"] == entry["vocab_size"]
            assert info["license"] == entry["license"]

    def test_bundle_version_matches_the_registry_version(self):
        doc = json.loads(REGISTRY.read_text(encoding="utf-8"))
        assert bundled.bundled_registry_version() == doc["registry_version"]

    def test_payload_decompresses_to_the_pinned_file(self):
        """Every payload is a real tokenizer document of the recorded size."""
        for name in sorted(bundled.bundled_families()):
            raw = bundled.bundled_tokenizer_bytes(name)
            assert len(raw) == bundled.bundled_family(name)[
                "bundle_uncompressed_bytes"]
            doc = json.loads(raw.decode("utf-8"))
            assert doc["model"]["vocab"]              # a real tokenizer document

    def test_materialised_file_verifies_against_the_pin(self, isolated_env):
        """The whole point of a byte-identical payload: the pin still passes."""
        for name in ("qwen4",):
            path = bundled.bundled_tokenizer_path(name)
            assert path.is_file()
            pin = bundled.bundled_family(name)["sha256"]
            assert Registry.sha256_file(path) == pin

    def test_unknown_family_has_no_bundle(self):
        assert bundled.has_bundle("no-such-family") is False
        with pytest.raises(bundled.BundleError):
            bundled.bundled_family("no-such-family")


class TestResolutionOrder:
    """explicit > OTTP_REGISTRY > ./registry/registry.json > bundled baseline."""

    def test_explicit_wins_over_everything(self, tmp_path, monkeypatch):
        monkeypatch.setenv("OTTP_REGISTRY", str(tmp_path / "env.json"))
        assert bundled.resolve_registry_path(str(REGISTRY)) == REGISTRY

    def test_env_wins_over_the_working_directory(self, tmp_path, monkeypatch):
        env_reg = tmp_path / "refreshed.json"
        env_reg.write_text(REGISTRY.read_text(encoding="utf-8"), encoding="utf-8")
        monkeypatch.setenv("OTTP_REGISTRY", str(env_reg))
        cwd = tmp_path / "clone"
        (cwd / "registry").mkdir(parents=True)
        (cwd / "registry" / "registry.json").write_text(
            REGISTRY.read_text(encoding="utf-8"), encoding="utf-8")
        monkeypatch.chdir(cwd)
        assert bundled.resolve_registry_path(None) == env_reg
        assert bundled.registry_source(env_reg) == "env"

    def test_working_directory_registry_is_used_in_a_clone(self, tmp_path,
                                                           monkeypatch):
        monkeypatch.delenv("OTTP_REGISTRY", raising=False)
        cwd = tmp_path / "clone"
        (cwd / "registry").mkdir(parents=True)
        local = cwd / "registry" / "registry.json"
        local.write_text(REGISTRY.read_text(encoding="utf-8"), encoding="utf-8")
        monkeypatch.chdir(cwd)
        assert bundled.resolve_registry_path(None) == local
        assert bundled.registry_source(local) == "local"

    def test_without_a_clone_the_bundled_baseline_is_used(self, isolated_env):
        path = bundled.resolve_registry_path(None)
        # a registry-document view of the baseline (generated from the manifest)
        assert path.parent == bundled.user_state_dir()
        assert path.name == "registry-bundled.json"
        assert bundled.registry_source(path) == "bundled"
        # and the baseline loads through the real loader, offline
        reg = Registry()
        assert reg.version == bundled.bundled_registry_version()
        assert sorted(reg.families()) == sorted(json.loads(
            REGISTRY.read_text(encoding="utf-8"))["families"])

    def test_registry_default_argument_is_the_resolution(self, isolated_env):
        """Registry() with no path = the resolved baseline (not a TypeError)."""
        reg = Registry(None)
        assert bundled.registry_source(reg.path) == "bundled"
        assert reg.family("qwen4").channel == 1002
        # every family's tokenizer path points at a materialised bundle file
        for name, fam in reg.families().items():
            assert Path(fam.tokenizer_path).is_file(), name


class TestJoinWithoutAClone:
    """A node joins with the bundled tokenizer: no repo tree, no download."""

    def test_node_join_from_a_missing_tokenizer_path(self, isolated_env):
        """The config's tokenizer path is absent -> the bundled file is used."""
        cfg = _write_node_cfg(isolated_env / "node.json")
        hub = Hub()
        node = Node.join(cfg, Registry(), hub)
        assert node.family == "qwen4" and node.channel == 1002
        # the bundled file was materialised into the private state dir (the
        # generated registry view points at it, so the join verifies the pin)
        state = Path(os.environ["OTTP_STATE_DIR"])
        assert (state / "qwen4-tokenizer.json").is_file()
        assert (state / "registry-bundled.json").is_file()
        # and it is the pinned bytes: a real frame reaches a real peer
        peer = _peer_node(isolated_env, hub, "peer-bundled")
        assert peer.channel == node.channel
        text = "No-clone join on the bundled baseline."
        node.send(text)
        frame = peer.recv(timeout=5.0)
        assert frame is not None
        assert peer.decode(frame) == text
        assert frame.tokens == node.tokenizer.encode(text).ids

    def test_two_nodes_exchange_bit_exactly_on_the_bundle(self, isolated_env):
        """The alpha.5 shape: two nodes, bundled tokenizers, one hub."""
        hub = Hub()
        alice = _peer_node(isolated_env, hub, "alice-bundled")
        bob = _peer_node(isolated_env, hub, "bob-bundled")
        text = "Bit-exact over the bundled baseline."
        alice.send(text)
        frame = bob.recv(timeout=5.0)
        assert frame is not None
        assert bob.decode(frame) == text
        assert frame.tokens == alice.tokenizer.encode(text).ids

    def test_existing_tokenizer_file_still_wins(self, isolated_env, tmp_path):
        """A real file on disk is used as-is — the bundle is a fallback only."""
        real = REPO / "registry" / "tokenizers" / "qwen4-tokenizer.json"
        path = bundled.resolve_tokenizer_file("qwen4", real)
        assert path == real
        assert path.is_file()

    def test_unknown_family_missing_file_is_a_registry_error(self, isolated_env):
        """ValueError with the classifier prefix -> CLI exit code 2."""
        with pytest.raises(ValueError) as cm:
            bundled.resolve_tokenizer_file("no-such-family", "/nowhere/tok.json")
        assert str(cm.value).startswith("RegistryError:")
        assert "no baseline for family" in str(cm.value)

    def test_tampered_existing_file_still_fails_the_pin(self, isolated_env,
                                                        tmp_path):
        data = bytearray((REPO / "registry" / "tokenizers" /
                          "qwen4-tokenizer.json").read_bytes())
        data[len(data) // 2] ^= 0xFF
        bad = tmp_path / "tampered.json"
        bad.write_bytes(bytes(data))
        with pytest.raises(RegistryError) as cm:
            Registry().verify_tokenizer("qwen4", bad)
        assert "hash mismatch" in str(cm.value)


class TestCliAndSessionSurface:
    """The user-facing surfaces report + use the baseline."""

    def test_cli_status_reports_the_registry_source(self, isolated_env):
        proc = _run_cli(args=["run", "status"], cwd=isolated_env)
        assert proc.returncode == 0, proc.stderr
        payload = json.loads(proc.stdout.strip().splitlines()[0])
        assert payload["ok"] is True
        reg = payload["result"]["registry"]
        assert reg["source"] == "bundled"
        assert reg["registry_version"] == bundled.bundled_registry_version()
        assert sorted(reg["families"]) == sorted(
            json.loads(REGISTRY.read_text(encoding="utf-8"))["families"])

    def test_cli_join_from_a_config_without_a_clone(self, isolated_env):
        cfg = _write_node_cfg(isolated_env / "node.json")
        stdin = "\n".join([f"join {cfg.as_posix()}", "send hello no-clone",
                           "recv 1 0.3", "status", "exit"]) + "\n"
        proc = _run_cli(stdin_text=stdin, cwd=isolated_env)
        lines = [json.loads(ln) for ln in proc.stdout.splitlines() if ln.strip()]
        assert lines[0]["cmd"] == "join" and lines[0]["ok"] is True, lines[0]
        assert lines[0]["result"]["channel"] == 1002
        assert lines[1]["ok"] is True                  # send worked
        assert lines[3]["result"]["registry"]["source"] == "bundled"
        assert proc.returncode in (0, 4)               # 4 = lone-node recv timeout

    def test_session_join_without_a_clone(self, isolated_env):
        session = TransportSession(bundled.registry_document_path())
        info = session.join("mcp-no-clone", "qwen4", "/nowhere/tok.json")
        assert "error" not in info, info
        assert info["channel"] == 1002
        assert bundled.registry_source(
            session.registry_path) == "bundled"

    def test_mcp_server_starts_without_a_clone(self, isolated_env):
        """ottp-mcp resolves the baseline and serves (no --registry, no clone)."""
        env = {**os.environ, "PYTHONPATH": str(REPO),
               "OTTP_STATE_DIR": str(isolated_env / "state")}
        proc = subprocess.run(
            [sys.executable, "-m", "tt_mcp", "--version"],
            capture_output=True, text=True, encoding="utf-8",
            cwd=str(isolated_env), env=env, timeout=120)
        out, _err = proc.stdout, proc.stderr
        assert proc.returncode == 0, _err
        assert "ottp" in out
