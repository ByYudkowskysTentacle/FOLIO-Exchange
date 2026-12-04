"""W6: marc_field, one local MARC field on a MARC-source instance or holdings record, through quickMARC."""
from __future__ import annotations

import pytest
from writekit import U, write_job, write_values

from folio_exchange.cli import main
from folio_exchange.config import load_site
from folio_exchange.writes import account, engine, marc, preview, registry
from folio_exchange.writes.job import Job, JobError, Operation, load_job

MARC_SOURCE = U(392)            # the mock's "MARC" holdings source
QM = registry.QUICKMARC_PATH


def write(site, *args) -> int:
    return main(["-s", str(site), "write", *args])


def run_job(site, monkeypatch, text: str, rows: list[list[str]]) -> preview.Preview:
    import yaml

    name = yaml.safe_load(text)["job"]
    write_job(site, text)
    write_values(site, rows, rel=f"inputs/{name}.csv")
    monkeypatch.setattr("builtins.input", lambda prompt="": name)
    s = load_site(site)
    return preview.run_preview(s, load_job(s, name), account.client_for(s))


def by_key(pv) -> dict[str, dict]:
    return {r["key"]: r for r in pv.records}


def tags(folio, external_id: str, tag: str) -> list[str]:
    return [f["content"] for f in folio.marc_views[external_id]["fields"] if f["tag"] == tag]


def qm_puts(folio) -> list[dict]:
    return [w for w in folio.writes if w["method"] == "PUT" and w["path"].startswith(QM)]


ADD_590 = """\
job: local-notes
record_type: instance
match: {key: hrid, column: hrid}
input: {file: inputs/local-notes.csv}
operations:
  - marc_field: {tag: 590, action: add, from: note}
"""


# ------------------------------------------------------------------ the operation through quickMARC
def test_a_field_is_added_through_quickmarc_with_both_versions(wsite, folio, monkeypatch):
    pv = run_job(wsite, monkeypatch, ADD_590, [["hrid", "note"], ["in00000000001", "Gift of the  class of 1950; $5"]])
    rec = by_key(pv)["in00000000001"]
    assert rec["outcome"] == "change" and rec["id"] == U(1)
    assert rec["before"] == {"marc:590": []}
    assert rec["after"]["marc:590"][0]["content"] == "$a Gift of the class of 1950; {dollar}5"
    assert write(wsite, "apply", "local-notes") == 0
    [put] = qm_puts(folio)
    view = folio.marc_views[U(1)]
    assert put["path"] == f"{QM}/{view['parsedRecordId']}" and put["body"]["parsedRecordId"] == view["parsedRecordId"]
    assert set(put["body"]) <= set(marc.EDIT_KEYS)
    assert put["body"]["sourceVersion"] == 1 and put["body"]["relatedRecordVersion"] == "1"
    assert not [k for k in put["body"] if k.startswith("_") or k in ("updateInfo", "id", "hrid")]
    assert [f["tag"] for f in view["fields"]] == ["001", "008", "020", "050", "100", "245", "590", "949", "999"]
    assert tags(folio, U(1), "590") == ["$a Gift of the class of 1950; {dollar}5"]
    assert view["sourceVersion"] == 2
    assert not [w for w in folio.writes if w["path"].startswith("/inventory/")]


def test_adding_again_changes_nothing(wsite, folio, monkeypatch):
    rows = [["hrid", "note"], ["in00000000001", "Gift"]]
    run_job(wsite, monkeypatch, ADD_590, rows)
    assert write(wsite, "apply", "local-notes") == 0
    pv = run_job(wsite, monkeypatch, ADD_590, rows)
    assert by_key(pv)["in00000000001"]["outcome"] == "done"
    assert len(qm_puts(folio)) == 1


def test_replace_and_remove(wsite, folio, monkeypatch):
    job = ADD_590.replace("tag: 590, action: add, from: note", "tag: 949, action: replace, from: note, "
                                                                "indicators: [' ', '1'], subfield: b")
    pv = run_job(wsite, monkeypatch, job, [["hrid", "note"], ["in00000000001", "NEW-LOCAL"]])
    rec = by_key(pv)["in00000000001"]
    assert rec["steps"][0]["before"] == "949 \\\\ $a OLD-LOCAL-DATA"
    assert rec["steps"][0]["after"] == "949 \\1 $b NEW-LOCAL"
    assert write(wsite, "apply", "local-notes") == 0
    assert tags(folio, U(1), "949") == ["$b NEW-LOCAL"]
    job = ADD_590.replace("tag: 590, action: add, from: note", "tag: 949, action: remove")
    pv = run_job(wsite, monkeypatch, job, [["hrid"], ["in00000000001"]])
    assert by_key(pv)["in00000000001"]["outcome"] == "change"
    assert write(wsite, "apply", "local-notes") == 0
    assert tags(folio, U(1), "949") == []
    assert [f["tag"] for f in folio.marc_views[U(1)]["fields"]][-1] == "999"


