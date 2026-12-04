"""`folio-exchange write …`: the write module's commands.

The main command line hands everything after ``write`` to ``run()``, importing this module only then, so nothing
else (``run --due`` above all) ever loads the write module.
"""
from __future__ import annotations

import argparse
import csv
import json
import signal
import sys
import threading

from ..config import Site, find_site, load_site
from ..errors import FxError, LockBusy
from . import account

PROG = "folio-exchange write"
LOCK_BUSY = ("Another write run is in progress for this site (data/write.lock). Wait for it to finish; if none is "
             "running, the lock clears when the stuck process ends.")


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
    ap = sub.add_parser("apply", help="apply the job's newest preview, after you type the job's name")
    ap.add_argument("job", help="the job's name")
    ap.add_argument("--limit", type=int, metavar="N", help="apply only the next N changes, to check them in FOLIO "
                                                           "first")
    ud = sub.add_parser("undo", help="reverse an apply run's own changes, after a preview and the typed job name")
    ud.add_argument("run", type=int, help="the apply run's number (see write log)")
    lg = sub.add_parser("log", help="the write runs, or one run's changes; works while writing is off")
    lg.add_argument("run", nargs="?", type=int, help="a run's number")
    lg.add_argument("--job", help="only this job's runs")
    lg.add_argument("-n", type=int, default=20, help="how many runs to list (default 20)")
    lg.add_argument("--csv", action="store_true", help="a run's changes as CSV, every column")
    return p


def cmd_status(site: Site, _args) -> int:
    if not site.writes.get("enabled"):
        print(account.TURN_ON)
        return 0
    print("Writing to FOLIO: on")
    print(f"Write account: {account.account(site)} (password: {account.password_source(site)})")
    shared = account.notice(site)
    if shared:
        print(shared)
    else:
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


def ask(prompt: str) -> str:
    try:
        return input(prompt)
    except EOFError:
        return ""


def terminal() -> bool:
    """Whether a person can type here: standard input is a terminal, not a file or another program's output."""
    try:
        return bool(sys.stdin) and sys.stdin.isatty()
    except (AttributeError, ValueError):       # no stdin, or a closed one
        return False


def confirm_by_name(name: str, lines: list[str]) -> bool:
    """The typed confirmation of an apply or an undo. It must be typed by a person: input from a file or another
    program is refused, so no script can write to FOLIO unattended (there's no --yes, by design)."""
    print("\n".join(lines))
    if not terminal():
        print("Nothing was changed. The job's name has to be typed at the keyboard, and this input comes from a file "
              "or another program.")
        return False
    typed = ask(f"Type the job's name ({name}) to go ahead, or press Enter to stop: ").strip()
    if typed != name:
        print("Nothing was changed.")
        return False
    return True


class _StopFlag:
    """Ctrl+C asks the run to stop after the record it's on, so nothing is left half done. A second Ctrl+C stops
    at once: a save that was out then is logged as unconfirmed, and the next write run reads that record back."""

    def __init__(self) -> None:
        self.asked = False
        self._old = None

    def __call__(self) -> bool:
        return self.asked

    def __enter__(self) -> _StopFlag:
        if threading.current_thread() is threading.main_thread():
            self._old = signal.signal(signal.SIGINT, self._handle)
        return self

    def _handle(self, *_):
        if self.asked:
            raise KeyboardInterrupt
        self.asked = True
        print("\nStopping after this record…", file=sys.stderr)

    def __exit__(self, *exc) -> None:
        if self._old is not None:
            signal.signal(signal.SIGINT, self._old)


def _settle(site: Site, engine):
    """Under the write lock: read back the saves an earlier run couldn't confirm, and say what was found. The
    client it signed in with, or None when there was nothing to check."""
    if not engine.unsettled(site):
        return None
    client = account.client_for(site)
    print("An earlier write run couldn't confirm every save. Read back now:")
    for line in engine.settle(site, client):
        print(f"  {line}")
    return client


