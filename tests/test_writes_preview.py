"""W2: write jobs, their values files, reference data, the operations on items, the capability check, and
``write preview``, which reads and changes nothing."""
from __future__ import annotations

import csv
import json

import pytest
from writekit import (
    DATE_ADDED,
    LAST_CHECKOUT,
    PILOT_JOB,
    PILOT_ROWS,
    WRITE_PASSWORD,
    U,
    turn_on,
    write_job,
    write_values,
)

from folio_exchange.cli import main
from folio_exchange.config import load_site
from folio_exchange.writes import account, ops, preview, refdata, registry
from folio_exchange.writes.inputs import read_values
from folio_exchange.writes.job import JobError, load_job


def run_preview(site) -> preview.Preview:
    s = load_site(site)
    return preview.run_preview(s, load_job(s, "legacy-history"), account.client_for(s))


def rows(pv: preview.Preview) -> list[dict]:
    with (pv.folder / "preview.csv").open(encoding="utf-8-sig", newline="") as fh:
        return list(csv.DictReader(fh))


def job_text(**changes) -> str:
    """The pilot job with some lines swapped: job_text(old="new")."""
    text = PILOT_JOB
    for old, new in changes.items():
        assert old.replace("_", " ") in text or old in text
        text = text.replace(old, new)
    return text


# ------------------------------------------------------------------ the pilot job's preview, record by record
def test_the_pilot_preview_is_right_record_by_record(pilot, folio, capsys):
    folio.requests.clear()
    assert main(["-s", str(pilot), "write", "preview", "legacy-history"]) == 0
    out = capsys.readouterr().out
    assert "Will change:      3" in out and "not found 1" in out and "Nothing was changed in FOLIO" in out
    assert "folio-exchange write apply legacy-history" in out
    assert not [r for r in folio.requests if not r.startswith(("GET", "POST /authn"))]
    assert folio.writes == []

    folder = next((pilot / "write-runs" / "legacy-history").iterdir())
    plan = json.loads((folder / "plan.json").read_text(encoding="utf-8"))
    by_key = {r["key"]: r for r in plan["records"]}
    it21 = by_key[U(21)]
    assert it21["outcome"] == "change" and it21["hrid"] == "it21" and it21["version"] == 1
    assert [s["detail"]["added"] for s in it21["steps"]] == [
        {"itemNoteTypeId": DATE_ADDED, "note": "1998-03-15", "staffOnly": True},
        {"itemNoteTypeId": LAST_CHECKOUT, "note": "2019-11-02", "staffOnly": True}]
    assert it21["digest"] == ops.digest({"notes": None})
    it22 = by_key[U(22)]                      # no last checkout: one note, the other step is "nothing"
    assert [s["outcome"] for s in it22["steps"]] == ["change", "nothing"]
    it23 = by_key[U(23)]                      # it has notes of other types already; they stay
    assert len(it23["after"]["notes"]) == 4 and it23["before"]["notes"] == folio.find("items", U(23))["notes"]
    assert by_key[U(99)]["outcome"] == "not_found" and by_key[U(99)]["id"] is None
    assert plan["job_digest"] and plan["values_digest"] and plan["folio"]["tenant"] == "diku"
    assert plan["write_account"] == "fx-writer@diku" and plan["touched"] == ["notes"]

    table = {r["item_id"]: r for r in csv.DictReader((folder / "preview.csv").open(encoding="utf-8-sig"))}
    assert table[U(21)]["outcome"] == "will change" and table[U(21)]["hrid"] == "it21"
    assert table[U(21)]["after"] == "1998-03-15 (staff only) | 2019-11-02 (staff only)"
    assert table[U(99)]["outcome"] == "not found" and "no item has ID" in table[U(99)]["why"]
    assert "Will change:      3" in (folder / "summary.txt").read_text(encoding="utf-8")


def test_a_second_preview_after_the_notes_are_there_changes_nothing(pilot, folio):
    def has_notes(r):
        r.setdefault("notes", []).extend([
            {"itemNoteTypeId": DATE_ADDED, "note": "1998-03-15", "staffOnly": True},
            {"itemNoteTypeId": LAST_CHECKOUT, "note": "2019-11-02", "staffOnly": True}])
    folio.edit("items", U(21), has_notes)
    pv = run_preview(pilot)
    by_key = {r["key"]: r for r in pv.records}
    assert by_key[U(21)]["outcome"] == "done" and pv.counts == {"change": 2, "done": 1, "not_found": 1}
    assert "already there" in [s["why"] for s in by_key[U(21)]["steps"]]


