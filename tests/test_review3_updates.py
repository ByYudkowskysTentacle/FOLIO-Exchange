"""Review of 4 Dec 2026, the update and install path: commands made by older pips, a program folder reached
through a junction, a site on a network share, and what the installer checks. Offline; nothing real is installed."""
import io
import os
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