def test_an_empty_cell_never_removes_every_field_of_the_tag(wsite, folio, monkeypatch):
    job = ADD_590.replace("action: add", "action: remove").replace("590", "949")
    pv = run_job(wsite, monkeypatch, job, [["hrid", "note"], ["in00000000001", ""], ["in00000000003", "nope"]])
    out = by_key(pv)
    assert out["in00000000001"]["outcome"] == "done"
    assert out["in00000000001"]["steps"][0]["why"] == "nothing in the file for this record"
    assert out["in00000000003"]["outcome"] == "done"
    assert "OLD-LOCAL-DATA" in str(folio.quickmarc_view(U(1))["fields"])


def test_records_whose_source_isnt_marc_are_refused(wsite, folio, monkeypatch):
    pv = run_job(wsite, monkeypatch, ADD_590, [["hrid", "note"], ["in00000000002", "x"], ["in00000000004", "y"]])
    out = by_key(pv)
    assert out["in00000000002"]["outcome"] == "refused"
    assert "its source isn't MARC" in out["in00000000002"]["why"]
    assert out["in00000000004"]["outcome"] == "refused"
    assert "quickMARC has no MARC record for it" in out["in00000000004"]["why"]
    assert write(wsite, "apply", "local-notes") == 0
    assert not [w for w in folio.writes if w["method"] == "PUT"]


# ------------------------------------------------------------------ what a job may hold
@pytest.mark.parametrize("tag", ["001", "005", "008", "100", "245", "650", "852", "999", "490", "5XX", "abc"])
def test_tags_a_job_may_never_change(wsite, tag):
    write_job(wsite, ADD_590.replace("tag: 590", f"tag: '{tag}'"))
    with pytest.raises(JobError, match="isn't a tag a job may change: local notes and fields only"):
        load_job(load_site(wsite), "local-notes")


@pytest.mark.parametrize("setting, problem", [
    ("action: move", "must be add, replace or remove"),
    ("indicators: ['1']", "indicators: must be two characters"),
    ("subfield: ab", "subfield: must be one letter or digit"),
])
def test_marc_settings_that_are_refused(wsite, setting, problem):
    write_job(wsite, ADD_590.replace("action: add", "action: add, " + setting if "action" not in setting
                                     else setting))
    with pytest.raises(JobError, match=problem):
        load_job(load_site(wsite), "local-notes")


def test_marc_fields_are_only_on_instances_and_holdings(wsite):
    write_job(wsite, ADD_590.replace("record_type: instance", "record_type: item")
              .replace("key: hrid, column: hrid", "key: barcode, column: hrid"))
    with pytest.raises(JobError, match="MARC fields are on instances and holdings records, not on a item"):
        load_job(load_site(wsite), "local-notes")


def test_a_marc_job_holds_only_marc_operations(wsite):
    write_job(wsite, ADD_590 + "  - set_field: {field: staffSuppress, value: true}\n")
    with pytest.raises(JobError, match="a job with marc_field changes MARC fields only"):
        load_job(load_site(wsite), "local-notes")


def test_a_marc_job_needs_quickmarc_not_the_records_own_write_permission():
    def perms(record_type, match="id"):
        op = Operation("marc_field", {"tag": 590, "action": "add", "from": "a"}, 1)
        return registry.permissions_for(Job("j", "j", record_type, match, "k", None, [op], {}, None, ""))

    assert perms("instance", "hrid") == [
        "inventory-storage.instances.collection.get", "inventory.instances.item.get",
        "marc-records-editor.item.get", "marc-records-editor.item.put"]
    assert perms("holdings") == [
        "inventory-storage.holdings-sources.collection.get", "inventory-storage.holdings.item.get",
        "marc-records-editor.item.get", "marc-records-editor.item.put"]


