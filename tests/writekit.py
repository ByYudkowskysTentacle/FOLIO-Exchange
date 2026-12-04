"""Helpers for the write module's tests: a site with writing turned on, against the mock FOLIO.

The write account is ``fx-writer``, whose password the mock FOLIO knows as ``write-secret``; it comes from
FOLIO_WRITE_PASSWORD, never from a keyring.
"""
from __future__ import annotations

import uuid
from pathlib import Path

import pytest
import yaml

WRITER, WRITE_PASSWORD = "fx-writer", "write-secret"


def turn_on(root: Path, **writes) -> Path:
    """Add a writes: block to root/site.yaml (enabled, as fx-writer, unless ``writes`` says otherwise)."""
    path = root / "site.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data["writes"] = {"enabled": True, "username": WRITER, "max_per_second": 50, **writes}
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return root


@pytest.fixture
def wsite(site, monkeypatch):
    """The conftest ``site`` with the write module on, signing in as fx-writer."""
    monkeypatch.setenv("FOLIO_WRITE_PASSWORD", WRITE_PASSWORD)
    return turn_on(site)


@pytest.fixture(autouse=True)
def at_a_terminal(monkeypatch):
    """The typed confirmation refuses input that isn't a terminal, and pytest's isn't: tests answer it by patching
    input(), as a person at the keyboard. ``test_writes_apply`` checks the refusal with the real check."""
    monkeypatch.setattr("folio_exchange.writes.cli.terminal", lambda: True)


@pytest.fixture
def settle_now(monkeypatch):
    """No wait before an unconfirmed save that still shows the old values is taken as not saved."""
    from datetime import timedelta

    monkeypatch.setattr("folio_exchange.writes.engine.SETTLE_WAIT", timedelta(0))


@pytest.fixture
def no_sleep(monkeypatch):
    import time

    from folio_exchange.writes import client as wclient

    monkeypatch.setattr(wclient.time, "sleep", lambda s: None)
    monkeypatch.setattr(time, "sleep", lambda s: None)


# ------------------------------------------------------------------ write jobs
# Items in the mock FOLIO: U(21)..U(28), HRIDs it21..it28, barcodes B0001..B0008 (it24 has none).
def U(n: int) -> str:
    """The mock FOLIO's IDs: U(21) is it21."""
    return str(uuid.UUID(int=n))


DATE_ADDED, LAST_CHECKOUT = U(333), U(334)
PILOT_JOB = """\
job: legacy-history
title: Legacy history notes
record_type: item
match:
  key: id
  column: item_id
input:
  file: inputs/legacy-history.csv
operations:
  - add_note:
      type: Legacy date added
      from: date_added
      staff_only: true
      check: date
  - add_note:
      type: Legacy last checkout
      from: last_checkout
      staff_only: true
      check: date
limits:
  max_records: 6000
  max_errors: 10
"""
# Made-up values: four items, one with no last checkout, one ID that isn't in FOLIO.
PILOT_ROWS = [
    ["item_id", "date_added", "last_checkout"],
    [U(21), "1998-03-15", "2019-11-02"],
    [U(22), "2001-07-30", ""],
    [U(23), "1987-01-09", "2015-05-21"],
    [U(99), "2003-04-01", "2004-04-01"],
]


def add_pilot_note_types(folio) -> None:
    """The two item note types the pilot library makes in FOLIO Settings before its job runs."""
    folio.data["itemNoteTypes"] += [{"id": DATE_ADDED, "name": "Legacy date added"},
                                    {"id": LAST_CHECKOUT, "name": "Legacy last checkout"}]


def write_job(root: Path, text: str, name: str | None = None) -> Path:
    data = yaml.safe_load(text)
    path = root / "write-jobs" / f"{name or data['job']}.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def write_values(root: Path, rows: list[list[str]], rel: str = "inputs/legacy-history.csv",
                 encoding: str = "utf-8") -> Path:
    import csv
    import io

    path = root / "write-jobs" / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    buf = io.StringIO()
    csv.writer(buf, lineterminator="\n").writerows(rows)
    path.write_bytes(buf.getvalue().encode(encoding))
    return path


@pytest.fixture
def pilot(wsite, folio):
    """The pilot job (two staff-only item notes from a CSV keyed by item ID) on a site with writing on."""
    add_pilot_note_types(folio)
    write_job(wsite, PILOT_JOB)
    write_values(wsite, PILOT_ROWS)
    return wsite
