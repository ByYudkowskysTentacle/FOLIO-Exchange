"""The Windows installer (installer/install.ps1), read as text: there is no PowerShell test harness, so these check
the few lines whose regressions would matter most."""
from __future__ import annotations

import re
from pathlib import Path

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


def test_a_long_install_path_suggests_a_folder_in_the_users_own_profile():
    """Regression: it suggested C:\\FOLIO-Exchange, which every user of the PC can change (check warns about it)."""
    ps1 = _ps1()
    warning = ps1[ps1.index("This folder path is long."):]
    warning = warning[:warning.index("\n")]
    assert "C:\\FOLIO-Exchange" not in warning and "your own profile" in warning
    assert "Join-Path $env:USERPROFILE 'FOLIO-Exchange'" in ps1
