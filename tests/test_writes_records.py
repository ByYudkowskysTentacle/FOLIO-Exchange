"""W5: the same operations on holdings records and instances, aware of each record's source."""
from __future__ import annotations

import pytest
from writekit import WRITE_PASSWORD, WRITER, U, write_job, write_values

from folio_exchange.cli import main
from folio_exchange.client import FolioError
from folio_exchange.config import load_site
from folio_exchange.writes import account, preview, registry
from folio_exchange.writes.client import WriteClient
from folio_exchange.writes.job import JobError, load_job

MARC_SOURCE = U(392)            # the mock's "MARC" holdings source
FOLIO_SOURCE = U(391)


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


HOLDINGS_JOB = """\
job: holdings-notes
record_type: holdings
match: {key: hrid, column: hrid}
input: {file: inputs/holdings-notes.csv}
operations:
  - add_note: {type: Binding, from: binding}
  - set_field: {field: copyNumber, from: copy}
  - set_field: {field: discoverySuppress, from: suppress}
  - add_statistical_code: {from: code}
"""


# ------------------------------------------------------------------ holdings
def test_holdings_whose_source_is_folio_take_every_operation(wsite, folio, monkeypatch, capsys):
    folio.edit("holdingsRecords", U(12), lambda r: r.update(sourceId=FOLIO_SOURCE))
    pv = run_job(wsite, monkeypatch, HOLDINGS_JOB, [["hrid", "binding", "copy", "suppress", "code"],
                                                    ["ho1", "Quarter leather", "c.2", "", "LEGACY"],
                                                    ["ho2", "", "c.1", "true", ""]])
    out = by_key(pv)
    assert out["ho1"]["outcome"] == "change" and out["ho2"]["outcome"] == "change"
    assert out["ho1"]["after"]["notes"] == [{"holdingsNoteTypeId": U(372), "note": "Quarter leather",
                                             "staffOnly": True}]
    assert write(wsite, "apply", "holdings-notes") == 0
    ho1, ho2 = folio.find("holdingsRecords", U(11)), folio.find("holdingsRecords", U(12))
    assert ho1["copyNumber"] == "c.2" and ho1["statisticalCodeIds"] == [U(361)] and len(ho1["notes"]) == 1
    assert ho2["discoverySuppress"] is True and ho2["copyNumber"] == "c.1"
    assert ho1["permanentLocationId"] and ho1["instanceId"] == U(1)          # the rest sent back as read
    assert [w["path"] for w in folio.writes if w["method"] == "PUT"] == [
        f"/holdings-storage/holdings/{U(11)}", f"/holdings-storage/holdings/{U(12)}"]
    capsys.readouterr()
    assert write(wsite, "undo", "2") == 0
    ho1 = folio.find("holdingsRecords", U(11))
    assert ho1["notes"] == [] and "copyNumber" not in ho1 and ho1["statisticalCodeIds"] == []


def test_holdings_whose_source_is_marc_take_only_folio_controlled_fields(wsite, folio, monkeypatch):
    folio.edit("holdingsRecords", U(11), lambda r: r.update(sourceId=MARC_SOURCE))
    pv = run_job(wsite, monkeypatch, HOLDINGS_JOB, [["hrid", "binding", "copy", "suppress", "code"],
                                                    ["ho1", "Quarter leather", "", "", ""],
                                                    ["ho2", "", "", "", ""]])
    assert by_key(pv)["ho1"]["outcome"] == "refused"
    assert "its source is MARC, so its notes change in quickMARC" in by_key(pv)["ho1"]["why"]
    pv = run_job(wsite, monkeypatch, HOLDINGS_JOB, [["hrid", "binding", "copy", "suppress", "code"],
                                                    ["ho1", "", "c.9", "", ""]])
    assert "its source is MARC, so copyNumber comes from the MARC record" in by_key(pv)["ho1"]["why"]
    pv = run_job(wsite, monkeypatch, HOLDINGS_JOB, [["hrid", "binding", "copy", "suppress", "code"],
                                                    ["ho1", "", "", "true", "WEED"]])
    assert by_key(pv)["ho1"]["outcome"] == "change"
    assert write(wsite, "apply", "holdings-notes") == 0
    ho1 = folio.find("holdingsRecords", U(11))
    assert ho1["discoverySuppress"] is True and ho1["statisticalCodeIds"] == [U(362)]


def test_the_marc_holdings_source_falls_back_to_folios_own_id(wsite, folio, monkeypatch):
    folio.data["holdingsRecordsSources"] = [{"id": FOLIO_SOURCE, "name": "FOLIO"}]
    folio.edit("holdingsRecords", U(11), lambda r: r.update(sourceId=registry.MARC_HOLDINGS_SOURCE))
    pv = run_job(wsite, monkeypatch, HOLDINGS_JOB, [["hrid", "binding", "copy", "suppress", "code"],
                                                    ["ho1", "", "c.9", "", ""]])
    assert by_key(pv)["ho1"]["outcome"] == "refused"


@pytest.mark.parametrize("field", ["permanentLocationId", "callNumber", "instanceId", "hrid", "holdingsTypeId",
                                   "effectiveLocationId", "id"])
