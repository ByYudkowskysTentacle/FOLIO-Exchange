"""W1: nothing but the write module can write, and the write module can write only what's listed."""
from __future__ import annotations

import ast
import json
import subprocess
import sys
from pathlib import Path

import pytest
from sitekit import make_feed
from writekit import WRITE_PASSWORD, WRITER, turn_on

from folio_exchange.cli import main
from folio_exchange.client import FolioClient, FolioError, guard
from folio_exchange.config import load_site
from folio_exchange.errors import ConfigError, PatronDataRefused
from folio_exchange.recipe import RecipeLibrary, load_feed
from folio_exchange.writes import account, registry
from folio_exchange.writes.client import WriteClient, WriteConflict, WriteForbidden, WriteUncertain
from folio_exchange.writes.registry import ALLOWED, write_guard

PACKAGE = Path(__file__).parents[1] / "src" / "folio_exchange"
SCHEMAS = PACKAGE / "schemas"
ITEM = "00000000-0000-0000-0000-000000000015"          # it21 in the mock FOLIO


# ------------------------------------------------------------------ who imports the write module
def _imports_writes(path: Path) -> list[tuple[int, bool]]:
    """(line, inside a function) for every import of folio_exchange.writes in ``path``."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found = []

    def visit(node, in_function):
        for child in ast.iter_child_nodes(node):
            inner = in_function or isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))
            if isinstance(child, ast.ImportFrom):
                mod = child.module or ""
                names = {a.name for a in child.names}
                if ("writes" in mod.split(".") or (child.level and mod == "" and "writes" in names)
                        or mod.endswith("folio_exchange") and "writes" in names):
                    found.append((child.lineno, in_function))
            elif isinstance(child, ast.Import) and any("folio_exchange.writes" in a.name for a in child.names):
                found.append((child.lineno, in_function))
            visit(child, inner)

    visit(tree, False)
    return found


def test_only_the_write_module_and_one_lazy_import_in_cli_load_it():
    outside = {}
    for path in PACKAGE.rglob("*.py"):
        rel = path.relative_to(PACKAGE).as_posix()
        if rel.startswith("writes/"):
            continue
        hits = _imports_writes(path)
        if hits:
            outside[rel] = hits
    assert set(outside) == {"cli.py"}, outside
    assert len(outside["cli.py"]) == 1 and outside["cli.py"][0][1], "cli.py must import it once, in a function"


@pytest.mark.parametrize("module", ["runner", "schedule", "recipe", "sync", "jobs", "ui", "views", "setupops",
                                   "feedops", "wizard", "client", "reads"])
def test_feed_modules_never_import_it(module):
    assert _imports_writes(PACKAGE / f"{module}.py") == []


def test_the_desktop_app_never_imports_it():
    for path in (PACKAGE / "desktop").rglob("*.py"):
        assert _imports_writes(path) == [], path


def test_run_due_never_loads_the_write_module(site):
    code = ("import sys; from folio_exchange import cli, runner, schedule, ui, views; "
            f"code = cli.main(['-s', {str(site)!r}, 'run', '--due']); "
            "print(code, 'folio_exchange.writes' in sys.modules)")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True,
                         cwd=Path(__file__).parent)
    assert out.stdout.strip().splitlines()[-1] == "0 False"


def test_recipes_and_feeds_have_no_way_to_name_a_write_job(site):
    for name in ("recipe.schema.json", "feed.schema.json"):
        text = (SCHEMAS / name).read_text(encoding="utf-8").lower()
        schema = json.loads(text)
        assert "write" not in schema["properties"] and "writes" not in schema["properties"], name
        assert "write-job" not in text and "write_job" not in text, name
    make_feed(site, writes={"job": "legacy-history"})
    with pytest.raises(ConfigError, match="writes: unknown setting"):
        load_feed(site / "feeds" / "chq.yaml", RecipeLibrary(load_site(site).recipe_dirs), site)


# ------------------------------------------------------------------ the guards
@pytest.mark.parametrize("method,path", [
    ("PUT", f"/item-storage/items/{ITEM}"), ("PUT", "/inventory/instances/" + ITEM),
    ("PUT", "/holdings-storage/holdings/" + ITEM), ("DELETE", "/locations"), ("POST", "/item-storage/items"),
    ("PUT", "/records-editor/records/" + ITEM),
])
def test_the_read_guard_still_refuses_every_write(method, path):
    with pytest.raises(FolioError):
        guard(method, path)


@pytest.mark.parametrize("method,path", [
    ("GET", f"/item-storage/items/{ITEM}"), ("PUT", f"/item-storage/items/{ITEM}"),
    ("GET", "/item-storage/items?query=hrid%3D%3D%22it21%22"), ("GET", "/item-note-types"),
    ("PUT", f"/holdings-storage/holdings/{ITEM}"), ("PUT", f"/inventory/instances/{ITEM}"),
    ("GET", "/users-keycloak/_self?expandPermissions=true"), ("POST", "/authn/login-with-expiry"),
    ("GET", "/statistical-codes"), ("GET", f"/records-editor/records?externalId={ITEM}"),
    ("PUT", f"/records-editor/records/{ITEM}"),
])
def test_the_write_guard_allows_what_is_listed(method, path):
    write_guard(method, path)


@pytest.mark.parametrize("method,path,words", [
    ("DELETE", f"/item-storage/items/{ITEM}", "never deletes"),
    ("DELETE", "/item-storage/items", "never deletes"),
    ("POST", "/item-storage/items", "never creates"),
    ("POST", "/item-storage/batch/synchronous?upsert=true", "never creates"),
    ("PUT", "/item-storage/items", "not on the write module's list"),
    ("PUT", "/item-storage/items/not-a-uuid", "not on the write module's list"),
    ("PUT", f"/item-storage/items/{ITEM}/..", "not on the write module's list"),
    ("PUT", f"/item-storage/items/{ITEM}/../../locations", "not on the write module's list"),
    ("PUT", "/item-storage/items/%2e%2e", "not on the write module's list"),
    ("PATCH", f"/item-storage/items/{ITEM}", "not on the write module's list"),
    ("PUT", f"/locations/{ITEM}", "not on the write module's list"),
    ("PUT", f"/item-note-types/{ITEM}", "not on the write module's list"),
    ("GET", "/loan-storage/loans", "not on the write module's list"),
    ("PUT", f"/instance-storage/instances/{ITEM}", "not on the write module's list"),
])
def test_the_write_guard_refuses_everything_else(method, path, words):
    with pytest.raises(FolioError, match=words):
        write_guard(method, path)


@pytest.mark.parametrize("method,path", [
    ("GET", "/users"), ("PUT", f"/users/{ITEM}"), ("GET", "/users-keycloak/users"),
    ("GET", f"/users-keycloak/users/{ITEM}"), ("PUT", "/users-keycloak/_self"), ("DELETE", "/users-keycloak/_self"),
    ("GET", "/users-keycloak/_self/x"), ("GET", "/circulation/loans"), ("PUT", f"/request-storage/requests/{ITEM}"),
    ("DELETE", f"/accounts/{ITEM}"), ("GET", "/notes"),
])
def test_the_write_guard_refuses_patron_paths_first(method, path):
    with pytest.raises(PatronDataRefused):
        write_guard(method, path)


def test_no_delete_and_no_post_but_login_is_on_the_list():
    assert not [m for m, _t in ALLOWED if m == "DELETE"]
    assert {t for m, t in ALLOWED if m == "POST"} == {"/authn/login-with-expiry", "/authn/login"}
    assert all(t.endswith("{id}") for m, t in ALLOWED if m == "PUT")


def test_a_record_path_takes_only_an_id():
    t = registry.record_type("item")
    assert t.path(ITEM, write=True) == f"/item-storage/items/{ITEM}"
    for bad in ("../locations", "", "it21", f"{ITEM}/x"):
        with pytest.raises(FolioError, match="isn't a FOLIO record ID"):
            t.path(bad)


def test_capabilities_follow_folio_s_mapping():
    assert registry.capability("inventory-storage.items.item.put") == "inventory-storage_items_item.edit"
    assert registry.capability("inventory-storage.items.item.get") == "inventory-storage_items_item.view"


# ------------------------------------------------------------------ the write client against the mock
def writer(folio, password=WRITE_PASSWORD) -> WriteClient:
    return WriteClient(folio.url, "diku", WRITER, password, max_retries=2)


def test_the_write_client_reads_and_writes_one_record(folio):
    c = writer(folio)
    rec = c.get(f"/item-storage/items/{ITEM}")
    assert rec["_version"] == 1 and rec["hrid"] == "it21"
    rec["copyNumber"] = "2"
    assert c.request("PUT", f"/item-storage/items/{ITEM}", json=rec) is None
    assert folio.find("items", ITEM)["copyNumber"] == "2" and folio.version(ITEM) == 2
    assert folio.writes[-1]["user"] == WRITER


def test_the_write_client_refuses_before_sending(folio):
    c = writer(folio)
    c.login()
    folio.requests.clear()
    for method, path in (("DELETE", f"/item-storage/items/{ITEM}"), ("GET", "/users"),
                         ("POST", "/item-storage/items"), ("PUT", "/locations/" + ITEM)):
        with pytest.raises((FolioError, PatronDataRefused)):
            c.request(method, path, json={})
    assert folio.requests == [] and folio.writes == []


def test_a_stale_or_missing_version_is_a_conflict(folio):
    c = writer(folio)
    rec = c.get(f"/item-storage/items/{ITEM}")
    folio.edit("items", ITEM, lambda r: r.update(volume="v.9"))       # someone saves it meanwhile
    with pytest.raises(WriteConflict) as err:
        c.request("PUT", f"/item-storage/items/{ITEM}", json=rec)
    assert err.value.status == 409
    del rec["_version"]
    with pytest.raises(WriteConflict):
        c.request("PUT", f"/item-storage/items/{ITEM}", json=rec)
    assert folio.find("items", ITEM)["volume"] == "v.9"


def test_a_put_is_never_sent_blind_a_second_time(folio, no_sleep):
    c = writer(folio)
    rec = c.get(f"/item-storage/items/{ITEM}")
    folio.drop_put = [True]                                   # saved, but the answer never came
    with pytest.raises(WriteUncertain):
        c.request("PUT", f"/item-storage/items/{ITEM}", json=rec)
    assert len([w for w in folio.writes if w["method"] == "PUT"]) == 1
    folio.fail_put = [502]
    with pytest.raises(WriteUncertain):
        c.request("PUT", f"/item-storage/items/{ITEM}", json=c.get(f"/item-storage/items/{ITEM}"))
    assert len([w for w in folio.writes if w["method"] == "PUT"]) == 2


def test_busy_answers_wait_and_send_again_a_403_stops(folio, no_sleep):
    c = writer(folio)
    rec = c.get(f"/item-storage/items/{ITEM}")
    folio.fail_put = [503, 429]
    c.request("PUT", f"/item-storage/items/{ITEM}", json=rec)
    assert len(folio.writes) == 3 and folio.version(ITEM) == 2
    folio.forbid.add("/item-storage/items/")
    with pytest.raises(WriteForbidden):
        c.request("PUT", f"/item-storage/items/{ITEM}", json=c.get("/item-note-types"))


def test_errors_never_include_the_write_password(folio):
    c = writer(folio, password="wrong-write-pass-42")
    with pytest.raises(FolioError) as err:
        c.get(f"/item-storage/items/{ITEM}")
    assert "wrong-write-pass-42" not in str(err.value)


def test_the_read_client_still_cannot_write_through_the_mock(folio):
    c = FolioClient(folio.url, "diku", "fx_reader", "secret")
    with pytest.raises(FolioError, match="not a path in the reads registry|read-only"):
        c.request("PUT", f"/item-storage/items/{ITEM}", json={})
    assert folio.writes == []


# ------------------------------------------------------------------ the toggle and the account
def test_writes_are_off_by_default(site):
    s = load_site(site)
    assert s.writes == {"enabled": False, "username": None, "secret": "keyring", "max_per_second": 5,
                        "preview_valid_hours": 24, "check_permissions": True}
    assert s.writes_path == s.root / "data" / "writes.sqlite" and s.write_lock_path.name == "write.lock"
    with pytest.raises(account.WritesOff, match="writes.enabled: true"):
        account.client_for(s)


@pytest.mark.parametrize("writes,words", [
    ({"enabled": "yes"}, "writes.enabled: must be true or false"),
    ({"max_per_second": 0}, "writes.max_per_second"), ({"max_per_second": 500}, "writes.max_per_second"),
    ({"preview_valid_hours": 0}, "writes.preview_valid_hours"), ({"secret": "plain"}, "writes.secret"),
    ({"username": ""}, "writes.username"), ({"colour": "red"}, "writes.colour: unknown setting"),
    ({"password": "x"}, "secrets never go in files"), ({"check_permissions": "no"}, "writes.check_permissions"),
])
def test_bad_writes_settings_are_refused(site, writes, words):
    turn_on(site, **writes)
    with pytest.raises(ConfigError, match=words):
        load_site(site)


@pytest.mark.parametrize("username", [None, "FX_Reader"])   # left out, or folio.username in other letters
def test_the_feeds_account_writes_when_there_is_no_account_of_its_own(wsite, monkeypatch, username):
    """The maintainer's decision (2 Dec 2026): a separate write account is recommended, not required."""
    turn_on(wsite, username=username)
    monkeypatch.delenv("FOLIO_WRITE_PASSWORD")
    s = load_site(wsite)
    assert account.problems(s) == [] and not account.separate(s)
    assert account.account(s) == "fx_reader@diku"
    assert account.password_source(s) == s.folio_password_source()
    assert "Writing as the feeds' account, fx_reader@diku" in account.notice(s)
    c = account.client_for(s)
    assert isinstance(c, WriteClient) and c.username == "fx_reader"
    monkeypatch.delenv("FOLIO_PASSWORD")
    assert "No password found for the feeds' account fx_reader@diku" in account.problems(load_site(wsite))[0]


