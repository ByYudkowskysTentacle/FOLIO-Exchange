"""Third review round, minor findings: the client's clock and login, staged uploads, the connection save, secrets in
messages, names Windows or an update would trip on, a rename's keyring step, and whose scheduled task a site has."""
import errno
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from unittest import mock

import pytest
import requests
import test_setup
from sitekit import FOLIO_TEST_PASSWORD, make_feed

from folio_exchange import client as client_mod
from folio_exchange import credentials, delivery, setupops, siteops
from folio_exchange.client import FolioClient
from folio_exchange.config import load_site, read_yaml, write_yaml
from folio_exchange.errors import ConfigError, DeliveryError
from folio_exchange.recipe import RecipeLibrary

keyring = test_setup.keyring        # the in-memory keyring in place of Credential Manager


# ------------------------------------------------------------ a fake FOLIO session for the client's own tests
class Resp:
    def __init__(self, status=200, body=None, *, text=None, headers=None):
        self.status_code = status
        self.ok = 200 <= status < 400
        self.headers = {"Date": format_datetime(datetime.now(timezone.utc), usegmt=True), **(headers or {})}
        self._body = body
        self.text = text if text is not None else ("" if body is None else "json")
        self.content = self.text.encode()

    def json(self):
        if self._body is None:
            raise ValueError("Expecting value: line 1 column 1 (char 0)")
        return self._body


class FakeSession:
    """Answers a login and GETs the way FOLIO would; ``login`` is a list of what the next logins answer."""

    def __init__(self, login=None):
        self.cookies: dict = {}
        self.headers: dict = {}
        self.posts: list[str] = []
        self.gets = 0
        self.login = list(login or [])

    def post(self, url, json=None, timeout=None, allow_redirects=False):
        self.posts.append(url.rsplit("/", 1)[-1])
        if self.login:
            answer = self.login.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer
        self.cookies["folioAccessToken"] = "tok"
        expiry = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat()
        return Resp(201, {"accessTokenExpiration": expiry})

    def request(self, method, url, **kw):
        self.gets += 1
        return Resp(200, {"instances": []})


def fake_client(session) -> FolioClient:
    c = FolioClient("https://folio.example", "diku", "fx", "pw", max_retries=5)
    c.session = session
    return c


# ------------------------------------------------------------ 12: the token's expiry and FOLIO's clock
def test_a_computer_clock_ahead_of_folios_does_not_log_in_before_every_request(monkeypatch):
    """Regression (review 3, finding 12): the token's expiry (FOLIO's time) was compared with this computer's clock,
    so a clock 9 minutes ahead with a 10-minute token logged in again before every request."""
    real = datetime

    class Ahead(real):
        @classmethod
        def now(cls, tz=None):
            return real.now(tz) + timedelta(minutes=9, seconds=30)

    monkeypatch.setattr(client_mod, "datetime", Ahead)
    session = FakeSession()
    c = fake_client(session)
    for _ in range(20):
        c.get("/instance-storage/instances")
    assert session.gets == 20
    assert session.posts == ["login-with-expiry"]


def test_an_expired_token_is_still_renewed_by_folios_clock(monkeypatch):
    session = FakeSession()
    c = fake_client(session)
    c.get("/instance-storage/instances")
    c._expires = c.server_now() + timedelta(seconds=30)        # within the minute's margin
    c.get("/instance-storage/instances")
    assert session.posts == ["login-with-expiry", "login-with-expiry"]


# ------------------------------------------------------------ 20: the legacy login and an answer that isn't FOLIO's
@pytest.fixture
def no_sleep(monkeypatch):
    monkeypatch.setattr(client_mod.time, "sleep", lambda s: None)


@pytest.mark.parametrize("error", [requests.ConnectionError("Connection aborted"), requests.Timeout("read timed out")])
def test_a_failure_of_the_legacy_login_is_worded_never_a_traceback(no_sleep, error):
    """Regression (review 3, finding 20): the legacy /authn/login POST, tried after a 404, was outside the ``try``
    that words connection errors, so ``connect()`` raised the raw ``requests`` error."""
    session = FakeSession(login=[Resp(404, {}), error] * 10)
    c = fake_client(session)
    with pytest.raises(client_mod.FolioError) as caught:
        c.connect()
    assert not isinstance(caught.value, requests.RequestException)
    assert "did not answer the login properly" in str(caught.value)


def test_a_login_before_folio_answered_anything_is_unreachable(no_sleep):
    session = FakeSession(login=[requests.ConnectionError("getaddrinfo failed")])
    with pytest.raises(client_mod.FolioUnreachable, match="the name was not found"):
        fake_client(session).connect()


