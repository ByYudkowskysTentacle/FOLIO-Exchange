"""Third review, findings 23 to 25: failures the desktop side swallowed, the page, the app, `init` and the command
line disagreeing, and docs, tests and dead code. Widget tests run only where Qt loads (``QT_LOADS``); the rest
run everywhere."""
from __future__ import annotations

import json
import logging
import re
import shutil
import subprocess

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
    warned = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warned) == 1 and "Traceback" in warned[0] and "TypeError: snapshot" in warned[0]
    assert any(r.levelno == logging.DEBUG and "FxError: No site.yaml" in r.getMessage() for r in caplog.records)


# ------------------------------------------------------------------ 23: the exception hook from the first dialog
@needs_qt
def test_the_site_picker_runs_with_the_exception_hook(qapp, monkeypatch):
    """Regression: the hook was installed only once the window opened, so an exception in a slot of the site
    picker was lost (pythonw has no console)."""
    import sys

    from folio_exchange.desktop import app as desktop_app

    seen = []
    monkeypatch.setattr(desktop_app, "setup_logging", lambda *a, **kw: None)
    monkeypatch.setattr(desktop_app.theme, "apply", lambda qapp: None)
    monkeypatch.setattr(desktop_app, "site_from",
                        lambda named: seen.append((sys.excepthook, desktop_app._log_where)) and None)
    before = sys.excepthook
    assert desktop_app.run(None, console=True) == 0                  # the picker was closed
    assert seen == [(desktop_app.report_unexpected, None)]            # no site log yet, so none is named
    assert sys.excepthook is before


@needs_qt
def test_an_unexpected_error_before_a_site_log_names_no_log(qapp, monkeypatch):
    from folio_exchange.desktop import app as desktop_app

    shown = []
    monkeypatch.setattr(desktop_app, "alert", lambda parent, message, icon=None: shown.append(message))
    for where in (None, desktop_app.SITE_LOG):
        with desktop_app.reporting_unexpected(where):
            try:
                raise ValueError("boom")
            except ValueError as exc:
                desktop_app.report_unexpected(type(exc), exc, exc.__traceback__)
    assert shown[0] == ("Something went wrong: ValueError: boom\n\nIf the window stops working properly, close it "
                        "and start it again.")
    assert "The details are in the site's logs/folio-exchange.log. If the window" in shown[1]


@needs_qt
def test_the_tray_runs_with_the_exception_hook(quiet_tray_start, monkeypatch):
    """Regression: the tray ran with no hook at all, so an exception in one of its slots was lost."""
    import sys

    from folio_exchange.desktop import app as desktop_app
    from folio_exchange.desktop import tray

    seen = []
    monkeypatch.setattr(tray, "_run_tray", lambda *a: seen.append((sys.excepthook, desktop_app._log_where,
                                                                   desktop_app._restart)) or 0)
    before = sys.excepthook
    assert tray.run_tray(None) == 0
    (hook, where, restart), = seen
    assert hook is desktop_app.report_unexpected and sys.excepthook is before
    assert where == str(places.local_dir() / "logs" / "folio-exchange.log")
    assert restart == "If the tray stops working properly, quit it and start it again."


# ------------------------------------------------------------------ 24: the page's badges for a run that sent nothing
def _app_js() -> str:
    from folio_exchange import ui

    return (ui.WEB / "app.js").read_text(encoding="utf-8")


