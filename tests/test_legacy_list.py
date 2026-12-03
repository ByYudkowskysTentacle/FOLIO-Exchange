"""R1: legacy.created_date_note_type names one note type or a list, read in order; the first note that reads as a
date wins. A single name behaves exactly as before."""
from __future__ import annotations

import csv
import json
import shutil
import subprocess
from pathlib import Path

import jsonschema
import pytest
from conftest import QT_LOADS
from sitekit import make_feed

from folio_exchange import setupops
from folio_exchange.build import BuildReport, legacy_warnings
from folio_exchange.cli import main
from folio_exchange.config import load_site, read_yaml
from folio_exchange.errors import ConfigError
from folio_exchange.fields import Ref, RowBuilder
from folio_exchange.recipe import RecipeLibrary, load_feed
from folio_exchange.wizard import ScriptedPrompter

SCHEMAS = Path(__file__).parents[1] / "src" / "folio_exchange" / "schemas"
NT_ADDED, NT_MIGRATED = "nt-added", "nt-migrated"


def builder(created):
    tables = {k: {} for k in Ref.__dataclass_fields__}
    tables["item_note_types"] = {NT_ADDED: {"name": "Legacy date added"}, NT_MIGRATED: {"name": "Migrated date"}}
    return RowBuilder(Ref(**tables), {"timezone": "UTC"}, {"created_date_note_type": created})


def created(rb, n, *notes):
    item = {"id": f"id{n}", "hrid": f"it{n}", "metadata": {"createdDate": "2023-08-01T09:00:00.000+00:00"},
            "notes": [{"itemNoteTypeId": t, "note": v} for t, v in notes]}
    return rb.build(item, {}, {}, {})["created_date"]


BOTH = ["Legacy date added", "Migrated date"]


def test_the_first_note_type_that_reads_wins_in_list_order():
    rb = builder(BOTH)
    assert created(rb, 1, (NT_ADDED, "1998-03-15"), (NT_MIGRATED, "2020-07-07")) == "1998-03-15T00:00:00"
    assert created(rb, 2, (NT_MIGRATED, "2020-07-07")) == "2020-07-07T00:00:00"          # only the second type
    assert created(rb, 3, (NT_ADDED, "March 1998"), (NT_MIGRATED, "2020-07-07")) == "2020-07-07T00:00:00"
    assert rb.unparsed == {}                                       # a later type read, so nothing is unparsed
    assert created(rb, 4) == "2023-08-01T09:00:00"                 # no notes: FOLIO's date, nothing counted
    assert rb.unparsed == {}


def test_unparsed_only_when_notes_exist_and_none_reads():
    rb = builder(BOTH)
    assert created(rb, 1, (NT_ADDED, "1998"), (NT_MIGRATED, "soon")) == "2023-08-01T09:00:00"
    assert created(rb, 2, (NT_MIGRATED, "soon")) == "2023-08-01T09:00:00"
    assert rb.unparsed == {"created_date_note_type": {"count": 2, "examples": ["it1", "it2"]}}


def test_the_order_of_the_list_decides():
    rb = builder(list(reversed(BOTH)))
    assert created(rb, 1, (NT_ADDED, "1998-03-15"), (NT_MIGRATED, "2020-07-07")) == "2020-07-07T00:00:00"


@pytest.mark.parametrize("setting", ["Legacy date added", ["Legacy date added"]])
def test_one_name_behaves_as_before(setting):
    # Only an item's first note of the type is read, as before: a later readable note of the same type is not.
    rb = builder(setting)
    assert created(rb, 1, (NT_ADDED, "unknown"), (NT_ADDED, "1998-03-15")) == "2023-08-01T09:00:00"
    assert created(rb, 2, (NT_ADDED, "1998-03-15")) == "1998-03-15T00:00:00"
    assert created(rb, 3, (NT_MIGRATED, "2020-07-07")) == "2023-08-01T09:00:00"         # another type: ignored
    assert rb.unparsed == {"created_date_note_type": {"count": 1, "examples": ["it1"]}}


def test_an_unknown_name_in_the_list_is_refused():
    with pytest.raises(ValueError, match="Nowhere"):
        builder(["Legacy date added", "Nowhere"])