def test_a_shared_account_never_reads_the_folio_write_secret(wsite, monkeypatch):
    from folio_exchange import credentials

    asked = []
    real = credentials.resolve

    def spy(ref, service, acct, **kw):
        asked.append(service)
        return real(ref, service, acct, **kw)

    monkeypatch.setattr(credentials, "resolve", spy)
    monkeypatch.setenv("FOLIO_WRITE_PASSWORD", "not-this-one")
    turn_on(wsite, username=None)
    c = account.client_for(load_site(wsite))
    assert c._password != "not-this-one" and credentials.FOLIO_WRITE_SERVICE not in asked
    assert credentials.FOLIO_SERVICE in asked


def test_the_feeds_client_still_refuses_writes_with_the_same_account(wsite):
    turn_on(wsite, username=None)
    s = load_site(wsite)
    reader = FolioClient(s.folio["base_url"], "diku", "fx_reader", "x")
    with pytest.raises(FolioError, match="Refused PUT"):
        reader.request("PUT", "/item-storage/items/00000000-0000-0000-0000-000000000015", json={})


def test_a_separate_write_account_never_reads_the_feeds_password(wsite, monkeypatch):
    turn_on(wsite)
    monkeypatch.delenv("FOLIO_WRITE_PASSWORD")
    found = account.problems(load_site(wsite))
    assert "No password found for the write account fx-writer@diku" in found[0]
    assert "secret set folio-write" in found[0]
    # The read account's password is never used for writing, even when it's the only one there is.
    assert account.password_source(load_site(wsite)).startswith("NOT FOUND")