@pytest.mark.skipif(shutil.which("node") is None, reason="needs Node.js to run the page's script")
def test_the_pages_badges_never_show_ok_for_a_run_that_sent_nothing():
    """Regression: the sidebar, the feed's Last run, the history and a run's own badges showed a green "OK" for a
    run of a feed with no delivery, though the server sends last_not_sent and not_sent (the app read them).

    Node runs the page's pure helpers; the rest checks the page's script by its text, as tests/test_ui.py does.
    Neither renders the page in a browser."""
    js = _app_js()
    pure = js[js.index("// ---- pure helpers: begin"):js.index("// ---- pure helpers: end")]
    script = pure + """
console.log(JSON.stringify([runStatus("success", true), runStatus("success", false), runStatus("success", undefined),
                            runStatus("held", true), runStatus(null, false)]));
"""
    out = json.loads(subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout)
    assert out == ["built", "success", "success", "held", None]
    # Every badge of a run's status goes through runStatus, with the not-sent flag the server sends for it.
    assert "badge(runStatus(f.last_status, f.last_not_sent))" in js                 # the sidebar
    assert "badge(runStatus(last.status, last.not_sent))" in js                     # the feed's Last run
    assert "badge(runStatus(r.status, r.not_sent))" in js                           # the history
    assert "badge(runStatus(run.status || R.status, run.not_sent))" in js           # a run's head
    assert 'badge(runStatus(run.status, run.not_sent)), " ", runLabel(run)' in js   # its summary, in words too
    assert "Open the run of ${when(r.started)}: ${runLabel(r)}" in js              # what a screen reader hears
    assert not re.search(r"badge\((f\.last_status|last\.status|r\.status|run\.status)", js)


# ------------------------------------------------------------------ 24: running init again
def _feed(root):
    import yaml

    return yaml.safe_load((root / "feeds" / "chq.yaml").read_text(encoding="utf-8"))


def _set_enabled_by_hand(root, on: bool) -> None:
    path = root / "feeds" / "chq.yaml"
    text = path.read_text(encoding="utf-8")
    path.write_text(re.sub(r"(?m)^enabled: .*$", f"enabled: {'true' if on else 'false'}", text), encoding="utf-8")


@pytest.mark.parametrize("resume", [False, True])
def test_init_asks_before_resuming_a_feed_paused_by_hand(tmp_path, folio, monkeypatch, resume):
    """Regression: running init again set a feed paused by editing its file back to enabled without asking (only
    `feeds pause` was recognized)."""
    from sitekit import FOLIO_TEST_PASSWORD
    from test_fix_now import new_site_answers, rerun_answers

    from folio_exchange.wizard import ScriptedPrompter, run_wizard

    monkeypatch.setenv("FOLIO_PASSWORD", FOLIO_TEST_PASSWORD)
    root = tmp_path / "site"
    assert run_wizard(root, ScriptedPrompter(new_site_answers(folio.url))) == 0
    assert _feed(root)["enabled"] is True
    _set_enabled_by_hand(root, False)
    p = ScriptedPrompter(rerun_answers(resume=resume))
    assert run_wizard(root, p) == 0, "\n".join(p.transcript)
    assert _feed(root)["enabled"] is resume
    assert any("This feed was paused" in line and "Resume it now?" in line for line in p.transcript)


def test_init_asks_when_a_feed_init_paused_was_resumed_and_paused_again_by_hand(tmp_path, folio, monkeypatch):
    from sitekit import FOLIO_TEST_PASSWORD
    from test_fix_now import new_site_answers, rerun_answers

    from folio_exchange import delivery
    from folio_exchange.cli import main
    from folio_exchange.wizard import ScriptedPrompter, run_wizard

    monkeypatch.setenv("FOLIO_PASSWORD", FOLIO_TEST_PASSWORD)

    def unreachable(d):
        raise OSError("the share is offline")

    monkeypatch.setattr(delivery, "check_delivery", unreachable)        # init keeps the feed paused itself
    root = tmp_path / "site"
    assert run_wizard(root, ScriptedPrompter(new_site_answers(folio.url))) == 0
    assert _feed(root)["enabled"] is False
    monkeypatch.setattr(delivery, "check_delivery", lambda d: [])
    assert main(["-s", str(root), "feeds", "resume", "chq"]) == 0
    _set_enabled_by_hand(root, False)
    p = ScriptedPrompter(rerun_answers(resume=False))
    assert run_wizard(root, p) == 0, "\n".join(p.transcript)
    assert _feed(root)["enabled"] is False


def _with_saved_key(root):
    """The feed as the page leaves it after "Use a private key": SFTP with keys/chq.key."""
    from sitekit import write_yaml

    raw = _feed(root)
    raw["delivery"] = {"transport": "sftp", "host": "h.example", "port": 22, "username": "u", "remote_dir": ".",
                       "host_key_fingerprint": "SHA256:" + "k" * 43, "secret": "keyring",
                       "private_key": "keys/chq.key"}
    write_yaml(root / "feeds" / "chq.yaml", raw)
    key = root / "keys" / "chq.key"
    key.parent.mkdir(exist_ok=True)
    key.write_text("not a real key\n", encoding="utf-8")
    return key


