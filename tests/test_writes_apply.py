"""W3: ``write apply`` with ``_version``, the change log, the limits, resume and ``--limit``, ``write log``, the audit
lines, and the updater's copy of ``writes.sqlite``."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest
from writekit import DATE_ADDED, LAST_CHECKOUT, PILOT_ROWS, WRITE_PASSWORD, U, turn_on, write_job, write_values

from folio_exchange.cli import main
from folio_exchange.config import load_site
from folio_exchange.errors import NewerData
from folio_exchange.history import History
from folio_exchange.writes import engine
from folio_exchange.writes.log import FORMAT, WriteLog

JOB = "legacy-history"
NOTES_21 = [{"itemNoteTypeId": DATE_ADDED, "note": "1998-03-15", "staffOnly": True},
            {"itemNoteTypeId": LAST_CHECKOUT, "note": "2019-11-02", "staffOnly": True}]


@pytest.fixture
def typed(monkeypatch):
    """What the person types at apply's confirmation (the job's name, unless a test says otherwise)."""
    answers = {"text": JOB}
    monkeypatch.setattr("builtins.input", lambda prompt="": answers["text"])
    return answers


def write(site, *args) -> int:
    return main(["-s", str(site), "write", *args])


def puts(folio) -> list[dict]:
    return [w for w in folio.writes if w["method"] == "PUT"]


def log_rows(site, run: int) -> list[dict]:
    with WriteLog(load_site(site).writes_path) as wl:
        return wl.changes(run)


def last_run(site) -> dict:
    with WriteLog(load_site(site).writes_path) as wl:
        return wl.runs(limit=1)[0]


# ------------------------------------------------------------------ the pilot: preview, a few, the rest, again
def test_the_pilot_applies_with_a_limit_resumes_and_then_has_nothing_left(pilot, folio, typed, no_sleep, capsys):
    assert write(pilot, "preview", JOB) == 0
    assert folio.writes == []
    assert write(pilot, "apply", JOB, "--limit", "1") == 0
    out = capsys.readouterr().out
    assert "This changes 1 item in FOLIO" in out and "the next 1 of 3 still to apply" in out
    assert "Applied:               1" in out and "2 changes are still to apply" in out
    assert [w["path"] for w in puts(folio)] == [f"/item-storage/items/{U(21)}"]
    assert puts(folio)[0]["body"]["_version"] == 1 and puts(folio)[0]["user"] == "fx-writer"
    it21 = folio.find("items", U(21))
    assert it21["notes"] == NOTES_21 and folio.version(U(21)) == 2
    assert it21["barcode"] == "B0001" and it21["effectiveLocationId"]     # the whole record went back
    first = last_run(pilot)
    assert first["outcome"] == "limit" and first["counts"]["applied"] == 1

    assert write(pilot, "apply", JOB) == 0                                 # resumes: the other two
    assert "Applied:               2" in capsys.readouterr().out
    assert [w["path"].rsplit("/", 1)[1] for w in puts(folio)] == [U(21), U(22), U(23)]
    assert [n["note"] for n in folio.find("items", U(22))["notes"]] == ["2001-07-30"]
    assert len(folio.find("items", U(23))["notes"]) == 4                  # its two old notes kept
    assert last_run(pilot)["outcome"] == "finished"

    assert write(pilot, "apply", JOB) == 0
    assert "Nothing to apply" in capsys.readouterr().out
    assert len(puts(folio)) == 3

    assert write(pilot, "preview", JOB) == 0                               # a second run changes nothing
    out = capsys.readouterr().out
    assert "Will change:      0" in out and "Already done:     3" in out and "write apply" not in out


@pytest.mark.parametrize("answer", ["", "legacy history", "LEGACY-HISTORY", "yes"])
def test_anything_but_the_jobs_name_changes_nothing(pilot, folio, typed, answer, capsys):
    write(pilot, "preview", JOB)
    typed["text"] = answer
    assert write(pilot, "apply", JOB) == 1
    assert "Nothing was changed." in capsys.readouterr().out and puts(folio) == []


def test_no_input_at_all_changes_nothing(pilot, folio, monkeypatch):
    write(pilot, "preview", JOB)

    def eof(prompt=""):
        raise EOFError
    monkeypatch.setattr("builtins.input", eof)
    assert write(pilot, "apply", JOB) == 1 and puts(folio) == []


def test_there_is_no_yes_flag(pilot, typed):
    with pytest.raises(SystemExit) as done:
        write(pilot, "apply", JOB, "--yes")
    assert done.value.code == 1


# ------------------------------------------------------------------ what apply refuses
def test_apply_needs_a_preview(pilot, typed, capsys):
    assert write(pilot, "apply", JOB) == 1
    assert "There's no preview of legacy-history" in capsys.readouterr().err


@pytest.mark.parametrize("change,words", [
    ("job", "The job file changed since the preview"),
    ("values", "The values file changed since the preview"),
    ("folio", "this site now connects to"),
    ("account", "the write account is now"),
    ("old", "more than 24 hours ago"),
])
def test_apply_refuses_a_preview_that_no_longer_holds(pilot, folio, typed, change, words, capsys):
    write(pilot, "preview", JOB)
    if change == "job":
        path = pilot / "write-jobs" / f"{JOB}.yaml"
        path.write_text(path.read_text(encoding="utf-8").replace("max_errors: 10", "max_errors: 9"), encoding="utf-8")
    elif change == "values":
        write_values(pilot, [*PILOT_ROWS, [U(24), "2000-01-01", ""]])
    elif change == "folio":
        import yaml
        data = yaml.safe_load((pilot / "site.yaml").read_text(encoding="utf-8"))
        data["folio"]["tenant"] = "other"
        (pilot / "site.yaml").write_text(yaml.safe_dump(data), encoding="utf-8")
    elif change == "account":
        folio.passwords["fx-writer2"] = WRITE_PASSWORD
        turn_on(pilot, username="fx-writer2")
    else:
        folder = engine.previews(load_site(pilot), JOB)[-1]
        plan = json.loads((folder / "plan.json").read_text(encoding="utf-8"))
        plan["created"] = (datetime.now(timezone.utc) - timedelta(hours=25)).isoformat(timespec="seconds")
        (folder / "plan.json").write_text(json.dumps(plan), encoding="utf-8")
    assert write(pilot, "apply", JOB) == 1
    assert words in capsys.readouterr().err and puts(folio) == []


def test_apply_needs_writing_turned_on(pilot, folio, typed, capsys):
    write(pilot, "preview", JOB)
    turn_on(pilot, enabled=False)
    assert write(pilot, "apply", JOB) == 1 and puts(folio) == []


def test_one_write_run_at_a_time(pilot, folio, typed, capsys):
    write(pilot, "preview", JOB)
    with engine.locked(load_site(pilot)):
        assert write(pilot, "apply", JOB) == 1
    assert "Another write run is in progress" in capsys.readouterr().err and puts(folio) == []


def test_the_write_lock_is_not_the_feeds_lock(pilot):
    from folio_exchange.lock import RunLock

    s = load_site(pilot)
    with RunLock(s.lock_path), engine.locked(s):
        pass


# ------------------------------------------------------------------ a conflict is never overwritten
def test_a_record_changed_since_the_preview_is_skipped(pilot, folio, typed, capsys):
    write(pilot, "preview", JOB)
    folio.edit("items", U(21), lambda r: r.setdefault("notes", []).append({"itemNoteTypeId": DATE_ADDED,
                                                                            "note": "typed by a person"}))
    assert write(pilot, "apply", JOB) == 0
    assert "Changed since preview: 1" in capsys.readouterr().out
    assert folio.find("items", U(21))["notes"] == [{"itemNoteTypeId": DATE_ADDED, "note": "typed by a person"}]
    rows = {r["record_id"]: r for r in log_rows(pilot, last_run(pilot)["id"])}
    assert rows[U(21)]["status"] == "skipped" and rows[U(21)]["message"] == "changed since preview"


def test_a_change_to_another_field_only_doesnt_stop_the_record(pilot, folio, typed):
    write(pilot, "preview", JOB)
    folio.edit("items", U(21), lambda r: r.update(volume="v.7"))           # untouched field: read again, fine
    assert write(pilot, "apply", JOB) == 0
    rec = folio.find("items", U(21))
    assert rec["volume"] == "v.7" and rec["notes"] == NOTES_21


def test_a_save_in_between_is_read_again_and_tried_once_more(pilot, folio, typed):
    write(pilot, "preview", JOB)
    edits = []

    def someone_saves(key, rid):
        if rid == U(21) and not edits:
            edits.append(rid)
            folio.edit(key, rid, lambda r: r.update(volume="v.8"))
    folio.before_put = someone_saves
    assert write(pilot, "apply", JOB) == 0
    rec = folio.find("items", U(21))
    assert rec["volume"] == "v.8" and rec["notes"] == NOTES_21              # their edit kept, ours added
    assert [w["body"]["_version"] for w in puts(folio) if U(21) in w["path"]] == [1, 2]


def test_two_saves_in_between_skip_the_record_as_a_conflict(pilot, folio, typed, capsys):
    write(pilot, "preview", JOB)

    def always(key, rid):
        if rid == U(21):
            folio.edit(key, rid, lambda r: r.update(volume=f"v.{folio.version(rid)}"))
    folio.before_put = always
    assert write(pilot, "apply", JOB) == 0
    assert "Saved by someone else: 1" in capsys.readouterr().out
    assert "notes" not in folio.find("items", U(21))
    rows = {r["record_id"]: r for r in log_rows(pilot, last_run(pilot)["id"])}
    assert rows[U(21)]["status"] == "conflict"
    assert rows[U(22)]["status"] == "applied" and rows[U(22)]["version_before"] == 1
    assert rows[U(22)]["version_after"] == 2


# ------------------------------------------------------------------ lost answers, failures and the stop limits
def test_a_lost_answer_is_read_back_never_sent_again(pilot, folio, typed):
    write(pilot, "preview", JOB)
    folio.drop_put = [True, False]          # it21 saved but unanswered; it22 dropped before saving
    assert write(pilot, "apply", JOB) == 0
    rows = {r["record_id"]: r for r in log_rows(pilot, last_run(pilot)["id"])}
    assert rows[U(21)]["status"] == "applied" and "read back" in rows[U(21)]["message"]
    assert rows[U(22)]["status"] == "failed" and "not saved" in rows[U(22)]["message"]
    assert [w["path"].rsplit("/", 1)[1] for w in puts(folio)] == [U(21), U(22), U(23)]   # each sent once
    assert write(pilot, "apply", JOB) == 0                                   # resume: it22 only
    assert [w["path"].rsplit("/", 1)[1] for w in puts(folio)][-1] == U(22)
    assert len(puts(folio)) == 4 and folio.find("items", U(22))["notes"]


def test_errors_stop_at_max_errors(pilot, folio, typed, capsys):
    write_job(pilot, (pilot / "write-jobs" / f"{JOB}.yaml").read_text(encoding="utf-8")
              .replace("max_errors: 10", "max_errors: 2"))
    write(pilot, "preview", JOB)
    folio.fail_put = [422, 422, 422]
    assert write(pilot, "apply", JOB) == 1
    assert "stopped after 2 errors (limits.max_errors)" in capsys.readouterr().out
    assert len(puts(folio)) == 2 and last_run(pilot)["outcome"] == "stopped"


def test_the_feeds_account_writes_and_says_so_each_time(pilot, folio, typed, capsys):
    """Without writes.username the feeds' account writes (an account of its own is recommended, not required),
    and every preview, apply and undo says so; the run names it."""
    turn_on(pilot, username=None)
    notice = "Writing as the feeds' account, fx_reader@diku."
    assert write(pilot, "preview", JOB) == 0
    assert capsys.readouterr().out.startswith(notice)
    assert write(pilot, "apply", JOB) == 0
    out = capsys.readouterr().out.splitlines()
    assert sum(line.startswith(notice) for line in out) == 1
    i = next(i for i, line in enumerate(out) if line.startswith(notice))
    assert out[i + 1].startswith("This changes 3 items in FOLIO") and "as fx_reader@diku" in out[i + 1]
    assert {w["user"] for w in puts(folio)} == {"fx_reader"}
    assert last_run(pilot)["write_account"] == "fx_reader@diku"
    with History(load_site(pilot).history_path) as h:
        assert {a["detail"]["account"] for a in h.audit_log(3)} == {"fx_reader@diku"}
    assert write(pilot, "undo", "2") == 0
    out = capsys.readouterr().out.splitlines()
    i = next(i for i, line in enumerate(out) if line.startswith(notice))
    assert out[i + 1].startswith("This changes 3 records back")


def test_a_finished_run_with_a_failure_isnt_reported_as_limited(pilot, folio, typed, capsys):
    """Regression: a record that failed was counted as left, so the run read "applied the first N (--limit)"."""
    write(pilot, "preview", JOB)
    folio.fail_put = [422]
    assert write(pilot, "apply", JOB) == 0
    out = capsys.readouterr().out
    assert "--limit" not in out and "still to apply" not in out and "Failed:" in out
    assert "To try the ones that didn't save again, run the same command." in out
    assert last_run(pilot)["outcome"] == "finished"
    assert write(pilot, "apply", JOB) == 0                     # and the same command tries it again
    assert len(puts(folio)) == 4


def test_five_failures_in_a_row_stop_the_run(pilot, folio, typed, capsys):
    rows_ = [PILOT_ROWS[0]] + [[U(n), "1998-03-15", ""] for n in range(21, 29)]
    write_values(pilot, rows_)
    write(pilot, "preview", JOB)
    folio.fail_put = [400] * 10
    assert write(pilot, "apply", JOB) == 1
    assert "stopped after 5 failures in a row" in capsys.readouterr().out and len(puts(folio)) == 5


def test_the_first_403_stops_the_run(pilot, folio, typed, capsys):
    write(pilot, "preview", JOB)
    folio.forbid.add("/item-storage/items/")
    assert write(pilot, "apply", JOB) == 1
    assert "stopped at a refusal from FOLIO (403" in capsys.readouterr().out
    assert len([r for r in log_rows(pilot, last_run(pilot)["id"]) if r["status"] == "failed"]) == 1


def test_asked_to_stop_it_finishes_the_record_and_resumes_later(pilot, folio, typed):
    write(pilot, "preview", JOB)
    s = load_site(pilot)
    from folio_exchange.writes import account

    job, folder, plan, _prev, _todo = engine.prepare(s, JOB)
    with engine.locked(s):
        result = engine.apply(s, job, folder, plan, account.client_for(s), stop=lambda: len(puts(folio)) >= 1)
    assert result.outcome == "stopped" and result.counts["applied"] == 1 and result.left == 2
    assert write(pilot, "apply", JOB) == 0 and len(puts(folio)) == 3


def test_it_keeps_to_max_per_second(pilot, folio):
    turn_on(pilot, max_per_second=2)
    from folio_exchange.writes import account, preview
    from folio_exchange.writes.job import load_job

    s = load_site(pilot)
    preview.run_preview(s, load_job(s, JOB), account.client_for(s))
    job, folder, plan, _prev, _todo = engine.prepare(s, JOB)
    now, slept = [10.0], []

    def sleep(seconds):
        slept.append(seconds)
        now[0] += seconds
    engine.apply(s, job, folder, plan, account.client_for(s), sleep=sleep, clock=lambda: now[0])
    assert slept == [0.5, 0.5]                      # three writes, half a second apart


# ------------------------------------------------------------------ the log, the audit and the updater's copy
def test_write_log_lists_runs_and_a_runs_changes_even_while_off(pilot, folio, typed, capsys):
    write(pilot, "preview", JOB)
    write(pilot, "apply", JOB)
    capsys.readouterr()
    turn_on(pilot, enabled=False)
    assert write(pilot, "log") == 0
    out = capsys.readouterr().out.splitlines()
    assert "apply   legacy-history (of run 1): finished. applied 3" in out[0]
    assert "preview legacy-history: finished. planned 3" in out[1] or "preview legacy-history: finished." in out[1]
    assert write(pilot, "log", "2") == 0
    detail = capsys.readouterr().out
    assert f"line 2: {U(21)}  applied" in detail and "as fx-writer@diku" in detail
    assert write(pilot, "log", "2", "--csv") == 0
    import csv
    import io
    rows = list(csv.DictReader(io.StringIO(capsys.readouterr().out)))
    assert [r["status"] for r in rows] == ["applied"] * 3
    assert json.loads(rows[0]["after"]) == {"notes": NOTES_21} and json.loads(rows[0]["before"]) == {"notes": None}
    assert write(pilot, "log", "99") == 1


def test_write_log_with_no_runs(site, capsys):
    assert write(site, "log") == 0 and "No write runs yet." in capsys.readouterr().out
    assert not load_site(site).writes_path.exists()


def test_previews_and_applies_go_in_the_sites_audit_log(pilot, typed):
    write(pilot, "preview", JOB)
    write(pilot, "apply", JOB, "--limit", "2")
    with History(load_site(pilot).history_path) as h:
        actions = [(a["action"], a["detail"]) for a in reversed(h.audit_log(20))]
    names = [a for a, _ in actions]
    assert names[-3:] == ["write preview", "write apply started", "write apply"]
    assert actions[-1][1]["counts"]["applied"] == 2 and actions[-1][1]["left"] == 1
    assert {d["account"] for _a, d in actions[-3:]} == {"fx-writer@diku"}          # the account that wrote


def test_the_log_keeps_touched_fields_only_and_no_secret(pilot, typed):
    write(pilot, "preview", JOB)
    write(pilot, "apply", JOB)
    raw = load_site(pilot).writes_path.read_bytes()
    assert WRITE_PASSWORD.encode() not in raw and b"B0001" not in raw      # no barcode: not a touched field
    with sqlite3.connect(load_site(pilot).writes_path) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == FORMAT


def test_a_newer_write_log_is_refused(pilot, typed, capsys):
    s = load_site(pilot)
    s.writes_path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(s.writes_path) as db:
        db.execute(f"PRAGMA user_version = {FORMAT + 1}")
    with pytest.raises(NewerData):
        WriteLog(s.writes_path)
    assert write(pilot, "preview", JOB) == 1 and "newer version" in capsys.readouterr().err


def test_a_run_left_running_is_marked_stopped(pilot, typed):
    s = load_site(pilot)
    with WriteLog(s.writes_path) as wl:
        wl.start(JOB, "apply", account="fx-writer@diku", folio="x", tenant="diku")
    write(pilot, "preview", JOB)
    write(pilot, "apply", JOB)
    with WriteLog(s.writes_path) as wl:
        assert wl.run(1)["outcome"] == "stopped"


def test_the_updater_copies_the_write_log(pilot, typed, tmp_path):
    from folio_exchange import selfupdate

    write(pilot, "preview", JOB)
    got = selfupdate.copy_sites([pilot], tmp_path / "copies")
    copy = selfupdate.site_copy_folder(tmp_path / "copies", pilot) / "writes.sqlite"
    assert got["copied"] == [str(pilot)] and copy.is_file()
    with sqlite3.connect(copy) as db:
        assert db.execute("SELECT count(*) FROM runs").fetchone()[0] == 1


# ------------------------------------------------------------------ regressions from the review of the first series
def test_apply_after_an_undo_applies_the_undone_records_again(pilot, folio, typed, capsys):
    """Regression: records an undo had reversed still counted as applied, so apply left them out and said every
    change was applied."""
    for n in (21, 22):
        folio.edit("items", U(n), lambda r: r.setdefault("notes", []))    # as FOLIO gives an item with no notes
    write(pilot, "preview", JOB)
    assert write(pilot, "apply", JOB, "--limit", "2") == 0                 # run 2: it21, it22
    assert write(pilot, "undo", "2") == 0                                  # run 3
    assert folio.find("items", U(21))["notes"] == []
    capsys.readouterr()
    assert write(pilot, "apply", JOB) == 0                                 # run 4: all three, not just it23
    out = capsys.readouterr().out
    assert "This changes 3 items in FOLIO" in out and "Applied:               3" in out
    assert folio.find("items", U(21))["notes"] == NOTES_21 and len(folio.find("items", U(22))["notes"]) == 1
    assert write(pilot, "apply", JOB) == 0
    assert "Nothing to apply" in capsys.readouterr().out
    assert write(pilot, "undo", "4") == 0 and folio.find("items", U(21))["notes"] == []


def test_apply_refuses_a_values_file_changed_while_it_asked_for_the_name(pilot, folio, monkeypatch, capsys):
    """Regression: the file was checked before the question and read again after it, with no second check."""
    write(pilot, "preview", JOB)

    def swap_then_type(prompt=""):
        write_values(pilot, [PILOT_ROWS[0], [U(21), "2011-11-11", ""], *PILOT_ROWS[2:]])
        return JOB
    monkeypatch.setattr("builtins.input", swap_then_type)
    assert write(pilot, "apply", JOB) == 1
    assert "The values file changed since the preview" in capsys.readouterr().err
    assert puts(folio) == [] and [r["kind"] for r in runs_of(pilot)] == ["preview"]


def runs_of(site) -> list[dict]:
    with WriteLog(load_site(site).writes_path) as wl:
        return list(reversed(wl.runs(limit=100)))


def cut_off_the_next_save(monkeypatch, after_saving: bool) -> None:
    """The next save ends as a second Ctrl+C or a killed program ends it: after FOLIO saved it, or before it was
    sent."""
    from folio_exchange.writes.client import WriteClient

    real, fired = WriteClient.request, []

    def request(self, method, path, **kw):
        if method == "PUT" and not fired:
            fired.append(path)
            if after_saving:
                real(self, method, path, **kw)
            raise KeyboardInterrupt
        return real(self, method, path, **kw)
    monkeypatch.setattr(WriteClient, "request", request)


@pytest.mark.parametrize("saved", [True, False])
def test_a_save_cut_off_is_in_the_log_and_the_next_run_settles_it(pilot, folio, typed, monkeypatch, capsys, saved):
    """Regression: a change was logged only after FOLIO answered, so one cut off in between was in FOLIO and not
    in the log, where undo couldn't find it."""
    write(pilot, "preview", JOB)
    cut_off_the_next_save(monkeypatch, saved)
    assert write(pilot, "apply", JOB) == 1
    out = capsys.readouterr().out
    assert "stopped at once" in out and "wasn't confirmed" in out
    [row] = log_rows(pilot, 2)
    assert row["record_id"] == U(21) and row["status"] == "unconfirmed" and row["after"] == {"notes": NOTES_21}
    assert len(puts(folio)) == (1 if saved else 0)

    assert write(pilot, "apply", JOB) == 0                                 # run 3: reads it21 back first
    out = capsys.readouterr().out
    assert "An earlier write run couldn't confirm every save" in out and f"Run 2, line 2 ({U(21)})" in out
    [row] = log_rows(pilot, 2)
    if saved:
        assert row["status"] == "applied" and row["version_after"] == 2 and "This changes 2 items" in out
        assert runs_of(pilot)[1]["counts"]["applied"] == 1
    else:
        assert row["status"] == "failed" and "not saved" in row["message"] and "This changes 3 items" in out
    assert [w["path"].rsplit("/", 1)[1] for w in puts(folio)] == [U(21), U(22), U(23)]      # each saved once
    assert folio.find("items", U(21))["notes"] == NOTES_21