def test_quickmarc_writes_only_to_a_record_id():
    from folio_exchange.client import FolioError
    from folio_exchange.writes.registry import write_guard

    write_guard("PUT", f"{QM}/{U(9)}")
    for bad in (QM, f"{QM}/{U(9)}/x", f"{QM}/status", "/records-editor/records?externalId=x"):
        with pytest.raises(FolioError):
            write_guard("PUT", bad)
    with pytest.raises(FolioError, match="never creates records"):
        write_guard("POST", QM)


# ------------------------------------------------------------------ conflicts, lost answers, undo
def test_someone_elses_quickmarc_save_between_read_and_write_is_kept(wsite, folio, monkeypatch, no_sleep):
    run_job(wsite, monkeypatch, ADD_590, [["hrid", "note"], ["in00000000001", "Gift"]])
    fired = []

    def other_cataloger(key, rid):
        if key == "quickmarc" and not fired:
            fired.append(rid)
            folio.edit_marc(rid, lambda v: v["fields"].insert(5, {"tag": "500", "indicators": ["\\", "\\"],
                                                                   "content": "$a Someone else's note"}))

    folio.before_put = other_cataloger
    assert write(wsite, "apply", "local-notes") == 0
    assert fired == [U(1)]
    puts = qm_puts(folio)
    assert len(puts) == 2 and puts[1]["body"]["sourceVersion"] == 2
    assert tags(folio, U(1), "500") == ["$a Someone else's note"]
    assert tags(folio, U(1), "590") == ["$a Gift"]


def test_a_field_changed_since_preview_is_skipped(wsite, folio, monkeypatch, capsys):
    run_job(wsite, monkeypatch, ADD_590, [["hrid", "note"], ["in00000000001", "Gift"]])
    folio.edit_marc(U(1), lambda v: v["fields"].insert(6, {"tag": "590", "indicators": ["\\", "\\"],
                                                           "content": "$a Added by hand"}))
    assert write(wsite, "apply", "local-notes") == 0
    out = capsys.readouterr().out
    assert "Changed since preview: 1" in out and "Run 2: finished\n" in out and "still to apply" not in out
    assert "To include the records that changed, preview again: folio-exchange write preview local-notes" in out
    assert tags(folio, U(1), "590") == ["$a Added by hand"]
    assert qm_puts(folio) == []


def test_a_lost_answer_is_read_back_not_resent(wsite, folio, monkeypatch, no_sleep):
    run_job(wsite, monkeypatch, ADD_590, [["hrid", "note"], ["in00000000001", "Gift"]])
    folio.drop_put = [True]                 # saved, then the answer never came
    assert write(wsite, "apply", "local-notes") == 0
    assert len(qm_puts(folio)) == 1
    assert tags(folio, U(1), "590") == ["$a Gift"]
    # Regression: quickMARC gives the field back with a key the module didn't send, and the read-back compared
    # whole fields, so a save that landed was logged as failed.
    assert "isProtected" in folio.marc_views[U(1)]["fields"][6] and "isProtected" not in qm_puts(folio)[0]["body"][
        "fields"][6]
    from folio_exchange.writes.log import WriteLog

    with WriteLog(load_site(wsite).writes_path) as wl:
        assert [c["status"] for c in wl.changes(2)] == ["applied"]


def test_undo_takes_the_field_back_out_and_restores_what_was_replaced(wsite, folio, monkeypatch, capsys):
    job = ADD_590.replace("operations:\n  - marc_field: {tag: 590, action: add, from: note}",
                          "operations:\n  - marc_field: {tag: 949, action: replace, from: note}")
    run_job(wsite, monkeypatch, job, [["hrid", "note"], ["in00000000001", "NEW-LOCAL"]])
    assert write(wsite, "apply", "local-notes") == 0
    assert tags(folio, U(1), "949") == ["$a NEW-LOCAL"]
    capsys.readouterr()
    assert write(wsite, "undo", "2") == 0
    assert tags(folio, U(1), "949") == ["$a OLD-LOCAL-DATA"]
    assert [f["tag"] for f in folio.marc_views[U(1)]["fields"]][-2:] == ["949", "999"]
    assert len(qm_puts(folio)) == 2
    assert not [w for w in folio.writes if w["path"].startswith("/inventory/")]


def changes(site, run: int) -> list[dict]:
    from folio_exchange.writes.log import WriteLog

    with WriteLog(load_site(site).writes_path) as wl:
        return wl.changes(run)


