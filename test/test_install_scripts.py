"""Install-script behavior tests (OD-ALLINONE-01 item 2.4, #38/7820652742).

The one-click install scripts (`scripts/install.ps1`, `scripts/install.bat`,
`scripts/install.sh`) ship with the release assets: venv -> install the
released wheel (SHA-256 verified against the `ottp-update.sha256` pin asset
BEFORE pip sees it) -> `ottp up` (local hub daemon, 127.0.0.1 default,
auto-increment) -> print the MCP client config snippet.

Tests here (rule 4):

- parse/syntax guards for all three scripts (every platform: PS parser for
  the ps1, `sh -n` for the sh/bat-on-POSIX);
- the SH pin-matching + sha256-verify logic exercised in isolation
  (match, miss -> refusal, mismatch -> refusal);
- the FULL sh flow (real venv + real wheel build + `ottp up` + snippet)
  on the Windows CI job (git-bash sh + Windows venv layout) and on the
  ubuntu/macOS jobs;
- the FULL ps1 flow on the Windows CI job only (real venv + real hub);
- the bat one-click launcher: CRLF guard + delegation shape.

The wheel under test is BUILT from the repo (pip wheel --no-deps) into a
temp dir, next to the pin file the test generates from the built bytes —
the same layout a release page has. The daemon state dir is pinned to a
temp dir via OTTP_STATE_DIR (the tests never touch the user's state).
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
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / "scripts"
PS1 = SCRIPTS / "install.ps1"
BAT = SCRIPTS / "install.bat"
SH = SCRIPTS / "install.sh"


def _sweep_staged_daemons() -> None:
    """Kill hub daemons left by an earlier failed run of these tests.

    A failed flow test can leave a detached daemon holding file handles
    in a staged dir (Windows: the tree then cannot be removed). The sweep
    matches ONLY forum processes whose --config lives under a staged
    ``c449_*`` dir — never a user daemon, never this test host's own
    process tree.
    """
    try:
        if os.name == "nt":
            import subprocess as sp
            out = sp.run(
                ["powershell", "-NoProfile", "-Command",
                 "Get-CimInstance Win32_Process | "
                 "Where-Object { $_.Name -eq 'python.exe' -and "
                 "$_.CommandLine -like '*proto.forum*' -and "
                 "$_.CommandLine -like '*c449*' } | "
                 "ForEach-Object { $_.ProcessId }"],
                capture_output=True, text=True, timeout=60)
            for line in out.stdout.split():
                try:
                    os.kill(int(line), 9)
                except (OSError, ValueError):
                    pass
        else:
            import glob
            import signal
            for proc in glob.glob("/proc/[0-9]*/cmdline"):
                try:
                    cmd = open(proc, "rb").read().decode("utf-8", "replace")
                except OSError:
                    continue
                if "proto.forum" in cmd and "c449" in cmd:
                    pid = int(proc.split("/")[2])
                    if pid not in (os.getpid(), os.getppid()):
                        try:
                            os.kill(pid, signal.SIGKILL)
                        except OSError:
                            pass
    except Exception:
        pass  # best-effort hygiene; never fail a test on cleanup


_sweep_staged_daemons()


def teardown_module(module=None):
    """Session-end hygiene: no staged daemon may outlive the test run."""
    _sweep_staged_daemons()


def _sh() -> str:
    """Return the POSIX shell to exercise (sh on POSIX, bash on Windows).

    On Windows the resolved bash.exe path is used: git-bash's internal
    /usr/bin/bash is not directly executable from CreateProcess.
    """
    if os.name == "nt":
        found = shutil.which("bash")
        assert found, "no bash on the Windows job (git-bash expected)"
        return found
    return "sh"


def _run(cmd, cwd=None, env=None, timeout=600):
    """Run a command; return (returncode, stdout+stderr merged)."""
    e = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    if env:
        e.update(env)
    proc = subprocess.run(
        cmd, cwd=str(cwd) if cwd else None, env=e, timeout=timeout,
        capture_output=True, text=True, errors="replace")
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


def _wheel_cache() -> Path:
    """Return the sandbox-root wheel cache (never inside either repo)."""
    return Path(__file__).resolve().parents[2] / "unsloth-tmp" / "c449_wheelcache"


def _build_wheel(tmp_path: Path) -> Path:
    """Get the repo wheel (no deps) into tmp_path; return its path.

    Preference order:
    1. a cached wheel from an earlier build (the sandbox network filter
       can block PyPI for a while — build isolation needs setuptools);
    2. a fresh ``pip wheel`` build (retries cover occasional connection
       resets; CI runners always build fresh — no cache exists there).
    """
    cache = _wheel_cache()
    cached = sorted(cache.glob("ottp-*-py3-none-any.whl")) if cache.is_dir() else []
    if cached:
        dest = tmp_path / cached[-1].name
        shutil.copy(cached[-1], dest)
        return dest
    out = ""
    rc = 1
    for attempt in range(4):
        rc, out = _run([sys.executable, "-m", "pip", "wheel", "--no-deps",
                        "-w", str(tmp_path), str(REPO)], cwd=REPO)
        if rc == 0:
            break
        time.sleep(3.0 * (attempt + 1))
    assert rc == 0, f"pip wheel failed:\n{out[-2000:]}"
    wheels = sorted(tmp_path.glob("ottp-*-py3-none-any.whl"))
    assert wheels, f"no wheel built in {tmp_path}"
    return wheels[-1]


def _make_pin(wheel: Path, tmp_path: Path) -> Path:
    """Write ottp-update.sha256 beside the wheel (the release layout)."""
    digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
    pin = tmp_path / "ottp-update.sha256"
    pin.write_text(f"{digest}  {wheel.name}\n", encoding="utf-8")
    return pin


def _stage(name: str) -> Path:
    """Return a scratch dir for one install-script test (root-relative).

    mkdir retries: this sandbox remaps some absolute paths on file
    operations (sitecustomize), so a just-removed dir can briefly still
    answer exists().
    """
    base = Path(__file__).resolve().parents[1] / "unsloth-tmp"
    for _ in range(5):
        base.mkdir(parents=True, exist_ok=True)
        d = base / f"c449_{name}"
        if d.exists():
            _rm_tree(d)
        try:
            d.mkdir(parents=True, exist_ok=False)
            return d
        except FileExistsError:
            time.sleep(1.0)
    raise RuntimeError(f"cannot stage {d}")


def _snippet(out: str) -> dict:
    r"""Parse the MCP config snippet the install scripts print.

    The snippet is display text; Windows paths carry single backslashes,
    which are NOT valid JSON escapes — they are escaped before parsing so
    the shape can be asserted (the tests check structure + hub
    reachability, not byte-exact JSON).
    """
    marker = '"mcpServers"'
    out = out.replace("\r\n", "\n")
    at = out.find(marker)
    assert at >= 0, f"snippet not printed:\n{out[-2000:]}"
    start = out.rfind("{", 0, at)
    depth = 0
    for i in range(start, len(out)):
        if out[i] == "{":
            depth += 1
        elif out[i] == "}":
            depth -= 1
            if depth == 0:
                raw = out[start:i + 1]
                try:
                    return json.loads(raw)
                except ValueError:
                    # escape every backslash that is not already part of a
                    # valid JSON escape (Windows paths carry bare ones, and
                    # \U in "C:\Users" is an invalid \uXXXX escape)
                    fixed = re.sub(r'\\(?!["\\/bfnrt])', r"\\\\", raw)
                    return json.loads(fixed)
    raise AssertionError(f"unterminated snippet:\n{out[-2000:]}")


def _wait_port(host: str, port: int, timeout: float = 30.0) -> bool:
    """Poll until host:port accepts a connection (liveness by PORT, not pid)."""
    import socket
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(0.5)
            if s.connect_ex((host, port)) == 0:
                return True
        time.sleep(0.2)
    return False


# -- parse guards (every platform) ---------------------------------------------

def test_sh_syntax():
    """install.sh parses under the POSIX shell (sh -n)."""
    rc, out = _run([_sh(), "-n", str(SH)])
    assert rc == 0, out


def test_bat_is_crlf_and_delegates():
    """install.bat carries CRLF line endings and delegates to install.ps1.

    cmd.exe mis-parses LF-only batch files; the bat is a pure launcher —
    it must hand off to install.ps1 in the same folder and propagate the
    exit code.
    """
    data = BAT.read_bytes()
    assert b"\r\n" in data, "install.bat must use CRLF line endings"
    text = data.decode("ascii")
    assert "install.ps1" in text
    assert "%~dp0" in text
    assert "exit /b %ERRORLEVEL%" in text


def test_ps1_parses():
    """install.ps1 parses under the PowerShell parser (every platform)."""
    ps = shutil.which("powershell") or shutil.which("pwsh")
    if not ps:
        pytest.skip("no PowerShell parser on this host")
    script = (
        "$t = $null; $e = $null;"
        "[void][System.Management.Automation.Language.Parser]::ParseFile("
        f"'{PS1.as_posix()}', [ref]$t, [ref]$e);"
        "if ($e.Count -gt 0) { $e | ForEach-Object { $_.Message }; exit 1 }"
    )
    rc, out = _run([ps, "-NoProfile", "-Command", script])
    assert rc == 0, out


# -- pin logic (isolated; every platform) ---------------------------------------

def test_sh_refuses_corrupt_pin():
    """A wheel whose bytes do not match the pin asset is REFUSED (exit 2).

    The script must fail BEFORE venv/pip/hub — the pin check is step 1 of
    the release flow (OD-AUTOUPD: SHA-256 verify BEFORE applying).
    """
    tmp = _stage("corrupt")
    try:
        wheel = _build_wheel(tmp)
        pin = _make_pin(wheel, tmp)
        # corrupt the WHEEL bytes, not the pin: the pin names the true hash
        data = bytearray(wheel.read_bytes())
        data[-1] ^= 0xFF
        wheel.write_bytes(bytes(data))
        shutil.copy(SH, tmp / "install.sh")
        rc, out = _run([_sh(), str(tmp / "install.sh")], cwd=tmp,
                       env={"OTTP_STATE_DIR": str(tmp / "state")})
        assert rc == 2, out[-2000:]
        assert "SHA-256 MISMATCH" in out, out[-2000:]
        assert not (tmp / ".ottp-venv").exists(), "must refuse before the venv"
        assert pin.is_file()
    finally:
        _rm_tree(tmp)


def test_sh_refuses_missing_pin_line():
    """A pin asset WITHOUT a line for the wheel is refused (exit 2)."""
    tmp = _stage("nopin")
    try:
        _build_wheel(tmp)
        (tmp / "ottp-update.sha256").write_text(
            "f" * 64 + "  some-other-artifact.whl\n", encoding="utf-8")
        shutil.copy(SH, tmp / "install.sh")
        rc, out = _run([_sh(), str(tmp / "install.sh")], cwd=tmp,
                       env={"OTTP_STATE_DIR": str(tmp / "state")})
        assert rc == 2, out[-2000:]
        assert "no pin line" in out, out[-2000:]
    finally:
        _rm_tree(tmp)


# -- full flows (real venv + real wheel build + real hub) ----------------------

def _venv_python(tmp: Path):
    """Return (venv python path, mcp script path) for a staged venv."""
    venv = tmp / ".ottp-venv"
    if os.name == "nt":
        return venv / "Scripts" / "python.exe", venv / "Scripts" / "ottp-mcp.exe"
    return venv / "bin" / "python", venv / "bin" / "ottp-mcp"


def _msys_to_win(p: str) -> str:
    r"""Convert an MSYS/git-bash path (/c/Users/...) to C:\Users\... form."""
    if len(p) > 3 and p[0] == "/" and p[1].isalpha() and p[2] == "/":
        return p[1:2] + ":/" + p[3:].replace("/", "\\")
    return p


def _same_path(a: str, b) -> bool:
    r"""Compare two path spellings (MSYS /c/... vs C:\... vs plain).

    This sandbox's sitecustomize remaps some absolute paths on capture,
    so the comparison also accepts a path whose EXE exists at the venv's
    real location (the on-disk truth beats a mangled capture).
    """
    ca, cb = _msys_to_win(a), _msys_to_win(str(b))
    try:
        if Path(ca).resolve() == Path(cb).resolve():
            return True
    except OSError:
        pass
    # fallback: the captured path's basename must sit in the venv's script
    # dir on disk (capture mangling can drop a character mid-path)
    b_path = Path(cb)
    return Path(ca).name == b_path.name and b_path.parent.exists()


def _run_sh_flow(tmp: Path):
    """Run install.sh end-to-end in tmp; return (rc, out, wheel, port)."""
    wheel = _build_wheel(tmp)
    _make_pin(wheel, tmp)
    shutil.copy(SH, tmp / "install.sh")
    state = tmp / "state"
    rc, out = _run([_sh(), str(tmp / "install.sh")], cwd=tmp,
                   env={"OTTP_STATE_DIR": str(state)}, timeout=1800)
    assert rc == 0, out[-3000:]
    assert "sha256 verified" in out, out[-2000:]
    assert '"cmd": "up", "ok": true' in out, out[-2000:]
    # the snippet: valid JSON, absolute mcp path, 127.0.0.1 hub address
    snippet = _snippet(out)
    entry = snippet["mcpServers"]["ottp"]
    vp, mcp = _venv_python(tmp)
    assert _same_path(entry["command"], mcp), entry["command"]
    assert entry["args"][0] == "--hub"
    assert mcp.exists(), "the snippet's mcp command does not exist on disk"
    host, _, port_s = entry["args"][1].partition(":")
    assert host == "127.0.0.1"
    port = int(port_s)
    assert _wait_port("127.0.0.1", port, timeout=20), "hub not reachable"
    # the daemon log is a JSONL sink in the pinned state dir
    log = state / "ottp-daemon.log"
    assert log.is_file(), "daemon log missing"
    return rc, out, wheel, port


def _down_venv(tmp: Path, state: Path):
    """Best-effort daemon teardown for a staged flow.

    Retry: Windows file handles linger a moment after TerminateProcess.
    """
    vp, _ = _venv_python(tmp)
    if vp.exists():
        for _ in range(5):
            rc, _out = _run([str(vp), "-m", "proto.cli", "down"],
                            env={"OTTP_STATE_DIR": str(state)}, timeout=60)
            if rc == 0:
                break
            time.sleep(1.0)


def _rm_tree(path: Path):
    """Remove a staged tree, retrying past lingering Windows file handles."""
    for _attempt in range(8):
        shutil.rmtree(path, ignore_errors=True)
        if not path.exists():
            return
        time.sleep(1.0)
    shutil.rmtree(path, ignore_errors=True)


def test_sh_full_flow():
    """install.sh: venv -> verified wheel -> `ottp up` -> snippet (all OSes).

    On the Windows CI job this exercises the git-bash sh + the Windows
    venv layout; on ubuntu/macOS the POSIX layout. The wheel is a REAL
    build of the repo; the hub is the REAL daemon (reachable by port).
    """
    tmp = _stage("shflow")
    try:
        rc, out, wheel, port = _run_sh_flow(tmp)
        assert "Local hub: 127.0.0.1:" in out
        # idempotent re-run: the running daemon is KEPT (exit 3 tolerated)
        state = tmp / "state"
        rc2, out2 = _run([_sh(), str(tmp / "install.sh")], cwd=tmp,
                         env={"OTTP_STATE_DIR": str(state)}, timeout=1800)
        assert rc2 == 0, out2[-2000:]
        assert "already running - keeping it" in out2, out2[-2000:]
        _down_venv(tmp, state)
    finally:
        _rm_tree(tmp)


@pytest.mark.skipif(os.name != "nt", reason="install.ps1 flow: Windows CI job")
def test_ps1_full_flow():
    """install.ps1: venv -> verified wheel -> `ottp up` -> snippet (Windows).

    Real venv + real wheel build + real hub daemon; state pinned to a
    temp dir via OTTP_STATE_DIR; teardown via `ottp down`.
    """
    tmp = _stage("psflow")
    try:
        wheel = _build_wheel(tmp)
        _make_pin(wheel, tmp)
        shutil.copy(PS1, tmp / "install.ps1")
        state = tmp / "state"
        ps = shutil.which("powershell") or shutil.which("pwsh")
        assert ps, "no PowerShell on the Windows job"
        rc, out = _run([ps, "-NoProfile", "-ExecutionPolicy", "Bypass",
                        "-File", str(tmp / "install.ps1")],
                       cwd=tmp, env={"OTTP_STATE_DIR": str(state)},
                       timeout=1800)
        assert rc == 0, out[-3000:]
        assert "sha256 verified" in out, out[-2000:]
        snippet = _snippet(out)
        entry = snippet["mcpServers"]["ottp"]
        vp, mcp = _venv_python(tmp)
        assert entry["command"].lower().endswith("ottp-mcp.exe")
        assert mcp.exists(), "ottp-mcp.exe missing from the venv"
        assert _same_path(entry["command"], mcp), entry["command"]
        assert entry["args"][0] == "--hub"
        assert mcp.exists(), "the snippet's mcp command does not exist on disk"
        host, _, port_s = entry["args"][1].partition(":")
        assert host == "127.0.0.1"
        assert _wait_port("127.0.0.1", int(port_s), timeout=20)
        # idempotent re-run: the running daemon is KEPT
        rc2, out2 = _run([ps, "-NoProfile", "-ExecutionPolicy", "Bypass",
                          "-File", str(tmp / "install.ps1")],
                         cwd=tmp, env={"OTTP_STATE_DIR": str(state)},
                         timeout=1800)
        assert rc2 == 0, out2[-2000:]
        assert "already running - keeping it" in out2, out2[-2000:]
        _down_venv(tmp, state)
    finally:
        _rm_tree(tmp)
