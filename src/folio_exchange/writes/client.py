"""The write client: ``FolioClient`` with ``write_guard`` in place of the read guard.

Only ``request()`` is overridden; logging in is inherited unchanged. A GET is retried as the read client retries it.
A PUT is never sent blind a second time: after a timeout or a dropped connection it raises ``WriteUncertain``, and
the engine reads the record again to see whether the change landed. 429 and 503 wait as ``Retry-After`` says and
send again (the record's ``_version`` makes a second copy of a PUT that did land a 409, never a second change).
When those tries run out on a write, it raises ``WriteUncertain`` too: the first 503 may have come after FOLIO saved.
A 401 signs in again once; a 403 raises ``WriteForbidden``, which stops a run; a 409 raises ``WriteConflict``.
"""
from __future__ import annotations

import logging
import time
from typing import Any

import requests

from ..client import (
    RETRY_STATUSES,
    UNTRUSTED,
    FolioClient,
    FolioError,
    FolioUnreachable,
    _no_redirect,
    _TransientLoginError,
    _untrusted,
)
from .registry import write_guard

log = logging.getLogger(__name__)

MAX_WAIT = 120          # seconds; a longer Retry-After isn't believed


class WriteConflict(FolioError):
    """FOLIO answered 409: the record was saved by someone else since it was read (a stale or missing _version).
    ``resent`` is true when this save had been sent before and answered 429 or 503, so the first copy may be what
    was saved."""

    resent = False


class WriteForbidden(FolioError):
    """FOLIO answered 403: the write account lacks a permission. A run stops at the first one."""


class WriteUncertain(FolioError):
    """A PUT timed out, its connection dropped, a gateway answered 5xx, or FOLIO stayed busy until the tries ran out,
    so whether FOLIO saved it isn't known. Never sent again blind."""


def _retry_after(resp, attempt: int) -> float:
    value = (getattr(resp, "headers", None) or {}).get("Retry-After")
    try:
        return max(0.0, min(float(value), MAX_WAIT))
    except (TypeError, ValueError):
        return float(min(60, 2 ** attempt))


class WriteClient(FolioClient):
    """Signs in with the write account (see ``account.client_for``) and sends only what ``write_guard`` allows."""

    def request(self, method: str, path: str, *, params: dict | None = None, json: Any = None) -> Any:
        method = method.upper()
        write_guard(method, path)
        url = f"{self.base_url}/{path.lstrip('/')}"
        attempt = 0
        relogged = False
        resent = False              # a write answered 429 or 503 is being sent again
        while True:
            wait: float | None = None
            try:
                self._ensure_token()
                resp = self.session.request(method, url, params=params, json=json, timeout=self.timeout,
                                            allow_redirects=False)
            except _TransientLoginError as exc:
                err: Any = exc
            except (requests.ConnectionError, requests.Timeout, requests.exceptions.ChunkedEncodingError) as exc:
                if _untrusted(exc):
                    raise FolioUnreachable(f"Cannot connect to FOLIO at {self.base_url}: {UNTRUSTED}") from None
                if method != "GET":
                    raise WriteUncertain(f"{method} {path.split('?', 1)[0]}: no answer from FOLIO "
                                         f"({type(exc).__name__}), so it isn't known whether it was saved.") from None
                err = exc
            else:
                self._reached = True
                self._note_clock(resp)
                _no_redirect(resp)
                if resp.status_code == 401 and not relogged:
                    relogged = True
                    self._token = None
                    continue
                if resp.ok:
                    try:
                        return resp.json() if resp.content else None
                    except ValueError:
                        if method != "GET":
                            return None             # saved; FOLIO said so with a status, not a body
                        err = "a reply that isn't JSON"
                else:
                    text = (resp.text or "")[:500]
                    where = f"{method} {path.split('?', 1)[0]}"
                    if resp.status_code == 409:
                        conflict = WriteConflict(f"{where} -> 409: {text}", status=409)
                        conflict.resent = resent
                        raise conflict
                    if resp.status_code == 403:
                        raise WriteForbidden(f"{where} -> 403: {text}", status=403)
                    if method != "GET" and resp.status_code >= 500 and resp.status_code != 503:
                        raise WriteUncertain(f"{where} -> {resp.status_code}, so it isn't known whether it was "
                                             f"saved: {text}", status=resp.status_code)
                    if resp.status_code not in RETRY_STATUSES or (method != "GET"
                                                                  and resp.status_code not in (429, 503)):
                        raise FolioError(f"{where} -> {resp.status_code}: {text}", status=resp.status_code)
                    err = f"HTTP {resp.status_code}"
                    if resp.status_code in (429, 503):
                        wait = _retry_after(resp, attempt + 1)
                        resent = resent or method != "GET"
            attempt += 1
            if attempt > self.max_retries:
                where = f"{method} {path.split('?', 1)[0]}"
                if resent:
                    raise WriteUncertain(f"{where}: FOLIO was still busy after {self.max_retries} retries ({err}), "
                                         "so it isn't known whether it was saved.")
                raise FolioError(f"{where} failed after {self.max_retries} retries: {err}")
            wait = wait if wait is not None else min(60, 2 ** attempt)
            log.warning("%s %s failed (%s); retrying in %ss", method, path.split("?", 1)[0], err, wait)
            time.sleep(wait)
