"""Review of 4 Dec 2026, the update and install path: commands made by older pips, a program folder reached
through a junction, a site on a network share, and what the installer checks. Offline; nothing real is installed."""
import io
import os
import sqlite3
import subprocess
import sys
import time
import zipfile
from pathlib import Path

import pytest

from folio_exchange import selfupdate, swaphelper


# ------------------------------------------------------------------ finding 1: commands made by pip 24.2 and older
def _command(newline: bytes, between: bytes = b"") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("__main__.py", "import sys\n")
    return b"MZ stub" + b'#!"C:\\fx\\program.new\\Scripts\\python.exe"' + newline + between + buf.getvalue()


@pytest.mark.parametrize("newline", [b"\r\n", b"\n", b"\n\r\n"])
def test_a_command_is_retargeted_whatever_line_end_pip_wrote(newline):
    out = selfupdate._retarget(_command(newline), b"C:\\fx\\program.new\\", b"C:\\fx\\program\\", exe=True)
    assert out is not None
    assert b"C:\\fx\\program\\Scripts\\python.exe" in out and b"program.new" not in out
    assert zipfile.ZipFile(io.BytesIO(out)).namelist() == ["__main__.py"]


@pytest.mark.parametrize("between", [b" ", b"x\r\n", b"\t"])
def test_only_line_ends_may_come_between_the_line_and_the_zip(between):
    """Skipping the extra line end of older pips mustn't let anything else through."""
    assert selfupdate._retarget(_command(b"\n\r\n", between), b"C:\\fx\\program.new\\", b"C:\\fx\\program\\",
                                exe=True) is None


def test_a_command_with_no_zip_after_its_line_is_left_alone():
    data = b'MZ stub#!"C:\\fx\\program.new\\Scripts\\python.exe"\n\r\n\r\n'
    assert selfupdate._retarget(data, b"C:\\fx\\program.new\\", b"C:\\fx\\program\\", exe=True) is None


# ------------------------------------------------------------------ finding 8: a site on a network share
@pytest.mark.skipif(os.name != "nt", reason="Windows paths")
@pytest.mark.parametrize(("path", "uri"), [
    (r"C:\sites\lakeside\data\history.sqlite", "file:///C:/sites/lakeside/data/history.sqlite?mode=ro"),
    (r"\\server\share\lakeside\data\history.sqlite", "file:////server/share/lakeside/data/history.sqlite?mode=ro"),
    (r"Z:\lakeside\history.sqlite", "file:///Z:/lakeside/history.sqlite?mode=ro"),
    (r"C:\a #1\100% done\b?c\h.sqlite", "file:///C:/a %231/100%25 done/b%3Fc/h.sqlite?mode=ro"),
    (r"C:\Bibliothèque\h.sqlite", "file:///C:/Bibliothèque/h.sqlite?mode=ro"),
])
def test_the_sqlite_uri_for_windows_paths(path, uri):
    assert selfupdate.sqlite_uri(path) == uri


@pytest.mark.skipif(os.name == "nt", reason="POSIX paths")
def test_the_sqlite_uri_for_posix_paths():
    assert selfupdate.sqlite_uri("/srv/sites/a #1/100%/h?.sqlite") == "file:///srv/sites/a %231/100%25/h%3F.sqlite?mode=ro"
    assert selfupdate.sqlite_uri("/x/h.sqlite", mode="rw") == "file:///x/h.sqlite?mode=rw"


def test_the_sqlite_uri_is_never_one_with_a_host():
    """The old URI, Path.as_uri(), gave a share's server as the URI's host, which SQLite refuses."""
    for path in (r"\\server\share\h.sqlite", "/srv/h.sqlite", r"C:\h.sqlite"):
        assert not selfupdate.sqlite_uri(path).startswith("file://server")


def _database(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path)
    with db:
        db.execute("CREATE TABLE runs (id INTEGER PRIMARY KEY, note TEXT)")
        db.execute("INSERT INTO runs (note) VALUES ('first delivery')")
    db.close()


def _notes(path: Path) -> list:
    db = sqlite3.connect(path)
    try:
        return [r[0] for r in db.execute("SELECT note FROM runs")]
    finally:
        db.close()


