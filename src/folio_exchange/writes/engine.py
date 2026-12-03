"""``write apply``: apply the newest preview of a job, record by record, and log each one.

Apply refuses when the job file, the values file or the FOLIO address changed since the preview, or the preview is
older than ``writes.preview_valid_hours``. For each record it reads the record again: when the touched fields aren't
what the preview saw, the record is skipped as "changed since preview"; otherwise it works the change out again and
sends the whole record back with the ``_version`` it just read. A 409 means someone saved the record in between: it
reads again, works the change out again and tries once more, then skips the record and reports it. A write whose
answer never came is read back to see whether it landed; it's never sent a second time blind.

The run stops when errors reach ``limits.max_errors``, after five failures in a row, at the first 403, and cleanly
when asked (Ctrl+C); it keeps to ``writes.max_per_second``. Run again, it skips what an earlier apply of the same
preview applied, and carries on. It holds ``data/write.lock``, apart from the feeds' ``run.lock``.

``write_one`` and ``run_loop`` are shared with undo, which writes records back the same careful way.
"""
from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ..client import FolioError
from ..config import Site
from ..errors import FxError
from ..lock import RunLock
from . import account, ops, refdata
from .client import WriteConflict, WriteForbidden, WriteUncertain
from .inputs import digest_of, norm_key, read_values
from .job import Job, load_job
from .log import WriteLog, site_audit
from .preview import PLAN_FORMAT, check_permissions
from .registry import RecordType

log = logging.getLogger(__name__)

FAILURES_IN_A_ROW = 5
DEFAULT_MAX_ERRORS = 10


class ApplyRefused(FxError):
    """Apply (or undo) won't start: no preview, a stale one, or something changed since it was made."""


@dataclass
class Result:
    run: int
    outcome: str                # finished | stopped | limit
    counts: dict[str, int] = field(default_factory=dict)
    message: str = ""
    left: int = 0               # changes this run didn't get to (stopped, or past --limit)
    command: str = "apply"

    def lines(self, job: str) -> list[str]:
        c = self.counts
        done = "Undone:" if self.command == "undo" else "Applied:"
        out = [f"Run {self.run}: {self.message}" if self.message else f"Run {self.run}: {self.outcome}.",
               f"  {done:<22} {c.get('applied', 0) + c.get('undone', 0):,}",
               f"  {'Already done:':<22} {c.get('unchanged', 0):,}"]
        for key, label in (("skipped", "Changed since preview" if self.command == "apply" else "Left as they are"),
                           ("conflict", "Saved by someone else"), ("failed", "Failed")):
            if c.get(key):
                out.append(f"  {label + ':':<22} {c[key]:,}")
        if self.left:
            out.append(f"{self.left:,} changes are still to {self.command}. Run the same command again to carry on.")
        elif c.get("failed") or c.get("conflict"):
            out.append("To try the ones that didn't save again, run the same command.")
        if self.command == "apply" and c.get("skipped"):
            out.append(f"To include the records that changed, preview again: folio-exchange write preview {job}")
        out.append(f"The changes are logged: folio-exchange write log {self.run}")
        return out


@dataclass
class Worked:
    """A record's change worked out from the record as just read."""
    outcome: str                # change | done | refused
    record: dict
    before: dict
    after: dict
    why: str = ""


def previews(site: Site, job: str) -> list[Path]:
    base = site.write_runs_dir / job
    if not base.is_dir():
        return []
    return sorted((p for p in base.iterdir() if p.name[:1].isdigit() and (p / "plan.json").is_file()),
                  key=lambda p: p.name)


def newest_plan(site: Site, job: Job, *, now: datetime | None = None) -> tuple[Path, dict]:
    """The newest preview's folder and plan, refused when it can't be applied as it stands."""
    found = previews(site, job.name)
    if not found:
        raise ApplyRefused(f"There's no preview of {job.name} to apply. Run `folio-exchange write preview "
                           f"{job.name}` first, and read it.")
    folder = found[-1]
    plan = json.loads((folder / "plan.json").read_text(encoding="utf-8"))
    again = f" Preview it again: folio-exchange write preview {job.name}"
    if plan.get("format") != PLAN_FORMAT or plan.get("job") != job.name:
        raise ApplyRefused(f"The preview in {folder} wasn't made by this version for this job.{again}")
    if plan.get("job_digest") != job.digest:
        raise ApplyRefused(f"The job file changed since the preview ({folder.name}).{again}")
    if Path(plan.get("values_file", "")) != job.input_file or not job.input_file.is_file() or \
            digest_of(job.input_file) != plan.get("values_digest"):
        raise ApplyRefused(f"The values file changed since the preview ({folder.name}).{again}")
    check_same_place(site, plan, again)
    if plan.get("write_account") != account.account(site):
        raise ApplyRefused(f"The preview was made as {plan.get('write_account')}, and the write account is now "
                           f"{account.account(site)}.{again}")
    check_fresh(site, plan, again, now)
    return folder, plan


