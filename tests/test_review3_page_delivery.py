"""Third review round: the page sends only what it showed, a server name with capitals keeps its pin, password and
destination, and two sites in folders of the same name never share a scheduled task without a word."""
import types
from pathlib import Path

import pytest
import test_setup
import test_ui
import yaml
from sitekit import FOLIO_TEST_PASSWORD, make_feed
from test_setup import KEYS, sftp_form
from test_ui import call, wait

from folio_exchange import credentials, delivery, schedule, setupops, siteops
from folio_exchange.cli import _register_task, build_parser
from folio_exchange.config import load_site, read_yaml
from folio_exchange.errors import ConfigError
from folio_exchange.history import History
from folio_exchange.recipe import RecipeLibrary
from folio_exchange.wintools import system_tool
from folio_exchange.wizard import ScriptedPrompter, run_wizard

keyring = test_setup.keyring        # the in-memory keyring in place of Credential Manager
server = test_ui.server             # the page, served for the test


# ------------------------------------------------------------ 2: the page's release checks what it showed
def test_the_page_refuses_older_files_when_a_newer_run_failed_after_it_showed_them(server, site):
    """Regression (review 3, finding 2): the page released the run it was told with no ``expected``, so a run that
    failed after "Review and send…" was opened didn't stop the older files going to the vendor."""
    done = wait(server, call(server, "/api/feeds/chq/run", {})[1])
    assert done["result"]["status"] == "held"
    summary = call(server, "/api/feeds/chq/release-preview", {})[1]
    with History(load_site(site).history_path) as hist:                 # a scheduled run fails meanwhile
        rid = hist.start_run("chq", "chq-academic", "1.0.0", "schedule", None)
        hist.finish_run(rid, "failed", error="FOLIO did not answer.")
    status, job, _ = call(server, "/api/feeds/chq/release", {"run_dir": summary["run_dir"]})
    assert status == 200
    done = wait(server, job)
    assert done["status"] != "done" and "failed" in done["error"]
    assert not (site / "vendor-drop").exists()


def test_the_page_sends_nothing_it_has_not_shown(server, site):
    assert wait(server, call(server, "/api/feeds/chq/run", {})[1])["result"]["status"] == "held"
    with History(load_site(site).history_path) as hist:
        run_dir = hist.last_run("chq")["run_dir"]
    status, err, _ = call(server, "/api/feeds/chq/release", {"run_dir": run_dir})
    assert status == 400 and "Review and send" in err["error"]
    # a summary the browser sends back counts for nothing: only what the server gave out is compared
    status, err, _ = call(server, "/api/feeds/chq/release", {"run_dir": run_dir, "expected": {"run_dir": run_dir}})
    assert status == 400 and "Review and send" in err["error"]
    assert not (site / "vendor-drop").exists()
    summary = call(server, "/api/feeds/chq/release-preview", {})[1]
    assert wait(server, call(server, "/api/feeds/chq/release", {"run_dir": summary["run_dir"]})[1])["result"][
        "status"] == "success"


# ------------------------------------------------------------ 3: a server name with capitals
OTHER = {"sha256": "SHA256:" + "z" * 43, "md5": "cd:" * 15 + "cd", "type": "ssh-ed25519"}


def capital_feed(site, keyring, **extra):
    """chq delivering by SFTP to a server whose name was saved with capitals, its key confirmed and its password
    stored under the name as saved."""
    d = {"transport": "sftp", "host": "SFTP.Vendor.Example", "port": 22, "username": "lib1", "remote_dir": ".",
         "host_key_fingerprint": KEYS["sha256"], "secret": "keyring", **extra}
    make_feed(site, delivery=d)
    keyring[(credentials.SFTP_SERVICE, credentials.sftp_account("lib1", "SFTP.Vendor.Example"))] = "pw"
    return d


