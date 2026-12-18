"""ottp CLI — the scriptable surface over TransportSession (ROADMAP A4).

Modes
-----
    ottp [--registry PATH] [--hub HOST:PORT] [repl]
                             command loop on stdin (default). The registry
                             resolves to --registry, then $OTTP_REGISTRY, then
                             ./registry/registry.json, then the baseline bundled
                             in the package — an installed wheel needs no clone.
    ottp [--registry PATH] [--hub HOST:PORT] run CMD ...
                             run command lines from argv

The CLI process owns ONE TransportSession — and with it a real Registry and
a real Hub — so join/send/recv/status drive the real transport stack, not a
stub. The hub is in-process by default (prototype scope, spec gap G3);
``--hub HOST:PORT`` attaches the session to an INDEPENDENT localhost hub
process instead (issue #68, ROADMAP B3-(a) test infrastructure — frame
bytes, security and spool unchanged; run one with
``python -m proto.transport --port PORT [--spool-dir DIR]``).

Command language (one command per stdin line / argv entry, shlex syntax;
blank lines and `#` comments are skipped silently; pass paths with forward
slashes — a backslash is an escape character to shlex):

    join <config.json>       onboard via a node config file (the onboarding
                             surface of the experiment: one config file plus
                             a registry tokenizer)
    send <text...>           publish text (tokenized with the family tokenizer)
    send --tokens ID ID ...  publish raw token ids (the transport primitive)
    recv [count] [timeout]   wait for frames (defaults: count=1, timeout=1.0s)
    status                   full session state
    exit | quit              end the loop (EOF ends it too)

Output contract — exactly one JSON object per command on stdout (JSONL):

    {"cmd": NAME, "ok": true,  "result": {...}}
    {"cmd": NAME, "ok": false, "error": "MSG", "exit": N}

`recv` that gets no frame within its timeout is reported ok=false with
exit 4: for scripting purposes, a wait that came up empty IS a timeout.

Exit-code map (ROADMAP A4)
--------------------------
    0  ok        every executed command produced ok=true
    1  usage     bad CLI invocation, unknown/malformed command, bad config file
    2  registry  registry missing/unreadable, unknown family, pin mismatch
    3  protocol  session-state violations (send before join), bans, frame
                 errors, hub-process connection failures (``--hub``)
    4  timeout   recv got no frame within its timeout

The process exit code is the FIRST non-zero classification in execution
order (0 if none). Commands keep executing after a failed one — a failed
`join` still lets you inspect `status`.
"""
from __future__ import annotations

import argparse
import json
import shlex
import sys

from proto.bundled import REGISTRY_ENV, registry_source, resolve_registry_path
from proto.transport import TransportError, parse_hub_addr
from tt_mcp.session import TransportSession

EXIT_OK, EXIT_USAGE, EXIT_REGISTRY, EXIT_PROTOCOL, EXIT_TIMEOUT = 0, 1, 2, 3, 4

# -- exit-code classification --------------------------------------------------

# Session failures arrive as "<ExcName>: <message>" (or plain messages for
# argument-contract violations), so the type-name prefix is the classifier key.
_REGISTRY_PREFIXES = ("RegistryError:",)
_PROTOCOL_PREFIXES = ("PermissionError:", "NodeError:", "FrameError:",
                      "ValueError:")
_USAGE_PREFIXES = ("ConfigError:", "FileNotFoundError:", "OSError:",
                   "TypeError:", "KeyError:")
_USAGE_MARKERS = ("exactly one of", "must be ", "provide ", "not a number")


def classify_error(message: str) -> int:
    """Map a session error message onto the CLI exit-code map."""
    for prefix in _REGISTRY_PREFIXES:
        if message.startswith(prefix):
            return EXIT_REGISTRY
    for prefix in _PROTOCOL_PREFIXES:
        if message.startswith(prefix):
            return EXIT_PROTOCOL
    for prefix in _USAGE_PREFIXES:
        if message.startswith(prefix):
            return EXIT_USAGE
    if "not joined" in message:              # session-state violation
        return EXIT_PROTOCOL
    for marker in _USAGE_MARKERS:
        if marker in message:
            return EXIT_USAGE
    return EXIT_PROTOCOL                     # unexpected -> protocol