def test_holdings_fields_that_are_never_settable(wsite, field):
    write_job(wsite, HOLDINGS_JOB.replace("field: copyNumber", f"field: {field}"))
    with pytest.raises(JobError, match=f"'{field}' isn't a field a job may set on a holdings record"):
        load_job(load_site(wsite), "holdings-notes")


def test_holdings_are_never_matched_by_barcode(wsite):
    write_job(wsite, HOLDINGS_JOB.replace("key: hrid, column: hrid", "key: barcode, column: hrid"))
    with pytest.raises(JobError, match="match.key: must be one of id, hrid for a holdings record"):
        load_job(load_site(wsite), "holdings-notes")


# ------------------------------------------------------------------ instances
INSTANCE_JOB = """\
job: instance-fixes
record_type: instance
match: {key: hrid, column: hrid}
input: {file: inputs/instance-fixes.csv}
operations:
  - add_note: {type: Legacy bib note, from: note}
  - set_field: {field: statusId, from: status}
  - set_field: {field: staffSuppress, from: staff}
  - add_statistical_code: {from: code}
"""


def test_instances_whose_source_is_folio_take_every_operation(wsite, folio, monkeypatch):
    pv = run_job(wsite, monkeypatch, INSTANCE_JOB, [["hrid", "note", "status", "staff", "code"],
                                                    ["in00000000002", "From the old catalog", "Cataloged", "true",
                                                     "LEGACY"]])
    assert by_key(pv)["in00000000002"]["outcome"] == "change"
    assert write(wsite, "apply", "instance-fixes") == 0
    inst = folio.find("instances", U(2))
    assert inst["notes"] == [{"instanceNoteTypeId": U(382), "note": "From the old catalog", "staffOnly": True}]
    assert inst["statusId"] == U(395) and inst["staffSuppress"] is True and inst["statisticalCodeIds"] == [U(361)]
    assert inst["title"] == "A FOLIO-only record"
    assert [w["path"] for w in folio.writes if w["method"] == "PUT"] == [f"/inventory/instances/{U(2)}"]


def test_instances_whose_source_is_marc_take_only_folio_controlled_fields(wsite, folio, monkeypatch):
    pv = run_job(wsite, monkeypatch, INSTANCE_JOB, [["hrid", "note", "status", "staff", "code"],
                                                    ["in00000000001", "From the old catalog", "", "", ""],
                                                    ["in00000000003", "", "Uncataloged", "true", "WEED"]])
    out = by_key(pv)
    assert out["in00000000001"]["outcome"] == "refused" and "quickMARC" in out["in00000000001"]["why"]
    assert out["in00000000003"]["outcome"] == "change"
    assert write(wsite, "apply", "instance-fixes") == 0
    inst = folio.find("instances", U(3))
    assert inst["statusId"] == U(396) and inst["staffSuppress"] is True and inst["statisticalCodeIds"] == [U(362)]
    assert "notes" not in folio.find("instances", U(1))


def test_folio_itself_refuses_a_marc_controlled_change_to_an_instance(wsite, folio):
    """The business endpoint backs up the module's own check (mod-inventory's 422)."""
    c = WriteClient(folio.url, "diku", WRITER, WRITE_PASSWORD, max_retries=1)
    rec = c.get(f"/inventory/instances/{U(1)}")
    rec["title"] = "Learning Python, again"
    with pytest.raises(FolioError) as err:
        c.request("PUT", f"/inventory/instances/{U(1)}", json=rec)
    assert err.value.status == 422 and "controlled by MARC record" in str(err.value)
    assert folio.find("instances", U(1))["title"] == "Learning Python"


def test_instances_are_written_through_inventory_never_storage():
    t = registry.record_type("instance")
    assert t.write_path == "/inventory/instances/{id}"
    assert ("PUT", "/instance-storage/instances/{id}") not in registry.ALLOWED


@pytest.mark.parametrize("field", ["title", "source", "hrid", "instanceTypeId", "contributors", "identifiers",
                                   "precedingTitles", "id"])
def test_instance_fields_that_are_never_settable(wsite, field):
    write_job(wsite, INSTANCE_JOB.replace("field: staffSuppress", f"field: {field}"))
    with pytest.raises(JobError, match=f"'{field}' isn't a field a job may set on a instance"):
        load_job(load_site(wsite), "instance-fixes")


def test_each_record_types_permissions():
    from folio_exchange.writes.job import Job, Operation

    def perms(record_type, match="id", ops=()):
        return registry.permissions_for(Job("j", "j", record_type, match, "k", None, list(ops), {}, None, ""))

    note = Operation("add_note", {"type": "x", "from": "a"}, 1)
    assert perms("holdings", ops=[note]) == [
        "inventory-storage.holdings-note-types.collection.get", "inventory-storage.holdings-sources.collection.get",
        "inventory-storage.holdings.item.get", "inventory-storage.holdings.item.put"]
    assert perms("instance", "hrid", [note]) == [
        "inventory-storage.instance-note-types.collection.get", "inventory-storage.instances.collection.get",
        "inventory.instances.item.get", "inventory.instances.item.put"]