@pytest.mark.parametrize("transport", [("local", "drop"), ("none",)])
def test_init_removes_the_saved_key_when_the_feed_stops_using_it(tmp_path, folio, monkeypatch, transport):
    """Regression: the settings form removes keys/<feed>.key when the delivery changes to a folder or to none,
    and init left it on disk."""
    from sitekit import FOLIO_TEST_PASSWORD
    from test_fix_now import new_site_answers, rerun_answers

    from folio_exchange.wizard import ScriptedPrompter, run_wizard

    monkeypatch.setenv("FOLIO_PASSWORD", FOLIO_TEST_PASSWORD)
    root = tmp_path / "site"
    assert run_wizard(root, ScriptedPrompter(new_site_answers(folio.url))) == 0
    key = _with_saved_key(root)
    p = ScriptedPrompter(rerun_answers(transport=transport))
    assert run_wizard(root, p) == 0, "\n".join(p.transcript)
    d = _feed(root)["delivery"]
    assert d["transport"] == transport[0] and "private_key" not in d
    assert not key.exists()


# ------------------------------------------------------------------ 24: check probes what the enabled feeds need
def test_check_probes_only_what_the_enabled_feeds_need(site, monkeypatch, capsys):
    """Regression: `check` probed the reads of paused feeds too; the page and design.md say enabled feeds only. A
    feed named on the command line is probed even when paused, since the person asked for it."""
    import yaml
    from sitekit import make_feed, write_yaml

    from folio_exchange import cli
    from folio_exchange.config import BUNDLED_RECIPES

    data = yaml.safe_load((BUNDLED_RECIPES / "chq-academic" / "1.0.0.yaml").read_text(encoding="utf-8"))
    data["version"] = "2.0.0"
    data["changelog"] = [{"version": "2.0.0", "date": "2026-12-07", "changes": "No MARC"}]
    data["reads"] = [r for r in data["reads"] if r != "marc"]
    write_yaml(site / "recipes" / "chq-academic" / "2.0.0.yaml", data)
    make_feed(site, "nomarc", uses="chq-academic@^2.0", file_prefix="nomarc")
    assert cli.main(["-s", str(site), "feeds", "pause", "chq"]) == 0   # chq-academic 1.0 reads MARC
    asked = []
    real = cli.probe
    monkeypatch.setattr(cli, "probe", lambda client, names: asked.append(set(names)) or real(client, names))
    assert cli.main(["-s", str(site), "check"]) == 0, capsys.readouterr()
    assert cli.main(["-s", str(site), "check", "chq"]) == 0
    assert "marc" not in asked[0] and asked[0] == set(data["reads"])
    assert "marc" in asked[1]


# ------------------------------------------------------------------ the app's "Register the scheduled task…"
@needs_qt
def test_a_task_of_another_site_is_named_in_the_app_and_no_console_opens(qtbot, site, monkeypatch):
    """Regression: the refusal (schedule.task_clash) was printed in a console window that closed at once, and
    the app said only "The task wasn't registered (exit code 1)"."""
    from test_desktop_setup import LONG, click, window

    from folio_exchange import schedule, siteops

    clash = ("The scheduled task \"FOLIO-Exchange site\" already runs the site in D:\\Other\\site, whose folder "
             "has the same name as this one. Registering would replace it and stop that site's feeds and alerts, "
             "so nothing was changed.")
    asked = []
    monkeypatch.setattr(siteops, "task_registered", lambda root, run=None: False)
    monkeypatch.setattr(schedule, "task_clash", lambda root, run=None: asked.append(root) or clash)
    w = window(qtbot, site)
    w.options.set_platform(windows=True)
    w.start_console = lambda exe, args, folder: pytest.fail("a console opened for a registration that is refused")
    w.select("options")
    click(qtbot, w.options.register_button)
    qtbot.waitUntil(lambda: not w.registering and w.options.register_result.text() == clash, timeout=LONG)
    assert asked == [w.site_root]
    assert w.options.register_button.isEnabled()                       # it can be tried again after a rename

    def broken(root, run=None):
        raise OSError("schtasks is missing")

    monkeypatch.setattr(schedule, "task_clash", broken)
    click(qtbot, w.options.register_button)
    qtbot.waitUntil(lambda: not w.registering and "Couldn't check Task Scheduler" in
                    w.options.register_result.text(), timeout=LONG)


