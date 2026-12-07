"""Recovery paths of the in-place update (findings 22 and 25 of the codebase review of 4 Dec 2026): a
program.failed left by an earlier rollback, site copies pruned only once the new ones exist, a build that times out
or a folder that can't be protected stopping with a sentence and its clean-up, a swap that can't start, Qt tested in
program.new before the swap, and constants kept in two modules that mustn't drift apart. PR 36's fixtures: a faked
GitHub, a throwaway key, a temporary install folder. Nothing real is installed or renamed."""
# Fixtures are imported from test_selfupdate, and test functions take them by name.
# ruff: noqa: F811
from __future__ import annotations

import os
from pathlib import Path

from test_selfupdate import (  # noqa: F401
    CALM,
    NEW,
    OLD,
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