@pytest.mark.parametrize("how", ["connect", "get"])
def test_a_login_answered_by_a_web_filter_is_never_posted_again(no_sleep, how):
    """Regression (review 3, finding 20): an OK login whose body isn't JSON (a web filter's block page) was taken
    as transient by ``request()``, so the password was posted six times."""
    block = Resp(200, None, text="<html>This site is blocked</html>")
    session = FakeSession(login=[block] * 10)
    c = fake_client(session)
    for _ in range(2):
        with pytest.raises(client_mod.FolioUnreachable) as caught:
            c.connect() if how == "connect" else c.get("/instance-storage/instances")
    assert session.posts == ["login-with-expiry"]
    assert session.gets == 0
    assert "web filter" in str(caught.value) and "pw" not in str(caught.value).split()


def test_an_accepted_login_with_an_empty_body_still_works():
    session = FakeSession(login=[Resp(201, None, text="")])
    session.cookies["folioAccessToken"] = "tok"
    c = fake_client(session)
    c.connect()
    assert c.session.headers["x-okapi-token"] == "tok"


# ------------------------------------------------------------ 15: staged uploads that fail while renaming
PIN = {"host": "h", "username": "u", "host_key_fingerprint": "SHA256:x", "transport": "sftp", "remote_dir": "/in",
       "secret": "env:SFTP_PW"}


@pytest.fixture
def three(tmp_path, monkeypatch):
    monkeypatch.setenv("SFTP_PW", "pw")
    files = []
    for name in ("a.mrc", "b.psv", "c.psv"):
        (tmp_path / name).write_text(name)
        files.append(tmp_path / name)
    return files


def _deliver(files, side_effect, rename=None):
    with mock.patch("paramiko.SSHClient") as ssh:
        sftp = ssh.return_value.open_sftp.return_value
        sftp.posix_rename.side_effect = side_effect
        if rename is not None:
            sftp.rename.side_effect = rename
        try:
            return delivery.deliver(files, PIN, "chq"), sftp
        except Exception as exc:  # noqa: BLE001 - the test looks at it
            return exc, sftp


def test_a_rename_that_fails_part_way_names_the_part_files_and_removes_nothing(three):
    """Regression (review 3, finding 15): any OSError from posix_rename was taken as "not supported", so the
    vendor's current file was removed before a rename that could still fail, and the unrenamed .part files went
    unnamed."""
    err, sftp = _deliver(three, [None, OSError(errno.EACCES, "Permission denied"), None])
    assert isinstance(err, DeliveryError)
    assert err.sent == ["sftp://u@h:22//in/a.mrc"]
    assert not sftp.remove.called and not sftp.rename.called
    assert "b.psv.part, c.psv.part" in str(err) and "a.mrc.part" not in str(err)


def test_a_generic_rename_failure_is_not_taken_for_a_missing_extension(three):
    err, sftp = _deliver(three, OSError("Failure"))
    assert isinstance(err, DeliveryError) and err.sent == []
    assert not sftp.remove.called and not sftp.rename.called
    assert "a.mrc.part, b.psv.part, c.psv.part" in str(err)


def test_a_server_without_posix_rename_renames_without_removing_first_when_it_can(three):
    sent, sftp = _deliver(three, OSError("Operation unsupported"))
    assert len(sent) == 3
    assert sftp.rename.call_args_list == [mock.call("/in/a.mrc.part", "/in/a.mrc"),
                                          mock.call("/in/b.psv.part", "/in/b.psv"),
                                          mock.call("/in/c.psv.part", "/in/c.psv")]
    assert not sftp.remove.called


def test_a_server_without_posix_rename_replaces_the_vendors_file_only_then(three):
    sent, sftp = _deliver(three, OSError("Operation unsupported"), rename=[OSError("Failure"), None] * 3)
    assert len(sent) == 3
    assert sftp.remove.call_args_list == [mock.call("/in/a.mrc"), mock.call("/in/b.psv"), mock.call("/in/c.psv")]


def test_the_known_hosts_login_rejects_any_unknown_server(tmp_path, monkeypatch):
    """The login path for a feed with no pinned fingerprint (no test covered it): only keys in known_hosts are
    accepted; an unknown server is refused by paramiko's RejectPolicy, never added."""
    import paramiko

    monkeypatch.setenv("SFTP_PW", "pw")
    kh = tmp_path / "known_hosts"
    kh.write_text("h ssh-ed25519 AAAA\n")
    d = {k: v for k, v in PIN.items() if k != "host_key_fingerprint"}
    with mock.patch("paramiko.SSHClient") as ssh:
        delivery.check_delivery({**d, "known_hosts": str(kh)})
        client = ssh.return_value
        client.load_host_keys.assert_called_once_with(str(kh))
        (policy,), _ = client.set_missing_host_key_policy.call_args
        assert isinstance(policy, paramiko.RejectPolicy)
        assert client.connect.call_args.kwargs["hostname"] == "h"
        assert client.connect.call_args.kwargs["look_for_keys"] is False

        ssh.reset_mock()
        delivery.check_delivery({**d, "known_hosts": str(tmp_path / "missing")})
        assert not ssh.return_value.load_host_keys.called
        (policy,), _ = ssh.return_value.set_missing_host_key_policy.call_args
        assert isinstance(policy, paramiko.RejectPolicy)


