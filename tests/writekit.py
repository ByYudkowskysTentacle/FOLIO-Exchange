"""Helpers for the write module's tests: a site with writing turned on, against the mock FOLIO.

The write account is ``fx-writer``, whose password the mock FOLIO knows as ``write-secret``; it comes from
FOLIO_WRITE_PASSWORD, never from a keyring.
"""
from __future__ import annotations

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


@pytest.fixture
def no_sleep(monkeypatch):
    import time

    from folio_exchange.writes import client as wclient

    monkeypatch.setattr(wclient.time, "sleep", lambda s: None)
    monkeypatch.setattr(time, "sleep", lambda s: None)

