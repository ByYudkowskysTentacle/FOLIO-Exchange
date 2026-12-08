"""Recovery paths of the in-place update (findings 22 and 25 of the codebase review of 4 Dec 2026): a
program.failed left by an earlier rollback, site copies pruned only once the new ones exist, a build that times out
or a folder that can't be protected stopping with a sentence and its clean-up, a swap that can't start, Qt tested in
program.new before the swap, and constants kept in two modules that mustn't drift apart. PR 36's fixtures: a faked
GitHub, a throwaway key, a temporary install folder. Nothing real is installed or renamed."""
# Fixtures are imported from test_selfupdate, and test functions take them by name.
# ruff: noqa: F811
from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
from test_selfupdate import (  # noqa: F401
    CALM,
    NEW,
    OLD,
    Builder,
    FakeGitHub,
    Runner,
    a_site,
    fake_env,
    install,
    key,
    ready,
    release,
    run_prepare,
)

from folio_exchange import selfupdate, swaphelper
from folio_exchange.errors import FxError


def updates_dir(install) -> Path:
    return Path(install["root"]).parent / "app" / "updates"


# ------------------------------------------------------------------ 22a: a program.failed left from before
def test_a_rollback_goes_on_when_an_earlier_one_left_program_failed(install, ready):
    """Regression: the rename of the broken version to program.failed failed on the leftover, so the broken
    version stayed in program and the working one in program.outgoing."""
    root = Path(install["root"])
    fake_env(root / "program.failed", "0.2.5")                     # an earlier rollback couldn't delete it
    result = selfupdate.swap(ready, run=Runner(broken={"program"}), processes=lambda f: [], now=lambda: CALM,
                             sleep=lambda s: None)
    assert result["program"] == "old", result
    assert result["reason"].endswith("The old version was put back.")
    assert (root / "program" / "VERSION").read_text(encoding="utf-8") == OLD
    assert not (root / "program.failed").exists() and not (root / "program.outgoing").exists()


def test_a_leftover_program_failed_that_will_not_go_is_moved_past(install, ready, monkeypatch):
    root = Path(install["root"])
    leftover = root / "program.failed"
    fake_env(leftover, "0.2.5")
    remove = swaphelper._remove
    monkeypatch.setattr(swaphelper, "_remove", lambda p: False if Path(p) == leftover else remove(p))
    result = selfupdate.swap(ready, run=Runner(broken={"program"}), processes=lambda f: [], now=lambda: CALM,
                             sleep=lambda s: None)
    assert result["program"] == "old" and result["reason"].endswith("The old version was put back.")
    assert (root / "program" / "VERSION").read_text(encoding="utf-8") == OLD
    assert (leftover / "VERSION").read_text(encoding="utf-8") == "0.2.5"      # left as it was
    assert not (root / "program.failed.1").exists()                           # the new broken one, removed


def test_a_failed_rollback_names_the_folder_the_broken_version_went_to(install, ready):
    """A rollback that moved the broken version aside, then couldn't put the old one back, says where both are."""
    root = Path(install["root"])

    def rename(src, dst):
        if (Path(src).name, Path(dst).name) == ("program.outgoing", "program"):
            raise PermissionError(5, "Access is denied")
        os.rename(src, dst)

    result = selfupdate.swap(ready, run=Runner(broken={"program"}), rename=rename, processes=lambda f: [],
                             now=lambda: CALM, sleep=lambda s: None)
    assert result["program"] == "none"
    assert f"FOLIO-Exchange {NEW}, which didn't pass its check, is in {root / 'program.failed'}." in result["done"]
    assert (root / "program.outgoing" / "VERSION").read_text(encoding="utf-8") == OLD


# ------------------------------------------------------------------ 22b: older copies go only once new ones exist
def test_older_site_copies_stay_when_this_update_cannot_copy_a_site(install, key, a_site):
    """Regression: older downloads and site copies were deleted before the sites were copied again, so a copy that
    failed left no copy at all. docs/updates-inplace.md: deleted only after a new set is ready."""
    updates = updates_dir(install)
    older = updates / "from-0.1.0" / "lakeside"
    older.mkdir(parents=True)
    (older / "site.yaml").write_text("kept", encoding="utf-8")
    (updates / "0.1.0").mkdir()
    (a_site / "data" / "history.sqlite").write_bytes(b"this is not a database at all" * 10)
    result = run_prepare(install, key, FakeGitHub(release(key[0])), sites=[a_site])
    assert result["stage"] == "copy" and result["ok"] is False
    assert (older / "site.yaml").read_text(encoding="utf-8") == "kept"
    assert (updates / "0.1.0").is_dir()


