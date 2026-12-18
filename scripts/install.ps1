<#
install.ps1 — one-click OTTP install (OD-ALLINONE-01 item 2.4, #38/7820652742).

Flow (the directive, in order): venv -> install the released wheel ->
`ottp up` (local hub daemon, 127.0.0.1:8765 default, auto-increment on
port conflict) -> print the MCP client config snippet for the user's AI
client.

Run from the release-page folder that holds the wheel:

    powershell -ExecutionPolicy Bypass -File install.ps1

Flags:
  -Wheel <path>   install THIS wheel instead of scanning the script folder
  -Mcp            also install the MCP extra (requires network: the
                  `mcp` extra is PyPI-only until the PyPI hold lifts,
                  OI-5/#36 — without it the transport itself works)
  -StateDir <dir> pin the daemon state dir (tests / unusual layouts;
                  default = the product's per-user state dir)
  -NoUp           skip `ottp up` (install + snippet only)

Exit codes: 0 ok · 1 usage/precondition · 2 verify/install failure ·
3 hub start failed.

Guardrail 7: the hub binds 127.0.0.1 by default; the printed snippet
points at 127.0.0.1:<port>; NO boot autostart is installed (boot-time
autostart is opt-in only — documented decision); no credentials anywhere.
#>
[CmdletBinding()]
param(
    [string]$Wheel = "",
    [switch]$Mcp,
    [string]$StateDir = "",
    [switch]$NoUp
)

$ErrorActionPreference = "Stop"

function Write-Step([string]$Message) {
    Write-Host "==> $Message"
}

# -- 0) locate a Python 3.10+ ------------------------------------------------
$py = ""
$cmd = Get-Command python -ErrorAction SilentlyContinue
if ($cmd) {
    $ver = & python -c "import sys; print('%d%d' % sys.version_info[:2])" 2>$null
    if ($LASTEXITCODE -eq 0 -and [int]$ver -ge 310) { $py = "python" }
}
if (-not $py) {
    $cmd = Get-Command py -ErrorAction SilentlyContinue
    if ($cmd) {
        $ver = & py -3 -c "import sys; print('%d%d' % sys.version_info[:2])" 2>$null
        if ($LASTEXITCODE -eq 0 -and [int]$ver -ge 310) { $py = "py -3" }
    }
}
if (-not $py) {
    Write-Error "ottp: no Python 3.10+ found on PATH. Install Python 3.10+ (https://www.python.org/downloads/) and re-run install.ps1."
    exit 1
}
Write-Step "python: $py"

# -- 1) find the release wheel + the SHA-256 pin -----------------------------
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$wheelPath = ""
if ($Wheel) {
    if (-not (Test-Path -LiteralPath $Wheel)) {
        Write-Error "ottp: wheel not found: $Wheel"
        exit 1
    }
    $wheelPath = (Resolve-Path -LiteralPath $Wheel).Path
} else {
    $found = Get-ChildItem -LiteralPath $here -Filter "ottp-*-py3-none-any.whl" -File -ErrorAction SilentlyContinue |
        Sort-Object Name -Descending
    if (-not $found) {
        Write-Error "ottp: no ottp-*-py3-none-any.whl next to install.ps1. Run this script from the release-page folder (the one holding the wheel), or pass -Wheel <path>."
        exit 1
    }
    $wheelPath = $found[0].FullName
}
Write-Step "wheel: $wheelPath"

$pinPath = ""
foreach ($dir in @($here, (Split-Path -Parent $wheelPath))) {
    $cand = Join-Path $dir "ottp-update.sha256"
    if (Test-Path -LiteralPath $cand) { $pinPath = $cand; break }
}

if ($pinPath) {
    $leaf = Split-Path -Leaf $wheelPath
    $expected = ""
    foreach ($line in Get-Content -LiteralPath $pinPath) {
        # Trim strips CR too: a pin file from a Windows editor can carry CRLF
        $parts = ($line.Trim()) -split "\s+"
        if ($parts.Count -lt 2) { continue }
        if (($parts[1] -replace "^\*", "") -eq $leaf) { $expected = $parts[0]; break }
    }
    if (-not $expected) {
        Write-Error "ottp: no pin line for '$leaf' in $pinPath - refusing to install an unverified artifact."
        exit 2
    }
    # SHA-256 of the wheel: Get-FileHash when the platform offers it
    # (PowerShell 4+), else the .NET SHA256 class (PS 2.0+ — the CI
    # Windows job's PowerShell predates Get-FileHash).
    $actual = ""
    if (Get-Command Get-FileHash -ErrorAction SilentlyContinue) {
        $actual = (Get-FileHash -LiteralPath $wheelPath -Algorithm SHA256).Hash.ToLowerInvariant()
    } else {
        $sha = [System.Security.Cryptography.SHA256]::Create()
        try {
            $stream = [System.IO.File]::OpenRead($wheelPath)
            try {
                $actual = ([System.BitConverter]::ToString($sha.ComputeHash($stream)) -replace "-", "").ToLowerInvariant()
            } finally {
                $stream.Close()
            }
        } finally {
            $sha.Dispose()
        }
    }
    if ($actual -ne $expected.ToLowerInvariant()) {
        Write-Error "ottp: SHA-256 MISMATCH for $leaf`n  expected: $expected`n  actual:   $actual`nCorrupt or tampered wheel - NOT installing. Re-download the release assets."
        exit 2
    }
    Write-Step "sha256 verified: $actual"
} else {
    Write-Warning "ottp: no ottp-update.sha256 pin asset found - installing WITHOUT the integrity check. Release installs must keep the pin asset beside the wheel."
}

# -- 2) virtual environment (the directive: venv -> wheel -> up -> snippet) --
$scriptDir = $here
$venv = Join-Path $scriptDir ".ottp-venv"
if (-not (Test-Path -LiteralPath (Join-Path $venv "Scripts\python.exe"))) {
    Write-Step "creating venv: $venv"
    & $py -m venv $venv
    if ($LASTEXITCODE -ne 0) {
        Write-Error "ottp: venv creation failed (exit $LASTEXITCODE)"
        exit 2
    }
} else {
    Write-Step "venv exists: $venv"
}
$vp = Join-Path $venv "Scripts\python.exe"  # Windows venv layout

# -- 3) install the verified wheel ------------------------------------------
Write-Step "installing the wheel (pip)"
& $vp -m pip install --disable-pip-version-check --no-input $wheelPath
if ($LASTEXITCODE -ne 0) {
    Write-Error "ottp: wheel install failed (exit $LASTEXITCODE)"
    exit 2
}
if ($Mcp) {
    Write-Step "installing the MCP extra (network)"
    & $vp -m pip install --disable-pip-version-check --no-input "ottp[mcp]"
    if ($LASTEXITCODE -ne 0) {
        Write-Error "ottp: 'ottp[mcp]' install failed (exit $LASTEXITCODE) - the MCP extra is PyPI-only until the PyPI hold lifts (OI-5/#36). Without it the transport still works; only the MCP client layer is missing."
        exit 2
    }
}

# -- 4) bring the local hub daemon up ---------------------------------------
if ($StateDir) { $env:OTTP_STATE_DIR = $StateDir }
if (-not $NoUp) {
    Write-Step "starting the local hub daemon (ottp up)"
    & $vp -m proto.cli up
    if ($LASTEXITCODE -eq 3) {
        # exit 3 = a daemon is already running (lock live) — idempotent
        # re-run: keep it, the snippet below reports its real port.
        Write-Step "a hub daemon is already running - keeping it"
    } elseif ($LASTEXITCODE -ne 0) {
        Write-Error "ottp: 'ottp up' failed (exit $LASTEXITCODE). Check the daemon log in the state dir, then re-run install.ps1."
        exit 3
    }
}

# -- 5) report the hub address + print the MCP config snippet ----------------
$port = 8765
try {
    $st = & $vp -m proto.cli status | ConvertFrom-Json
    if ($st.result.running -and $st.result.port) { $port = [int]$st.result.port }
} catch { }

$mcpCmd = Join-Path $venv "Scripts\ottp-mcp.exe"
Write-Host ""
Write-Host "OTTP installed. Local hub: 127.0.0.1:$port"
Write-Host ""
Write-Host "Add this to your AI client's MCP config (Claude Desktop, Unsloth Desktop, ...):"
Write-Host ""
Write-Host "{"
Write-Host '  "mcpServers": {'
Write-Host '    "ottp": {'
Write-Host "      ""command"": ""$mcpCmd"","
Write-Host "      ""args"": [ ""--hub"", ""127.0.0.1:$port"" ]"
Write-Host '    }'
Write-Host '  }'
Write-Host "}"
Write-Host ""
Write-Host "Notes: the server auto-starts the hub when it is not already up"
Write-Host "(zero-action first run); the registry baseline ships inside the"
Write-Host "package (no --registry needed). Boot-time autostart is NOT installed"
Write-Host "(opt-in only). Full guide: docs/mcp-setup.md in the repository."
exit 0