def test_a_note_that_isnt_staff_only_is_another_note(pilot, folio):
    folio.edit("items", U(21), lambda r: r.setdefault("notes", []).append(
        {"itemNoteTypeId": DATE_ADDED, "note": "1998-03-15", "staffOnly": False}))
    pv = run_preview(pilot)
    assert {r["key"]: r for r in pv.records}[U(21)]["outcome"] == "change"


def test_a_value_that_isnt_a_date_refuses_the_whole_record(pilot):
    rows_ = [r[:] for r in PILOT_ROWS]
    rows_[1][2] = "last spring"
    write_values(pilot, rows_)
    pv = run_preview(pilot)
    r = {r["key"]: r for r in pv.records}[U(21)]
    assert r["outcome"] == "refused" and "'last spring' isn't a date" in r["why"]
    assert r["after"] == r["before"]                       # nothing of it is applied, not even the good note
    assert pv.counts["refused"] == 1 and "Refused:          1" in "\n".join(pv.summary_lines())


def test_a_date_format_reads_dates_as_the_feed_will(pilot):
    write_job(pilot, job_text(**{"check: date\n  - add_note": "check: date\n      date_format: '%d/%m/%Y'\n  - add_note"}))
    rows_ = [r[:] for r in PILOT_ROWS]
    rows_[1][1] = "15/03/1998"
    write_values(pilot, rows_)
    pv = run_preview(pilot)
    assert {r["key"]: r for r in pv.records}[U(21)]["outcome"] == "change"


# ------------------------------------------------------------------ job files that can't be used
@pytest.mark.parametrize("change,words", [
    ({"record_type: item": "record_type: patron"}, "record_type: must be one of item, holdings, instance"),
    ({"limits:": "colour: red\nlimits:"}, "colour: unknown setting"),
    ({"key: id": "key: isbn"}, "match.key: must be one of id, hrid, barcode for a item"),
    ({"job: legacy-history": "job: another-name"}, "but the file is legacy-history.yaml"),
    ({"  - add_note:\n      type: Legacy last checkout": "  - stamp_record:\n      type: Legacy last checkout"},
     "'stamp_record' isn't an operation"),
    ({"from: date_added": "from: date_added\n      value: 1999-01-01"}, "not both"),
    ({"check: date\n  - add_note": "check: datetime\n  - add_note"}, "check: must be date"),
    ({"staff_only: true\n      check: date\n  - add_note": "staff_only: yes\n      check: date\n  - add_note"},
     "staff_only: must be true or false"),
    ({"max_records: 6000": "max_records: 0"}, "limits.max_records"),
    ({"file: inputs/legacy-history.csv": "file: inputs/legacy-history.xlsx"}, "must be a .csv file"),
    ({"  - add_note:\n      type: Legacy last checkout\n      from: last_checkout\n      staff_only: true\n"
      "      check: date\n": "  - set_field:\n      field: barcode\n      from: last_checkout\n"},
     "'barcode' isn't a field a job may set on a item"),
    ({"  - add_note:\n      type: Legacy last checkout\n      from: last_checkout\n      staff_only: true\n"
      "      check: date\n": "  - set_field:\n      field: status\n      value: Missing\n"}, "'status' isn't a field"),
    ({"  - add_note:\n      type: Legacy last checkout\n      from: last_checkout\n      staff_only: true\n"
      "      check: date\n": "  - set_field:\n      field: holdingsRecordId\n      from: last_checkout\n"},
     "'holdingsRecordId' isn't a field"),
    ({"  - add_note:\n      type: Legacy last checkout\n      from: last_checkout\n      staff_only: true\n"
      "      check: date\n": "  - add_note:\n      type: Legacy last checkout\n      staff_only: true\n"},
     "needs from (a column of the values file) or value"),
    ({"limits:": "token: abc\nlimits:"}, "secrets never go in files"),
])
def test_a_job_that_cant_be_used_stops_before_folio_is_asked(pilot, folio, change, words):
    write_job(pilot, job_text(**change), name="legacy-history")
    folio.requests.clear()
    with pytest.raises(JobError, match=words.replace("(", r"\(").replace(")", r"\)").replace(".", r"\.")):
        load_job(load_site(pilot), "legacy-history")
    assert folio.requests == []


