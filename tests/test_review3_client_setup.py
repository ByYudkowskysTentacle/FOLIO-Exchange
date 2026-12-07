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