class UsageError(Exception):
    """Bad CLI invocation — maps to exit code 1.

    argparse's default error exit (2) would collide with the 2=registry
    slot of the exit-code map.
    """


class _CLIParser(argparse.ArgumentParser):
    """ArgumentParser that raises UsageError instead of exiting."""

    def error(self, message):
        self.print_usage(sys.stderr)
        raise UsageError(message)


def build_parser() -> argparse.ArgumentParser:
    """Build the argparse parser (raises UsageError instead of exiting)."""
    ap = _CLIParser(
        prog="ottp",
        description=(
            "Scriptable CLI for the token-level transport: a command loop "
            "over one TransportSession (real registry, real hub — "
            "in-process, or a localhost hub process via --hub HOST:PORT). "
            "Commands: join <config.json> | send <text...> | "
            "send --tokens ID... | recv [count] [timeout] | status | exit. "
            "One JSON object per command on stdout."
        ),
        epilog=(
            "exit codes: 0 ok, 1 usage, 2 registry, 3 protocol, 4 timeout "
            "(the first non-zero command classification wins)"
        ),
    )
    ap.add_argument("--registry", default=None, metavar="PATH",
                    help="registry.json to use; default: $OTTP_REGISTRY, then "
                         "./registry/registry.json, then the registry baseline "
                         "bundled in the package (no repo clone needed)")
    ap.add_argument("--hub", default=None, metavar="HOST:PORT",
                    help="attach to a localhost hub process at HOST:PORT "
                         "instead of the in-process hub (issue #68, B3-(a) "
                         "test infrastructure); run one with "
                         "'python -m proto.transport'")
    sub = ap.add_subparsers(dest="mode")
    sub.add_parser("repl", help="command loop on stdin (default mode)")
    run = sub.add_parser("run", help="run COMMAND lines from argv, then exit")
    run.add_argument("commands", nargs="+", metavar="COMMAND",
                     help="a command line to execute (repeatable)")
    # Daemon commands (OD-ALLINONE-01 item 2.2): `ottp up` brings the
    # local hub daemon up (127.0.0.1:8765 default, auto-increment, lock
    # file, log file, persistent identity, detached); `ottp status`
    # reports it; `ottp down` stops it. They never touch a session.
    up = sub.add_parser("up", help="start the local hub daemon (detached)")
    up.add_argument("--port", type=int, default=None, metavar="PORT",
                    help="listen port (default 8765; auto-increment on "
                         "conflict; 0 = OS-assigned)")
    up.add_argument("--host", default=None, metavar="HOST",
                    help="bind address (default 127.0.0.1 — guardrail 7: "
                         "exposure is a documented conscious choice)")
    up.add_argument("--family", default=None, metavar="FAMILY",
                    help="identity family for the FIRST run only "
                         "(default qwen4 — the active test scope, ARCH-9)")
    sub.add_parser("status", help="report the local hub daemon (JSON)")
    sub.add_parser("down", help="stop the local hub daemon")
    return ap


