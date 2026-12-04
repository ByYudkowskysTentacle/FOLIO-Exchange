"""Double-click launchers for one site: a small script that runs `folio-exchange ui` (the local page), or on
Windows a shortcut that opens the desktop app.

The page's launcher is a ``.cmd`` file on Windows, by default on the desktop; on macOS a ``.command`` file
(Finder opens it in Terminal) and elsewhere a ``.sh`` file. The app's shortcut is a ``.lnk`` file that starts
``folio-exchange-app --site <folder>`` with no console window (``write_shortcut``; the installer makes it when
the app is installed). Each names this install's program and the site folder in full, so it works without
activating anything or setting FOLIO_EXCHANGE_SITE. Neither holds secrets.
"""
from __future__ import annotations

import os
import re
import shlex
import shutil
import sys
from pathlib import Path

from .errors import ConfigError
from .schedule import task_name, win_quote

MARKER = "Made by folio-exchange launcher"
KEEP_OPEN = ("Keep this window open while you use the page. To stop, press Ctrl+C here; "
             "a run or release still going finishes first.")


APP = "folio-exchange-app.exe"           # the desktop app's program on Windows, which a shortcut starts


def _installed(name: str) -> str:
    """The program ``name`` of the install running now (beside its Python), else the one on PATH."""
    here = Path(sys.executable).with_name(f"{name}.exe" if os.name == "nt" else name)
    if here.is_file():
        return str(here)
    return shutil.which(name) or str(here)


def program_path() -> str:
    """The folio-exchange program of the install running now, else the one on PATH."""
    return _installed("folio-exchange")


def app_path() -> str:
    """The desktop app's program (folio-exchange-app) of the install running now, else the one on PATH."""
    return _installed("folio-exchange-app")


def desktop() -> Path | None:
    """The user's desktop folder (Windows may move it, for example into OneDrive), or None."""
    if os.name == "nt":
        try:
            import winreg

            key = r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders"
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as k:
                value, _type = winreg.QueryValueEx(k, "Desktop")
            path = Path(os.path.expandvars(value))
            if path.is_dir():
                return path
        except OSError:
            pass
    path = Path.home() / "Desktop"
    return path if path.is_dir() else None


def _label(site_root: Path) -> str:
    """"FOLIO-Exchange (<site folder>)" without characters that Command Prompt treats specially (& % ^ ! ...),
    for the file name and the window title."""
    return " ".join(re.sub(r"[^\w .()-]", "", task_name(site_root)).split())


def file_name(site_root: Path, system: str) -> str:
    return _label(site_root) + {"Windows": ".cmd", "Darwin": ".command"}.get(system, ".sh")


def script(site_root: Path, executable: str, system: str) -> str:
    """The launcher's text. Paths are quoted for the shell that runs it; nothing else is substituted."""
    site = str(site_root)
    if system == "Windows":
        title = _label(site_root)
        # % is expanded even inside quotes in a batch file; & ^ | < > are safe inside them
        cmd = f"{win_quote(executable)} --site {win_quote(site)} ui".replace("%", "%%")
        lines = ["@echo off"]
        if not cmd.isascii():
            lines.append("chcp 65001 >nul")       # read the paths below as UTF-8
        lines += [f"rem {MARKER}: opens the FOLIO-Exchange page for one site.",
                  f"title {title}", f"echo {KEEP_OPEN}", "echo.", cmd,
                  "if errorlevel 1 pause"]        # keep an error on screen instead of closing the window
        return "\r\n".join(lines) + "\r\n"
    return "\n".join([
        "#!/bin/sh", f"# {MARKER}: opens the FOLIO-Exchange page for one site.",
        f"echo {shlex.quote(KEEP_OPEN)}",
        f"exec {shlex.quote(executable)} --site {shlex.quote(site)} ui",
    ]) + "\n"


def _not_ours(path: Path) -> ConfigError:
    return ConfigError(f"{path} already exists and was not made by folio-exchange; nothing was changed. "
                       "Move it, or choose another folder with --folder.")


def is_ours(path: Path) -> bool:
    """Whether ``path`` is a page launcher that ``write`` made."""
    try:
        return path.is_file() and MARKER in path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False


def write(site_root: Path, folder: Path, executable: str, system: str) -> Path:
    """Write the launcher into ``folder``. Replaces an earlier launcher, never any other file."""
    path = folder / file_name(site_root, system)
    if path.exists() and not is_ours(path):
        raise _not_ours(path)
    text = script(site_root, executable, system)
    path.write_bytes(text.encode("utf-8"))
    if system != "Windows":
        path.chmod(0o755)
    return path


# ------------------------------------------------------------------ the desktop app's shortcut (Windows)
def shortcut_name(site_root: Path) -> str:
    return _label(site_root) + ".lnk"


def app_shortcut(path: Path) -> str | None:
    """The app program that the shortcut ``path`` starts, when it is one ``write_shortcut`` makes (it starts
    folio-exchange-app with --site); else None, also when it isn't there or can't be read."""
    from . import winlink

    if not path.is_file():
        return None
    try:
        found = winlink.read(path)
    except OSError:
        return None
    if Path(found["target"]).name.lower() != APP or not found["arguments"].startswith("--site "):
        return None
    return found["target"]


def write_shortcut(site_root: Path, folder: Path, app: str) -> Path:
    """Write a shortcut into ``folder`` that opens the desktop app ``app`` for the site, named as the page's
    launcher is but ending in ``.lnk``. Replaces an earlier one, never any other file. Windows only."""
    from . import winlink

    path = folder / shortcut_name(site_root)
    if path.exists() and app_shortcut(path) is None:
        raise _not_ours(path)
    winlink.write(path, app, f"--site {win_quote(str(site_root))}", folder=str(Path(app).parent),
                  description=f"Opens FOLIO-Exchange for {Path(site_root).name}.")
    return path


def remove_broken_shortcut(site_root: Path, folder: Path) -> Path | None:
    """Remove this install's app shortcut for the site from ``folder`` when the app can't start here (Qt doesn't
    load, as after the installer fell back to the page): the page's launcher takes its place. A shortcut to
    another install's app, or to one that starts, stays. Returns the file removed, or None."""
    path = folder / shortcut_name(site_root)
    target = app_shortcut(path)
    if target is None or os.path.normcase(target) != os.path.normcase(app_path()):
        return None
    from .desktop import qt_problem  # no Qt until it is called

    if Path(target).is_file() and qt_problem() is None:
        return None
    try:
        path.unlink()
    except OSError:
        return None
    return path


def remove_page_launcher(site_root: Path, folder: Path) -> Path | None:
    """Remove the page's launcher for the site from ``folder`` once the app's shortcut is there (the page opens
    from the app). Only a launcher ``write`` made, and never on error. Returns the file removed, or None."""
    path = folder / file_name(site_root, "Windows")
    if not is_ours(path):
        return None
    try:
        path.unlink()
    except OSError:
        return None
    return path
