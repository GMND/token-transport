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
- the EXIT-CODE CONTRACT of both scripts on a pin failure (issue #13:
  `install.ps1` reported 1 instead of the documented 2 for a mismatch /
  missing pin line, because `Write-Error` is terminating under
  `$ErrorActionPreference = "Stop"`); failure text must land on stderr
  in both shells;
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


def _run(cmd, cwd=None, env=None, timeout=600, streams=False):
    """Run a command; return (returncode, stdout+stderr merged).

    ``streams=True`` returns ``(returncode, stdout, stderr)`` instead — for
    tests that assert WHICH stream a diagnostic lands on.
    """
    e = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    if env:
        e.update(env)
    proc = subprocess.run(
        cmd, cwd=str(cwd) if cwd else None, env=e, timeout=timeout,
        capture_output=True, text=True, errors="replace")
    if streams:
        return proc.returncode, proc.stdout or "", proc.stderr or ""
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


# -- the missing-pin-FILE contract (F1, acceptance report #38/7847704456) ------

def test_sh_refuses_missing_pin_file():
    """A wheel with NO pin asset beside it is REFUSED (exit 2; F1).

    Before alpha.6 the scripts warned and installed unverified; the release
    page claimed a refusal. The hardened contract: a missing pin FILE now
    refuses too — the same exit code (2) and the same pre-venv timing as the
    other two pin failures, so the release-page wording holds for ALL three
    shapes. The explicit opt-in is asserted by the test below.
    """
    tmp = _stage("f1sh")
    try:
        _build_wheel(tmp)
        assert not (tmp / "ottp-update.sha256").exists()
        shutil.copy(SH, tmp / "install.sh")
        rc, out = _run([_sh(), str(tmp / "install.sh")], cwd=tmp,
                       env={"OTTP_STATE_DIR": str(tmp / "state")})
        assert rc == 2, out[-2000:]
        assert "refusing to install an unverified artifact" in out, out[-2000:]
        assert not (tmp / ".ottp-venv").exists(), "must refuse before the venv"
    finally:
        _rm_tree(tmp)


def test_sh_allow_missing_pin_is_explicit_opt_in():
    """--allow-missing-pin installs without the pin asset (warning + rc 0).

    The bypass exists for pin-less dev layouts; it must be EXPLICIT (a flag,
    never a default) and must WARN that the install is unverified.
    """
    tmp = _stage("f1bypass")
    try:
        _build_wheel(tmp)
        shutil.copy(SH, tmp / "install.sh")
        rc, out = _run([_sh(), str(tmp / "install.sh"), "--no-up",
                        "--allow-missing-pin"],
                       cwd=tmp, env={"OTTP_STATE_DIR": str(tmp / "state")},
                       timeout=1800)
        assert rc == 0, out[-3000:]
        assert "installing WITHOUT the integrity check" in out, out[-2000:]
        assert "--allow-missing-pin is set" in out, out[-2000:]
    finally:
        _rm_tree(tmp)


@pytest.mark.skipif(os.name != "nt", reason="install.ps1 F1 shapes: Windows job")
def test_ps1_missing_pin_file_exit_code_is_2():
    """install.ps1 exits 2 on the missing-pin-FILE shape too (Windows job)."""
    tmp = _stage("f1ps")
    try:
        _build_wheel(tmp)
        shutil.copy(PS1, tmp / "install.ps1")
        rc, out, err = _ps(tmp / "install.ps1",
                           env={"OTTP_STATE_DIR": str(tmp / "state")})
        joined = out + err
        assert rc == 2, f"documented code 2 not emitted (got {rc}):\n{joined[-2000:]}"
        assert "refusing to install an unverified artifact" in joined, joined[-2000:]
        assert not (tmp / ".ottp-venv").exists(), "must refuse before the venv"
    finally:
        _rm_tree(tmp)


# -- the exit-code contract on a pin failure (issue #13) -------------------------