def main(argv=None) -> int:
    """CLI entry point: parse args, load the registry, run repl or run mode.

    Returns an exit code from the exit-code map (0 when every command was ok).
    """
    ap = build_parser()
    try:
        args = ap.parse_args(argv)
    except UsageError as e:
        print(f"ottp: error: {e}", file=sys.stderr)
        return EXIT_USAGE

    # Daemon commands first (OD-ALLINONE-01 item 2.2): they manage the
    # local hub daemon and need no session, no registry load, no hub.
    if args.mode in ("up", "status", "down"):
        return _daemon_command(args)

    # Registry resolution (OD-ALLINONE-01 item 2.1): explicit --registry wins,
    # then $OTTP_REGISTRY, then ./registry/registry.json, then the baseline
    # shipped INSIDE the package — so an installed wheel runs with no repo
    # clone and no network. The resolved path goes on the session status.
    registry_path = resolve_registry_path(args.registry)
    if not registry_path.exists():
        print(f"ottp: registry not found: {registry_path} "
              f"(pass --registry, or set {REGISTRY_ENV})", file=sys.stderr)
        return EXIT_REGISTRY
    if args.hub is not None:
        try:
            parse_hub_addr(args.hub)
        except ValueError as e:
            print(f"ottp: error: {e}", file=sys.stderr)
            return EXIT_USAGE
    try:
        session = TransportSession(registry_path, hub_addr=args.hub)
    except TransportError as e:
        print(f"ottp: hub connection error: {e}", file=sys.stderr)
        return EXIT_PROTOCOL
    except (OSError, ValueError) as e:    # RegistryError is a ValueError
        print(f"ottp: registry error: {type(e).__name__}: {e}",
              file=sys.stderr)
        return EXIT_REGISTRY

    if args.mode == "run":
        return cmd_run(session, args.commands)
    return cmd_repl(session)              # repl mode (also the no-subcommand default)


# -- daemon commands (OD-ALLINONE-01 item 2.2) ------------------------------------

def _daemon_command(args) -> int:
    """Dispatch `ottp up` / `ottp status` / `ottp down` (the daemon trio).

    One JSON object on stdout per invocation (the CLI output contract);
    exit codes follow the CLI map: 0 ok · 1 usage · 2 registry ·
    3 protocol (a daemon already up, a failed start, no live daemon for
    `status`/`down`) · 4 timeout. `--host` is the explicit conscious-
    choice escape hatch (guardrail 7): the default binds 127.0.0.1.
    """
    from proto.daemon import (DEFAULT_HOST, DEFAULT_PORT, DaemonError,
                              start, status, stop)

    cmd = args.mode
    if cmd == "up":
        host = args.host or DEFAULT_HOST
        port = args.port if args.port is not None else DEFAULT_PORT
        family = args.family
        try:
            rec = start(host=host, port=port, family=family or "qwen4")
        except DaemonError as e:
            print(json.dumps({"cmd": cmd, "ok": False, "error": str(e),
                              "exit": EXIT_PROTOCOL}))
            return EXIT_PROTOCOL
        print(json.dumps({"cmd": cmd, "ok": True, "result": rec}))
        return EXIT_OK
    if cmd == "status":
        st = status()
        print(json.dumps({"cmd": cmd, "ok": True, "result": st}))
        return EXIT_OK
    # down
    try:
        rec = stop()
    except DaemonError as e:
        print(json.dumps({"cmd": cmd, "ok": False, "error": str(e),
                          "exit": EXIT_PROTOCOL}))
        return EXIT_PROTOCOL
    print(json.dumps({"cmd": cmd, "ok": True, "result": rec}))
    return EXIT_OK


# -- command dispatch ------------------------------------------------------------

def _ok(cmd: str, result) -> dict:
    return {"cmd": cmd, "ok": True, "result": result}


def _err(cmd: str, message: str, code: int) -> dict:
    return {"cmd": cmd, "ok": False, "error": message, "exit": code}