def check_same_place(site: Site, plan: dict, again: str) -> None:
    f = plan.get("folio") or {}
    if (f.get("base_url"), f.get("tenant")) != (site.folio["base_url"], site.folio["tenant"]):
        raise ApplyRefused(f"The preview was made against {f.get('base_url')} ({f.get('tenant')}), and this site now "
                           f"connects to {site.folio['base_url']} ({site.folio['tenant']}).{again}")


def check_fresh(site: Site, plan: dict, again: str, now: datetime | None = None) -> None:
    now = now or datetime.now(timezone.utc)
    made = datetime.fromisoformat(plan["created"])
    hours = int(site.writes["preview_valid_hours"])
    if now - made > timedelta(hours=hours):
        raise ApplyRefused(f"The preview is from {made.astimezone():%Y-%m-%d %H:%M}, more than {hours} hours ago "
                           f"(writes.preview_valid_hours), so FOLIO may have changed since.{again}")


def pending(plan: dict, done: dict[str, str]) -> list[dict]:
    return [r for r in plan["records"] if r["outcome"] == "change" and r["id"] not in done]


class Pacer:
    def __init__(self, per_second: float, clock=time.monotonic, sleep=time.sleep) -> None:
        self.gap = 1.0 / float(per_second)
        self.clock, self.sleep = clock, sleep
        self.last: float | None = None

    def wait(self) -> None:
        if self.last is not None:
            left = self.gap - (self.clock() - self.last)
            if left > 0:
                self.sleep(left)
        self.last = self.clock()


def audit(site: Site, action: str, detail: dict) -> None:
    """An audit line naming the account that writes (the feeds' account when there's none of its own)."""
    site_audit(site.history_path, action, {**detail, "account": account.account(site)})


def prepare(site: Site, job_name: str, *, now: datetime | None = None) -> tuple[Job, Path, dict, int, list[dict]]:
    """Everything apply checks before asking for the typed confirmation: the job, the newest preview, the
    preview's run in the log, and the changes still to apply."""
    account.require_enabled(site)
    job = load_job(site, job_name)
    folder, plan = newest_plan(site, job, now=now)
    with WriteLog(site.writes_path) as wl:
        prev = plan.get("run")
        applies = [r["id"] for r in wl.runs_of(prev, "apply")] if prev else []
        todo = pending(plan, wl.done_in(applies))
    return job, folder, plan, prev, todo


# ------------------------------------------------------------------ one record, written the careful way
Outcome = tuple[str, str, "int | None", "dict | None"]      # status, message, version after, touched after


def write_one(client, t: RecordType, record_id: str, expected: str, fields: list[str],
              work: Callable[[dict], Worked], pacer: Pacer, *, done_status: str = "applied",
              changed: str = "changed since preview", read: Callable[[], dict] | None = None,
              put: Callable[[dict], None] | None = None) -> Outcome:
    """Read the record; skip it when its touched fields no longer match ``expected`` (their digest when the
    preview read them); else work the change out from it again and PUT the whole record with its ``_version``.
    One more try after a 409; a lost answer is read back, never resent. ``read`` and ``put`` replace the record's
    own GET and PUT (a marc_field job reads and saves through quickMARC)."""
    path = t.path(record_id)
    read = read or (lambda: client.get(path))
    put = put or (lambda rec: client.request("PUT", t.path(record_id, write=True), json=rec))
    for attempt in (1, 2):
        try:
            rec = read()
        except WriteForbidden as exc:
            return "failed", f"403 reading the record: {exc}", None, None
        except FolioError as exc:
            if exc.status == 404:
                return "failed", "the record isn't in FOLIO any more", None, None
            return "failed", f"couldn't read the record: {exc}", None, None
        if ops.digest(ops.touched(rec, fields)) != expected:
            return "skipped", changed, None, None
        w = work(rec)
        if w.outcome == ops.DONE:
            return "unchanged", w.why or "already done", rec.get("_version"), w.after
        if w.outcome == ops.REFUSED:
            return "skipped", f"refused now: {w.why}", None, None
        pacer.wait()
        try:
            put(w.record)
        except WriteConflict:
            if attempt == 1:
                continue
            return "conflict", "saved by someone else twice while this run worked on it; skipped", None, None
        except WriteForbidden as exc:
            return "failed", f"403: {exc}", None, None
        except WriteUncertain as exc:
            return _landed(read, fields, w, exc, done_status)
        except FolioError as exc:
            return "failed", str(exc), None, None
        version = rec.get("_version")
        return done_status, w.why, (version + 1 if isinstance(version, int) else None), w.after
    raise AssertionError("unreachable")


