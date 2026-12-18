#!/bin/sh
# install.sh — one-click OTTP install (OD-ALLINONE-01 item 2.4, #38/7820652742).
# POSIX twin of install.ps1. Flow (the directive, in order):
#   venv -> install the released wheel -> `ottp up` (local hub daemon,
#   127.0.0.1:8765 default, auto-increment) -> print the MCP client config
#   snippet for the user's AI client.
#
# Run from the release-page folder that holds the wheel:
#   sh install.sh
#
# Flags:
#   --wheel PATH    install THIS wheel instead of scanning this folder
#   --mcp           also install the MCP extra (network: the `mcp` extra
#                   is PyPI-only until the PyPI hold lifts, OI-5/#36 —
#                   without it the transport itself works)
#   --state-dir DIR pin the daemon state dir (tests / unusual layouts)
#   --no-up         skip `ottp up` (install + snippet only)
#   --allow-missing-pin
#                   EXPLICIT opt-in: install even when the pin asset
#                   ottp-update.sha256 is missing (default: REFUSE — F1,
#                   acceptance report #38/7847704456; mirrors the updater's
#                   auto_update_allow_missing_pins override)
#
# Exit codes: 0 ok · 1 usage/precondition · 2 verify/install failure ·
# 3 hub start failed.
#
# Guardrail 7: the hub binds 127.0.0.1 by default; the snippet points at
# 127.0.0.1:<port>; NO boot autostart is installed — boot-time autostart
# is opt-in only (documented decision; see docs/mcp-setup.md); no
# credentials anywhere. Runs with plain POSIX sh (no bashisms).
set -u

HERE=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
WHEEL=""
MCP=0
STATE_DIR=""
NO_UP=0
ALLOW_MISSING_PIN=0
while [ "$#" -gt 0 ]; do
    case "$1" in
        --wheel) WHEEL="${2:-}"; shift 2 ;;
        --mcp) MCP=1; shift ;;
        --state-dir) STATE_DIR="${2:-}"; shift 2 ;;
        --no-up) NO_UP=1; shift ;;
        --allow-missing-pin) ALLOW_MISSING_PIN=1; shift ;;
        *) echo "ottp: unknown flag: $1 (try: --wheel PATH | --mcp | --state-dir DIR | --no-up | --allow-missing-pin)" >&2; exit 1 ;;
    esac
done

step() { echo "==> $1"; }

# -- 0) locate a Python 3.10+ ------------------------------------------------
PY=""
for cand in python3 python; do
    if command -v "$cand" >/dev/null 2>&1; then
        if "$cand" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' 2>/dev/null; then
            PY="$cand"; break
        fi
    fi
done
if [ -z "$PY" ]; then
    echo "ottp: no Python 3.10+ found on PATH (tried: python3, python). Install Python 3.10+ and re-run install.sh." >&2
    exit 1
fi
step "python: $PY"

# -- 1) find the release wheel + the SHA-256 pin -----------------------------
if [ -n "$WHEEL" ]; then
    if [ ! -f "$WHEEL" ]; then
        echo "ottp: wheel not found: $WHEEL" >&2
        exit 1
    fi
    WHEEL_PATH=$(CDPATH= cd -- "$(dirname -- "$WHEEL")" && pwd)/$(basename -- "$WHEEL")
else
    WHEEL_PATH=$(find "$HERE" -maxdepth 1 -name 'ottp-*-py3-none-any.whl' -type f | sort | tail -n 1)
    if [ -z "$WHEEL_PATH" ]; then
        echo "ottp: no ottp-*-py3-none-any.whl next to install.sh. Run this script from the release-page folder (the one holding the wheel), or pass --wheel PATH." >&2
        exit 1
    fi
fi
step "wheel: $WHEEL_PATH"

PIN_PATH=""
for dir in "$HERE" "$(dirname -- "$WHEEL_PATH")"; do
    if [ -f "$dir/ottp-update.sha256" ]; then PIN_PATH="$dir/ottp-update.sha256"; break; fi
done

if [ -n "$PIN_PATH" ]; then
    LEAF=$(basename -- "$WHEEL_PATH")
    # strip CR: a pin file downloaded/edited on Windows can carry CRLF
    EXPECTED=$(tr -d '\r' < "$PIN_PATH" | grep -E "^[0-9a-fA-F]{64}[[:space:]]+\*?${LEAF}$" | head -n 1 | awk '{print $1}')
    if [ -z "$EXPECTED" ]; then
        echo "ottp: no pin line for '$LEAF' in $PIN_PATH - refusing to install an unverified artifact." >&2
        exit 2
    fi
    if command -v sha256sum >/dev/null 2>&1; then
        ACTUAL=$(sha256sum "$WHEEL_PATH" | awk '{print $1}')
    elif command -v shasum >/dev/null 2>&1; then
        ACTUAL=$(shasum -a 256 "$WHEEL_PATH" | awk '{print $1}')
    else
        ACTUAL=""
        echo "ottp: WARNING: neither sha256sum nor shasum found - cannot verify; installing WITHOUT the integrity check." >&2
    fi
    if [ -n "$ACTUAL" ] && [ "$ACTUAL" != "$EXPECTED" ]; then
        echo "ottp: SHA-256 MISMATCH for $LEAF" >&2
        echo "  expected: $EXPECTED" >&2
        echo "  actual:   $ACTUAL" >&2
        echo "Corrupt or tampered wheel - NOT installing. Re-download the release assets." >&2
        exit 2
    fi
    [ -n "$ACTUAL" ] && step "sha256 verified: $ACTUAL"