def _execute(session, line: str):
    """Run one command line.

    Returns (envelope, stop, exit_code): envelope None = silently skipped
    (blank line / comment); stop=True = leave the loop (exit/quit command).
    """
    line = line.strip()
    if not line or line.startswith("#"):
        return None, False, EXIT_OK
    try:
        tokens = shlex.split(line)
    except ValueError as e:
        return (_err("<line>", f"cannot parse command: {e}", EXIT_USAGE),
                False, EXIT_USAGE)
    if not tokens:
        return None, False, EXIT_OK
    cmd, args = tokens[0], tokens[1:]

    if cmd in ("exit", "quit"):
        return _ok(cmd, {}), True, EXIT_OK

    if cmd == "join":
        if len(args) != 1:
            return _err(cmd, "usage: join <config.json>", EXIT_USAGE), False, EXIT_USAGE
        result = session.join_from_config(args[0])
        if isinstance(result, dict) and "error" in result:
            code = classify_error(result["error"])
            return _err(cmd, result["error"], code), False, code
        return _ok(cmd, result), False, EXIT_OK

    if cmd == "send":
        if not args:
            msg = "usage: send <text...>  |  send --tokens ID ID ..."
            return _err(cmd, msg, EXIT_USAGE), False, EXIT_USAGE
        if args[0] == "--tokens":
            if len(args) < 2:
                msg = "usage: send --tokens ID ID ..."
                return _err(cmd, msg, EXIT_USAGE), False, EXIT_USAGE
            try:
                ids = [int(t) for t in args[1:]]
            except ValueError:
                return (_err(cmd, "token ids must be integers", EXIT_USAGE),
                        False, EXIT_USAGE)
            result = session.send(token_ids=ids)
        else:
            result = session.send(text=" ".join(args))
        if isinstance(result, dict) and "error" in result:
            code = classify_error(result["error"])
            return _err(cmd, result["error"], code), False, code
        return _ok(cmd, result), False, EXIT_OK

    if cmd == "recv":
        count, timeout = 1, 1.0
        if len(args) > 2:
            msg = "usage: recv [count] [timeout]"
            return _err(cmd, msg, EXIT_USAGE), False, EXIT_USAGE
        try:
            if len(args) >= 1:
                count = int(args[0])
            if len(args) == 2:
                timeout = float(args[1])
        except ValueError:
            msg = "recv: count and timeout must be numbers"
            return _err(cmd, msg, EXIT_USAGE), False, EXIT_USAGE
        result = session.receive(count=count, timeout=timeout)
        if isinstance(result, dict) and "error" in result:
            code = classify_error(result["error"])
            return _err(cmd, result["error"], code), False, code
        if not result:
            # A wait that came up empty is a timeout for scripting purposes.
            msg = f"no frame arrived within {timeout}s"
            return _err(cmd, msg, EXIT_TIMEOUT), False, EXIT_TIMEOUT
        return _ok(cmd, {"messages": result}), False, EXIT_OK

    if cmd == "status":
        st = session.status()
        # where this session's registry came from (bundled / env / local /
        # explicit) — an operator must always be able to tell which pin table
        # a node is running against (item 2.1 refresh path).
        st["registry"]["source"] = registry_source(session.registry_path)
        return _ok(cmd, st), False, EXIT_OK

    msg = (f"unknown command: {cmd!r} "
           f"(commands: join, send, send --tokens, recv, status, exit)")
    return _err(cmd, msg, EXIT_USAGE), False, EXIT_USAGE


def _run_lines(session, lines) -> int:
    """Shared engine for repl and run: execute lines, print JSONL, track exit.

    Prints exactly one JSON object per command to stdout and tracks the
    FIRST non-zero exit code.
    """
    code = EXIT_OK
    for line in lines:
        envelope, stop, c = _execute(session, line)
        if envelope is not None:
            print(json.dumps(envelope), flush=True)
        if stop:
            break
        if c != EXIT_OK and code == EXIT_OK:
            code = c
    return code


def cmd_repl(session, stdin=None) -> int:
    """Stdin command loop over ONE TransportSession (ROADMAP A4)."""
    return _run_lines(session, sys.stdin if stdin is None else stdin)


def cmd_run(session, commands) -> int:
    """Run the given command lines (argv), then exit.

    Same dispatch, same output contract, same exit-code semantics as
    cmd_repl.
    """
    return _run_lines(session, commands)


if __name__ == "__main__":
    raise SystemExit(main())