def test_older_site_copies_go_once_the_new_ones_are_made(install, key, a_site):
    updates = updates_dir(install)
    (updates / "from-0.1.0").mkdir(parents=True)
    result = run_prepare(install, key, FakeGitHub(release(key[0])), sites=[a_site])
    assert result["ok"], result["reason"]
    assert not (updates / "from-0.1.0").exists()
    assert any((updates / f"from-{OLD}").iterdir())


# ------------------------------------------------------------------ 22c: errors that escaped prepare and start_swap
def test_a_build_step_that_takes_too_long_stops_with_a_sentence(tmp_path):
    def run(argv, **kw):
        raise subprocess.TimeoutExpired(argv, kw["timeout"])

    with pytest.raises(selfupdate.Stopped) as stopped:
        selfupdate.build_environment(Path("python"), tmp_path / "x.zip", tmp_path / "program.new", tmp_path,
                                     desktop=False, run=run)
    assert stopped.value.stage == "build"
    assert stopped.value.reason == "Making the new program folder took more than 30 minutes, so it was stopped."


def test_a_timeout_in_the_build_still_cleans_up(install, key):
    """Regression: subprocess.TimeoutExpired escaped prepare, so program.new was left and no sentence was given."""
    def builder(base_python, archive, target, work, *, desktop):
        fake_env(target, NEW)
        raise subprocess.TimeoutExpired(["pip"], 1800)

    result = run_prepare(install, key, FakeGitHub(release(key[0])), builder=builder)
    assert result["ok"] is False and result["stage"] == "build"
    assert result["reason"].startswith("The update stopped (") and result["reason"].endswith("Nothing was changed.")
    assert result["done"][-1] == f"FOLIO-Exchange {OLD} is still installed."
    assert not (Path(install["root"]) / "program.new").exists()


def test_an_updates_folder_that_cannot_be_protected_stops_with_a_sentence(install, key):
    """Regression: setupops._owner_only's FxError escaped prepare as a traceback."""
    def protect(path, *, folder=False):
        raise FxError("Could not limit who can read updates (Access is denied).")

    result = selfupdate.prepare(f"v{NEW}", key=key[1], install=install, current=OLD,
                                http=FakeGitHub(release(key[0])), builder=Builder(), run=Runner(), sites=(),
                                now=CALM, processes=lambda f: [], updates_dir=updates_dir(install), protect=protect)
    assert result["ok"] is False
    assert result["reason"] == ("The update stopped (Could not limit who can read updates (Access is denied)). "
                                "Nothing was changed.")


def test_a_plan_that_cannot_be_read_does_not_start_the_swap(tmp_path):
    plan = tmp_path / "plan.json"
    plan.write_text("{not json", encoding="utf-8")
    result = selfupdate.start_swap(plan, now=CALM, launch=pytest.fail)
    assert result["ok"] is False and result["stage"] == "swap" and result["program"] == "old"
    assert result["reason"].startswith("The update couldn't start (")
    assert result["reason"].endswith("Nothing was changed.")
    result = selfupdate.start_swap(tmp_path / "gone.json", now=CALM, launch=pytest.fail)
    assert result["ok"] is False and result["reason"].endswith("Nothing was changed.")


def test_a_launch_refused_for_other_reasons_removes_the_marker_too(install, ready):
    """Popen raises ValueError for arguments it refuses; only OSError was caught, so the marker stayed and every
    run skipped for an hour."""
    def launch(*a, **k):
        raise ValueError("embedded null byte")

    result = selfupdate.start_swap(ready, now=CALM, launch=launch)
    assert result == {"ok": False, "stage": "swap", "program": "old", "done": [], "left": [],
                      "reason": "The update couldn't start (embedded null byte). Nothing was changed."}
    root = Path(install["root"])
    assert not (root / "updating.json").exists()
    assert (root / "program" / "VERSION").read_text(encoding="utf-8") == OLD


