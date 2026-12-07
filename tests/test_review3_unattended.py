"""Third review, unattended runs (findings 4, 5 and 10): a cache that mixes two FOLIOs after a first sync failed
part way, a scheduled pass ended during the sync with no trace, and a site.yaml that no longer loads."""
import json
from datetime import datetime, timedelta, timezone

import pytest
from sitekit import make_feed, write_yaml
from test_fix_now import last_report

from folio_exchange import client as client_mod
from folio_exchange import feedops, notify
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


# ------------------------------------------------------- 5: a scheduled pass ended during the sync
class Killed(BaseException):
    """Stands in for the end of the process (Task Scheduler's 12-hour limit, a power cut): nothing catches it."""


class FakeSend:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

    def __call__(self, alerts, subject, text, account="default"):
        self.sent.append((subject, text))
        return ["webhook"]

    def texts(self) -> list[str]:
        return [text for _subject, text in self.sent]


@pytest.fixture
def alerts(site, monkeypatch):
    edit_site(site, alerts={"on": "failure", "webhook": "env:HOOK"})
    fake = FakeSend()
    monkeypatch.setattr(notify, "send", fake)
    return fake


def edit_site(root, **sections) -> None:
    raw = read_yaml(root / "site.yaml")
    for key, values in sections.items():
        raw[key] = {**(raw.get(key) or {}), **values}
    write_yaml(root / "site.yaml", raw)


def history(site) -> History:
    return History(site / "data" / "history.sqlite")


def due_daily(site) -> None:
    make_feed(site, schedule="daily 00:00")
    with history(site) as h:
        h.set_meta("feed_seen:chq", (datetime.now(timezone.utc) - timedelta(days=7)).isoformat())


def due(site) -> int:
    return main(["-s", str(site), "run", "--due"])


def end_the_pass_during_the_sync(monkeypatch, during=None):
    """The next sync downloads the reference data, then the process ends inside the sync itself."""
    original = Syncer.sync_entity

    def ended(self, entity, mode, since):
        if during is not None:
            during()
        raise Killed()

    monkeypatch.setattr(Syncer, "sync_entity", ended)
    return lambda: monkeypatch.setattr(Syncer, "sync_entity", original)


def stopped(texts: list[str]) -> list[str]:
    return [t for t in texts if "stopped without finishing" in t]


def test_a_pass_ended_during_the_sync_is_failed_and_alerted_by_the_next(site, alerts, monkeypatch):
    due_daily(site)
    restore = end_the_pass_during_the_sync(monkeypatch)
    with pytest.raises(Killed):
        due(site)
    restore()
    with history(site) as h:
        row = h.last_run("chq")
    assert row["status"] == "running" and row["trigger"] == "schedule"   # recorded before the sync began
    assert stopped(alerts.texts()) == []
    due(site)
    with history(site) as h:
        killed = h.get(row["id"])
    assert killed["status"] == "failed" and "stopped without finishing" in killed["error"]
    told = stopped(alerts.texts())
    when = datetime.fromisoformat(row["started"]).astimezone().strftime("%Y-%m-%d %H:%M")
    assert len(told) == 1 and f"The run of chq that started {when}" in told[0]
    due(site)
    assert len(stopped(alerts.texts())) == 1                           # once per such pass, not every hour


def test_a_pass_ended_during_the_sync_counts_as_the_slots_attempt(site, alerts, monkeypatch):
    edit_site(site, runs={"max_attempts_per_slot": 1})
    due_daily(site)
    restore = end_the_pass_during_the_sync(monkeypatch)
    with pytest.raises(Killed):
        due(site)
    restore()
    assert due(site) == 0                                              # the slot's only attempt was the one lost
    given_up = [t for t in alerts.texts() if "was given up after 1 failed attempt(s)" in t]
    assert len(given_up) == 1 and "stopped without finishing" in given_up[0]
    with history(site) as h:
        assert [r["status"] for r in h.runs("chq")] == ["failed"]


def test_a_pass_still_syncing_is_not_reported_as_lost(site, alerts, monkeypatch):
    due_daily(site)
    seen = []

    def another_start():                                               # the lock is held by the pass syncing
        assert due(site) == 0
        with history(site) as h:
            seen.append(h.last_run("chq")["status"])

    restore = end_the_pass_during_the_sync(monkeypatch, during=another_start)
    with pytest.raises(Killed):
        due(site)
    restore()
    assert seen == ["running"] and stopped(alerts.texts()) == []


# ------------------------------------------------------- 10: a site.yaml that no longer loads
def test_a_site_yaml_that_no_longer_loads_still_leaves_a_trace(site):
    good = (site / "site.yaml").read_text(encoding="utf-8")
    (site / "site.yaml").write_text(good + "runs: [broken\n", encoding="utf-8")   # a hand edit gone wrong
    assert due(site) == 1
    logged = (site / "logs" / "folio-exchange.log").read_text(encoding="utf-8")
    assert "layout is broken" in logged and "The scheduled pass didn't run" in logged
    ended = json.loads((site / "data" / feedops.LAST_PASS).read_text(encoding="utf-8"))
    assert ended["error"].startswith("ConfigError: ") and "layout is broken" in ended["error"]
    (site / "site.yaml").write_text(good, encoding="utf-8")
    s = load_site(site)
    feeds, _errors = load_all(s, RecipeLibrary(s.recipe_dirs))
    with History(s.history_path) as h:
        task = feedops.task_status(h, feeds, datetime.now(timezone.utc), lock_path=s.lock_path)
    assert task["state"] == "stale" and task.get("failing")            # what check and the page show
    assert "the last pass ended with ConfigError" in task["text"]


def test_a_site_yaml_that_no_longer_loads_logs_any_command(site):
    (site / "site.yaml").write_text("folio: [broken\n", encoding="utf-8")
    assert main(["-s", str(site), "check"]) == 1
    assert "layout is broken" in (site / "logs" / "folio-exchange.log").read_text(encoding="utf-8")
    assert not (site / "data" / feedops.LAST_PASS).exists()           # only a scheduled pass is noted there