def test_undo_reverses_a_save_that_was_cut_off(pilot, folio, typed, monkeypatch, capsys):
    folio.edit("items", U(21), lambda r: r.setdefault("notes", []))
    write(pilot, "preview", JOB)
    cut_off_the_next_save(monkeypatch, after_saving=True)
    assert write(pilot, "apply", JOB) == 1
    assert folio.find("items", U(21))["notes"] == NOTES_21                  # in FOLIO, and not yet logged applied
    capsys.readouterr()
    assert write(pilot, "undo", "2") == 0
    out = capsys.readouterr().out
    assert "Read back now" in out and "Will change back:  1" in out
    assert folio.find("items", U(21))["notes"] == []


def test_a_409_to_the_second_copy_of_a_save_that_landed_is_applied(pilot, folio, typed, no_sleep):
    """Regression: FOLIO saved the record, a gateway answered 503, the client sent it again and got 409; the record
    was then logged as skipped, "changed since preview", though this run had changed it."""
    write(pilot, "preview", JOB)
    folio.late_put = [503]
    assert write(pilot, "apply", JOB) == 0
    rows = {r["record_id"]: r for r in log_rows(pilot, last_run(pilot)["id"])}
    assert rows[U(21)]["status"] == "applied" and "409 to a second copy" in rows[U(21)]["message"]
    assert rows[U(21)]["after"] == {"notes": NOTES_21} and rows[U(21)]["version_after"] == 2
    assert folio.find("items", U(21))["notes"] == NOTES_21                  # once, not doubled
    assert [w["path"].rsplit("/", 1)[1] for w in puts(folio)] == [U(21), U(21), U(22), U(23)]
    assert last_run(pilot)["counts"]["applied"] == 3


