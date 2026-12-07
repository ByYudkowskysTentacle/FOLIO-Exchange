"""Third review round, minor findings: the client's clock and login, staged uploads, the connection save, secrets in
messages, names Windows or an update would trip on, a rename's keyring step, and whose scheduled task a site has."""
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime

import pytest
import requests

from folio_exchange import client as client_mod
from folio_exchange.client import FolioClient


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
