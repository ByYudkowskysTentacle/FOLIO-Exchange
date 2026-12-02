"""`folio-exchange write …`: the write module's commands.

The main command line hands everything after ``write`` to ``run()``, importing this module only then, so nothing
else (``run --due`` above all) ever loads the write module.
"""
from __future__ import annotations

import argparse
import sys

from ..config import Site, find_site, load_site
from ..errors import FxError
from . import account

PROG = "folio-exchange write"


class _Parser(argparse.ArgumentParser):
    """Usage mistakes exit 1, as the main command line's do."""

    def error(self, message: str):
        self.print_usage(sys.stderr)
        self.exit(1, f"{self.prog}: error: {message}\n")


def build_parser() -> argparse.ArgumentParser:
    p = _Parser(prog=PROG, description="Set values on FOLIO records from a file, with a preview, a typed "
                                       "confirmation, a change log and undo. Off until site.yaml turns it on.")
    sub = p.add_subparsers(dest="action", required=True, metavar="ACTION")
    sub.add_parser("status", help="whether writing is on, the write account, and where its password comes from")
    pv = sub.add_parser("preview", help="read every record a job names and show what would change; changes nothing")
    pv.add_argument("job", help="the job's name: write-jobs/<job>.yaml")
    return p


def cmd_status(site: Site, _args) -> int:
    if not site.writes.get("enabled"):
        print(account.TURN_ON)
        return 0
    print("Writing to FOLIO: on")
    print(f"Write account: {account.account(site)} (password: {account.password_source(site)})")
    print(f"Read account:  {site.folio['username']}@{site.folio['tenant']} (feeds only; never writes)")
    found = account.problems(site)
    for problem in found:
        print(f"PROBLEM: {problem}")
    return 1 if found else 0


def cmd_preview(site: Site, args) -> int:
    from . import preview
    from .job import load_job

    account.require_enabled(site)
    job = load_job(site, args.job)
    client = account.client_for(site)
    pv = preview.run_preview(site, job, client)
    print("\n".join(pv.summary_lines()))
    return 0


HANDLERS = {"status": cmd_status, "preview": cmd_preview}


def run(site_arg: str | None, argv: list[str], *, verbose: bool = False) -> int:
    args = build_parser().parse_args(argv)
    site = load_site(find_site(site_arg))
    try:
        return HANDLERS[args.action](site, args)
    except FxError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