def test_every_operation_kind_is_on_the_schema():
    from test_schemas import schema

    from folio_exchange.writes import job

    s = schema("write-job")
    assert set(s["properties"]) == job.JOB_KEYS
    assert set(s["properties"]["operations"]["items"]["properties"]) == set(job.OPERATIONS)


def test_the_example_jobs_match_the_schema():
    import jsonschema
    import yaml
    from test_schemas import schema

    jsonschema.validate(yaml.safe_load(PILOT_JOB), schema("write-job"))


def test_a_missing_job_names_the_ones_there(pilot, capsys):
    assert main(["-s", str(pilot), "write", "preview", "no-such-job"]) == 1
    err = capsys.readouterr().err
    assert "No write job named 'no-such-job'" in err and "legacy-history" in err
    assert main(["-s", str(pilot), "write", "preview", "../site"]) == 1
    assert "isn't a job name" in capsys.readouterr().err


def test_preview_needs_writing_turned_on(pilot, capsys):
    turn_on(pilot, enabled=False)
    assert main(["-s", str(pilot), "write", "preview", "legacy-history"]) == 1
    assert account.TURN_ON in capsys.readouterr().err
    assert not (pilot / "write-runs").exists()


# ------------------------------------------------------------------ the values file
@pytest.mark.parametrize("values,words", [
    ([["item_id", "date_added"], [U(21), "1998-03-15"]], "no column 'last_checkout'"),
    ([*PILOT_ROWS, ["", "1998-03-15", ""]], "line 6: the item_id column is blank"),
    ([*PILOT_ROWS, [U(21).upper(), "1998-03-15", ""]], "is on line 2 too"),
    ([PILOT_ROWS[0]], "has a header but no rows"),
    ([], "is empty"),
    ([["item_id", "date_added", "last_checkout", "date_added"], [U(21), "1", "2", "3"]], "two columns named"),
    ([*PILOT_ROWS, [U(30), "1998-03-15", "", "extra"]], "more cells than columns"),
])
def test_a_values_file_that_cant_be_read_stops_the_preview(pilot, values, words):
    write_values(pilot, values)
    with pytest.raises(JobError, match=words):
        read_values(load_job(load_site(pilot), "legacy-history"))


def test_more_rows_than_the_limit_stops_the_preview(pilot):
    write_job(pilot, job_text(**{"max_records: 6000": "max_records: 3"}))
    with pytest.raises(JobError, match="more than 3 rows"):
        read_values(load_job(load_site(pilot), "legacy-history"))


def test_utf8_with_a_byte_order_mark_and_without(pilot):
    write_values(pilot, PILOT_ROWS, encoding="utf-8-sig")
    v1 = read_values(load_job(load_site(pilot), "legacy-history"))
    write_values(pilot, PILOT_ROWS)
    v2 = read_values(load_job(load_site(pilot), "legacy-history"))
    assert v1.columns == v2.columns == ["item_id", "date_added", "last_checkout"]
    assert [r.cells for r in v1.rows] == [r.cells for r in v2.rows] and v1.digest != v2.digest
    write_values(pilot, [["item_id", "date_added", "last_checkout"], [U(21), "caf\xe9", ""]], encoding="cp1252")
    with pytest.raises(JobError, match="isn't UTF-8"):
        read_values(load_job(load_site(pilot), "legacy-history"))


# ------------------------------------------------------------------ reference data
def test_a_note_type_not_in_folio_stops_the_preview_and_says_which(pilot, folio):
    folio.data["itemNoteTypes"] = [n for n in folio.data["itemNoteTypes"] if n["id"] != LAST_CHECKOUT]
    with pytest.raises(JobError, match="no item note type named 'Legacy last checkout'"):
        run_preview(pilot)
    assert not (pilot / "write-runs").exists() and folio.writes == []


def test_a_name_on_two_note_types_stops_the_preview(pilot, folio):
    folio.data["itemNoteTypes"].append({"id": U(339), "name": "legacy  date added"})
    with pytest.raises(JobError, match="Two or more item note types are named 'Legacy date added'"):
        run_preview(pilot)


