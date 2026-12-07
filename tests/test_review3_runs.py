"""Third review, runs and recipes (findings 11, 13, 14, 18, 19, 21 and part of 25): a run report that can't be
written, bibs left out of the MARC file for size, line breaks in item text, output names that differ only by
case, two previews at once, a malformed recipe file, and the truncated-download guard."""
import logging
import pathlib

import pytest

from folio_exchange import client as client_mod
from folio_exchange.cli import main
from folio_exchange.history import History


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr(client_mod.time, "sleep", lambda s: None)


def last_row(site, feed="chq") -> dict:
    with History(site / "data" / "history.sqlite") as h:
        return h.last_run(feed)


def refuse_run_reports(monkeypatch):
    """Every write of run-report.json fails, as on a full disk; other files are written as usual."""
    real = pathlib.Path.write_text

    def write_text(self, *args, **kwargs):
        if self.name == "run-report.json":
            raise OSError(28, "No space left on device")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(pathlib.Path, "write_text", write_text)


# ------------------------------------------------------- 11: run-report.json can't be written
def test_a_sent_run_is_recorded_when_its_report_cant_be_written(site, monkeypatch, caplog):
    assert main(["-s", str(site), "run", "chq"]) == 2                  # first delivery held
    assert main(["-s", str(site), "release", "chq", "--yes"]) == 0
    refuse_run_reports(monkeypatch)
    with caplog.at_level(logging.WARNING):
        assert main(["-s", str(site), "run", "chq"]) == 0
    row = last_row(site)
    assert row["status"] == "success" and row["delivered"]             # not left `running`, to be sent again
    assert "Couldn't write run-report.json" in caplog.text


def test_a_released_run_is_recorded_when_its_report_cant_be_written(site, monkeypatch):
    assert main(["-s", str(site), "run", "chq"]) == 2
    refuse_run_reports(monkeypatch)
    assert main(["-s", str(site), "run", "chq"]) == 2                  # still held, and finished as held
    assert last_row(site)["status"] == "held"
    assert main(["-s", str(site), "release", "chq", "--yes"]) == 0
    row = last_row(site)
    assert row["status"] == "success" and row["delivered"]             # no longer held: it was sent


# ------------------------------------------------------- 13: bibs left out of the MARC file or cut for size
def latest_report(site, kind="") -> dict:
    import json

    runs = sorted(p for p in (site / "out" / "chq").iterdir() if p.name.startswith(kind) and p.name[:1] != ".")
    return json.loads((runs[-1] / "run-report.json").read_text(encoding="utf-8"))


def test_bibs_left_out_or_cut_for_size_are_warned_about(site, monkeypatch):
    from folio_exchange import marc

    monkeypatch.setattr(marc, "MAX_RECORD_BYTES", 10)        # no record fits: every bib is left out
    monkeypatch.setattr(marc, "MAX_FIELD_BYTES", 30)         # and the longer fields are cut
    assert main(["-s", str(site), "run", "chq", "--no-deliver"]) == 0
    report = latest_report(site, "2")
    assert report["build"]["bibs_written"] == 0 and report["build"]["items_written"] > 0
    warnings = report["warnings"]
    left_out = next(w for w in warnings if "left out of the MARC file" in w)
    assert left_out.startswith(f"{report['build']['marc_oversize_skipped']:,} bibs were too big")
    assert "in00000000001" in left_out and "Their items are still in the other files." in left_out
    assert any("longer than 9,999 bytes and were cut short" in w for w in warnings)
    with History(site / "data" / "history.sqlite") as h:      # what the page and the app read
        assert h.last_run("chq")["report"]["warnings"] == warnings

    assert main(["-s", str(site), "preview", "chq", "-n", "2"]) == 0
    assert any("left out of the MARC file" in w for w in latest_report(site, "preview-")["warnings"])


def test_bibs_with_items_left_out_of_their_marc_record_are_warned_about():
    from pymarc import Field, Indicators, Record, Subfield

    from folio_exchange.build import BuildReport
    from folio_exchange.marc import MarcBuilder
    from folio_exchange.runner import marc_warnings

    rec = Record(leader="00000nam a2200000 a 4500")
    rec.add_field(Field(tag="245", indicators=Indicators("0", "0"), subfields=[Subfield("a", "T")]))
    mb = MarcBuilder({"embed_items": True, "item_field": {"tag": "949", "max_per_record": 2,
                                                          "subfields": {"a": "barcode"}}}, lambda n, v: v)
    assert mb.finalize(rec, {"hrid": "in7", "id": "u7"}, [{"barcode": f"B{i}"} for i in range(3)]) is not None
    rep = BuildReport(outputs={"bibs": ["b.mrc"], "items": ["i.csv"]}, marc_items_truncated=mb.truncated,
                      marc_size_examples=getattr(mb, "examples", {}))

    class Site:
        folio: dict = {}

    assert marc_warnings(Site(), rep) == [
        "1 bibs had more items than fit in one MARC record, so some items were left out of it (for example in7). "
        "Every item is still in the other files."]