# ------------------------------------------------------------------ 25: docs against code
def _design() -> str:
    from pathlib import Path

    return (Path(__file__).parent.parent / "docs" / "design.md").read_text(encoding="utf-8")


def test_design_lists_every_write_default_and_every_reserved_feed_name():
    """Regression: design.md's site.yaml "with every default" left out writes.check_permissions, and its reserved
    feed names left out folio-write."""
    import yaml

    from folio_exchange.config import SITE_DEFAULTS
    from folio_exchange.recipe import RESERVED_FEED_NAMES

    text = _design()
    block = text[text.index("`site.yaml` with every default"):]
    block = block[block.index("```yaml") + len("```yaml"):]
    shown = yaml.safe_load(block[:block.index("```")])
    assert shown["writes"] == SITE_DEFAULTS["writes"]
    names = text[text.index("`feeds/<name>.yaml`; the feed's name"):]
    names = names[:names.index(")")].split(", and not a name Windows keeps")[0]     # device names follow the list
    assert set(re.findall(r"`([a-z-]+)`", names)) == RESERVED_FEED_NAMES


def test_the_example_site_file_doesnt_forbid_the_read_account_for_writing():
    """A separate write account is recommended, not required (writes/account.py accepts folio.username)."""
    from pathlib import Path

    text = (Path(__file__).parent.parent / "examples" / "site.yaml").read_text(encoding="utf-8")
    assert "never folio.username" not in text and "one of its own is recommended" in text


@pytest.mark.parametrize(("before", "after"), [
    ("enabled: true   # paused at the vendor's request\n", "enabled: false   # paused at the vendor's request\n"),
    ("enabled : true\n", "enabled: false\n"),
    ("enabled\t: true # why\n", "enabled: false # why\n"),
    ("enabled: # set by feeds pause\n", "enabled: false # set by feeds pause\n"),
    ("enabled: 'a # b'  # kept\n", "enabled: false  # kept\n"),
    ('enabled: "say \\"#\\""\n', "enabled: false\n"),
    ("enabled: it's#not a comment\n", "enabled: false\n"),
    ("enabled_too: true\n", "enabled_too: true\nenabled: false\n"),
])
def test_rewrite_key_keeps_the_comment_on_the_line(tmp_path, before, after):
    """Regression: rewrite_key dropped a comment at the end of the line, and missed `enabled : true`, adding a
    second enabled line below it (the last one wins when the file is read, but the file then says both)."""
    from folio_exchange.config import rewrite_key

    path = tmp_path / "feed.yaml"
    path.write_text(f"# the feed\nuses: chq-academic@^1.0\n{before}schedule: weekly\n", encoding="utf-8")
    rewrite_key(path, "enabled", "false")
    expected = f"# the feed\nuses: chq-academic@^1.0\n{after}schedule: weekly\n"
    if before.startswith("enabled_too"):
        expected = "# the feed\nuses: chq-academic@^1.0\nenabled_too: true\nschedule: weekly\nenabled: false\n"
    assert path.read_text(encoding="utf-8") == expected


# ------------------------------------------------------------------ 25: dead code
def test_code_nothing_used_is_gone():
    """errors.HeldForRelease was never raised (held runs end with a status, not an exception), though cli.main
    still mapped it to exit code 2; ui.App._ready was never called."""
    from folio_exchange import errors, ui

    assert not hasattr(errors, "HeldForRelease") and not hasattr(ui.App, "_ready")


def test_a_failed_safety_check_still_exits_2(site, monkeypatch):
    from folio_exchange import cli
    from folio_exchange.errors import FxError, SafetyCheckFailed

    for exc, code in ((SafetyCheckFailed("The item count fell below 90% of the last delivery."), 2),
                      (FxError("Something else."), 1)):
        def raising(args, exc=exc):
            raise exc

        monkeypatch.setitem(cli.HANDLERS, "check", raising)
        assert cli.main(["-s", str(site), "check"]) == code