def test_names_in_the_values_file_are_all_checked_before_any_record_is_read(pilot, folio):
    write_job(pilot, job_text(**{"  - add_note:\n      type: Legacy last checkout\n      from: last_checkout\n"
                                 "      staff_only: true\n      check: date\n":
                                 "  - set_field:\n      field: permanentLoanTypeId\n      from: last_checkout\n"}))
    write_values(pilot, [["item_id", "date_added", "last_checkout"], [U(21), "", "Can circulate"],
                         [U(22), "", "Reading room"], [U(23), "", "Overnight"]])
    folio.requests.clear()
    with pytest.raises(JobError) as err:
        run_preview(pilot)
    assert "'Overnight'" in str(err.value) and "'Reading room'" in str(err.value)
    assert not [r for r in folio.requests if "/item-storage/items" in r]


# ------------------------------------------------------------------ matching
HRID_JOB = """\
job: by-hrid
record_type: item
match: {key: hrid, column: hrid}
input: {file: inputs/by-hrid.csv}
operations:
  - set_field: {field: volume, from: volume}
"""


def test_matching_by_hrid_or_barcode_reports_no_match_and_more_than_one(pilot, folio):
    write_job(pilot, HRID_JOB)
    write_values(pilot, [["hrid", "volume"], ["it21", "v.1"], ["it22", "v.2"], ["it99", "v.9"]],
                 rel="inputs/by-hrid.csv")
    s = load_site(pilot)
    pv = preview.run_preview(s, load_job(s, "by-hrid"), account.client_for(s))
    out = {r["key"]: r for r in pv.records}
    assert out["it21"]["outcome"] == "change" and out["it21"]["id"] == U(21)
    assert out["it22"]["outcome"] == "done"                 # v.2 already
    assert out["it99"]["outcome"] == "no_match" and "no item has hrid 'it99'" in out["it99"]["why"]

    folio.edit("items", U(26), lambda r: r.update(barcode="B0001"))      # two items share a barcode
    write_job(pilot, HRID_JOB.replace("by-hrid", "by-barcode").replace("key: hrid, column: hrid",
                                                                       "key: barcode, column: barcode"))
    write_values(pilot, [["barcode", "volume"], ["B0001", "v.1"], ["B0003", "v.3"]], rel="inputs/by-barcode.csv")
    pv = preview.run_preview(s, load_job(s, "by-barcode"), account.client_for(s))
    out = {r["key"]: r for r in pv.records}
    assert out["B0001"]["outcome"] == "many" and "2 items have barcode" in out["B0001"]["why"]
    assert out["B0003"]["outcome"] == "change" and out["B0003"]["id"] == U(23)


def test_a_key_that_isnt_a_record_id_is_reported_not_sent(pilot, folio):
    write_values(pilot, [PILOT_ROWS[0], ["../locations", "1998-03-15", ""], [U(21), "1998-03-15", ""]])
    folio.requests.clear()
    pv = run_preview(pilot)
    assert pv.counts == {"bad_id": 1, "change": 1}
    assert not [r for r in folio.requests if "locations" in r]


# ------------------------------------------------------------------ the operations on items
OPS_JOB = """\
job: item-fixes
record_type: item
match: {key: id, column: id}
input: {file: inputs/item-fixes.csv}
operations:
%s
"""


def ops_preview(site, operations: str, rows_: list[list[str]]) -> dict[str, dict]:
    write_job(site, OPS_JOB % operations)
    write_values(site, rows_, rel="inputs/item-fixes.csv")
    s = load_site(site)
    pv = preview.run_preview(s, load_job(s, "item-fixes"), account.client_for(s))
    return {r["key"]: r for r in pv.records}