def _landed(read: Callable[[], dict], fields: list[str], w: Worked, exc: Exception, done_status: str) -> Outcome:
    """A write whose answer never came: read the record back to see whether it landed."""
    try:
        rec = read()
    except FolioError:
        return "failed", f"no answer, and the record couldn't be read back to check: {exc}", None, None
    now = ops.touched(rec, fields)
    if now == w.after:
        return done_status, "saved (the answer was lost; read back to check)", rec.get("_version"), w.after
    if now == w.before:
        return "failed", "not saved (the answer was lost; read back to check)", None, None
    return "failed", "the answer was lost and the record now holds something else; check it in FOLIO", None, None


def run_loop(wl: WriteLog, run: int, record_type: str, entries: list[dict],
             one: Callable[[dict], Outcome], *, max_errors: int, stop: Callable[[], bool],
             counts: dict[str, int]) -> tuple[str, str]:
    """Write each entry with ``one`` and log it, keeping the stop rules. Returns (outcome, message)."""
    errors = in_a_row = 0
    try:
        for entry in entries:
            if stop():
                return "stopped", "stopped when asked; nothing was left half done"
            status, msg, version_after, after = one(entry)
            counts[status] = counts.get(status, 0) + 1
            wl.add(run, record_type, entry["id"], status, line=entry.get("line"), key=entry.get("key"),
                   operations=entry.get("steps"), before=entry.get("before"), after=after,
                   version_before=entry.get("version"), version_after=version_after, message=msg or None)
            if status in ("failed", "conflict"):
                errors += 1
                in_a_row += status == "failed"
            else:
                in_a_row = 0
            if status == "failed" and msg.startswith("403"):
                return "stopped", f"stopped at a refusal from FOLIO ({msg})"
            if errors >= max_errors:
                return "stopped", f"stopped after {errors} errors (limits.max_errors)"
            if in_a_row >= FAILURES_IN_A_ROW:
                return "stopped", f"stopped after {in_a_row} failures in a row"
    except KeyboardInterrupt:
        return "stopped", "stopped when asked"
    except FolioError as exc:
        return "stopped", f"stopped: {exc}"
    return "finished", ""


# ------------------------------------------------------------------ apply
def apply(site: Site, job: Job, folder: Path, plan: dict, client, *, limit: int | None = None,
          stop: Callable[[], bool] = lambda: False, sleep=time.sleep, clock=time.monotonic) -> Result:
    """Apply a preview checked by ``prepare``. Hold the write lock while calling it (``locked``)."""
    t = job.type
    values = read_values(job)
    cells = {norm_key(job, r.key): r.cells for r in values.rows}
    client.login()
    check_permissions(client, job)
    refs = refdata.load(client, job.refdata_kinds())
    refdata.check(job, values, refs)
    fields = plan["touched"]
    pacer = Pacer(site.writes["max_per_second"], clock, sleep)
    counts = {"applied": 0, "unchanged": 0, "skipped": 0, "conflict": 0, "failed": 0}

    def one(entry: dict) -> Outcome:
        row = cells[norm_key(job, entry["key"])]

        def work(rec: dict) -> Worked:
            p = ops.plan_record(job, rec, row, refs)
            return Worked(p.outcome, p.record, p.before, p.after, p.why if p.outcome == ops.REFUSED else "")
        if job.uses_marc():
            from . import marc

            return write_one(client, t, entry["id"], entry["digest"], fields, work, pacer,
                             read=lambda: marc.read_for(client, t, entry["id"], lambda r: ops.is_marc(job, r, refs)),
                             put=lambda view: marc.put_view(client, view))
        return write_one(client, t, entry["id"], entry["digest"], fields, work, pacer)

    with WriteLog(site.writes_path) as wl:
        wl.fail_unfinished()
        prev = plan.get("run")
        applies = [r["id"] for r in wl.runs_of(prev, "apply")] if prev else []
        todo = pending(plan, wl.done_in(applies))
        batch = todo[:limit] if limit else todo
        run = wl.start(job.name, "apply", account=account.account(site), folio=site.folio["base_url"],
                       tenant=site.folio["tenant"], job_digest=job.digest, values_digest=plan["values_digest"],
                       folder=str(folder), of_run=prev)
        audit(site, "write apply started", {"job": job.name, "run": run, "preview": folder.name,
                                            "records": len(batch), "limit": limit})
        outcome, message = "stopped", "stopped"
        try:
            outcome, message = run_loop(wl, run, job.record_type, batch, one, stop=stop, counts=counts,
                                        max_errors=int(job.limits["max_errors"]))
        finally:
            # Records this run tried and couldn't save (skipped, conflict, failed) aren't "left": they're counted.
            left = len(todo) - sum(counts.values())
            if outcome == "finished" and len(batch) < len(todo):
                outcome, message = "limit", f"applied the first {len(batch):,} changes (--limit)"
            elif outcome == "finished":
                message = "finished"
            wl.finish(run, outcome, counts, message)
            audit(site, "write apply", {"job": job.name, "run": run, "outcome": outcome, "counts": counts,
                                        "left": left})
    return Result(run, outcome, counts, message, left)


def locked(site: Site):
    return RunLock(site.write_lock_path)
