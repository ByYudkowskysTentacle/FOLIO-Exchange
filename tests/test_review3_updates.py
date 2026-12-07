"""Review of 4 Dec 2026, the update and install path: commands made by older pips, a program folder reached
through a junction, a site on a network share, and what the installer checks. Offline; nothing real is installed."""
import io
import zipfile

import pytest

from folio_exchange import selfupdate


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