def test_set_field_text_true_false_and_a_looked_up_name(pilot, folio):
    folio.data["loantypes"].append({"id": U(312), "name": "Reading room"})
    out = ops_preview(pilot, "  - set_field: {field: copyNumber, from: copy}\n"
                             "  - set_field: {field: discoverySuppress, from: suppress}\n"
                             "  - set_field: {field: temporaryLoanTypeId, from: loan}\n",
                      [["id", "copy", "suppress", "loan"], [U(21), "1", "TRUE", "Reading room"],
                       [U(22), "", "", ""], [U(28), "c.2", "maybe", ""]])
    a = out[U(21)]
    assert [s["outcome"] for s in a["steps"]] == ["done", "change", "change"]
    assert a["after"] == {"copyNumber": "1", "discoverySuppress": True, "temporaryLoanTypeId": U(312)}
    assert a["steps"][2]["after"] == "Reading room" and a["steps"][2]["detail"]["old"] is None
    assert out[U(22)]["outcome"] == "done"                   # empty cells: nothing, never "clear"
    assert out[U(28)]["outcome"] == "refused" and "takes true or false, not 'maybe'" in out[U(28)]["why"]


def test_statistical_codes_by_code_or_name(pilot, folio):
    folio.edit("items", U(22), lambda r: r.update(statisticalCodeIds=[U(361)]))
    out = ops_preview(pilot, "  - add_statistical_code: {from: code}\n",
                      [["id", "code"], [U(21), "legacy"], [U(22), "LEGACY"], [U(23), "Weeding candidate"]])
    assert out[U(21)]["after"] == {"statisticalCodeIds": [U(361)]}
    assert out[U(22)]["outcome"] == "done"
    assert out[U(23)]["after"] == {"statisticalCodeIds": [U(362)]}


def test_replace_and_remove_notes(pilot, folio):
    count = "00000000-0000-0000-0000-00000000014b"          # "Legacy circ count", U(331)
    assert count == U(331)
    folio.edit("items", U(21), lambda r: r.update(notes=[{"itemNoteTypeId": count, "note": "7", "staffOnly": True},
                                                         {"itemNoteTypeId": count, "note": "8", "staffOnly": True},
                                                         {"itemNoteTypeId": DATE_ADDED, "note": "x"}]))
    out = ops_preview(pilot, "  - replace_note: {type: Legacy circ count, from: count}\n"
                             "  - remove_note: {type: Legacy date added}\n",
                      [["id", "count"], [U(21), "9"], [U(23), "42"]])
    a = out[U(21)]
    assert a["after"]["notes"] == [{"itemNoteTypeId": count, "note": "9", "staffOnly": True}]
    assert [len(s["detail"].get("removed", [])) for s in a["steps"]] == [2, 1]
    b = out[U(23)]                     # one note of the type, but not staff only: replaced; nothing to remove
    assert [s["outcome"] for s in b["steps"]] == ["change", "done"]


def test_remove_note_with_text_removes_only_that_one(pilot, folio):
    folio.edit("items", U(21), lambda r: r.update(notes=[{"itemNoteTypeId": DATE_ADDED, "note": "a"},
                                                         {"itemNoteTypeId": DATE_ADDED, "note": "b"}]))
    # Regression: an empty cell once meant "remove every note of the type".
    folio.edit("items", U(22), lambda r: r.update(notes=[{"itemNoteTypeId": DATE_ADDED, "note": "keep"}]))
    out = ops_preview(pilot, "  - remove_note: {type: Legacy date added, from: text}\n",
                      [["id", "text"], [U(21), "b"], [U(22), ""]])
    assert out[U(21)]["after"]["notes"] == [{"itemNoteTypeId": DATE_ADDED, "note": "a"}]
    assert out[U(22)]["outcome"] == "done" and out[U(22)]["steps"][0]["outcome"] == "nothing"


def test_a_note_longer_than_folio_takes_is_refused(pilot):
    out = ops_preview(pilot, "  - add_note: {type: Legacy date added, from: text}\n",
                      [["id", "text"], [U(21), "x" * 32001]])
    assert out[U(21)]["outcome"] == "refused" and "longer than FOLIO takes" in out[U(21)]["why"]


def test_staff_only_is_the_default(pilot):
    out = ops_preview(pilot, "  - add_note: {type: Legacy date added, value: imported}\n", [["id"], [U(21)]])
    assert out[U(21)]["steps"][0]["detail"]["added"]["staffOnly"] is True


