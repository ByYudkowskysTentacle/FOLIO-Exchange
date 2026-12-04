"""W4: ``write undo`` from the change log, the example job, and the operator guide."""
from __future__ import annotations

import shutil
from pathlib import Path

import pytest
import yaml
from writekit import DATE_ADDED, LAST_CHECKOUT, U, add_pilot_note_types, write_job, write_values

from folio_exchange.cli import main
from folio_exchange.config import load_site
from folio_exchange.writes import account, engine, undo
from folio_exchange.writes.log import WriteLog

ROOT = Path(__file__).parents[1]
JOB = "legacy-history"


@pytest.fixture
def typed(monkeypatch):
    answers = {"text": JOB}
    monkeypatch.setattr("builtins.input", lambda prompt="": answers["text"])
    return answers


def write(site, *args) -> int:
    return main(["-s", str(site), "write", *args])


def puts(folio) -> list[dict]:
    return [w for w in folio.writes if w["method"] == "PUT"]


def runs(site) -> list[dict]:
    with WriteLog(load_site(site).writes_path) as wl:
        return list(reversed(wl.runs(limit=100)))


def changes(site, run: int) -> dict[str, dict]:
    with WriteLog(load_site(site).writes_path) as wl:
        return {c["record_id"]: c for c in wl.changes(run)}


# ------------------------------------------------------------------ the pilot, undone
def test_the_pilot_is_undone_run_by_run(pilot, folio, typed, capsys):
    old_23 = list(folio.find("items", U(23))["notes"])
    write(pilot, "preview", JOB)
    write(pilot, "apply", JOB, "--limit", "1")       # run 2: it21
    write(pilot, "apply", JOB)                       # run 3: it22, it23
    assert [r["kind"] for r in runs(pilot)] == ["preview", "apply", "apply"]
    capsys.readouterr()

    assert write(pilot, "undo", "3") == 0
    out = capsys.readouterr().out
    assert "Undo of run 3 (legacy-history" in out and "Will change back:  2" in out
    assert "This changes 2 records back in FOLIO" in out and "Undone:                2" in out
    assert folio.find("items", U(22))["notes"] == []
    assert folio.find("items", U(23))["notes"] == old_23                 # its own notes stay
    assert len(folio.find("items", U(21))["notes"]) == 2                  # another run's: untouched
    undo_run = runs(pilot)[-1]
    assert undo_run["kind"] == "undo" and undo_run["of_run"] == 3 and undo_run["outcome"] == "finished"
    assert {c["status"] for c in changes(pilot, undo_run["id"]).values()} == {"undone"}

    assert write(pilot, "undo", "3") == 0                                 # nothing left of it
    assert "Nothing of run 3 is left to undo." in capsys.readouterr().out
    assert write(pilot, "undo", "2") == 0
    assert folio.find("items", U(21))["notes"] == []
    assert write(pilot, "preview", JOB) == 0                              # and it could be applied again
    assert "Will change:      3" in capsys.readouterr().out


def test_undo_leaves_what_a_person_changed_since(pilot, folio, typed, capsys):
    write(pilot, "preview", JOB)
    write(pilot, "apply", JOB)

    def staff_edit(r):          # a person deleted one of the run's notes and typed one of their own
        r["notes"] = [n for n in r["notes"] if n["itemNoteTypeId"] != LAST_CHECKOUT]
        r["notes"].append({"itemNoteTypeId": DATE_ADDED, "note": "checked by hand", "staffOnly": True})
    folio.edit("items", U(21), staff_edit)
    capsys.readouterr()
    assert write(pilot, "undo", "2") == 0
    notes = folio.find("items", U(21))["notes"]
    assert notes == [{"itemNoteTypeId": DATE_ADDED, "note": "checked by hand", "staffOnly": True}]
    folder = sorted((pilot / "write-runs" / JOB).glob("undo-2-*"))[-1]
    assert "isn't there any more" in (folder / "preview.csv").read_text(encoding="utf-8-sig")


FIELD_JOB = """\
job: volumes
record_type: item
match: {key: hrid, column: hrid}
input: {file: inputs/volumes.csv}
operations:
  - set_field: {field: volume, from: volume}
  - set_field: {field: copyNumber, from: copy}
  - add_statistical_code: {value: LEGACY}
"""