def test_a_save_quickmarc_only_accepted_is_read_back_until_it_shows(wsite, folio, monkeypatch):
    """Regression: quickMARC's 202 was logged as applied. Before Trillium it only means the save was accepted."""
    monkeypatch.setattr(engine, "CONFIRM_WAITS", (0, 0, 0))
    run_job(wsite, monkeypatch, ADD_590, [["hrid", "note"], ["in00000000001", "Gift"]])
    folio.marc_lag = 2                      # shows on the second read after the save
    assert write(wsite, "apply", "local-notes") == 0
    [row] = changes(wsite, 2)
    assert row["status"] == "applied" and row["message"] is None
    assert tags(folio, U(1), "590") == ["$a Gift"] and len(qm_puts(folio)) == 1


def test_a_save_that_never_shows_is_unconfirmed_until_a_later_run_finds_it(wsite, folio, monkeypatch, capsys):
    monkeypatch.setattr(engine, "CONFIRM_WAITS", (0, 0, 0))
    run_job(wsite, monkeypatch, ADD_590, [["hrid", "note"], ["in00000000001", "Gift"]])
    folio.marc_lag = 99
    assert write(wsite, "apply", "local-notes") == 0
    out = capsys.readouterr().out
    assert "Not confirmed:         1" in out and "reads those records back" in out
    [row] = changes(wsite, 2)
    assert row["status"] == "unconfirmed" and "accepted the save" in row["message"]
    assert tags(folio, U(1), "590") == []
    folio.marc_lag, folio.marc_waiting[U(1)][0] = 0, 1          # quickMARC gets to it in the end
    assert write(wsite, "apply", "local-notes") == 0
    out = capsys.readouterr().out
    assert "Read back now" in out and "Nothing to apply" in out
    assert changes(wsite, 2)[0]["status"] == "applied" and len(qm_puts(folio)) == 1
    assert write(wsite, "undo", "2") == 0 and tags(folio, U(1), "590") == []


def test_a_save_quickmarc_kept_in_another_form_is_never_logged_as_applied(wsite, folio, monkeypatch, capsys):
    """Regression: after a 202, a record that held neither the old fields nor the ones sent was logged applied. An
    undo would then look for the sent field, not find it, and put the old fields back beside what quickMARC kept.
    It stays unconfirmed, and the next run logs it as one to check."""
    monkeypatch.setattr(engine, "CONFIRM_WAITS", (0, 0, 0))
    run_job(wsite, monkeypatch, ADD_590, [["hrid", "note"], ["in00000000001", "Gift"]])
    folio.marc_rewrite = lambda fields: [{**f, "content": f["content"] + "."} if f["tag"] == "590" else f
                                         for f in fields]
    assert write(wsite, "apply", "local-notes") == 0
    out = capsys.readouterr().out
    assert "Not confirmed:         1" in out and "Applied:               0" in out
    [row] = changes(wsite, 2)
    assert row["status"] == "unconfirmed" and "something other than what was sent" in row["message"]
    assert tags(folio, U(1), "590") == ["$a Gift."]
    write(wsite, "apply", "local-notes")
    out = capsys.readouterr().out
    assert "Read back now" in out and "holds something else; check it in FOLIO" in out
    assert changes(wsite, 2)[0]["status"] == "failed"
    assert len(qm_puts(folio)) == 1 and tags(folio, U(1), "590") == ["$a Gift."]       # never sent again


def test_undo_puts_back_every_one_of_several_identical_fields():
    """Regression: one field came back where two alike had been removed."""
    f = {"tag": "590", "indicators": ["\\", "\\"], "content": "$a Same"}
    view = {"fields": [{"tag": "245", "content": "$a T"}, dict(f), dict(f)]}
    outcome, _b, _a, detail, _w = marc.change({"tag": 590, "action": "remove"}, view, None)
    assert outcome == "change" and len(view["fields"]) == 1
    assert marc.reverse(view, detail) is None
    assert [x["tag"] for x in view["fields"]] == ["245", "590", "590"]


# ------------------------------------------------------------------ holdings
HOLDINGS_JOB = """\
job: holdings-marc
record_type: holdings
match: {key: hrid, column: hrid}
input: {file: inputs/holdings-marc.csv}
operations:
  - marc_field: {tag: 561, action: add, from: provenance}
"""


