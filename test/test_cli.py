"""CLI acceptance tests (ROADMAP A4) — the CLI as a REAL subprocess.

Spawns `python -m proto.cli` and drives join -> send -> recv -> status
through piped stdin against a real hub: the CLI process owns a real
Registry, a real in-process Hub and one joined real node. Asserts the
JSONL output contract and the exit-code map (0 ok / 1 usage / 2 registry /
3 protocol / 4 timeout).

Note on the acceptance flow's exit code: the hub is in-process (prototype
scope, spec gap G3) and the lone CLI node has no peer on its channel
(Hub.publish skips the sender), so `recv` legitimately times out — the
flow exits 4 with join/send/status all ok. Two-party delivery itself is
covered by test_mcp_session.py (a peer Node shares the session hub) and
test_node_hub.py.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from proto.cli import (EXIT_OK, EXIT_PROTOCOL, EXIT_REGISTRY, EXIT_TIMEOUT,
                       EXIT_USAGE, UsageError, build_parser, classify_error,
                       cmd_repl, cmd_run)
from tt_mcp.session import TransportSession

REPO = Path(__file__).resolve().parents[1]
REGISTRY = REPO / "registry" / "registry.json"
QWEN3 = REPO / "registry" / "tokenizers" / "qwen3-tokenizer.json"

CLI_TIMEOUT = 120  # generous: the acceptance flow loads an 11 MB tokenizer


def run_cli(args=(), stdin_text=""):
    """Spawn the CLI as a real subprocess with piped stdin (text mode)."""
    proc = subprocess.run(
        [sys.executable, "-m", "proto.cli", *args],
        input=stdin_text, capture_output=True, text=True, encoding="utf-8",
        cwd=str(REPO), timeout=CLI_TIMEOUT,
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
    )
    lines = [json.loads(ln) for ln in proc.stdout.splitlines() if ln.strip()]
    return proc, lines


@pytest.fixture()
def node_config(tmp_path):
    cfg = tmp_path / "node.json"
    cfg.write_text(json.dumps({"node_id": "cli-alice", "family": "qwen3",
                               "tokenizer": str(QWEN3)}), encoding="utf-8")
    return cfg


@pytest.fixture()
def bad_family_config(tmp_path):
    cfg = tmp_path / "bad.json"
    cfg.write_text(json.dumps({"node_id": "cli-bob", "family": "no-such-family",
                               "tokenizer": str(QWEN3)}), encoding="utf-8")
    return cfg


class TestParserAndClassification:
    def test_build_parser_surface(self):
        ap = build_parser()
        args = ap.parse_args(["run", "status", "exit"])
        assert args.mode == "run"
        assert args.commands == ["status", "exit"]
        assert ap.parse_args([]).mode is None        # no subcommand -> repl
        args = ap.parse_args(["--registry", "r.json", "repl"])
        assert args.registry == "r.json" and args.mode == "repl"
        with pytest.raises(UsageError):
            ap.parse_args(["run"])                   # run needs >=1 COMMAND

    def test_argparse_errors_raise_usage_error_not_exit_2(self):
        # argparse's default error exit (2) would collide with 2=registry
        with pytest.raises(UsageError):
            build_parser().parse_args(["--no-such-flag"])

    def test_classify_exit_map(self):
        cases = [
            ("RegistryError: unknown tokenizer family: 'x'", EXIT_REGISTRY),
            ("RegistryError: tokenizer hash mismatch", EXIT_REGISTRY),
            ("ConfigError: unknown key(s)", EXIT_USAGE),
            ("FileNotFoundError: cfg.json", EXIT_USAGE),
            ("not joined - call join first", EXIT_PROTOCOL),
            ("PermissionError: node 'x' is banned on channel 1001", EXIT_PROTOCOL),
            ("NodeError: boom", EXIT_PROTOCOL),
            ("provide exactly one of: text, token_ids", EXIT_USAGE),
            ("count/timeout must be numbers", EXIT_USAGE),
            ("unexpected failure", EXIT_PROTOCOL),
        ]
        for msg, code in cases:
            assert classify_error(msg) == code, msg

    def test_pyproject_entry_point(self):
        data = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))
        scripts = data["project"]["scripts"]
        assert scripts["token-transport"] == "proto.cli:main"
        assert scripts["token-transport-mcp"] == "tt_mcp.server:main"


class TestSubprocessAcceptance:
    def test_join_send_recv_status_over_piped_stdin(self, node_config):
        """A4 acceptance: real subprocess, piped stdin, real hub."""
        stdin = "\n".join([
            f"join {node_config.as_posix()}",
            "send hello from the cli",
            "send --tokens 101 102",
            "# a comment line is skipped",
            "",
            "recv 1 0.3",
            "status",
            "exit",
        ]) + "\n"
        proc, lines = run_cli(stdin_text=stdin)
        # lone node, no peer on the channel -> recv times out -> exit 4
        assert proc.returncode == EXIT_TIMEOUT
        assert len(lines) == 6            # one JSON object per command
        join, send, send_tok, recv, status, bye = lines

        assert join["cmd"] == "join" and join["ok"] is True
        r = join["result"]
        assert r["node_id"] == "cli-alice" and r["family"] == "qwen3"
        assert r["channel"] == 1001       # registry pin (locked by test_registry)
        assert len(r["public_key"]) == 64

        assert send["cmd"] == "send" and send["ok"] is True
        assert send["result"]["mode"] == "text"
        assert send["result"]["chars"] == len("hello from the cli")
        assert send["result"]["seq"] == 1 and send["result"]["frame_bytes"] > 0

        assert send_tok["ok"] is True
        assert send_tok["result"]["mode"] == "token_ids"
        assert send_tok["result"]["n_tokens"] == 2 and send_tok["result"]["seq"] == 2

        assert recv["cmd"] == "recv" and recv["ok"] is False
        assert recv["exit"] == EXIT_TIMEOUT and "no frame" in recv["error"]

        assert status["ok"] is True
        st = status["result"]
        assert st["joined"] is True
        assert st["node"]["node_id"] == "cli-alice"
        assert st["node"]["sent"] == 2 and st["node"]["received"] == 0
        assert st["hub"]["channels"]["1001"] == ["cli-alice"]
        assert st["hub"]["delivered"] == 0
        assert st["registry"]["families"]["qwen3"]["channel"] == 1001

        assert bye["cmd"] == "exit" and bye["ok"] is True

    def test_unknown_command_and_bad_args_are_usage(self):
        proc, lines = run_cli(stdin_text="bogus\nrecv not-a-number\n")
        assert proc.returncode == EXIT_USAGE
        assert len(lines) == 2            # the loop continues past errors
        assert lines[0]["ok"] is False and lines[0]["exit"] == EXIT_USAGE
        assert "unknown command" in lines[0]["error"]
        assert lines[1]["cmd"] == "recv" and "must be numbers" in lines[1]["error"]

    def test_send_before_join_is_protocol(self):
        proc, lines = run_cli(stdin_text="send hi\n")
        assert proc.returncode == EXIT_PROTOCOL
        assert lines[0]["ok"] is False and lines[0]["exit"] == EXIT_PROTOCOL
        assert "not joined" in lines[0]["error"]

    def test_registry_error_exit_2(self, bad_family_config):
        proc, lines = run_cli(stdin_text=f"join {bad_family_config.as_posix()}\n")
        assert proc.returncode == EXIT_REGISTRY
        assert lines[0]["ok"] is False and lines[0]["exit"] == EXIT_REGISTRY
        assert "RegistryError" in lines[0]["error"]
        assert "no-such-family" in lines[0]["error"]

    def test_argparse_error_exits_1_with_usage_on_stderr(self):
        proc, lines = run_cli(args=["--no-such-flag"])
        assert proc.returncode == EXIT_USAGE
        assert lines == []                # nothing on stdout
        assert "usage:" in proc.stderr.lower()

    def test_missing_registry_is_exit_2(self, tmp_path):
        proc, lines = run_cli(args=["--registry", str(tmp_path / "missing.json")])
        assert proc.returncode == EXIT_REGISTRY
        assert lines == []
        assert "registry not found" in proc.stderr

    def test_run_mode_status_ok(self):
        proc, lines = run_cli(args=["run", "status"])
        assert proc.returncode == EXIT_OK
        assert len(lines) == 1
        assert lines[0]["cmd"] == "status" and lines[0]["ok"] is True
        assert lines[0]["result"]["joined"] is False


class TestLoopEngine:
    """In-process tests of the repl/run engine (no tokenizer loaded).

    The registry document alone is enough to construct a session.
    """

    def test_cmd_repl_skips_comments_and_blanks(self, capsys):
        session = TransportSession(REGISTRY)
        code = cmd_repl(session, stdin=["# comment\n", "\n", "   \n", "exit\n"])
        assert code == EXIT_OK
        out = [json.loads(ln) for ln in capsys.readouterr().out.splitlines()]
        assert [e["cmd"] for e in out] == ["exit"]

    def test_cmd_run_first_failure_wins(self, capsys):
        session = TransportSession(REGISTRY)
        # bogus=1 (usage) comes before send-before-join=3 (protocol)
        code = cmd_run(session, ["status", "bogus", "send hi"])
        assert code == EXIT_USAGE
        out = [json.loads(ln) for ln in capsys.readouterr().out.splitlines()]
        assert [e["cmd"] for e in out] == ["status", "bogus", "send"]
        assert out[0]["ok"] is True and out[1]["ok"] is False and out[2]["ok"] is False