def test_a_start_swap_that_raises_still_starts_the_closed_windows_again(tmp_path):
    """Regression: installing.install called start_swap with no try, so the windows and the tray it had closed
    stayed closed, and the person got a traceback."""
    from test_installing import Engine, Sockets, argv, run

    from folio_exchange.desktop import places, startup

    class Raising(Engine):
        def start_swap(self, plan, restart=()):
            raise FxError("The update's plan is from another version of FOLIO-Exchange.")

    other = tmp_path / "other"
    launched = []
    res = run(tmp_path / "own", Raising(sites=[other]), Sockets({places.instance_name(other): 1}),
              launched=launched)
    assert res["ok"] is False and res["stage"] == "swap"
    assert res["reason"] == ("Something went wrong, so the update didn't start. Nothing was changed. The details "
                             "are in the log.")
    assert launched == [argv(startup.app_command(other))]


# ------------------------------------------------------------------ 22d: Qt tested in program.new before the swap
def with_qt(install) -> None:
    (Path(install["program"]) / "Lib" / "site-packages" / "PySide6").mkdir()


def test_a_new_program_whose_qt_does_not_load_is_never_swapped_in(install, key):
    """Regression: only --version was checked, so a Qt that doesn't load was reported as "Updated". install.ps1
    tests the import; prepare now does too, before the swap, where a failure costs nothing."""
    with_qt(install)
    run = Runner(no_qt={"program.new"})
    result = run_prepare(install, key, FakeGitHub(release(key[0])), run=run)
    assert result["ok"] is False and result["stage"] == "check"
    assert result["reason"].startswith(f"FOLIO-Exchange {NEW} was built, but the desktop app's Qt doesn't load in "
                                       "it (ImportError: DLL load failed")
    assert result["reason"].endswith("Nothing was changed.")
    root = Path(install["root"])
    assert not (root / "program.new").exists()
    assert (root / "program" / "VERSION").read_text(encoding="utf-8") == OLD
    qt = [argv for argv in run.calls if argv[-2:] == ["-c", selfupdate.QT_IMPORT]]
    assert qt == [[str(swaphelper.env_python(root / "program.new")), "-I", "-X", "utf8", "-c", selfupdate.QT_IMPORT]]


def test_qt_is_tested_only_when_the_program_has_the_desktop_app(install, key):
    run = Runner(no_qt={"program.new"})
    assert run_prepare(install, key, FakeGitHub(release(key[0])), run=run)["ok"]
    assert not any(argv[-2:] == ["-c", selfupdate.QT_IMPORT] for argv in run.calls)
    with_qt(install)
    assert run_prepare(install, key, FakeGitHub(release(key[0])), run=Runner())["ok"]


def test_a_python_that_does_not_start_is_a_qt_problem(tmp_path):
    def run(argv, **kw):
        raise subprocess.TimeoutExpired(argv, kw["timeout"])

    assert selfupdate.qt_problem(run, tmp_path / "program.new").startswith("its Python didn't start (")


# ------------------------------------------------------------------ 25: a leftover program.new that won't go
def test_a_leftover_program_new_that_cannot_be_removed_is_said_plainly(install, key, monkeypatch):
    """The sentence for this was unreachable: shutil.rmtree raised before the check after it ran, so the person got
    "The update stopped ([WinError 5] …)" instead."""
    root = Path(install["root"])
    fake_env(root / "program.new", "0.2.9")
    remove = swaphelper._remove
    monkeypatch.setattr(swaphelper, "_remove", lambda p: False if Path(p) == root / "program.new" else remove(p))
    builder = Builder()
    result = run_prepare(install, key, FakeGitHub(release(key[0])), builder=builder)
    assert result["ok"] is False and result["stage"] == "build"
    assert result["reason"] == (f"{root / 'program.new'} is left from an earlier update and couldn't be removed. "
                                "Delete it, then try again.")
    assert builder.calls == []


# ------------------------------------------------------------------ 25: constants kept in two places
def test_the_constants_kept_in_two_modules_stay_the_same():
    """swaphelper.py imports nothing from the package (it runs from outside the program folder) and selfupdate.py
    never imports updates.py (the wiring passes the key in), so each keeps its own copy. They mustn't drift."""
    from folio_exchange import updates, updating

    assert swaphelper.MARKER == updating.MARKER == selfupdate.MARKER
    assert swaphelper.PROGRAM == updating.PROGRAM
    assert selfupdate.REPO == updates.REPO
    for tag in ["v0.3.0", "v10.20.30", "0.3.0", "v0.3", "v0.3.0-rc1", "v0.3.0\n", " v0.3.0", "V0.3.0", "", None,
                "v01.2.3", "vx.y.z"]:
        assert selfupdate.tag_version(tag) == updates.tag_version(tag), tag
    request = object()
    assert selfupdate._no_account(request) is request and updates._no_account(request) is request
