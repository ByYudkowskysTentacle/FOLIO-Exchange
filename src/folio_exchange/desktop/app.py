"""Starting the app: choose the site, log to it, take its one window (or hand over to the open one), run."""
from __future__ import annotations

import logging
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from PySide6.QtWidgets import QApplication, QMessageBox

from .. import siteops
from ..config import find_site, load_site
from ..errors import FxError
from ..logsetup import setup_logging
from . import places, single, theme
from .pages import alert
from .picker import SitePicker
from .window import MainWindow
from .worker import MainThreadCollector

log = logging.getLogger(__name__)

BUSY = ("FOLIO-Exchange seems to be open for this site already, but its window isn't responding. Close it, or end "
        "it in Task Manager, and start it again.")
ELSEWHERE = ("FOLIO-Exchange is already open for this site in another of your Windows sessions, such as a Remote "
             "Desktop sign-in. Use it there, or close it there and start it again here.")
_reporting = False
SITE_LOG = "the site's logs/folio-exchange.log"
WINDOW_RESTART = "If the window stops working properly, close it and start it again."
_log_where: str | None = SITE_LOG      # where report_unexpected says the details are; None: no log file yet
_restart = WINDOW_RESTART


def fail(message: str, console: bool) -> None:
    """An error before the window opens: in the console when there is one, else in a message box."""
    log.error("%s", message)
    if console:
        print(message, file=sys.stderr, flush=True)
    else:
        alert(None, message, QMessageBox.Icon.Critical)


def report_unexpected(exc_type, exc, tb) -> None:
    """sys.excepthook while the app runs: an exception in a slot is logged and shown, not lost."""
    global _reporting
    if issubclass(exc_type, KeyboardInterrupt):
        sys.__excepthook__(exc_type, exc, tb)
        return
    log.error("Unexpected error", exc_info=(exc_type, exc, tb))
    if _reporting or QApplication.instance() is None:
        return
    _reporting = True
    where = f"The details are in {_log_where}. " if _log_where else ""
    try:
        alert(None, f"Something went wrong: {exc_type.__name__}: {exc}\n\n{where}{_restart}",
              QMessageBox.Icon.Critical)
    finally:
        _reporting = False


@contextmanager
def reporting_unexpected(where: str | None, restart: str = WINDOW_RESTART) -> Iterator[None]:
    """``report_unexpected`` as sys.excepthook for the block, saying the details are in ``where`` (None: no log
    file yet, as in the site picker) and ending with ``restart``. The site picker, the window and the tray each
    run inside one, from before their first dialog."""
    global _log_where, _restart
    old = sys.excepthook, _log_where, _restart
    sys.excepthook, _log_where, _restart = report_unexpected, where, restart
    try:
        yield
    finally:
        sys.excepthook, _log_where, _restart = old


def log_here(where: str | None) -> None:
    """Inside ``reporting_unexpected``: the details now go to ``where``."""
    global _log_where
    _log_where = where


def site_from(named: str | None) -> Path | None:
    """The site folder to open: ``named`` (a folder with no site.yaml yet becomes a new site, as for
    `folio-exchange ui`), else the one chosen in the site picker, else None (the picker was closed)."""
    if named:
        new = siteops.new_site_root(named)
        if new is not None:
            siteops.make_site_folder(new)
            log.info("New site at %s: the app starts with the FOLIO connection", new)
            return new
        return find_site(named)
    picker = SitePicker()
    if picker.exec() and picker.chosen is not None:
        return picker.chosen
    return None


def logs_dir(root: Path) -> Path:
    """The site's log folder, as site.yaml sets it; ``logs`` while there is no site.yaml that loads."""
    try:
        return load_site(root).logs_dir
    except (FxError, OSError, ValueError):
        return root / "logs"


def run(named: str | None, *, verbose: bool = False, console: bool = True, view: str | None = None) -> int:
    qapp = QApplication.instance() or QApplication(["folio-exchange-app"])
    qapp.setApplicationName("FOLIO-Exchange")
    theme.apply(qapp)                                   # the page's look, with FOLIO's (see theme)
    collector = MainThreadCollector(qapp).start()       # garbage cycles freed on this thread only (see worker)
    try:
        with reporting_unexpected(None):                # an exception in the site picker's slots is shown too
            return _run(qapp, named, verbose, console, view)
    except Exception as exc:  # noqa: BLE001 - raised out of the start itself, and pythonw has no console
        log.exception("FOLIO-Exchange could not start")
        fail(f"FOLIO-Exchange couldn't start: {type(exc).__name__}: {exc}", console)
        return 1
    finally:
        collector.stop()
        collector.deleteLater()


def _run(qapp: QApplication, named: str | None, verbose: bool, console: bool, view: str | None = None) -> int:
    setup_logging(None, verbose, console=console)
    try:
        root = site_from(named)
    except FxError as exc:
        fail(str(exc), console)
        return 1
    if root is None:
        return 0
    setup_logging(logs_dir(root), verbose, console=console)
    log_here(SITE_LOG)
    kind, server = single.claim(places.instance_name(root), view)
    if kind == "shown":
        log.info("FOLIO-Exchange is already open for %s; brought its window to the front", root)
        return 0
    if kind in ("busy", "elsewhere"):
        fail(BUSY if kind == "busy" else ELSEWHERE, console)
        return 1
    places.remember_site(root)
    window = MainWindow(root, instance=server)
    server.shown.connect(window.bring_to_front)
    server.asked.connect(window.open_view)
    if view:
        window.open_view(view)
    log.info("Desktop app opened for %s", root)
    try:
        window.show()
        return qapp.exec()
    finally:
        window.shut_down()
