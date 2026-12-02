"""Call numbers go out once and on one line. Regression: a library's migration split each holdings call number
into class ("HD6960") and suffix (".C355 2007") while its items kept the whole number, and FOLIO's effective call
number fills the item's missing suffix from the holdings, so 94% of its item rows read "HD6960 .C355 2007 .C355
2007". Call numbers typed with line breaks, as on a spine label, also split rows of the item file."""
import csv

import pytest

from folio_exchange import client as client_mod
from folio_exchange.cli import main
from folio_exchange.fields import Ref, RowBuilder


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr(client_mod.time, "sleep", lambda s: None)


def build(components, **item):
    rb = RowBuilder(Ref(**{k: {} for k in Ref.__dataclass_fields__}), {"timezone": "UTC"}, None)
    return rb.build({"id": "i1", "hrid": "it1", "effectiveCallNumberComponents": components, **item}, {}, {}, {})


def test_a_suffix_the_call_number_already_ends_with_goes_out_once():
    row = build({"callNumber": "HD6960 .C355 2007", "suffix": ".C355 2007 "}, itemLevelCallNumber="HD6960 .C355 2007")
    assert row["call_number"] == "HD6960 .C355 2007"
    assert row["call_number_suffix"] == ""
    assert row["call_number_full"] == "HD6960 .C355 2007"
    assert row["call_number_bare"] == "HD6960 .C355 2007"


def test_the_prefix_stays_when_the_repeated_suffix_goes():
    row = build({"prefix": "Per. 80:1", "callNumber": "E169.12 .C39 2008", "suffix": "2008"})
    assert row["call_number"] == "Per. 80:1 E169.12 .C39 2008"


@pytest.mark.parametrize("components, expected", [
    ({"callNumber": "GV731 .H85 2009", "suffix": " c.2"}, "GV731 .H85 2009 c.2"),       # a real suffix
    ({"prefix": "BS", "callNumber": "1615.3", "suffix": ".B37"}, "BS 1615.3 .B37"),      # a split, nothing repeated
    ({"callNumber": "QA76 .B37", "suffix": "37"}, "QA76 .B37 37"),                       # only whole words repeat
    ({"callNumber": "PS3545 .I345", "suffix": ""}, "PS3545 .I345"),
])
def test_other_suffixes_are_kept(components, expected):
    assert build(components)["call_number"] == expected


def test_line_breaks_in_a_call_number_become_spaces():
    row = build({"prefix": "HD\n9992.\nU52\nK555 \n2018\n"}, itemLevelCallNumber="GV 701\r\n.D67")
    assert row["call_number"] == "HD 9992. U52 K555 2018"
    assert row["call_number_prefix"] == "HD 9992. U52 K555 2018"
    assert row["item_level_call_number"] == "GV 701 .D67"


def test_the_item_file_has_one_line_per_item(site, folio):
    items = {i["barcode"]: i for i in folio.data["items"]}
    items["B0001"]["effectiveCallNumberComponents"] = {"callNumber": "HD6960 .C355 2007", "suffix": ".C355 2007"}
    items["B0002"]["effectiveCallNumberComponents"] = {"callNumber": "ML\n3001 \n.L36 \n2012"}
    assert main(["-s", str(site), "run", "chq"]) == 2                    # the first delivery is held
    run = sorted(p for p in (site / "out" / "chq").iterdir() if p.is_dir() and p.name[:1].isdigit())[-1]
    psv = next(run.glob("*.psv"))
    with open(psv, newline="", encoding="utf-8") as fh:
        rows = {r["Barcode"]: r for r in csv.DictReader(fh, delimiter="|")}
    assert rows["B0001"]["Item_level_call_number"] == "HD6960 .C355 2007"
    assert rows["B0002"]["Item_level_call_number"] == "ML 3001 .L36 2012"
    assert len(psv.read_text(encoding="utf-8").splitlines()) == len(rows) + 1    # header plus a line per item