def test_a_409_because_someone_made_the_same_change_is_already_done(pilot, folio, typed):
    write(pilot, "preview", JOB)
    fired = []

    def the_same_change(key, rid):
        if rid == U(21) and not fired:
            fired.append(rid)
            folio.edit(key, rid, lambda r: r.update(notes=[dict(n) for n in NOTES_21]))
    folio.before_put = the_same_change
    assert write(pilot, "apply", JOB) == 0
    rows = {r["record_id"]: r for r in log_rows(pilot, last_run(pilot)["id"])}
    assert rows[U(21)]["status"] == "unchanged" and "someone else saved the same change" in rows[U(21)]["message"]
    assert folio.find("items", U(21))["notes"] == NOTES_21


def test_a_lost_answer_that_cant_be_read_back_stays_unconfirmed(pilot, folio, typed, no_sleep, capsys):
    """It was logged as failed, and a later run then skipped the record as changed, so the log never had it."""
    write(pilot, "preview", JOB)
    folio.drop_put = [True]                 # it21 is saved, and the answer never comes

    def then_it_cant_be_read(key, rid):
        if rid == U(21):
            folio.forbid.add(f"/item-storage/items/{U(21)}")
    folio.before_put = then_it_cant_be_read
    assert write(pilot, "apply", JOB) == 0
    out = capsys.readouterr().out
    assert "Not confirmed:         1" in out and "Applied:               2" in out
    folio.before_put = None
    folio.forbid.clear()
    assert log_rows(pilot, 2)[0]["status"] == "unconfirmed"
    assert write(pilot, "apply", JOB) == 0
    assert "Nothing to apply" in capsys.readouterr().out
    assert log_rows(pilot, 2)[0]["status"] == "applied" and last_run(pilot)["counts"]["applied"] == 3
    assert [w["path"].rsplit("/", 1)[1] for w in puts(folio)].count(U(21)) == 1