elif [ "$ALLOW_MISSING_PIN" -eq 1 ]; then
    echo "ottp: WARNING: no ottp-update.sha256 pin asset found - installing WITHOUT the integrity check (--allow-missing-pin is set; this is an explicit opt-in)." >&2
else
    echo "ottp: no ottp-update.sha256 pin asset found next to the wheel - refusing to install an unverified artifact." >&2
    echo "Re-download ALL release assets from the release page into this folder. Pass --allow-missing-pin to install without the integrity check (not recommended)." >&2
    exit 2
fi

# -- 2) virtual environment (the directive: venv -> wheel -> up -> snippet) --
VENV="$HERE/.ottp-venv"
# venv layout: bin/python on POSIX, Scripts/python.exe on Windows (a POSIX
# shell running ON Windows — git-bash/MSYS — gets the Windows layout).
if [ -x "$VENV/bin/python" ]; then
    VP="$VENV/bin/python"
    MCP_CMD="$VENV/bin/ottp-mcp"
elif [ -x "$VENV/Scripts/python.exe" ]; then
    VP="$VENV/Scripts/python.exe"
    MCP_CMD="$VENV/Scripts/ottp-mcp.exe"
else
    step "creating venv: $VENV"
    "$PY" -m venv "$VENV" || { echo "ottp: venv creation failed" >&2; exit 2; }
    if [ -x "$VENV/bin/python" ]; then
        VP="$VENV/bin/python"
        MCP_CMD="$VENV/bin/ottp-mcp"
    else
        VP="$VENV/Scripts/python.exe"
        MCP_CMD="$VENV/Scripts/ottp-mcp.exe"
    fi
fi

# -- 3) install the verified wheel ------------------------------------------
step "installing the wheel (pip)"
"$VP" -m pip install --disable-pip-version-check --no-input "$WHEEL_PATH" || { echo "ottp: wheel install failed" >&2; exit 2; }
if [ "$MCP" -eq 1 ]; then
    step "installing the MCP extra (network)"
    "$VP" -m pip install --disable-pip-version-check --no-input 'ottp[mcp]' || {
        echo "ottp: 'ottp[mcp]' install failed - the MCP extra is PyPI-only until the PyPI hold lifts (OI-5/#36). Without it the transport still works; only the MCP client layer is missing." >&2
        exit 2
    }
fi

# -- 4) bring the local hub daemon up ---------------------------------------
if [ -n "$STATE_DIR" ]; then OTTP_STATE_DIR="$STATE_DIR"; export OTTP_STATE_DIR; fi
if [ "$NO_UP" -eq 0 ]; then
    step "starting the local hub daemon (ottp up)"
    "$VP" -m proto.cli up
    UP_RC=$?
    if [ "$UP_RC" -eq 3 ]; then
        # exit 3 = a daemon is already running (lock live) — idempotent
        # re-run: keep it, the snippet below reports its real port.
        step "a hub daemon is already running - keeping it"
    elif [ "$UP_RC" -ne 0 ]; then
        echo "ottp: 'ottp up' failed. Check the daemon log in the state dir, then re-run install.sh." >&2
        exit 3
    fi
fi

# -- 5) report the hub address + print the MCP config snippet ----------------
PORT=8765
ST=$("$VP" -m proto.cli status 2>/dev/null)
if [ -n "$ST" ]; then
    P=$(printf '%s' "$ST" | grep -o '"port"[[:space:]]*:[[:space:]]*[0-9]*' | head -n 1 | grep -o '[0-9]*$')
    [ -n "$P" ] && PORT="$P"
fi

echo ""
echo "OTTP installed. Local hub: 127.0.0.1:$PORT"
echo ""
echo "Add this to your AI client's MCP config (Claude Desktop, Unsloth Desktop, ...):"
echo ""
echo "{"
echo '  "mcpServers": {'
echo '    "ottp": {'
echo "      \"command\": \"$MCP_CMD\","
echo "      \"args\": [ \"--hub\", \"127.0.0.1:$PORT\" ]"
echo '    }'
echo '  }'
echo "}"
echo ""
echo "Notes: the server auto-starts the hub when it is not already up"
echo "(zero-action first run); the registry baseline ships inside the"
echo "package (no --registry needed). Boot-time autostart is NOT installed"
echo "(opt-in only). Full guide: docs/mcp-setup.md in the repository."
exit 0