def test_a_database_in_a_folder_with_odd_characters_is_backed_up(tmp_path):
    src = tmp_path / "a #1" / "100% done" / "history.sqlite"
    _database(src)
    selfupdate._backup(src, tmp_path / "copy.sqlite")
    assert _notes(tmp_path / "copy.sqlite") == ["first delivery"]


def test_the_backup_opens_the_database_read_only(tmp_path):
    src = tmp_path / "history.sqlite"
    _database(src)
    db = sqlite3.connect(selfupdate.sqlite_uri(src), uri=True)
    try:
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            db.execute("INSERT INTO runs (note) VALUES ('x')")
    finally:
        db.close()


def test_a_database_on_a_network_share_is_backed_up(tmp_path):
    """Through this computer's own administrative share, where it can be reached; skipped elsewhere."""
    drive, rest = os.path.splitdrive(str(tmp_path))
    if os.name != "nt" or len(drive) != 2:
        pytest.skip("needs a Windows drive letter")
    share = Path(rf"\\localhost\{drive[0]}${rest}")
    if not share.is_dir():
        pytest.skip("this computer's administrative share can't be reached")
    _database(tmp_path / "site" / "history.sqlite")
    selfupdate._backup(share / "site" / "history.sqlite", tmp_path / "copy.sqlite")
    assert _notes(tmp_path / "copy.sqlite") == ["first delivery"]


# ------------------------------------------------------------------ finding 7: a program folder under a junction
def _link(real: Path, link: Path) -> None:
    """A junction to ``real`` at ``link`` on Windows (no rights needed), a symbolic link elsewhere; skips the
    test when neither can be made."""
    try:
        if os.name == "nt":
            import _winapi

            _winapi.CreateJunction(str(real), str(link))
        else:
            os.symlink(real, link, target_is_directory=True)
    except (ImportError, AttributeError, OSError, NotImplementedError) as exc:
        pytest.skip(f"a junction or link can't be made here ({exc})")


def test_a_program_in_a_folder_reached_through_a_junction_counts_as_inside_it(tmp_path):
    """Windows names a running program by its real path; the update names the folder as it was given."""
    real = tmp_path / "real"
    (real / "program" / "Scripts").mkdir(parents=True)
    _link(real, tmp_path / "linked")
    program = tmp_path / "linked" / "program"                 # as the product names it: never resolved
    reported = str(real / "program" / "Scripts" / "folio-exchange.exe")
    assert swaphelper._inside(reported, program)
    assert swaphelper._inside(str(program / "Scripts" / "python.exe"), program)
    assert not swaphelper._inside(str(real / "program.new" / "Scripts" / "python.exe"), program)
    assert not swaphelper._inside(str(tmp_path / "elsewhere" / "python.exe"), program)


def test_processes_in_finds_a_program_listed_by_its_real_path_under_a_junction(tmp_path, monkeypatch):
    real = tmp_path / "real"
    (real / "program" / "Scripts").mkdir(parents=True)
    _link(real, tmp_path / "linked")
    running = [(41, str(real / "program" / "Scripts" / "folio-exchange.exe")), (42, str(tmp_path / "other.exe"))]
    monkeypatch.setattr(swaphelper, "_windows_processes" if os.name == "nt" else "_proc_processes", lambda: running)
    assert swaphelper.processes_in(tmp_path / "linked" / "program") == running[:1]


@pytest.mark.skipif(os.name != "nt", reason="the venv's own python.exe stays running only on Windows")
def test_a_real_program_started_through_a_junction_is_found(tmp_path):
    """A real environment under a junction, a program started from it by the junction's path, and the folder
    asked about by that path too, as the update asks: the program must be found."""
    real = tmp_path / "real"
    real.mkdir()
    made = subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(real / "program")],
                          capture_output=True, text=True, timeout=120)
    assert made.returncode == 0, made.stderr
    _link(real, tmp_path / "linked")
    program = tmp_path / "linked" / "program"
    child = subprocess.Popen([str(program / "Scripts" / "python.exe"), "-c", "import time; time.sleep(60)"],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(50):
            if child.pid in [pid for pid, _ in swaphelper.processes_in(program)]:
                break
            time.sleep(0.1)
        else:
            pytest.fail("the program running from the folder under the junction wasn't found")
    finally:
        child.kill()
        child.wait(timeout=30)