def test_a_field_goes_back_only_when_it_still_holds_the_runs_value(pilot, folio, monkeypatch, capsys):
    monkeypatch.setattr("builtins.input", lambda prompt="": "volumes")
    write_job(pilot, FIELD_JOB)
    write_values(pilot, [["hrid", "volume", "copy"], ["it21", "v.1", ""], ["it22", "v.3", "c.1"],
                         ["it23", "v.4", ""]], rel="inputs/volumes.csv")
    assert write(pilot, "preview", "volumes") == 0
    assert write(pilot, "apply", "volumes") == 0
    assert folio.find("items", U(22))["volume"] == "v.3" and folio.find("items", U(22))["copyNumber"] == "c.1"
    folio.edit("items", U(23), lambda r: r.update(volume="v.44"))        # a person's correction
    capsys.readouterr()
    assert write(pilot, "undo", "2") == 0
    out = capsys.readouterr().out
    it21, it22, it23 = (folio.find("items", U(n)) for n in (21, 22, 23))
    assert "volume" not in it21 and it21["copyNumber"] == "1"            # it had no volume: taken away again
    assert it22["volume"] == "v.2" and "copyNumber" not in it22
    assert it23["volume"] == "v.44"                                      # left as the person set it
    assert all(not r.get("statisticalCodeIds") for r in (it21, it22))
    assert it23["statisticalCodeIds"] == []                              # the code it added still came off
    rows = changes(pilot, runs(pilot)[-1]["id"])
    assert rows[U(23)]["status"] == "undone" and "left as it is" in rows[U(23)]["message"]
    assert "Undone:                3" in out


def test_notes_a_run_removed_come_back(pilot, folio, monkeypatch):
    monkeypatch.setattr("builtins.input", lambda prompt="": "tidy")
    folio.edit("items", U(21), lambda r: r.update(notes=[{"itemNoteTypeId": DATE_ADDED, "note": "a"},
                                                         {"itemNoteTypeId": DATE_ADDED, "note": "b"}]))
    write_job(pilot, "job: tidy\nrecord_type: item\nmatch: {key: id, column: id}\ninput: {file: inputs/tidy.csv}\n"
                     "operations:\n  - replace_note: {type: Legacy date added, from: text}\n")
    write_values(pilot, [["id", "text"], [U(21), "c"]], rel="inputs/tidy.csv")
    write(pilot, "preview", "tidy")
    write(pilot, "apply", "tidy")
    assert [n["note"] for n in folio.find("items", U(21))["notes"]] == ["c"]
    assert write(pilot, "undo", "2") == 0
    assert [n["note"] for n in folio.find("items", U(21))["notes"]] == ["a", "b"]


def test_every_one_of_several_identical_notes_comes_back(pilot, folio, monkeypatch):
    """Regression: undo put back one note where a run had removed two that read the same."""
    monkeypatch.setattr("builtins.input", lambda prompt="": "tidy")
    twice = [{"itemNoteTypeId": DATE_ADDED, "note": "a", "staffOnly": True},
             {"itemNoteTypeId": DATE_ADDED, "note": "a", "staffOnly": True},
             {"itemNoteTypeId": LAST_CHECKOUT, "note": "kept"}]
    folio.edit("items", U(21), lambda r: r.update(notes=[dict(n) for n in twice]))
    write_job(pilot, "job: tidy\nrecord_type: item\nmatch: {key: id, column: id}\ninput: {file: inputs/tidy.csv}\n"
                     "operations:\n  - replace_note: {type: Legacy date added, from: text}\n")
    write_values(pilot, [["id", "text"], [U(21), "a"]], rel="inputs/tidy.csv")
    write(pilot, "preview", "tidy")
    write(pilot, "apply", "tidy")
    assert [n["note"] for n in folio.find("items", U(21))["notes"]] == ["kept", "a"]
    assert write(pilot, "undo", "2") == 0
    assert folio.find("items", U(21))["notes"] == twice                # each back where it was