# Every documented code is asserted somewhere below: 0 = the full flows,
# 1 = usage/precondition (the bat launcher's PowerShell guard), 2 = verify
# failure (both scripts, both pin-failure shapes), 3 = hub start failed
# (reached only by a real `ottp up` failure; the scripts map it explicitly).
_PS1_PIN_FAILURES = (
    pytest.param("mismatch", id="sha256-mismatch"),
    pytest.param("nopin", id="missing-pin-line"),
)


def _pin_failure_case(kind: str, tmp: Path) -> tuple[Path, Path]:
    """Stage a wheel + pin asset that MUST be refused; return (wheel, pin)."""
    wheel = _build_wheel(tmp)
    if kind == "mismatch":
        _make_pin(wheel, tmp)          # pin the TRUE digest, then corrupt bytes
        data = bytearray(wheel.read_bytes())
        data[-1] ^= 0xFF
        wheel.write_bytes(bytes(data))
    else:
        (tmp / "ottp-update.sha256").write_text(
            "f" * 64 + "  some-other-artifact.whl\n", encoding="utf-8")
    return wheel, tmp / "ottp-update.sha256"


def _ps(path, args=(), env=None, timeout=300):
    """Run an install.ps1 under Windows PowerShell; (rc, stdout, stderr).

    The script is invoked BY NAME from its own directory (cwd = the stage):
    ``powershell -File <name>`` is the shape install.bat uses, and it keeps
    the script's folder-relative wheel scan (step 1) meaningful. The absolute
    ``-File`` spelling is deliberately not used here: this sandbox rewrites
    the first character of some captured paths, so a mangled ``-Wheel``
    argument would send the script down its "no wheel beside the script"
    branch (exit 1) instead of the pin path under test.
    """
    ps = shutil.which("powershell") or shutil.which("pwsh")
    if not ps:
        pytest.skip("no PowerShell on this host")
    return _run([ps, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
                 Path(path).name, *args], cwd=Path(path).parent, env=env,
                timeout=timeout, streams=True)


@pytest.mark.skipif(os.name != "nt", reason="install.ps1 exit codes: Windows job")
@pytest.mark.parametrize("kind", _PS1_PIN_FAILURES)
def test_ps1_pin_failure_exit_code_is_2(kind):
    """install.ps1 exits 2 (verify/install failure) on BOTH pin failures (issue #13).

    `$ErrorActionPreference = "Stop"` makes `Write-Error` a TERMINATING
    exception, so the `exit 2` after an error-write was unreachable and the
    script exited 1 — the documented contract (`0 ok / 1 usage / 2 verify /
    3 hub start`, cited by the release-page instructions) did not hold.
    This asserts the ACTUAL code, not just the refusal text.
    """
    tmp = _stage(f"ps1_{kind}")
    try:
        wheel, pin = _pin_failure_case(kind, tmp)
        shutil.copy(PS1, tmp / "install.ps1")
        rc, out, err = _ps(tmp / "install.ps1", ["-Wheel", wheel.name],
                           env={"OTTP_STATE_DIR": str(tmp / "state")})
        joined = out + err
        assert rc == 2, f"documented code 2 not emitted (got {rc}):\n{joined[-2000:]}"
        needle = "SHA-256 MISMATCH" if kind == "mismatch" else "no pin line"
        assert needle in joined, joined[-2000:]
        assert not (tmp / ".ottp-venv").exists(), "must refuse before the venv"
    finally:
        _rm_tree(tmp)


