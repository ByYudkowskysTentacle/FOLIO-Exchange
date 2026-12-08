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


# ------------------------------------------------------- 14: line breaks in item text other than call numbers
def test_line_breaks_in_any_item_text_become_spaces():
    from folio_exchange.fields import Ref, RowBuilder

    rb = RowBuilder(Ref(**{k: {} for k in Ref.__dataclass_fields__}), {"timezone": "UTC"}, None)
    row = rb.build({"id": "i1", "hrid": "it1", "effectiveCallNumberComponents": {"callNumber": "QA76"},
                    "volume": "v.\n2", "enumeration": "no. 3\r\n", "chronology": "1999\n2000", "copyNumber": "2\n",
                    "itemIdentifier": "OLD\n21", "numberOfPieces": "2 \n discs"}, {}, {}, {})
    assert (row["volume"], row["enumeration"], row["chronology"], row["copy_number"]) == ("v. 2", "no. 3",
                                                                                          "1999 2000", "2")
    assert row["item_identifier"] == "OLD 21" and row["number_of_pieces"] == "2 discs"
    assert row["call_number_full"] == "QA76 v. 2 no. 3 1999 2000 c.2"


def test_the_item_file_has_one_line_per_item_whatever_the_item_text(site, folio):
    import csv

    items = {i["barcode"]: i for i in folio.data["items"]}
    items["B0001"].update(copyNumber="1\n", numberOfPieces="2\n")
    items["B0002"].update(volume="v.\n2", enumeration="no.\r\n3", chronology="1999\n2000")
    assert main(["-s", str(site), "run", "chq", "--no-deliver"]) == 0
    run = sorted(p for p in (site / "out" / "chq").iterdir() if p.is_dir() and p.name[:1].isdigit())[-1]
    psv = next(run.glob("*.psv"))
    with open(psv, newline="", encoding="utf-8") as fh:
        rows = {r["Barcode"]: r for r in csv.DictReader(fh, delimiter="|")}
    assert (rows["B0002"]["Volume"], rows["B0002"]["Enumeration"], rows["B0002"]["Chronology"]) == (
        "v. 2", "no. 3", "1999 2000")
    assert rows["B0001"]["Copy_number"] == "1" and rows["B0001"]["Number_of_pieces"] == "2"
    assert len(psv.read_text(encoding="utf-8").splitlines()) == len(rows) + 1    # header plus a line per item


# ------------------------------------------------------- 18: output file names that differ only by case
@pytest.mark.parametrize("file_name, extension", [("{prefix}_ITEMS_{date}", "psv"), ("{prefix}_items_{date}", "PSV")])
def test_two_outputs_whose_file_names_differ_only_in_case_are_refused(file_name, extension):
    import yaml

    from folio_exchange.config import BUNDLED_RECIPES
    from folio_exchange.recipe import validate_recipe

    data = yaml.safe_load((BUNDLED_RECIPES / "chq-academic" / "1.0.0.yaml").read_text(encoding="utf-8"))
    data["outputs"].append({"name": "copy", "format": "delimited", "file_name": file_name, "extension": extension,
                            "columns": [{"header": "Item", "field": "item_id"}]})
    problems = [p for p in validate_recipe(data, "x") if "outputs.copy.file_name" in p]
    assert problems and "differ only in case, so they are the same file on Windows" in problems[0]
    assert "each output needs its own file name" in problems[0]


# ------------------------------------------------------- 19: two previews of one site at once
def test_two_previews_of_one_site_at_once_each_have_their_own_cache(site, monkeypatch):
    import os
    import time

    from folio_exchange import runner
    from folio_exchange.config import load_site
    from folio_exchange.recipe import load_feeds
    from folio_exchange.sync import Syncer

    s = load_site(site)
    feed = load_feeds(s)[0]
    real = Syncer.sample
    seen = {}

    def sample(self, reads, instances):
        if "inner" not in seen:                    # while the first preview's cache is open, a second preview runs
            seen["inner"] = None
            seen["inner"] = runner.preview(s, feed, 2)
            seen["outer_left"] = self.cache.path.exists()
        return real(self, reads, instances)

    monkeypatch.setattr(Syncer, "sample", sample)
    stale = site / "data" / "preview-cache.sqlite"            # left by an older version, days ago
    stale.parent.mkdir(parents=True, exist_ok=True)
    stale.write_bytes(b"")
    os.utime(stale, (time.time() - 3 * 86400,) * 2)
    outer = runner.preview(s, feed, 2)
    assert seen["inner"].status == "preview" and outer.status == "preview", (seen["inner"].report, outer.report)
    assert seen["outer_left"]                                 # the second preview never removed the first one's
    assert not list((site / "data").glob("preview-cache*"))   # both cleaned up afterwards, and the stale one too