def test_the_known_hosts_login_refuses_a_server_it_does_not_know(tmp_path, monkeypatch):
    """With a real paramiko client: RejectPolicy turns down a host key not in known_hosts before logging in."""
    import paramiko

    monkeypatch.setenv("SFTP_PW", "pw")
    d = {k: v for k, v in PIN.items() if k != "host_key_fingerprint"}
    seen = {}

    def connect(self, **login):
        seen["policy"] = self._policy             # what paramiko's connect asks about a key it doesn't know
        self._transport = mock.Mock()             # for the policy's log line
        key = mock.Mock(get_name=lambda: "ssh-ed25519", get_fingerprint=lambda: b"\x01" * 16)
        self._policy.missing_host_key(self, login["hostname"], key)

    monkeypatch.setattr(paramiko.SSHClient, "connect", connect)
    with pytest.raises(paramiko.SSHException, match="not found in known_hosts"):
        delivery.check_delivery({**d, "known_hosts": str(tmp_path / "missing")})
    assert isinstance(seen["policy"], paramiko.RejectPolicy)


# ------------------------------------------------------------ 16: "Change connection" and an edit made meanwhile
def test_a_change_of_connection_never_overwrites_an_edit_made_during_its_login(tmp_path, folio, keyring,
                                                                               monkeypatch):
    """Regression (review 3, finding 16): connect read site.yaml, logged in (seconds), then wrote its stale copy
    back, so an edit made meanwhile (the app saving alerts, a hand edit) was lost without a word."""
    root = tmp_path / "s"
    setupops.connect(root, folio.url, "diku", "fx_reader", FOLIO_TEST_PASSWORD)
    path = root / "site.yaml"
    real = setupops.FolioClient.connect

    def edit_meanwhile(self):
        real(self)
        raw = read_yaml(path)
        write_yaml(path, {**raw, "alerts": {"on": "never"}}, "edited in another window")

    monkeypatch.setattr(setupops.FolioClient, "connect", edit_meanwhile)
    with pytest.raises(ConfigError, match="changed while FOLIO was being checked(.|\n)*Nothing was saved"):
        setupops.connect(root, folio.url, "diku", "fx_other", FOLIO_TEST_PASSWORD)
    raw = read_yaml(path)
    assert raw["alerts"] == {"on": "never"} and raw["folio"]["username"] == "fx_reader"
    assert ("folio-exchange/folio", "fx_other@diku") not in keyring


def test_a_change_of_connection_with_nothing_changed_meanwhile_is_saved(tmp_path, folio, keyring):
    root = tmp_path / "s"
    setupops.connect(root, folio.url, "diku", "fx_reader", FOLIO_TEST_PASSWORD)
    setupops.connect(root, folio.url, "diku", "fx_other", FOLIO_TEST_PASSWORD)
    assert read_yaml(root / "site.yaml")["folio"]["username"] == "fx_other"
    assert keyring[("folio-exchange/folio", "fx_other@diku")] == FOLIO_TEST_PASSWORD


# ------------------------------------------------------------ 17: a password typed where a secret reference goes
TYPED = "Mistyped-Pa55-qx72"    # gitleaks:allow - made up; the test proves it is never echoed


def test_a_password_typed_into_delivery_secret_is_never_echoed_by_the_feed_settings(site, keyring):
    """Regression (review 3, finding 17): the "not a secret reference" text carried the value, so a password typed
    by mistake into delivery.secret came back through the settings API and the app."""
    make_feed(site, delivery={"transport": "sftp", "host": "sftp.example.org", "username": "lib",
                              "host_key_fingerprint": "SHA256:" + "x" * 43, "secret": TYPED})
    s = load_site(site)
    got = setupops.feed_settings(s, RecipeLibrary(s.recipe_dirs), "chq")
    assert TYPED not in repr(got)
    assert "delivery.secret isn't a secret reference" in got["delivery"]["password"]


@pytest.mark.parametrize("service, setting", [(credentials.FOLIO_SERVICE, "folio.secret"),
                                              (credentials.SMTP_SERVICE, "alerts.email.secret"),
                                              (credentials.WEBHOOK_SERVICE, "alerts.webhook"),
                                              ("folio-exchange/other", "the secret setting")])