@pytest.mark.parametrize("operation, cell", [("replace_note: {type: Legacy date added, from: text}", "c"),
                                             ("remove_note: {type: Legacy date added, from: text}", "a")])
def test_an_undone_run_can_be_applied_again(pilot, folio, monkeypatch, capsys, operation, cell):
    """Regression: undo put removed notes back at the end, so the notes were the same in a new order, and an
    apply of the same preview again skipped the record as changed since preview."""
    monkeypatch.setattr("builtins.input", lambda prompt="": "tidy")
    notes = [{"itemNoteTypeId": DATE_ADDED, "note": "a", "staffOnly": True},
             {"itemNoteTypeId": LAST_CHECKOUT, "note": "kept"},
             {"itemNoteTypeId": DATE_ADDED, "note": "b", "staffOnly": True}]
    folio.edit("items", U(21), lambda r: r.update(notes=[dict(n) for n in notes]))
    write_job(pilot, "job: tidy\nrecord_type: item\nmatch: {key: id, column: id}\ninput: {file: inputs/tidy.csv}\n"
                     f"operations:\n  - {operation}\n")
    write_values(pilot, [["id", "text"], [U(21), cell]], rel="inputs/tidy.csv")
    write(pilot, "preview", "tidy")
    assert write(pilot, "apply", "tidy") == 0
    assert folio.find("items", U(21))["notes"] != notes
    assert write(pilot, "undo", "2") == 0
    assert folio.find("items", U(21))["notes"] == notes
    capsys.readouterr()
    assert write(pilot, "apply", "tidy") == 0
    out = capsys.readouterr().out
    assert "Applied:               1" in out and "Changed since preview" not in out


def test_reverse_counts_the_notes_still_there():
    a = {"itemNoteTypeId": DATE_ADDED, "note": "a", "staffOnly": False}
    steps = [{"kind": "remove_note", "outcome": "change", "field": "notes", "detail": {"removed": [a, a, a]}}]
    w = undo.reverse({"notes": [dict(a)]}, steps)             # a person put one back already
    assert w.after == {"notes": [a, a, a]}


def test_a_change_logged_without_places_still_comes_back():
    a, b = ({"itemNoteTypeId": DATE_ADDED, "note": x, "staffOnly": True} for x in "ab")
    steps = [{"kind": "remove_note", "outcome": "change", "field": "notes", "detail": {"removed": [a]}}]
    assert undo.reverse({"notes": [dict(b)]}, steps).after == {"notes": [b, a]}
    steps[0]["detail"]["at"] = [0]
    assert undo.reverse({"notes": [dict(b)]}, steps).after == {"notes": [a, b]}


# ------------------------------------------------------------------ what undo refuses
def test_undo_refuses_what_isnt_an_apply_of_this_site(pilot, folio, typed, capsys):
    assert write(pilot, "undo", "1") == 1
    assert "no write runs to undo" in capsys.readouterr().err
    write(pilot, "preview", JOB)
    assert write(pilot, "undo", "1") == 1
    assert "Run 1 is a preview, not an apply" in capsys.readouterr().err
    assert write(pilot, "undo", "7") == 1
    assert "There's no write run 7" in capsys.readouterr().err
    write(pilot, "apply", JOB)
    data = yaml.safe_load((pilot / "site.yaml").read_text(encoding="utf-8"))
    data["folio"]["tenant"] = "other"
    (pilot / "site.yaml").write_text(yaml.safe_dump(data), encoding="utf-8")
    assert write(pilot, "undo", "2") == 1
    assert "wrote to" in capsys.readouterr().err and len(puts(folio)) == 3


def test_undo_needs_the_jobs_name_typed(pilot, folio, typed, capsys):
    write(pilot, "preview", JOB)
    write(pilot, "apply", JOB)
    typed["text"] = "undo"
    assert write(pilot, "undo", "2") == 1
    assert "Nothing was changed." in capsys.readouterr().out
    assert len(puts(folio)) == 3 and len(folio.find("items", U(21))["notes"]) == 2


