"""The ``writes:`` settings, the write account's password, and the capability check.

The write module signs in with its own FOLIO account, stored under the keyring service ``folio-exchange/folio-write``
(account ``user@tenant``) or in ``FOLIO_WRITE_PASSWORD``. ``writes.username`` equal to ``folio.username`` is refused:
the read account never writes.
"""
from __future__ import annotations

import logging
from typing import Any

from .. import credentials
from ..client import FolioError, tls_verify
from ..config import Site
from ..errors import FxError
from .client import WriteClient
from .registry import SELF_PATH

log = logging.getLogger(__name__)

TURN_ON = ("Writing to FOLIO is off for this site. To turn it on, set writes.enabled: true in site.yaml, with "
           "writes.username naming a FOLIO account made for writing.")


class WritesOff(FxError):
    """The write module is switched off (writes.enabled: false) for this site."""


class AccountProblem(FxError):
    """The write account isn't set up: no username, the read account's, or no password."""


def account(site: Site) -> str:
    return credentials.folio_account(site.writes.get("username") or "", site.folio["tenant"])


def password_source(site: Site) -> str:
    return credentials.source(site.writes.get("secret"), credentials.FOLIO_WRITE_SERVICE, account(site),
                              env_first=credentials.FOLIO_WRITE_ENV)


def _password(site: Site) -> str | None:
    return credentials.resolve(site.writes.get("secret"), credentials.FOLIO_WRITE_SERVICE, account(site),
                               env_first=credentials.FOLIO_WRITE_ENV)


def problems(site: Site) -> list[str]:
    """Why the write module can't sign in, as sentences; [] when it can try. The toggle comes first."""
    w = site.writes
    if not w.get("enabled"):
        return [TURN_ON]
    user = str(w.get("username") or "").strip()
    if not user:
        return ["writes.username isn't set in site.yaml. Name the FOLIO account made for writing."]
    if user.lower() == str(site.folio.get("username") or "").strip().lower():
        return ["writes.username is the read account (folio.username). The write module needs a FOLIO account of "
                "its own, so feeds never run with write permissions."]
    if not _password(site):
        how = ("Set the environment variable it names" if str(w.get("secret") or "").startswith("env:") else
               "Store it with `folio-exchange secret set folio-write`")
        return [f"No password found for the write account {account(site)}. {how}, or set FOLIO_WRITE_PASSWORD."]
    return []


def require_enabled(site: Site) -> None:
    if not site.writes.get("enabled"):
        raise WritesOff(TURN_ON)


def client_for(site: Site) -> WriteClient:
    """A write client signed in as the write account. WritesOff or AccountProblem before anything is sent."""
    require_enabled(site)
    found = problems(site)
    if found:
        raise AccountProblem(found[0])
    f = site.folio
    return WriteClient(f["base_url"], f["tenant"], site.writes["username"], _password(site) or "",
                       timeout=f["timeout_seconds"], max_retries=f["max_retries"],
                       verify_tls=tls_verify(f, site.root))


# ------------------------------------------------------------------ the capability check
def granted(client: WriteClient) -> set[str] | None:
    """The permission names FOLIO says the write account holds, or None when FOLIO won't say (the call is refused,
    or the answer has no list). Only the names are kept from the account's own record."""
    try:
        data = client.get(SELF_PATH, {"expandPermissions": "true"})
    except FolioError as exc:
        log.info("FOLIO didn't say what the write account may do (%s); the first refusal will say instead.",
                 exc.status or type(exc).__name__)
        return None
    return _permission_names(data)


def _permission_names(data: Any) -> set[str] | None:
    perms = (data or {}).get("permissions") if isinstance(data, dict) else None
    names = perms.get("permissions") if isinstance(perms, dict) else perms
    if not isinstance(names, list):
        return None
    out = set()
    for p in names:
        name = p.get("permissionName") if isinstance(p, dict) else p
        if isinstance(name, str) and name:
            out.add(name)
    return out


def missing(needed: list[str], have: set[str] | None) -> list[str]:
    """The needed permissions FOLIO didn't list; [] when FOLIO won't say (the first 403 will)."""
    if have is None:
        return []
    return [p for p in needed if p not in have]