# ------------------------------------------------------- 21: a malformed recipe file
def misshapen_recipe(version="1.2.0") -> bytes:
    """A recipe whose checks fail with a TypeError rather than a RecipeError (columns: 5, not a list)."""
    import yaml
    from test_sources import newer

    data = yaml.safe_load(newer(version))
    next(o for o in data["outputs"] if o["format"] == "delimited")["columns"] = 5
    return yaml.safe_dump(data, sort_keys=False).encode("utf-8")


def test_a_misshapen_recipe_file_is_a_problem_not_a_traceback(site, capsys):
    from folio_exchange.config import load_site
    from folio_exchange.recipe import RecipeLibrary

    s = load_site(site)
    path = s.recipe_dirs[0] / "chq-academic" / "1.2.0.yaml"
    path.parent.mkdir(parents=True)
    path.write_bytes(misshapen_recipe())
    (problem,) = RecipeLibrary(s.recipe_dirs).problems()
    assert str(path) in problem and "could not be checked (TypeError" in problem
    assert main(["-s", str(site), "run", "chq", "--no-deliver"]) == 0    # the other recipes still load
    main(["-s", str(site), "feeds"])
    out = capsys.readouterr()
    assert "Traceback" not in out.out + out.err


def test_a_misshapen_recipe_from_a_vendor_is_refused_not_a_traceback(tmp_path):
    from sitekit import make_site
    from test_sources import BUNDLED, FakeGitHub

    from folio_exchange import sources
    from folio_exchange.config import load_site
    from folio_exchange.recipe import RecipeLibrary

    s = load_site(make_site(tmp_path / "site", "https://folio.example.org"))
    gh = FakeGitHub({"recipes/chq-academic/1.0.0.yaml": BUNDLED, "recipes/chq-academic/1.2.0.yaml": misshapen_recipe()})
    result = sources.check(s, RecipeLibrary(s.recipe_dirs), "foliohq", http=gh)
    by_version = {r["version"]: r for r in result["recipes"]}
    assert by_version["1.0.0"]["status"] == "installed"
    assert by_version["1.2.0"]["status"] == "invalid" and "could not be checked (TypeError" in \
        by_version["1.2.0"]["problem"]


# ------------------------------------------------------- 25: a bug's traceback, and the truncated-download guard
def test_an_unexpected_failure_logs_its_traceback_at_warning(site, monkeypatch, caplog):
    from folio_exchange import runner

    def broken(*args, **kwargs):
        raise RuntimeError("a bug in the build")

    monkeypatch.setattr(runner, "build", broken)
    with caplog.at_level(logging.WARNING):
        assert main(["-s", str(site), "run", "chq", "--no-deliver"]) == 1
    tracebacks = [r for r in caplog.records if r.levelno == logging.WARNING and "Traceback" in r.getMessage()]
    assert tracebacks and "a bug in the build" in tracebacks[0].getMessage()


def test_a_download_that_stops_early_fails_and_removes_nothing(site):
    from folio_exchange.cache import Cache
    from folio_exchange.client import FolioError
    from folio_exchange.config import load_site
    from folio_exchange.runner import client_for
    from folio_exchange.sync import Syncer

    assert main(["-s", str(site), "run", "chq", "--no-deliver"]) == 0     # a full cache to lose
    s = load_site(site)
    client = client_for(s)
    client.connect()
    real_pages = client.iter_pages

    def first_page_only(path, key, query=None, page_size=None):   # the paging ended after one page
        for page in real_pages(path, key, query, page_size):
            yield page
            return

    client.iter_pages = first_page_only
    client.count = lambda path: 1000                                     # FOLIO says it holds far more
    cache = Cache(s.cache_path)
    try:
        before = cache.count("items")
        with pytest.raises(FolioError, match=r"Fetched 2 items but FOLIO had 1,000; the download stopped early"):
            Syncer(client, cache, s).sync_entity("items", "full", None)
        assert cache.count("items") == before                           # nothing was removed from the cache
        assert cache.get_meta("items.incomplete") == "1"                # the next run tries a full download again
    finally:
        cache.close()
