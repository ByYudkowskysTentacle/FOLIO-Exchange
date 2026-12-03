"""The double-click launcher (`folio-exchange launcher`) and how the page shares its port."""
import json
import os
import socket
import subprocess
import sys
import types
from pathlib import Path

import pytest

from folio_exchange import launcher, ui
from folio_exchange.cli import main
from folio_exchange.errors import ConfigError, FxError

AWKWARD = "my lib (é) 100% & co"


def test_the_windows_launcher_quotes_both_paths_and_escapes_percent():
    text = launcher.script(r"C:\FOLIO-Exchange\100% & co", r"C:\Program Files\fx\folio-exchange.exe", "Windows")
    assert text.endswith("\r\n") and "\n" not in text.replace("\r\n", "")
    assert '"C:\\Program Files\\fx\\folio-exchange.exe" --site "C:\\FOLIO-Exchange\\100%% & co" ui\r\n' in text
    assert launcher.MARKER in text and "if errorlevel 1 pause" in text
    assert "chcp" not in text                                     # plain ASCII needs no code page change
    assert "chcp 65001" in launcher.script(r"C:\Bibliothèque", "fx.exe", "Windows")


def test_a_site_at_a_drive_root_keeps_its_closing_quote():
    assert '--site "C:\\\\" ui' in launcher.script("C:\\", "fx.exe", "Windows")


def test_the_posix_launcher_quotes_for_the_shell():
    text = launcher.script("/srv/my lib's site", "/opt/fx/bin/folio-exchange", "Linux")
    assert text.startswith("#!/bin/sh\n")
    assert "exec /opt/fx/bin/folio-exchange --site '/srv/my lib'\"'\"'s site' ui\n" in text
    assert launcher.file_name("/srv/mylib", "Darwin") == "FOLIO-Exchange (mylib).command"
    assert launcher.file_name("/srv/mylib", "Linux") == "FOLIO-Exchange (mylib).sh"


def test_write_replaces_its_own_launcher_but_never_another_file(tmp_path):
    site = tmp_path / "mylib"
    path = launcher.write(site, tmp_path, "fx.exe", "Windows")
    assert path.name == "FOLIO-Exchange (mylib).cmd"
    assert launcher.write(site, tmp_path, "other.exe", "Windows") == path
    assert '"other.exe"' in path.read_text(encoding="utf-8")
    path.write_bytes(b"@echo my own script\r\n")
    with pytest.raises(ConfigError, match="was not made by folio-exchange"):
        launcher.write(site, tmp_path, "fx.exe", "Windows")
    assert path.read_bytes() == b"@echo my own script\r\n"


@pytest.mark.skipif(os.name == "nt", reason="file modes are POSIX")
def test_the_posix_launcher_can_be_run(tmp_path):
    path = launcher.write(tmp_path / "mylib", tmp_path, "fx", "Linux")
    assert path.stat().st_mode & 0o111


@pytest.mark.skipif(os.name != "nt", reason="runs a .cmd file in Command Prompt")
def test_the_cmd_launcher_hands_the_program_its_arguments_intact(tmp_path):
    printer = tmp_path / "printer.py"
    printer.write_text("import json, sys\nprint(json.dumps(sys.argv[1:]))\n", encoding="utf-8")
    fake = tmp_path / "fake fx.cmd"                              # stands in for folio-exchange.exe
    fake.write_bytes(f'@"{sys.executable}" "{printer}" %*\r\n'.encode())
    site = tmp_path / AWKWARD
    path = launcher.write(site, tmp_path, str(fake), "Windows")
    assert path.name == "FOLIO-Exchange (my lib (é) 100 co).cmd"
    # as Explorer starts a .cmd: the outer quotes keep cmd /c from splitting the path at its spaces
    out = subprocess.run(f'cmd /d /c ""{path}""', capture_output=True, timeout=60, stdin=subprocess.DEVNULL)
    last = out.stdout.decode("utf-8", "replace").strip().splitlines()[-1]
    assert json.loads(last) == ["--site", str(site), "ui"]


def test_the_command_writes_into_the_folder_given(site, tmp_path, capsys):
    folder = tmp_path / "launchers"
    folder.mkdir()
    assert main(["-s", str(site), "launcher", "--folder", str(folder)]) == 0
    made = list(folder.iterdir())
    assert len(made) == 1 and made[0].name.startswith("FOLIO-Exchange (site)")
    assert str(site) in made[0].read_text(encoding="utf-8")
    assert "Double-click it" in capsys.readouterr().out
    assert main(["-s", str(site), "launcher", "--folder", str(tmp_path / "nope")]) == 1