def test_a_server_name_with_capitals_keeps_its_pin_password_and_destination(site, keyring):
    """Regression (review 3, finding 3): the form lower-cases the name, so a saved name with capitals never matched:
    the saved pin was ignored and the key offered now pinned unconfirmed, the stored password was looked for under
    another account, and the destination changed so the next delivery was held."""
    d = capital_feed(site, keyring)
    s = load_site(site)
    library = RecipeLibrary(s.recipe_dirs)
    before = delivery.destination_key(d)
    v = setupops.feed_settings(s, library, "chq")["version"]
    out = setupops.save_delivery(s, library, "chq", sftp_form(host="sftp.vendor.example"), version=v,
                                 read_keys=lambda h, p: KEYS)
    saved = read_yaml(site / "feeds" / "chq.yaml")["delivery"]
    assert saved["host_key_fingerprint"] == KEYS["sha256"] and "host_key_confirmed" not in saved   # still confirmed
    assert out["delivery"]["host_key_confirmed"] is True
    assert delivery.destination_key(saved) == before                                 # not a new destination
    assert credentials.resolve(saved["secret"], credentials.SFTP_SERVICE,
                               credentials.sftp_account(saved["username"], saved["host"])) == "pw"


def test_a_server_name_with_capitals_still_refuses_a_changed_key(site, keyring):
    capital_feed(site, keyring)
    s = load_site(site)
    library = RecipeLibrary(s.recipe_dirs)
    path = site / "feeds" / "chq.yaml"
    before = path.read_bytes()
    v = setupops.feed_settings(s, library, "chq")["version"]
    with pytest.raises(ConfigError, match="no longer offers the key saved for it"):
        setupops.save_delivery(s, library, "chq", sftp_form(host="sftp.vendor.example"), version=v,
                               read_keys=lambda h, p: OTHER)
    assert path.read_bytes() == before


def test_another_server_is_saved_lower_cased(site, keyring):
    capital_feed(site, keyring)
    s = load_site(site)
    library = RecipeLibrary(s.recipe_dirs)
    v = setupops.feed_settings(s, library, "chq")["version"]
    setupops.save_delivery(s, library, "chq", sftp_form(host="Other.Vendor.Example"), version=v,
                           read_keys=lambda h, p: OTHER)
    saved = read_yaml(site / "feeds" / "chq.yaml")["delivery"]
    assert saved["host"] == "other.vendor.example" and saved["host_key_confirmed"] is False


def drive(root, answers, keys=None):
    """Run init with scripted answers; a question the script didn't expect fails with the transcript."""
    p = ScriptedPrompter(answers)
    try:
        return run_wizard(root, p, read_host_key=lambda h, port: keys), p
    except AssertionError as exc:
        raise AssertionError("\n".join([str(exc), *p.transcript])) from None


def wizard_site(tmp_path, folio, monkeypatch, delivery_settings=None):
    """A site set up by init (local delivery), then, if given, its delivery replaced as if by hand."""
    monkeypatch.setenv("FOLIO_PASSWORD", FOLIO_TEST_PASSWORD)
    root = tmp_path / "site"
    first = [folio.url, "diku", "fx_reader",
             False,                                     # keep FOLIO_PASSWORD out of the keyring
             None, None, ["ONLINE"], [], True, "Legacy circ count", "Legacy created date", "", None,
             False,                                     # no preview
             "local", str(tmp_path / "drop"), None, "none"]
    code, _p = drive(root, first)
    assert code == 0
    monkeypatch.setattr(delivery, "check_delivery", lambda d: [])           # never an SFTP server
    if delivery_settings:
        feed_file = root / "feeds" / "chq.yaml"
        raw = yaml.safe_load(feed_file.read_text(encoding="utf-8"))
        raw["delivery"] = delivery_settings
        feed_file.write_text(yaml.safe_dump(raw), encoding="utf-8")
    return root


CAPITALS = {"transport": "sftp", "host": "SFTP.Vendor.Example", "port": 22, "username": "lib1", "remote_dir": ".",
            "host_key_fingerprint": KEYS["sha256"], "secret": "keyring"}
