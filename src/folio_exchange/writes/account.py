"""The ``writes:`` settings, the write account's password, and the capability check.

An account of its own for writing is recommended, not required (the maintainer's decision of 2 December 2026). With
``writes.username`` set to a name other than ``folio.username``, the module signs in as that account, whose password
is stored under the keyring service ``folio-exchange/folio-write`` (account ``user@tenant``) or in
``FOLIO_WRITE_PASSWORD``; the feeds' password is never tried for it. With ``writes.username`` left out, or the same as
``folio.username``, it signs in as the feeds' account with that account's own password, and says so each time
(``notice``). The feeds' own client still refuses every write, whichever account it signs in with.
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

TURN_ON = ("Writing to FOLIO is off for this site. To turn it on, set writes.enabled: true in site.yaml, and, as "
           "recommended, writes.username naming a FOLIO account made for writing.")


class WritesOff(FxError):
    """The write module is switched off (writes.enabled: false) for this site."""


class AccountProblem(FxError):
    """The account that would write can't sign in: no password for it."""


def separate(site: Site) -> bool:
    """Whether writes.username names an account of its own (not the feeds' account, in any letters)."""
    user = str(site.writes.get("username") or "").strip()
    return bool(user) and user.lower() != str(site.folio.get("username") or "").strip().lower()


def username(site: Site) -> str:
    """The FOLIO account that writes: writes.username when it's an account of its own, else the feeds' account."""
    return str(site.writes["username"]).strip() if separate(site) else str(site.folio.get("username") or "")


def account(site: Site) -> str:
    return credentials.folio_account(username(site), site.folio["tenant"])


def notice(site: Site) -> str | None:
    """What's said each time the feeds' account writes; None when the write module has an account of its own."""
    if separate(site):
        return None
    return (f"Writing as the feeds' account, {account(site)}. An account made only for writing is recommended "
            "(writes.username), so the feeds' account never needs write permissions.")


def password_source(site: Site) -> str:
    if not separate(site):
        return site.folio_password_source()
    return credentials.source(site.writes.get("secret"), credentials.FOLIO_WRITE_SERVICE, account(site),
                              env_first=credentials.FOLIO_WRITE_ENV)


def _password(site: Site) -> str | None:
    if not separate(site):
        return site.folio_password()
    return credentials.resolve(site.writes.get("secret"), credentials.FOLIO_WRITE_SERVICE, account(site),
                               env_first=credentials.FOLIO_WRITE_ENV)


def problems(site: Site) -> list[str]:
    """Why the write module can't sign in, as sentences; [] when it can try. The toggle comes first."""
    w = site.writes
    if not w.get("enabled"):
        return [TURN_ON]
    if not separate(site):
        if not username(site):
            return ["Neither writes.username nor folio.username is set in site.yaml."]
        if not _password(site):
            return [f"No password found for the feeds' account {account(site)}, which writes while writes.username "
                    "isn't set. `folio-exchange secret status` says where it's looked for."]
        return []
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
    return WriteClient(f["base_url"], f["tenant"], username(site), _password(site) or "",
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