def test_the_warning_names_every_note_type():
    rep = BuildReport(legacy_unparsed={"created_date_note_type": {"count": 3, "examples": ["it1"]}})
    (text,) = legacy_warnings(rep, {"created_date_note_type": BOTH})
    assert text.startswith("3 'Legacy date added' or 'Migrated date' notes (legacy.created_date_note_type)")
    (text,) = legacy_warnings(rep, {"created_date_note_type": "Old"})
    assert text.startswith("3 'Old' notes (legacy.created_date_note_type)")                 # as before


# ------------------------------------------------------------------ settings
def lib(s):
    return RecipeLibrary((s if hasattr(s, "recipe_dirs") else load_site(s)).recipe_dirs)


def test_a_feed_file_takes_a_list(site):
    library = lib(site)
    make_feed(site, legacy={"created_date_note_type": BOTH})
    assert load_feed(site / "feeds" / "chq.yaml", library, site).legacy["created_date_note_type"] == BOTH
    schema = json.loads((SCHEMAS / "feed.schema.json").read_text(encoding="utf-8"))
    jsonschema.validate(read_yaml(site / "feeds" / "chq.yaml"), schema)
    for bad, words in (([], "a list of names read in order"), (["A", ""], "a list of names read in order"),
                       (["A", "a"], "twice"), ([1], "a list of names read in order")):
        make_feed(site, legacy={"created_date_note_type": bad})
        with pytest.raises(ConfigError, match=words):
            load_feed(site / "feeds" / "chq.yaml", library, site)
    make_feed(site, legacy={"circ_count_note_type": ["A", "B"]})          # only the date added takes a list
    with pytest.raises(ConfigError, match=r"legacy\.circ_count_note_type: must be an item note type name, or empty"):
        load_feed(site / "feeds" / "chq.yaml", library, site)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({"uses": "x@^1.0", "legacy": {"created_date_note_type": []}}, schema)


def test_the_forms_save_a_list_and_one_name_as_text(site):
    s = load_site(site)
    path = site / "feeds" / "chq.yaml"
    out = setupops.feed_settings(s, lib(s), "chq")
    out = setupops.save_feed(s, lib(s), "chq", {"legacy": {"created_date_note_type": [" Legacy created date ",
                                                                                         "", "Legacy circ count",
                                                                                         "legacy created date"]}},
                             version=out["version"])
    assert read_yaml(path)["legacy"]["created_date_note_type"] == ["Legacy created date", "Legacy circ count"]
    assert out["legacy"]["created_date_note_type"] == ["Legacy created date", "Legacy circ count"]
    out = setupops.save_feed(s, lib(s), "chq", {"legacy": {"created_date_note_type": ["Legacy created date"]}},
                             version=out["version"])
    assert read_yaml(path)["legacy"]["created_date_note_type"] == "Legacy created date"
    out = setupops.save_feed(s, lib(s), "chq", {"legacy": {"created_date_note_type": ["", None]}},
                             version=out["version"])
    assert "created_date_note_type" not in read_yaml(path)["legacy"]
    with pytest.raises(ConfigError, match="a note type name or a list"):
        setupops.save_feed(s, lib(s), "chq", {"legacy": {"created_date_note_type": [3]}}, version=out["version"])


def test_init_keeps_the_note_types_after_the_first():
    from folio_exchange.wizard import ask_note_type

    options = [("", "none")] + [(t, t) for t in ("Legacy circ count", "Legacy created date", "Migrated date")]
    p = ScriptedPrompter(["Legacy circ count", "", ""])
    key = "created_date_note_type"
    assert ask_note_type(p, "Which?", options, ["Legacy created date", "Migrated date"], key) ==         ["Legacy circ count", "Migrated date"]
    assert any("Also read when that one has none: Migrated date." in line for line in p.transcript)
    assert ask_note_type(p, "Which?", options, ["Legacy created date", "Migrated date"], key) ==         ["Legacy created date", "Migrated date"]                                       # the default: unchanged
    assert ask_note_type(p, "Which?", options, "Legacy created date", key) == "Legacy created date"   # as before