# keep the connection, keep FOLIO_PASSWORD out of the keyring, recipe, name, filters, note types, pattern; no preview
RERUN_UNTIL_DELIVERY = [False, False, None, None, None, None, None, None, None, None, None, False]


def test_init_keeps_a_saved_server_name_with_capitals_and_its_confirmed_pin(tmp_path, folio, monkeypatch, keyring):
    """The same finding in `init`: typing the saved name in other case kept neither the pin nor its confirmation."""
    root = wizard_site(tmp_path, folio, monkeypatch, CAPITALS)
    keyring[(credentials.SFTP_SERVICE, credentials.sftp_account("lib1", "SFTP.Vendor.Example"))] = "pw"
    #        transport, host typed in lower case, port, user, folder, pin (default), keep password, schedule, alerts
    code, p = drive(root, RERUN_UNTIL_DELIVERY + [None, "sftp.vendor.example", None, None, None, None, None, None,
                                                  "none"], KEYS)
    assert code == 0
    d = yaml.safe_load((root / "feeds" / "chq.yaml").read_text(encoding="utf-8"))["delivery"]
    assert d["host"] == "SFTP.Vendor.Example" and d["host_key_fingerprint"] == KEYS["sha256"]
    assert "host_key_confirmed" not in d                                             # still confirmed
    assert "? An SFTP password is already stored. Keep it?" in p.transcript           # found under the saved name


def test_init_still_warns_of_a_changed_key_for_a_server_name_in_other_case(tmp_path, folio, monkeypatch, keyring):
    root = wizard_site(tmp_path, folio, monkeypatch, CAPITALS)
    #        transport, host typed in lower case, port, user, folder, pin: no (the only default offered)
    code, p = drive(root, RERUN_UNTIL_DELIVERY + [None, "sftp.vendor.example", None, None, None, None], OTHER)
    assert code == 1
    assert any("not the key saved for this server before" in line for line in p.transcript)


def test_init_saves_a_new_server_name_lower_cased(tmp_path, folio, monkeypatch, keyring):
    root = wizard_site(tmp_path, folio, monkeypatch)
    #        transport, host, port, user, folder, pin, password (later), schedule, alerts
    code, _p = drive(root, RERUN_UNTIL_DELIVERY + ["sftp", "SFTP.Vendor.Example", None, "lib1", None, "yes", "",
                                                   None, "none"], KEYS)
    assert code == 0
    assert yaml.safe_load((root / "feeds" / "chq.yaml").read_text(encoding="utf-8"))["delivery"]["host"] == \
        "sftp.vendor.example"


# ------------------------------------------------------------ 6: two sites, one task name
def schtasks_with(task_xml_for: Path | None, calls: list, *, stdout: bytes | None = None):
    """schtasks as a fake: /Query finds a task running ``task_xml_for`` (or answers ``stdout``); /Create works."""
    def run(argv, **_k):
        calls.append(list(argv))
        if "/Query" in argv:
            if stdout is not None:
                return types.SimpleNamespace(returncode=0, stdout=stdout)
            if task_xml_for is None:
                return types.SimpleNamespace(returncode=1, stdout=b"")
            xml = schedule.windows_task_xml(task_xml_for, r"C:\Program Files\FOLIO-Exchange\folio-exchange.exe")
            return types.SimpleNamespace(returncode=0, stdout=xml.encode("utf-16"))
        return types.SimpleNamespace(returncode=0)
    return run


def two_sites(tmp_path):
    a, b = tmp_path / "branch-a" / "folio-exchange", tmp_path / "branch-b" / "folio-exchange"
    a.mkdir(parents=True)
    b.mkdir(parents=True)
    assert schedule.task_name(a) == schedule.task_name(b)
    return a, b