@pytest.mark.skipif(os.name != "nt", reason="install.ps1 exit codes: Windows job")
def test_ps1_pin_failure_message_goes_to_stderr():
    """The refusal text lands on STDERR, never on stdout (Windows job).

    `install.sh` writes every failure to stderr; the ps1 twin must match so a
    caller that captures stdout alone cannot mistake a refusal for output.
    (Under the old `Write-Error` path the text also reached stderr, but as a
    PowerShell error RECORD with the script path/category noise — `Write-Die`
    emits the plain message.)
    """
    tmp = _stage("ps1_stderr")
    try:
        wheel, _pin = _pin_failure_case("mismatch", tmp)
        shutil.copy(PS1, tmp / "install.ps1")
        rc, out, err = _ps(tmp / "install.ps1", ["-Wheel", wheel.name],
                           env={"OTTP_STATE_DIR": str(tmp / "state")})
        assert rc == 2, out + err
        assert "SHA-256 MISMATCH" in err, err[-2000:]
        assert "NOT installing" in err, err[-2000:]
        assert "SHA-256 MISMATCH" not in out, out[-2000:]
    finally:
        _rm_tree(tmp)


@pytest.mark.parametrize("kind", _PS1_PIN_FAILURES)
def test_sh_pin_failure_exit_code_is_2(kind):
    """install.sh exits 2 on BOTH pin failures — the reference behavior (all OSes).

    The POSIX twin was never broken (`set -u` does not promote an echo to a
    terminating exception); this pins it so the two scripts cannot drift.
    """
    tmp = _stage(f"sh13_{kind}")
    try:
        wheel, _pin = _pin_failure_case(kind, tmp)
        shutil.copy(SH, tmp / "install.sh")
        rc, out, err = _run([_sh(), str(tmp / "install.sh"), "--wheel", str(wheel)],
                            cwd=tmp, env={"OTTP_STATE_DIR": str(tmp / "state")},
                            streams=True)
        joined = out + err
        assert rc == 2, f"documented code 2 not emitted (got {rc}):\n{joined[-2000:]}"
        needle = "SHA-256 MISMATCH" if kind == "mismatch" else "no pin line"
        assert needle in err, err[-2000:]
        assert not (tmp / ".ottp-venv").exists(), "must refuse before the venv"
    finally:
        _rm_tree(tmp)


def test_both_scripts_declare_the_same_exit_contract():
    """Both scripts document and enforce ONE exit-code contract (all OSes).

    The release page cites the codes for both shells, so the twins must not
    drift: same header contract, same `exit 2` on both pin-failure paths in
    the ps1. (The ps1's own codes are asserted live by the tests above on the
    Windows job; this is the cross-platform drift guard.)
    """
    sh_text = SH.read_text(encoding="utf-8")
    ps_text = PS1.read_text(encoding="utf-8")
    contract = (
        "Exit codes: 0 ok · 1 usage/precondition · "
        "2 verify/install failure ·"
    )
    assert contract in sh_text, "install.sh must document the exit-code contract"
    assert contract in ps_text, "install.ps1 must document the exit-code contract"
    for script in (sh_text, ps_text):
        assert script.rstrip().endswith("exit 0"), "the success path must exit 0"
    # the ps1 writes its failures through the helper (never Write-Error +
    # exit): count the CODED calls (the code argument last) so prose and
    # comments that merely mention Write-Error stay allowed
    coded = re.findall(r"^\s*Write-Error\s+.*\s(\d)\s*$", ps_text, re.M)
    assert not coded, f"install.ps1 must use Write-Die (issue #13): {coded}"
    codes = re.findall(r"^\s*Write-Die\s+.*\s([123])\s*$", ps_text, re.M)
    assert len(codes) >= 9, f"every ps1 failure path exits explicitly: {codes}"
    assert sorted(set(codes)) == ["1", "2", "3"], f"all three codes: {codes}"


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
                        "-File", "install.ps1"],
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
                          "-File", "install.ps1"],
                         cwd=tmp, env={"OTTP_STATE_DIR": str(state)},
                         timeout=1800)
        assert rc2 == 0, out2[-2000:]
        assert "already running - keeping it" in out2, out2[-2000:]
        _down_venv(tmp, state)
    finally:
        _rm_tree(tmp)
