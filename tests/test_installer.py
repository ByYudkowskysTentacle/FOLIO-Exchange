"""The Windows installer (installer/install.ps1), read as text: there is no PowerShell test harness, so these check
the few lines whose regressions would matter most. A few run single functions in Windows PowerShell, where it's
there, and never the installer itself."""
from __future__ import annotations

import base64
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

INSTALLER = Path(__file__).parents[1] / "installer"


def _ps1() -> str:
    return (INSTALLER / "install.ps1").read_text(encoding="utf-8")


def test_winget_installs_python_from_its_own_source_and_unattended_with_yes():
    """Regression: without --source winget, a PC that had never used winget first asked to accept the Microsoft
    Store source's terms, and -Yes had nothing to answer that (or a package's agreement) with."""
    ps1 = _ps1()
    args = re.search(r"\$wingetArgs = @\(([^)]*)\)", ps1).group(1)
    assert "'--source', 'winget'" in args and "'--scope', 'user'" in args
    assert "accept" not in args                                    # a person at the console sees any agreement
    unattended = ps1[ps1.index("if ($Yes) {", ps1.index("$wingetArgs = @(")):]
    unattended = unattended[:unattended.index("}")]
    assert "'--accept-source-agreements', '--accept-package-agreements'" in unattended


def _install_step(ps1: str) -> str:
    return ps1[ps1.index("# ------------------------------------------------------------ 3. program"):
               ps1.index("# ------------------------------------------------------------ 4.")]


def test_the_desktop_app_is_installed_with_the_same_copy_and_constraints():
    """The installer used to leave out the desktop extra, so no library install had the app, its update notice
    or Install X.Y.Z…, which in-place updates (selfupdate.py) were built for."""
    step = _install_step(_ps1())
    core = "$pinned + @('--upgrade', ('folio-exchange @ ' + (ConvertTo-FileUrl $archive))))"
    app = "$pinned + @('--upgrade', ('folio-exchange[desktop] @ ' + (ConvertTo-FileUrl $archive))))"
    assert core in step and app in step
    assert step.index(core) < step.index(app)
    # the program without the app first, which must work; the app after, whose failure only warns
    between = step[step.index(core):step.index(app)]
    assert "Stop-Install" in between
    after = step[step.index(app):]
    assert "Stop-Install" not in after[:after.index("} finally {")]


def test_the_app_is_used_only_when_qt_loads_in_the_program_folder():
    """Qt needs a Python it was built for (64-bit, python.org's): Anaconda's Python installs it but can't load it,
    and a 32-bit Python gets no Qt at all. Then the installer falls back to the page and says what to do."""
    ps1 = _ps1()
    step = _install_step(ps1)
    assert "Invoke-Captured $venvPython @('-I', '-X', 'utf8', '-c', 'import PySide6.QtWidgets,PySide6.QtNetwork')" in step
    assert "$hasApp = ($qt.ExitCode -eq 0) -and (Test-Path -LiteralPath $appExe -PathType Leaf)" in step
    assert "no matching distributions available for your environment" in step   # how pip says it under constraints
    assert "64-bit Python from python.org" in step and "$script:ToDo.Add('Add the desktop app" in step
    shortcut = ps1[ps1.index("# ------------------------------------------------------------ 4."):]
    assert "if ($hasApp) { $launcherArgs += '--app' }" in shortcut
    assert r"'^Made (.+\.(cmd|lnk))\s*$'" in shortcut


def test_an_open_app_counts_as_folio_exchange_running():
    ps1 = _ps1()
    running = ps1[ps1.index("function Get-RunningCopies"):]
    running = running[:running.index("\n}")]
    assert "'folio-exchange-app'" in running


def _run_functions(body: str, *names_from: str) -> subprocess.CompletedProcess:
    """Windows PowerShell running the installer's functions from ``names_from[0]`` up to ``names_from[1]``, then
    ``body``. Only those functions run, never the installer."""
    powershell = shutil.which("powershell.exe") if os.name == "nt" else None
    if not powershell:
        pytest.skip("needs Windows PowerShell")
    ps1 = _ps1()
    functions = ps1[ps1.index(f"function {names_from[0]}"):ps1.index(f"function {names_from[1]}")]
    script = base64.b64encode(f"{functions}\n{body}\n".encode("utf-16-le")).decode()
    return subprocess.run([powershell, "-NoProfile", "-NonInteractive", "-EncodedCommand", script],
                          capture_output=True, text=True, timeout=120)


def test_a_copy_running_from_a_folder_under_a_junction_is_found(tmp_path):
    """Regression: the folder was compared as text with the path a process was started by, so when the program
    folder is under a junction (a profile moved to another drive), a copy started by the other path (the real
    one, or the junction's) looked as if nothing ran from the folder."""
    if os.name != "nt":
        pytest.skip("the installer is for Windows")
    import _winapi

    real = tmp_path / "real"
    real.mkdir()
    made = subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(real / "program")],
                          capture_output=True, text=True, timeout=120)
    assert made.returncode == 0, made.stderr
    try:
        _winapi.CreateJunction(str(real), str(tmp_path / "linked"))
    except OSError as exc:
        pytest.skip(f"a junction can't be made here ({exc})")
    program = tmp_path / "linked" / "program"
    children = [subprocess.Popen([str(folder / "Scripts" / "python.exe"), "-c", "import time; time.sleep(120)"],
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                for folder in (program, real / "program")]
    try:
        time.sleep(1)
        for asked in (program, real / "program"):
            quoted = str(asked).replace("'", "''")
            out = _run_functions(f"Get-RealPath '{quoted}'\n"
                                 f"@(Get-RunningCopies '{quoted}') | ForEach-Object {{ $_.Id }}",
                                 "Get-RealPath", "Get-TaskAction")
            assert out.returncode == 0, out.stderr
            lines = [ln.strip() for ln in out.stdout.splitlines() if ln.strip()]
            assert os.path.normcase(lines[0]) == os.path.normcase(str(real / "program"))
            assert {str(c.pid) for c in children} <= set(lines[1:]), (asked, out.stdout)
    finally:
        for child in children:
            child.kill()
            child.wait(timeout=30)


def test_the_real_path_of_a_folder_with_no_links_is_itself(tmp_path):
    (tmp_path / "plain").mkdir()
    out = _run_functions(f"Get-RealPath '{tmp_path / 'plain'}\\'\nGet-RealPath '{tmp_path / 'not-there' / 'x'}'",
                         "Get-RealPath", "Get-RunningCopies")
    assert out.returncode == 0, out.stderr
    assert [ln.strip() for ln in out.stdout.splitlines() if ln.strip()] == [str(tmp_path / "plain"),
                                                                          str(tmp_path / "not-there" / "x")]


def test_a_long_install_path_suggests_a_folder_in_the_users_own_profile():
    """Regression: it suggested C:\\FOLIO-Exchange, which every user of the PC can change (check warns about it)."""
    ps1 = _ps1()
    warning = ps1[ps1.index("This folder path is long."):]
    warning = warning[:warning.index("\n")]
    assert "C:\\FOLIO-Exchange" not in warning and "your own profile" in warning
    assert "Join-Path $env:USERPROFILE 'FOLIO-Exchange'" in ps1
