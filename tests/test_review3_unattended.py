"""Third review, unattended runs (findings 4, 5 and 10): a cache that mixes two FOLIOs after a first sync failed
part way, a scheduled pass ended during the sync with no trace, and a site.yaml that no longer loads."""
import json
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest
from sitekit import make_feed, write_yaml
from test_fix_now import last_report

from folio_exchange import client as client_mod
from folio_exchange import feedops, notify, runner
from folio_exchange.cache import Cache
from folio_exchange.cli import main
from folio_exchange.config import load_site, read_yaml
from folio_exchange.history import History
from folio_exchange.recipe import RecipeLibrary, load_all
from folio_exchange.sync import Syncer


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr(client_mod.time, "sleep", lambda s: None)


def run(site, *args) -> int:
    return main(["-s", str(site), "run", "chq", "--no-deliver", *args])


def set_tenant(site, tenant: str) -> None:
    raw = read_yaml(site / "site.yaml")
    raw["folio"]["tenant"] = tenant                       # the mock answers any tenant
    write_yaml(site / "site.yaml", raw)


def quarantined(site) -> list:
    return sorted((site / "data").glob("cache.other-folio-*.sqlite"))


def cache_meta(site, key: str) -> str | None:
    c = Cache(site / "data" / "cache.sqlite")
    try:
        return c.get_meta(key)
    finally:
        c.close()


# ------------------------------------------------------- 4: a first sync that failed, then another FOLIO
def test_a_failed_first_sync_then_another_folio_downloads_afresh(site, folio):
    folio.forbid.add("/item-storage/items")                # instances and holdings finish, items are refused
    assert run(site) == 1
    assert cache_meta(site, "instances.last_sync") is not None
    assert cache_meta(site, "folio_source").endswith("tenant diku")   # stamped before the first download
    folio.forbid.clear()
    set_tenant(site, "production")
    assert run(site) == 0
    assert quarantined(site)                               # the test tenant's records were moved aside
    assert last_report(site)[1]["sync"]["mode"]["instances"] == "full"
    assert cache_meta(site, "folio_source").endswith("tenant production")


def test_a_failed_first_sync_carries_on_against_the_same_folio(site, folio):
    folio.forbid.add("/item-storage/items")
    assert run(site) == 1
    folio.forbid.clear()
    assert run(site) == 0
    assert not quarantined(site)                           # not rebuilt from scratch on every pass
    mode = last_report(site)[1]["sync"]["mode"]
    assert mode["instances"] == "delta" and mode["items"] == "full"


def test_an_unstamped_cache_that_holds_records_is_rebuilt_once(site):
    """A cache from a version before the stamp, or one whose every sync failed before this version."""
    assert run(site) == 0
    c = Cache(site / "data" / "cache.sqlite")
    c.db.execute("DELETE FROM meta WHERE key='folio_source'")
    c.db.commit()
    c.close()
    assert run(site, "--skip-sync") == 1                   # a build alone refuses it
    assert run(site) == 0
    assert len(quarantined(site)) == 1
    assert last_report(site)[1]["sync"]["mode"]["instances"] == "full"
    assert run(site) == 0
    assert len(quarantined(site)) == 1                     # once only: the new cache is stamped
    assert last_report(site)[1]["sync"]["mode"]["instances"] == "delta"
