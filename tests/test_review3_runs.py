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
