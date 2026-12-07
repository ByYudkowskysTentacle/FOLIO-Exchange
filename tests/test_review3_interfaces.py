"""Third review, findings 23 to 25: failures the desktop side swallowed, the page, the app, `init` and the command
line disagreeing, and docs, tests and dead code. Widget tests run only where Qt loads (``QT_LOADS``); the rest
run everywhere."""
from __future__ import annotations

import logging

import pytest
from conftest import QT_LOADS

from folio_exchange.desktop import places

needs_qt = pytest.mark.skipif(not QT_LOADS, reason="needs the desktop extra (PySide6) and pytest-qt, and a Qt "
                                                   "that loads")


def damage_tray_list(text: str = "{not json") -> str:
    path = places.local_dir() / places.TRAY_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return text


# ------------------------------------------------------------------ 23: the tray's list that can't be read
def test_a_tray_list_that_cannot_be_read_is_never_written_over(tmp_path, caplog):
    """Regression: watch_site rebuilt the list from a read that failed once, so turning the tray on for one site
    dropped every other site on it."""
    a, b, c = tmp_path / "a", tmp_path / "b", tmp_path / "c"
    places.watch_site(a, True)
    places.watch_site(b, True)
    for text in ("{not json", '{"sites": "a"}', "[]"):
        damaged = damage_tray_list(text)
        with pytest.raises(places.TrayListUnreadable, match="damaged"):
            places.read_watched()
        with pytest.raises(OSError, match="damaged"):                  # what callers already catch
            places.watch_site(c, True)
        places.rename_watched(a, c)                                    # logged, nothing written
        assert (places.local_dir() / places.TRAY_FILE).read_text(encoding="utf-8") == damaged
    with caplog.at_level(logging.WARNING):
        assert places.watched_sites() == [] and not places.is_watched(a)   # what only looks counts it as empty
    assert "damaged" in caplog.text


def test_a_tray_list_that_cannot_be_opened_is_not_an_empty_list(monkeypatch):
    path = places.local_dir() / places.TRAY_FILE
    path.mkdir(parents=True)                                           # a folder: reading it fails, but it's there
    with pytest.raises(places.TrayListUnreadable, match="Couldn't read the tray's list"):
        places.read_watched()
    path.rmdir()
    assert places.read_watched() == []                                 # no list at all: no sites, and no error


@needs_qt
def test_the_tray_keeps_its_sites_when_its_list_cannot_be_read_once(qtbot, site, tmp_path):
    """Regression: one failed read of tray.json made the tray quit, saying no site was watched any more."""
    from folio_exchange.desktop.tray import Tray

    places.watch_site(site, True)
    t = Tray(poll_ms=600_000)
    try:
        t.quits = []
        t.quit_app = lambda: t.quits.append(True)
        damage_tray_list()
        t.reload()
        assert t.quits == [] and t.roots == [site.absolute()]
        places.local_dir().joinpath(places.TRAY_FILE).unlink()
        places.watch_site(site, False)                                 # an empty list that reads: the tray closes
        t.reload()
        assert t.quits == [True]
    finally:
        t.shut_down()


@pytest.fixture
def quiet_tray_start(monkeypatch, qapp):
    """--tray in the test process, as test_desktop_tray's fixture of the same name."""
    from folio_exchange.desktop import tray

    monkeypatch.setattr(tray, "setup_logging", lambda *a, **kw: None)
    monkeypatch.setattr(tray.theme, "apply", lambda app: None)
    monkeypatch.setattr(places, "tray_instance_name", lambda: f"folio-exchange-test-tray-{id(monkeypatch)}")
    quits = qapp.quitOnLastWindowClosed()
    yield
    qapp.setQuitOnLastWindowClosed(quits)


@needs_qt
def test_a_tray_that_cannot_read_its_list_at_start_says_so(quiet_tray_start, capsys):
    """Regression: it said no site was watched yet and how to add one."""
    from folio_exchange.desktop import main

    damage_tray_list()
    assert main(["--tray"]) == 1
    err = capsys.readouterr().err
    assert "is damaged" in err and "The tray didn't start" in err and "No site is watched" not in err


@needs_qt
def test_options_says_the_tray_list_cannot_be_read_and_changes_nothing(qtbot, site):
    from test_desktop_setup import window

    w = window(qtbot, site)
    w.start_tray = lambda: pytest.fail("the tray was started though nothing was saved")
    damaged = damage_tray_list()
    w.watch_from_tray(True)
    assert "is damaged. Nothing was changed." in w.options.tray_result.text()
    assert (places.local_dir() / places.TRAY_FILE).read_text(encoding="utf-8") == damaged


# ------------------------------------------------------------------ 23: unexpected tracebacks at WARNING
def test_a_job_that_fails_unexpectedly_logs_its_traceback_at_warning(caplog):
    """Regression: the traceback went to DEBUG only, so a library's log held one line for a bug."""
    from folio_exchange.errors import FxError
    from folio_exchange.jobs import Jobs

    def broken():
        raise KeyError("delivery")

    jobs = Jobs()
    with caplog.at_level(logging.INFO, logger="folio_exchange"):
        job = jobs.start("run", "chq", broken)
        job.thread.join(10)
    assert job.error == "KeyError: 'delivery'"
    warned = [r for r in caplog.records if r.levelno == logging.WARNING and r.name == "folio_exchange.jobs"]
    assert len(warned) == 1 and "The run of chq failed unexpectedly" in warned[0].getMessage()
    assert "Traceback" in warned[0].getMessage() and "in broken" in warned[0].getMessage()
    assert not any("Traceback" in line for line in job.lines)          # the person's log shows the error only
    caplog.clear()

    def refused():
        raise FxError("Another action is still running.")

    with caplog.at_level(logging.INFO, logger="folio_exchange"):
        job = jobs.start("preview", None, refused)
        job.thread.join(10)
    assert job.error == "Another action is still running." and "Traceback" not in caplog.text


@needs_qt
def test_a_read_that_fails_unexpectedly_logs_its_traceback_at_warning(qtbot, caplog):
    from folio_exchange.desktop.worker import Reader
    from folio_exchange.errors import FxError

    reader = Reader()
    answers = []
    reader.done.connect(lambda result, error: answers.append(error))

    def broken():
        raise TypeError("snapshot")

    def expected():
        raise FxError("No site.yaml in the folder.")

    with caplog.at_level(logging.DEBUG, logger="folio_exchange"):
        for fn in (broken, expected):
            reader.read(fn)
            qtbot.waitUntil(lambda: not reader.busy, timeout=10_000)
    assert [type(e).__name__ for e in answers] == ["TypeError", "FxError"]
    warned = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warned) == 1 and warned[0].exc_info and warned[0].exc_info[0] is TypeError
    assert any(r.levelno == logging.DEBUG and r.exc_info and r.exc_info[0] is FxError for r in caplog.records)