def test_the_write_password_comes_from_its_own_keyring_entry(wsite, monkeypatch):
    from test_setup import keyring as _keyring  # noqa: F401

    store = {("folio-exchange/folio-write", "fx-writer@diku"): WRITE_PASSWORD}
    import types

    fake = types.SimpleNamespace(get_password=lambda s, u: store.get((s, u)),
                                 set_password=lambda s, u, v: store.__setitem__((s, u), v),
                                 get_keyring=lambda: types.SimpleNamespace(priority=5))
    monkeypatch.setitem(sys.modules, "keyring", fake)
    monkeypatch.delenv("FOLIO_WRITE_PASSWORD")
    s = load_site(wsite)
    assert account.password_source(s) == "system keyring (folio-exchange/folio-write, fx-writer@diku)"
    assert account.client_for(s).username == WRITER


def test_secret_set_folio_write_stores_under_its_own_service(wsite, monkeypatch, capsys):
    import types

    store: dict = {}
    fake = types.SimpleNamespace(get_password=lambda s, u: store.get((s, u)),
                                 set_password=lambda s, u, v: store.__setitem__((s, u), v),
                                 get_keyring=lambda: types.SimpleNamespace(priority=5))
    monkeypatch.setitem(sys.modules, "keyring", fake)
    monkeypatch.setattr("getpass.getpass", lambda prompt="": "typed-write-pass")
    assert main(["-s", str(wsite), "secret", "set", "folio-write"]) == 0
    assert store == {("folio-exchange/folio-write", "fx-writer@diku"): "typed-write-pass"}
    out = capsys.readouterr().out
    assert "typed-write-pass" not in out and "folio-exchange/folio-write" in out
    assert main(["-s", str(wsite), "secret", "status"]) == 0
    assert "folio-write" in capsys.readouterr().out