# ------------------------------------------------------------------ the capability check
def test_the_pilot_needs_these_permissions():
    from types import SimpleNamespace

    from folio_exchange.writes.job import Job, Operation

    job = Job("j", "j", "item", "id", "item_id", None, [Operation("add_note", {"type": "x", "from": "a"}, 1)],
              {}, None, "")
    assert registry.permissions_for(job) == ["inventory-storage.item-note-types.collection.get",
                                             "inventory-storage.items.item.get", "inventory-storage.items.item.put"]
    job.match_key = "barcode"
    assert "inventory-storage.items.collection.get" in registry.permissions_for(job)
    assert SimpleNamespace  # noqa: B018


def test_a_missing_permission_stops_the_preview_and_names_it(pilot, folio, capsys):
    folio.self_permissions = [{"permissionName": "inventory-storage.items.item.get"},
                              {"permissionName": "inventory-storage.item-note-types.collection.get"}]
    folio.requests.clear()
    assert main(["-s", str(pilot), "write", "preview", "legacy-history"]) == 1
    err = capsys.readouterr().err
    assert "inventory-storage.items.item.put (capability inventory-storage_items_item.edit)" in err
    assert not [r for r in folio.requests if "/item-storage/items/" in r]


def test_a_permission_folio_doesnt_list_can_be_let_through(pilot, folio, capsys):
    """Regression: when FOLIO's list was incomplete, the check stopped every job and nothing could get past it."""
    folio.self_permissions = ["inventory-storage.items.item.get", "inventory-storage.item-note-types.collection.get"]
    assert main(["-s", str(pilot), "write", "preview", "legacy-history"]) == 1
    assert "set writes.check_permissions: false in site.yaml" in capsys.readouterr().err
    turn_on(pilot, check_permissions=False)
    assert main(["-s", str(pilot), "write", "preview", "legacy-history"]) == 0
    out = capsys.readouterr().out
    assert "FOLIO doesn't list inventory-storage.items.item.put for the write account" in out
    assert "stop the run at its first refusal" in out and "Will change:      3" in out


def test_all_permissions_listed_as_plain_names_is_enough(pilot, folio):
    folio.self_permissions = ["inventory-storage.items.item.get", "inventory-storage.items.item.put",
                              "inventory-storage.item-note-types.collection.get"]
    pv = run_preview(pilot)
    assert not pv.unknown_permissions


def test_when_folio_wont_say_the_preview_goes_on_and_says_so(pilot, folio):
    folio.self_status = 403
    pv = run_preview(pilot)
    assert pv.unknown_permissions and "stop the run at its first refusal" in "\n".join(pv.summary_lines())
    folio.self_status = 200
    folio.self_permissions = None                           # an answer with no list
    assert run_preview(pilot).unknown_permissions


def test_a_403_while_reading_stops_the_preview(pilot, folio, capsys):
    folio.forbid.add("/item-storage/items/")
    assert main(["-s", str(pilot), "write", "preview", "legacy-history"]) == 1
    assert "403" in capsys.readouterr().err
    assert not (pilot / "write-runs").exists()


def test_the_write_password_is_never_written_down(pilot, capsys):
    assert main(["-s", str(pilot), "write", "preview", "legacy-history"]) == 0
    out = capsys.readouterr()
    assert WRITE_PASSWORD not in out.out + out.err
    for path in pilot.rglob("*"):
        if path.is_file() and path.suffix in (".json", ".csv", ".txt", ".log"):
            assert WRITE_PASSWORD not in path.read_text(encoding="utf-8", errors="replace"), path


def test_refdata_names_used(pilot):
    s = load_site(pilot)
    job = load_job(s, "legacy-history")
    assert refdata.names_used(job, read_values(job)) == {
        "item_note_types": {"Legacy date added", "Legacy last checkout"}}


def test_a_rows_line_is_where_it_starts_after_a_cell_that_runs_over_lines(pilot):
    """Regression: rows were counted, not lines, so every row after a quoted cell with a line break was misnumbered."""
    path = pilot / "write-jobs" / "inputs" / "legacy-history.csv"
    path.write_text(f'item_id,date_added,last_checkout\n{U(21)},"1998-03-15\n",2019-11-02\n\n'
                    f'{U(22)},2001-07-30,\n{U(22)},2001-07-30,\n', encoding="utf-8")
    s = load_site(pilot)
    with pytest.raises(JobError, match="line 6: item_id .* is on line 5 too"):
        read_values(load_job(s, "legacy-history"))
