"""Windows shortcuts (``.lnk`` files), made and read through the Shell's own ShellLink object, by ctypes.

The wide-character interfaces (IShellLinkW, IPersistFile) keep every path intact, whatever its characters.
WScript.Shell, PowerShell's usual way to make a shortcut, keeps only the characters of the ANSI code page: for a
site under a folder such as C:\\Users\\Łucja it saved a shortcut to the wrong place, or none at all. Windows
only, and no Qt.
"""
from __future__ import annotations

import ctypes
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

_CLSID_SHELL_LINK = "00021401-0000-0000-c000-000000000046"
_IID_SHELL_LINK_W = "000214f9-0000-0000-c000-000000000046"
_IID_PERSIST_FILE = "0000010b-0000-0000-c000-000000000046"
_CLSCTX_INPROC_SERVER = 0x1
_COINIT_APARTMENTTHREADED = 0x2
_RPC_E_CHANGED_MODE = -2147417850        # 0x80010106: COM is already set up another way on this thread
_STGM_READ = 0
_BUFFER = 32768                          # characters: the longest path Windows allows

# Each method's place in its interface's table (ShObjIdl_core.h, ObjIdl.h), counting IUnknown's three.
_QUERY_INTERFACE, _RELEASE = 0, 2
_GET_PATH, _SET_DESCRIPTION, _SET_WORKING_DIRECTORY, _GET_ARGUMENTS, _SET_ARGUMENTS, _SET_PATH = 3, 7, 9, 10, 11, 20
_LOAD, _SAVE = 5, 6


class _GUID(ctypes.Structure):
    _fields_ = [("data1", ctypes.c_uint32), ("data2", ctypes.c_uint16), ("data3", ctypes.c_uint16),
                ("data4", ctypes.c_ubyte * 8)]

    @classmethod
    def of(cls, text: str) -> _GUID:
        guid = cls()
        ctypes.memmove(ctypes.byref(guid), uuid.UUID(text).bytes_le, ctypes.sizeof(guid))
        return guid


def _call(obj: ctypes.c_void_p, index: int, argtypes: list, *args, restype=None):
    """Call method ``index`` of the COM interface ``obj``. A failing HRESULT raises OSError."""
    table = ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    method = ctypes.WINFUNCTYPE(restype or ctypes.HRESULT, ctypes.c_void_p, *argtypes)(table[index])
    return method(obj, *args)


@contextmanager
def _shell_link() -> Iterator[tuple[ctypes.c_void_p, ctypes.c_void_p]]:
    """A new ShellLink object, as its IShellLinkW and IPersistFile, with COM set up on this thread meanwhile."""
    ole32 = ctypes.WinDLL("ole32")
    ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    ole32.CoInitializeEx.restype = ctypes.c_long
    ole32.CoCreateInstance.argtypes = [ctypes.POINTER(_GUID), ctypes.c_void_p, ctypes.c_uint32,
                                       ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p)]
    ole32.CoCreateInstance.restype = ctypes.HRESULT
    started = ole32.CoInitializeEx(None, _COINIT_APARTMENTTHREADED)
    if started < 0 and started != _RPC_E_CHANGED_MODE:
        raise OSError(f"Windows couldn't start COM (error 0x{started & 0xFFFFFFFF:08X}).")
    link, file = ctypes.c_void_p(), ctypes.c_void_p()
    try:
        ole32.CoCreateInstance(ctypes.byref(_GUID.of(_CLSID_SHELL_LINK)), None, _CLSCTX_INPROC_SERVER,
                               ctypes.byref(_GUID.of(_IID_SHELL_LINK_W)), ctypes.byref(link))
        _call(link, _QUERY_INTERFACE, [ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p)],
              ctypes.byref(_GUID.of(_IID_PERSIST_FILE)), ctypes.byref(file))
        yield link, file
    finally:
        for obj in (file, link):
            if obj.value:
                _call(obj, _RELEASE, [], restype=ctypes.c_ulong)
        if started >= 0:                     # S_OK or S_FALSE: each needs its CoUninitialize
            ole32.CoUninitialize()


def write(path: Path, target: str, arguments: str = "", folder: str = "", description: str = "") -> None:
    """Make the shortcut ``path``, or replace it: it starts the program ``target`` with ``arguments`` (one
    string, quoted as Windows parses a command line) in ``folder``. ``description`` shows when the mouse rests on
    it. Raises OSError when Windows refuses."""
    text = ctypes.c_wchar_p
    with _shell_link() as (link, file):
        _call(link, _SET_PATH, [text], str(target))
        _call(link, _SET_ARGUMENTS, [text], arguments)
        _call(link, _SET_WORKING_DIRECTORY, [text], folder)
        _call(link, _SET_DESCRIPTION, [text], description)
        _call(file, _SAVE, [text, ctypes.c_int], str(path), 1)


def read(path: Path) -> dict[str, str]:
    """The program (``target``) and ``arguments`` of the shortcut ``path``. Raises OSError when it can't be
    read as a shortcut."""
    out = ctypes.POINTER(ctypes.c_wchar)
    with _shell_link() as (link, file):
        _call(file, _LOAD, [ctypes.c_wchar_p, ctypes.c_uint32], str(path), _STGM_READ)
        buf = ctypes.create_unicode_buffer(_BUFFER)
        _call(link, _GET_PATH, [out, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32], buf, _BUFFER, None, 0)
        target = buf.value
        buf = ctypes.create_unicode_buffer(_BUFFER)
        _call(link, _GET_ARGUMENTS, [out, ctypes.c_int], buf, _BUFFER)
        return {"target": target, "arguments": buf.value}