def cmd_apply(site: Site, args) -> int:
    from . import engine

    if args.limit is not None and args.limit < 1:
        raise FxError("--limit must be 1 or more.")
    account.require_enabled(site)
    try:
        with engine.locked(site):
            client = _settle(site, engine)
            job, folder, plan, _prev, todo = engine.prepare(site, args.job)
            if not todo:
                print(f"Every change in the newest preview of {job.name} ({folder.name}) is applied or already done. "
                      "Nothing to apply.")
                return 0
            n = min(len(todo), args.limit) if args.limit else len(todo)
            summary = (folder / "summary.txt").read_text(encoding="utf-8").splitlines()
            shared = account.notice(site)
            lines = [*[s for s in summary[:-2] if s != shared], "", *([shared] if shared else []),
                     f"This changes {n:,} {job.type.label}{'' if n == 1 else 's'} in FOLIO ({site.folio['base_url']}, tenant "
                     f"{site.folio['tenant']}) as {account.account(site)}" +
                     (f", the next {n:,} of {len(todo):,} still to apply." if n < len(todo) else ".")]
            if not confirm_by_name(job.name, lines):
                return 1
            client = client or account.client_for(site)
            with _StopFlag() as stop:
                result = engine.apply(site, job, folder, plan, client, limit=args.limit, stop=stop)
    except LockBusy:
        raise FxError(LOCK_BUSY) from None
    print("\n".join(result.lines(job.name)))
    return 0 if result.outcome in ("finished", "limit") else 1


def cmd_undo(site: Site, args) -> int:
    from . import engine, undo

    account.require_enabled(site)
    try:
        with engine.locked(site):
            run, changes, _undos = undo.load_run(site, args.run)
            client = _settle(site, engine)
            if client is not None:
                run, changes, _undos = undo.load_run(site, args.run)
            if not changes:
                print(f"Nothing of run {args.run} is left to undo.")
                return 0
            client = client or account.client_for(site)
            plan = undo.prepare(site, args.run, client)
            n = plan.counts.get("change", 0)
            if not n:
                print("\n".join(plan.lines()[:-1]))
                print("Nothing to change back.")
                return 0
            shared = account.notice(site)
            lines = [*plan.lines(), "", *([shared] if shared else []), f"This changes {n:,} record{'' if n == 1 else 's'} back in FOLIO ({site.folio['base_url']}, "
                                        f"tenant {site.folio['tenant']}) as {account.account(site)}."]
            if not confirm_by_name(run["job"], lines):
                return 1
            with _StopFlag() as stop:
                result = undo.apply(site, plan, client, stop=stop)
    except LockBusy:
        raise FxError(LOCK_BUSY) from None
    print("\n".join(result.lines(run["job"])))
    return 0 if result.outcome == "finished" else 1


def _counts(c: dict | None) -> str:
    return ", ".join(f"{k} {v:,}" for k, v in (c or {}).items() if v)


def cmd_log(site: Site, args) -> int:
    from .log import WriteLog

    if not site.writes_path.is_file():
        print("No write runs yet.")
        return 0
    with WriteLog(site.writes_path) as wl:
        if args.run is None:
            runs = wl.runs(args.job, args.n)
            if not runs:
                print("No write runs yet." if not args.job else f"No runs of {args.job}.")
            for r in runs:
                of = f" (of run {r['of_run']})" if r["of_run"] else ""
                print(f"{r['id']:>5}  {r['started'][:16].replace('T', ' ')}  {r['kind']:<7} {r['job']}{of}: "
                      f"{r['outcome']}. {_counts(r['counts'])}. By {r['windows_user']} as {r['write_account']}.")
            return 0
        run = wl.run(args.run)
        if run is None:
            raise FxError(f"There's no write run {args.run}. `folio-exchange write log` lists them.")
        changes = wl.changes(args.run)
    if args.csv:
        w = csv.writer(sys.stdout, lineterminator="\n")
        cols = ["line", "key", "record_type", "record_id", "status", "message", "version_before", "version_after",
                "before", "after", "operations", "at"]
        w.writerow(cols)
        for c in changes:
            w.writerow([json.dumps(c[k], ensure_ascii=False, sort_keys=True) if isinstance(c[k], (dict, list))
                        else ("" if c[k] is None else c[k]) for k in cols])
        return 0
    of = f", from run {run['of_run']}" if run["of_run"] else ""
    print(f"Run {run['id']}: {run['kind']} of {run['job']}{of}, {run['started'][:16].replace('T', ' ')} to "
          f"{(run['ended'] or '')[:16].replace('T', ' ')}, by {run['windows_user']} as {run['write_account']} on "
          f"{run['folio']} ({run['tenant']}). {run['outcome']}: {run['message'] or ''} {_counts(run['counts'])}")
    for c in changes:
        print(f"  line {c['line']}: {c['key']}  {c['status']}" + (f"  ({c['message']})" if c["message"] else ""))
    return 0


HANDLERS = {"status": cmd_status, "preview": cmd_preview, "apply": cmd_apply, "undo": cmd_undo, "log": cmd_log}


def run(site_arg: str | None, argv: list[str], *, verbose: bool = False) -> int:
    args = build_parser().parse_args(argv)
    site = load_site(find_site(site_arg))
    try:
        return HANDLERS[args.action](site, args)
    except FxError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