def test_secret_status_wants_a_write_password_only_when_one_is_used(wsite, monkeypatch, capsys):
    """Regression: it listed folio-write, and failed, whenever writes.username was set: also when that named the
    feeds' account, whose own password is used, and while writing was off."""
    monkeypatch.delenv("FOLIO_WRITE_PASSWORD")
    monkeypatch.setitem(sys.modules, "keyring", None)
    assert main(["-s", str(wsite), "secret", "status"]) == 1                # its own account, on, no password
    assert "folio-write" in capsys.readouterr().out
    turn_on(wsite, enabled=False)
    assert main(["-s", str(wsite), "secret", "status"]) == 0
    assert "not used while writes.enabled is false" in capsys.readouterr().out
    turn_on(wsite, username=" FX_Reader ")                                  # the feeds' account, in other letters
    assert main(["-s", str(wsite), "secret", "status"]) == 0
    assert "folio-write" not in capsys.readouterr().out
    assert main(["-s", str(wsite), "secret", "set", "folio-write"]) == 1
    assert "writes.username is the feeds' account" in capsys.readouterr().err


def test_folio_write_is_not_a_feed_name(site):
    make_feed(site, name="folio-write")
    with pytest.raises(ConfigError, match="reserved"):
        load_feed(site / "feeds" / "folio-write.yaml", RecipeLibrary(load_site(site).recipe_dirs), site)