def test_a_marc_holdings_record_takes_a_field_through_quickmarc(wsite, folio, monkeypatch):
    folio.edit("holdingsRecords", U(11), lambda r: r.update(sourceId=MARC_SOURCE))
    folio.marc_views[U(11)] = {
        "parsedRecordId": U(611), "parsedRecordDtoId": U(612), "externalId": U(11), "externalHrid": "ho1",
        "marcFormat": "HOLDINGS", "leader": "00000nx  a2200000zn 4500", "suppressDiscovery": False,
        "fields": [{"tag": "001", "content": "ho1"},
                   {"tag": "852", "indicators": ["0", "\\"], "content": "$b MAIN-STACKS $h QA76.73.P98"},
                   {"tag": "999", "indicators": ["f", "f"], "content": "$i x"}],
        "updateInfo": {"recordState": "ACTUAL"}, "sourceVersion": 4}
    pv = run_job(wsite, monkeypatch, HOLDINGS_JOB, [["hrid", "provenance"], ["ho1", "Bequest, 1962"],
                                                    ["ho2", "Purchase"]])
    out = by_key(pv)
    assert out["ho1"]["outcome"] == "change" and out["ho2"]["outcome"] == "refused"
    assert write(wsite, "apply", "holdings-marc") == 0
    [put] = qm_puts(folio)
    assert put["path"] == f"{QM}/{U(611)}" and put["body"]["sourceVersion"] == 4
    assert [f["tag"] for f in folio.marc_views[U(11)]["fields"]] == ["001", "561", "852", "999"]
    assert not [w for w in folio.writes if w["path"].startswith("/holdings-storage/")]


# ------------------------------------------------------------------ the pieces
def test_change_and_reverse_round_trip():
    view = {"fields": [{"tag": "245", "indicators": ["1", "0"], "content": "$a T"},
                       {"tag": "590", "indicators": ["\\", "\\"], "content": "$a One"},
                       {"tag": "590", "indicators": ["\\", "\\"], "content": "$a Two"}]}
    import copy

    start = copy.deepcopy(view)
    outcome, _b, _a, detail, _w = marc.change({"tag": 590, "action": "replace"}, view, "Three")
    assert outcome == "change" and [f["content"] for f in view["fields"]] == ["$a T", "$a Three"]
    assert marc.reverse(view, detail) is None
    assert view == start                    # the same fields in the same order
    outcome, *_ = marc.change({"tag": "590", "action": "remove"}, view, "two")
    assert outcome == "done"                # content must match exactly (spaces aside), case and all
    outcome, *_ = marc.change({"tag": "590", "action": "remove"}, view, " Two ")
    assert outcome == "change" and [f["content"] for f in view["fields"]][-1] == "$a One"


def test_reverse_puts_fields_back_where_they_were():
    """Regression: undo put removed fields back in tag order, after the others of their tag, so a record's 590s
    came back in a new order and an apply of the same preview again was skipped as changed since preview."""
    import copy

    def f(tag, text):
        return {"tag": tag, "indicators": ["\\", "\\"], "content": f"$a {text}"}
    view = {"fields": [f("001", "x"), f("590", "One"), f("500", "Out of order"), f("590", "Two"), f("590", "Three")]}
    start = copy.deepcopy(view)
    _o, _b, _a, detail, _w = marc.change({"tag": "590", "action": "remove"}, view, "Two")
    assert marc.reverse(view, detail) is None and view == start
    _o, _b, _a, detail, _w = marc.change({"tag": "590", "action": "replace"}, view, "Four")
    assert marc.reverse(view, detail) is None
    assert [x["content"] for x in view["fields"] if x["tag"] == "590"] == ["$a One", "$a Two", "$a Three"]
    _o, _b, _a, detail, _w = marc.change({"tag": "590", "action": "remove"}, view, None)
    assert marc.reverse(view, detail) is None
    assert [x["content"] for x in view["fields"] if x["tag"] == "590"] == ["$a One", "$a Two", "$a Three"]


def test_a_view_without_a_record_id_is_never_sent():
    from folio_exchange.client import FolioError

    class Client:
        def request(self, *a, **k):
            raise AssertionError("sent")

    with pytest.raises(FolioError, match="quickMARC gave no record ID"):
        marc.put_view(Client(), {"externalId": U(1), "parsedRecordId": None, "fields": []})