def test_the_launcher_names_this_install(monkeypatch, tmp_path):
    exe = tmp_path / ("folio-exchange.exe" if os.name == "nt" else "folio-exchange")
    app = tmp_path / ("folio-exchange-app.exe" if os.name == "nt" else "folio-exchange-app")
    exe.write_text("")
    app.write_text("")
    monkeypatch.setattr(sys, "executable", str(tmp_path / "python"))
    assert launcher.program_path() == str(exe)
    assert launcher.app_path() == str(app)


# ------------------------------------------------------------------ the desktop app's shortcut (Windows)
windows_only = pytest.mark.skipif(os.name != "nt", reason="Windows shortcuts are made through the Windows Shell")
UNICODE = "Łucja's lib (é) 100% & co"                   # Ł is outside the ANSI code page, which WScript.Shell keeps


@pytest.fixture
def app_install(tmp_path, monkeypatch):
    """A stand-in for this install's desktop app, whose Qt loads (``state["qt"]`` set to a reason says it doesn't)."""
    import folio_exchange.desktop as desktop

    scripts = tmp_path / "program" / "Scripts"
    scripts.mkdir(parents=True)
    app = scripts / launcher.APP
    app.write_bytes(b"MZ")
    state = {"qt": None}
    monkeypatch.setattr(launcher, "app_path", lambda: str(app))
    monkeypatch.setattr(desktop, "qt_problem", lambda: state["qt"])
    return types.SimpleNamespace(app=app, state=state)


@windows_only
def test_winlink_keeps_every_character_of_a_path(tmp_path):
    from folio_exchange import winlink

    folder = tmp_path / UNICODE
    folder.mkdir()
    target = folder / "folio-exchange-app.exe"
    target.write_bytes(b"MZ")
    link = tmp_path / "FOLIO-Exchange (Łucja).lnk"
    arguments = f'--site "{folder}"'
    winlink.write(link, str(target), arguments, folder=str(folder), description="Opens FOLIO-Exchange.")
    assert winlink.read(link) == {"target": str(target), "arguments": arguments}
    other = tmp_path / "not a shortcut.lnk"
    other.write_text("plain text", encoding="utf-8")
    with pytest.raises(OSError):
        winlink.read(other)


@windows_only
def test_the_app_shortcut_opens_the_app_for_the_site_and_replaces_only_its_own(tmp_path, app_install):
    site = tmp_path / UNICODE
    desk = tmp_path / "Desktop"
    desk.mkdir()
    path = launcher.write_shortcut(site, desk, str(app_install.app))
    assert path.name == "FOLIO-Exchange (Łucjas lib (é) 100 co).lnk"
    from folio_exchange import winlink

    assert winlink.read(path) == {"target": str(app_install.app), "arguments": f'--site "{site}"'}
    assert launcher.app_shortcut(path) == str(app_install.app)
    assert launcher.write_shortcut(site, desk, str(app_install.app)) == path          # its own: replaced
    assert launcher.write_shortcut(Path("C:\\"), desk, str(app_install.app)).is_file()
    assert winlink.read(desk / launcher.shortcut_name(Path("C:\\")))["arguments"] == '--site "C:\\\\"'
    # a shortcut to something else, or a file that isn't a shortcut, is never replaced
    notepad = tmp_path / "notepad.exe"
    notepad.write_bytes(b"MZ")
    winlink.write(path, str(notepad), f'--site "{site}"')
    with pytest.raises(ConfigError, match="was not made by folio-exchange"):
        launcher.write_shortcut(site, desk, str(app_install.app))
    assert winlink.read(path)["target"] == str(notepad)
    path.write_bytes(b"not a shortcut")
    with pytest.raises(ConfigError, match="was not made by folio-exchange"):
        launcher.write_shortcut(site, desk, str(app_install.app))
    assert path.read_bytes() == b"not a shortcut"


@windows_only
def test_launcher_app_replaces_the_pages_launcher_but_never_another_file(site, tmp_path, app_install, capsys):
    folder = tmp_path / "launchers"
    folder.mkdir()
    assert main(["-s", str(site), "launcher", "--folder", str(folder)]) == 0
    page = folder / launcher.file_name(site, "Windows")
    assert launcher.is_ours(page)
    assert main(["-s", str(site), "launcher", "--folder", str(folder), "--app"]) == 0
    out = capsys.readouterr().out
    link = folder / launcher.shortcut_name(site)
    assert f"Made {link}" in out and "open the desktop app" in out
    assert f"Removed {page}" in out and "Ctrl+B" in out
    assert not page.exists() and launcher.app_shortcut(link) == str(app_install.app)
    # a file of the same name that the launcher command didn't make stays
    page.write_bytes(b"@echo mine\r\n")
    assert main(["-s", str(site), "launcher", "--folder", str(folder), "--app"]) == 0
    assert page.read_bytes() == b"@echo mine\r\n" and "Removed" not in capsys.readouterr().out