def test_undo_leaves_a_record_changed_after_its_preview_and_a_new_undo_gets_it(pilot, folio, typed):
    """Someone edits a record between undo's preview and its save: that undo leaves the record as it is, and a new
    undo, which reads it as it now is, takes out just the run's own note."""
    write(pilot, "preview", JOB)
    write(pilot, "apply", JOB)
    s = load_site(pilot)
    client = account.client_for(s)
    with engine.locked(s):
        plan = undo.prepare(s, 2, client)
        folio.edit("items", U(22), lambda r: r["notes"].append({"itemNoteTypeId": DATE_ADDED, "note": "new"}))
        result = undo.apply(s, plan, client)
    assert result.outcome == "finished" and result.counts == {"undone": 2, "unchanged": 0, "skipped": 1,
                                                              "conflict": 0, "failed": 0}
    assert len(folio.find("items", U(22))["notes"]) == 2 and folio.find("items", U(21))["notes"] == []
    with engine.locked(s):
        result = undo.apply(s, undo.prepare(s, 2, client), client)
    assert result.outcome == "finished" and result.counts["undone"] == 1
    assert folio.find("items", U(22))["notes"] == [{"itemNoteTypeId": DATE_ADDED, "note": "new"}]


def test_an_undo_asked_to_stop_carries_on_later_with_records_as_they_then_are(pilot, folio, typed):
    write(pilot, "preview", JOB)
    write(pilot, "apply", JOB)
    s = load_site(pilot)
    client = account.client_for(s)
    with engine.locked(s):
        plan = undo.prepare(s, 2, client)
        folio.edit("items", U(22), lambda r: r["notes"].append({"itemNoteTypeId": DATE_ADDED, "note": "new"}))
        result = undo.apply(s, plan, client, stop=lambda: len(puts(folio)) >= 4)
    assert result.outcome == "stopped" and result.counts == {"undone": 1, "unchanged": 0, "skipped": 0,
                                                             "conflict": 0, "failed": 0}
    with engine.locked(s):
        result = undo.apply(s, undo.prepare(s, 2, client), client)
    assert result.outcome == "finished" and result.counts["undone"] == 2
    assert folio.find("items", U(22))["notes"] == [{"itemNoteTypeId": DATE_ADDED, "note": "new"}]
    assert folio.find("items", U(21))["notes"] == []


def test_undo_goes_in_the_sites_audit_log(pilot, typed):
    from folio_exchange.history import History

    write(pilot, "preview", JOB)
    write(pilot, "apply", JOB)
    write(pilot, "undo", "2")
    with History(load_site(pilot).history_path) as h:
        names = [a["action"] for a in reversed(h.audit_log(20))]
    assert names[-2:] == ["write undo started", "write undo"]


# ------------------------------------------------------------------ the example job and the guide
def test_the_example_job_loads_and_previews_against_the_mock(wsite, folio):
    import jsonschema
    from test_schemas import schema

    from folio_exchange.writes.inputs import read_values
    from folio_exchange.writes.job import load_job

    data = yaml.safe_load((ROOT / "examples" / "write-jobs" / "legacy-history.yaml").read_text(encoding="utf-8"))
    jsonschema.validate(data, schema("write-job"))
    shutil.copytree(ROOT / "examples" / "write-jobs", wsite / "write-jobs")
    add_pilot_note_types(folio)
    s = load_site(wsite)
    job = load_job(s, JOB)
    assert [r.key for r in read_values(job).rows][:1] == ["5b0f6e2a-1c3d-4e5f-8a9b-0c1d2e3f4a51"]
    from folio_exchange.writes import preview

    pv = preview.run_preview(s, job, account.client_for(s))
    assert pv.counts == {"not_found": 3}                                  # made-up IDs: in no FOLIO


def test_the_example_data_is_made_up():
    text = (ROOT / "examples" / "write-jobs" / "inputs" / "legacy-history.csv").read_text(encoding="utf-8")
    assert "00000000-0000-0000-0000" not in text and "@" not in text


def test_the_guide_covers_every_write_command():
    from folio_exchange.writes.cli import HANDLERS

    guide = (ROOT / "docs" / "writes.md").read_text(encoding="utf-8")
    for action in HANDLERS:
        assert f"folio-exchange write {action}" in guide, action
    assert "—" not in guide