# ------------------------------------------------------------------ write status
def test_write_status_when_off_says_how_to_turn_it_on(site, capsys):
    assert main(["-s", str(site), "write", "status"]) == 0
    assert capsys.readouterr().out.strip() == account.TURN_ON


def test_write_status_names_the_account_and_where_its_password_is(wsite, capsys):
    assert main(["-s", str(wsite), "write", "status"]) == 0
    out = capsys.readouterr().out
    assert "Writing to FOLIO: on" in out and "fx-writer@diku (password: environment (FOLIO_WRITE_PASSWORD))" in out
    assert WRITE_PASSWORD not in out
    turn_on(wsite, username=None)
    assert main(["-s", str(wsite), "write", "status"]) == 0
    out = capsys.readouterr().out
    assert "Write account: fx_reader@diku (password: environment (FOLIO_PASSWORD))" in out
    assert "Writing as the feeds' account, fx_reader@diku" in out and "Read account:" not in out


def test_write_help_and_mistakes(site, capsys):
    with pytest.raises(SystemExit) as done:
        main(["-s", str(site), "write", "--help"])
    assert done.value.code == 0 and "folio-exchange write" in capsys.readouterr().out
    with pytest.raises(SystemExit) as done:
        main(["-s", str(site), "write", "explode"])
    assert done.value.code == 1
    with pytest.raises(SystemExit) as done:
        main(["-s", str(site), "run", "--bogus"])
    assert done.value.code == 1