@windows_only
def test_launcher_app_refuses_without_an_app_that_starts(site, tmp_path, app_install, capsys):
    folder = tmp_path / "launchers"
    folder.mkdir()
    app_install.state["qt"] = "The FOLIO-Exchange desktop app needs Qt (PySide6), which isn't installed."
    assert main(["-s", str(site), "launcher", "--folder", str(folder), "--app"]) == 1
    assert "needs Qt" in capsys.readouterr().err
    app_install.state["qt"] = None
    app_install.app.unlink()
    assert main(["-s", str(site), "launcher", "--folder", str(folder), "--app"]) == 1
    assert "isn't installed with this copy" in capsys.readouterr().err
    assert list(folder.iterdir()) == []                                  # nothing made either time


def test_launcher_app_is_for_windows_only(site, tmp_path, monkeypatch, capsys):
    from folio_exchange import cli

    monkeypatch.setattr(cli.platform, "system", lambda: "Linux")
    assert main(["-s", str(site), "launcher", "--folder", str(tmp_path), "--app"]) == 1
    assert "folio-exchange-app --site" in capsys.readouterr().err
    assert list(tmp_path.glob("FOLIO-Exchange*")) == []


@windows_only
def test_the_pages_launcher_replaces_an_app_shortcut_that_cannot_start(site, tmp_path, app_install, capsys):
    """When the installer falls back to the page (Qt doesn't load any more), the app's shortcut it made before
    would sit beside the page's launcher under the same name, and fail."""
    folder = tmp_path / "launchers"
    folder.mkdir()
    link = launcher.write_shortcut(site, folder, str(app_install.app))
    assert main(["-s", str(site), "launcher", "--folder", str(folder)]) == 0      # the app starts: kept
    assert link.is_file() and "Removed" not in capsys.readouterr().out
    other = tmp_path / "other" / launcher.APP
    other.parent.mkdir()
    other.write_bytes(b"MZ")
    launcher.write_shortcut(site, folder, str(other))
    app_install.state["qt"] = "Qt doesn't load."
    assert main(["-s", str(site), "launcher", "--folder", str(folder)]) == 0      # another install's: kept
    assert link.is_file() and "Removed" not in capsys.readouterr().out
    launcher.write_shortcut(site, folder, str(app_install.app))
    assert main(["-s", str(site), "launcher", "--folder", str(folder)]) == 0
    assert not link.exists() and f"Removed {link}" in capsys.readouterr().out
    assert launcher.is_ours(folder / launcher.file_name(site, "Windows"))


# ------------------------------------------------------------------ the page's port
def test_a_second_page_cannot_take_a_port_that_is_in_use(site):
    httpd, app = ui.start_in_thread(site)
    try:
        with pytest.raises(OSError):
            ui._Server(("127.0.0.1", app.port), ui.make_handler(app))
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_opening_the_page_twice_reuses_the_open_one(site, capsys, monkeypatch):
    opened, shown = [], []
    monkeypatch.setattr(ui.webbrowser, "open", opened.append)
    monkeypatch.delenv("FOLIO_EXCHANGE_NO_BROWSER", raising=False)
    httpd, app = ui.start_in_thread(site, show=lambda url: shown.append(url) or "browser")
    try:
        ui.serve(site, port=app.port)                            # returns at once instead of serving
    finally:
        httpd.shutdown()
        httpd.server_close()
    assert "already open" in capsys.readouterr().out
    # the running page opens itself with a fresh one-time link; the second start never sees it
    assert not opened and len(shown) == 1 and shown[0].startswith(f"{app.address}?t=")


def test_another_program_on_the_default_port_moves_the_page_to_a_free_one(site, capsys, monkeypatch):
    other = socket.socket()
    other.bind(("127.0.0.1", 0))
    other.listen()
    monkeypatch.setattr(ui, "DEFAULT_PORT", other.getsockname()[1])
    monkeypatch.setattr(ui._Server, "serve_forever", lambda self, *a, **k: (_ for _ in ()).throw(KeyboardInterrupt))
    try:
        ui.serve(site, open_browser=False)
        with pytest.raises(FxError, match="Could not listen"):
            ui.serve(site, port=other.getsockname()[1], open_browser=False)
    finally:
        other.close()
    out = capsys.readouterr().out
    assert "is in use by something that is not this site's page, so the page uses port" in out
    assert "could pretend to be this page" in out                     # the risk, in one plain sentence