def test_registering_refuses_to_replace_another_sites_task(tmp_path, monkeypatch, capsys):
    """Regression (review 3, finding 6): the task is named after the folder alone and created with /F, so the second
    of two sites in folders of the same name silently replaced the first's task, stopping its feeds and alerts."""
    monkeypatch.setattr("platform.system", lambda: "Windows")
    a, b = two_sites(tmp_path)
    calls: list = []
    args = build_parser().parse_args(["-s", str(b), "schedule", "--register"])
    assert _register_task(args, run=schtasks_with(a, calls)) == 1
    assert [c[1] for c in calls] == ["/Query"]                                        # nothing was created
    assert calls[0] == [system_tool("schtasks"), "/Query", "/TN", schedule.task_name(b), "/XML"]
    out = capsys.readouterr().out
    assert str(a.resolve()) in out and "nothing was changed" in out and "rename-site" in out


def test_registering_again_for_the_same_folder_replaces_its_task(tmp_path, monkeypatch):
    monkeypatch.setattr("platform.system", lambda: "Windows")
    a, _b = two_sites(tmp_path)
    calls: list = []
    args = build_parser().parse_args(["-s", str(a), "schedule", "--register"])
    assert _register_task(args, run=schtasks_with(a, calls)) == 0
    assert [c[1] for c in calls] == ["/Query", "/Create"] and calls[1][-1] == "/F"
    calls.clear()
    assert _register_task(args, run=schtasks_with(None, calls)) == 0                  # no task yet
    assert [c[1] for c in calls] == ["/Query", "/Create"]


def test_a_task_that_names_no_site_folder_is_not_replaced(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("platform.system", lambda: "Windows")
    a, _b = two_sites(tmp_path)
    calls: list = []
    args = build_parser().parse_args(["-s", str(a), "schedule", "--register"])
    assert _register_task(args, run=schtasks_with(None, calls, stdout=b"")) == 1
    assert [c[1] for c in calls] == ["/Query"] and "schtasks /Delete" in capsys.readouterr().out


def test_the_check_is_a_no_op_off_windows(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("platform.system", lambda: "Linux")
    a, b = two_sites(tmp_path)
    calls: list = []
    assert schedule.task_clash(b, schtasks_with(a, calls)) is None and calls == []
    args = build_parser().parse_args(["-s", str(b), "schedule", "--register"])
    assert _register_task(args, run=schtasks_with(a, calls)) == 0 and calls == []
    assert "crontab" in capsys.readouterr().out


@pytest.mark.parametrize("folder", [r"C:\\", r"D:\branch-a\folio-exchange", r"D:\Lakeside Library\site"])
def test_the_folder_a_task_runs_is_read_from_its_definition(folder):
    xml = schedule.windows_task_xml(Path(folder), r"C:\Program Files\FOLIO-Exchange\folio-exchange.exe")
    site = schedule.task_site(schedule._decoded(xml.encode("utf-16")))
    assert site is not None and schedule.same_folder(site, Path(folder).resolve())
    assert schedule.task_site("<Task><Actions><Exec><Command>x</Command></Exec></Actions></Task>") is None


def test_a_rename_never_takes_another_sites_task_for_its_own(tmp_path, folio, monkeypatch):
    """rename-site removes the old task after registering the new one: a task of the same name that runs another
    site's folder is not this site's old task."""
    monkeypatch.setattr("platform.system", lambda: "Windows")
    from sitekit import make_site

    other = tmp_path / "branch-a" / "site"
    root = make_site(tmp_path / "branch-b" / "site", folio.url)
    other.mkdir(parents=True)
    calls: list = []
    res = siteops.rename_site(root, "Lakeside", via="cli", desktop=tmp_path / "no-desktop",
                              run=schtasks_with(other, calls))
    assert res["task"] is None and not any("scheduled task" in n for n in res["notes"])
    calls.clear()
    back = Path(res["root"])
    res = siteops.rename_site(back, "site", via="cli", desktop=tmp_path / "no-desktop",
                              run=schtasks_with(back.resolve(), calls))
    assert res["task"]["old"] == "FOLIO-Exchange (Lakeside)"                            # its own task still is