# ------------------------------------------------------------------ end to end
def test_a_feed_reads_the_date_from_either_note_type(site, folio):
    folio.data["itemNoteTypes"].append({"id": "00000000-0000-0000-0000-000000000333", "name": "Migrated date"})
    items = {i["barcode"]: i for i in folio.data["items"] if i.get("barcode")}
    items["B0001"]["notes"] = [{"itemNoteTypeId": "00000000-0000-0000-0000-000000000333", "note": "2020-07-07"}]
    make_feed(site, legacy={"created_date_note_type": ["Legacy created date", "Migrated date"]})
    assert main(["-s", str(site), "run", "chq"]) == 2                       # the first delivery is held
    run = sorted(p for p in (site / "out" / "chq").iterdir() if p.is_dir() and p.name[:1].isdigit())[-1]
    with open(next(run.glob("*.psv")), newline="", encoding="utf-8") as fh:
        rows = {r["Barcode"]: r for r in csv.DictReader(fh, delimiter="|")}
    assert rows["B0001"]["Created_date"] == "2020-07-07 00:00:00"           # from the second note type
    assert rows["B0003"]["Created_date"] == "1998-03-15 00:00:00"           # from the first, as before
    assert rows["B0002"]["Created_date"].startswith("2023-08-01")            # neither: FOLIO's date


# ------------------------------------------------------------------ the page's helpers
@pytest.mark.skipif(shutil.which("node") is None, reason="needs Node.js to run the page's script")
def test_the_page_sends_a_list_and_says_it_in_words():
    from test_ui import _pure_helpers

    script = _pure_helpers() + """
const base = { title: "CHQ", schedule: "Sun 03:30", file_prefix: "chq", filters: {}, checks: { min_item_ratio: 0.9 },
  legacy: { created_date_note_type: "Old date" } };
const edited = JSON.parse(JSON.stringify(base));
edited.legacy.created_date_note_type = noteTypeList(["Old date", " Migrated date ", "old date", ""]);
const same = JSON.parse(JSON.stringify(base));
same.legacy.created_date_note_type = noteTypeList(["Old date", ""]);
const listBase = JSON.parse(JSON.stringify(edited));
console.log(JSON.stringify({ edited: settingsChanges(base, edited), same: settingsChanges(base, same),
  listSame: settingsChanges(listBase, JSON.parse(JSON.stringify(edited))),
  words: [noteTypesText(["A", "B"]), noteTypesText("A"), noteTypesText(null)], none: noteTypeList(["", " "]) }));
"""
    out = json.loads(subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout)
    assert out["edited"]["values"] == {"legacy": {"created_date_note_type": ["Old date", "Migrated date"]}}
    (change,) = out["edited"]["changes"]
    assert (change["before"], change["after"]) == ("Old date", "Old date, then Migrated date")
    assert out["same"] == {"values": {}, "changes": []} and out["listSame"] == {"values": {}, "changes": []}
    assert out["words"] == ["A, then B", "A", "none"] and out["none"] is None


# ------------------------------------------------------------------ the app's form
@pytest.mark.skipif(not QT_LOADS, reason="needs Qt")
def test_the_app_form_has_a_second_note_type_and_keeps_the_rest(qtbot):
    from folio_exchange.desktop import model
    from folio_exchange.desktop.forms import LegacyFields

    form = LegacyFields("Settings")
    qtbot.addWidget(form)
    types = ["A", "B", "C", "D"]
    form.set_values({"created_date_note_type": ["A", "B", "C"]}, types)
    assert form.boxes["created_date_note_type"].currentData() == "A" and form.also.currentData() == "B"
    assert form.value()["created_date_note_type"] == ["A", "B", "C"]                   # C kept, though not shown
    form.also.setCurrentIndex(form.also.findData(""))
    assert form.value()["created_date_note_type"] == ["A", "C"]
    form.boxes["created_date_note_type"].setCurrentIndex(0)
    form.also.setCurrentIndex(form.also.findData("D"))
    assert form.value()["created_date_note_type"] == ["D", "C"]
    form.set_values({"created_date_note_type": "A"}, types)
    assert form.also.currentData() == "" and form.value()["created_date_note_type"] == "A"   # one name: text
    form.set_values({}, None)                                     # FOLIO's list couldn't be read: names are typed
    form.also.setEditText("B")
    form.boxes["created_date_note_type"].setEditText("A")
    assert form.value()["created_date_note_type"] == ["A", "B"]
    assert form.also.accessibleName() == "Settings: Or, when that has none"
    assert model.settings_changes(
        {"title": "", "schedule": "", "file_prefix": "", "filters": {}, "checks": {}, "legacy": {}},
        {"title": "", "schedule": "", "file_prefix": "", "filters": {}, "checks": {},
         "legacy": {"created_date_note_type": ["A", "B"]}})[1] == [("Date added in the old system", "none",
                                                                    "A, then B")]