def test_no_secret_source_carries_a_value_that_isnt_a_reference(service, setting):
    text = credentials.source(TYPED, service, "acct")
    assert TYPED not in text and setting in text and text.startswith("NOT FOUND")


# ------------------------------------------------------------ 18: names Windows or an update would trip on
@pytest.mark.parametrize("name", ["aux", "con", "nul", "prn", "com1", "lpt9"])
def test_a_feed_named_like_a_windows_device_is_refused(site, name):
    """Regression (review 3, finding 18): feeds named aux, con, nul or com1 passed validation and ended in an HTTP
    500 with a full path, or "already a feed"."""
    assert "Windows keeps" in setupops.feed_name_problem(name)
    s = load_site(site)
    with pytest.raises(ConfigError, match="Windows keeps"):
        setupops.add_feed(s, RecipeLibrary(s.recipe_dirs), name, "chq-academic@^1.0")
    assert setupops.feed_name_problem("aux-2") is None and setupops.feed_name_problem("com10") is None


@pytest.mark.parametrize("name", ["program.previous", "program.new", "program.outgoing", "program.failed",
                                  "Program.Previous", "PROGRAM.NEW"])
def test_a_site_folder_named_like_an_update_folder_is_refused(name):
    """Regression (review 3, finding 18): a site folder called program.previous (and the like) beside the program
    folder is removed by an in-app update, yet name_problem allowed the name."""
    assert "update" in siteops.name_problem(name)
    assert siteops.name_problem("program.notes") is None and siteops.name_problem("program") is None


# ------------------------------------------------------------ 24: a keyring refusal after the folder was renamed
def test_a_keyring_refusal_after_the_rename_says_the_folder_was_renamed(site, tmp_path, monkeypatch):
    """Regression (review 3, finding 24): a keyring that refused to store the alert address under the new name,
    after os.rename, made the rename report as failed though the folder already had its new name."""
    import sys
    import types

    from sitekit import site_data

    stored = {(credentials.WEBHOOK_SERVICE, site.name): "https://hooks.example/abc"}

    def refuse(*_a):
        raise RuntimeError("the keyring backend stopped answering")

    monkeypatch.setitem(sys.modules, "keyring", types.SimpleNamespace(
        get_password=lambda s, u: stored.get((s, u)), set_password=refuse,
        get_keyring=lambda: types.SimpleNamespace(priority=5)))
    monkeypatch.setattr(siteops.platform, "system", lambda: "Linux")
    make_feed(site, delivery={"transport": "local", "directory": str(site.parent / "vendor-drop")})
    data = site_data(load_site(site).folio["base_url"])
    data["alerts"] = {"on": "failure", "webhook": "keyring"}
    write_yaml(site / "site.yaml", data)
    res = siteops.rename_site(site, "Lakeside", via="cli", desktop=tmp_path / "no-desktop",
                              run=lambda *a, **k: types.SimpleNamespace(returncode=1, stdout=b""))
    new = site.parent / "Lakeside"
    assert res["root"] == str(new.resolve()) and new.is_dir() and not site.exists()
    note = next(n for n in res["notes"] if "couldn't be copied" in n)
    assert note.startswith("The folder was renamed") and "alert webhook address" in note
    assert "secret set webhook" in note and "hooks.example" not in " ".join(res["notes"])


# ------------------------------------------------------------ whose scheduled task a site has
def test_another_sites_task_of_the_same_name_is_not_this_sites(tmp_path, monkeypatch):
    """Regression (left over from review 2): task_registered checked only that a task with the site's name
    existed, so another site's task, in a folder of the same name elsewhere, read as registered for this one."""
    import types

    from folio_exchange import schedule

    monkeypatch.setattr(siteops.platform, "system", lambda: "Windows")
    here, there = (tmp_path / "a" / "Library").resolve(), (tmp_path / "b" / "Library").resolve()

    def task_running(folder):
        def run(args, **_k):
            assert args[1:] == ["/Query", "/TN", "FOLIO-Exchange (Library)", "/XML"]
            xml = schedule.windows_task_xml(folder, "folio-exchange.exe") if folder else "<Task></Task>"
            return types.SimpleNamespace(returncode=0, stdout=xml.encode("utf-16"))
        return run

    assert siteops.task_registered(here, run=task_running(there)) is False
    assert siteops.task_registered(here, run=task_running(None)) is False        # names no folder
    assert siteops.task_registered(here, run=task_running(here)) is True
    assert siteops.task_registered(here, run=lambda *a, **k: types.SimpleNamespace(returncode=1)) is False
    monkeypatch.setattr(siteops.platform, "system", lambda: "Linux")
    assert siteops.task_registered(here, run=task_running(here)) is None
