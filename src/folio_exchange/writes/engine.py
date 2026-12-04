"""``write apply``: apply the newest preview of a job, record by record, and log each one.

Apply refuses when the job file, the values file or the FOLIO address changed since the preview, or the preview is
older than ``writes.preview_valid_hours``. For each record it reads the record again: when the touched fields aren't
what the preview saw, the record is skipped as "changed since preview"; otherwise it works the change out again and
sends the whole record back with the ``_version`` it just read. A 409 means someone saved the record in between: it
reads again, works the change out again and tries once more, then skips the record and reports it. A write whose
answer never came is read back to see whether it landed; it's never sent a second time blind.

Each change is logged as ``unconfirmed`` just before its save is sent, and given its real status once FOLIO has
answered. A run cut off in between (the program ended, a second Ctrl+C) leaves that row, and the next apply or undo
reads the record back and settles it (``settle``) before doing anything else, so the log never misses a change that
landed. A save through quickMARC is read back each time, since its 202 doesn't say the record is saved.

The run stops when errors reach ``limits.max_errors``, after five failures in a row, at the first 403, and cleanly
when asked (Ctrl+C); it keeps to ``writes.max_per_second``. Run again, it skips what an earlier apply of the same
preview applied (and no undo has reversed since), and carries on. It holds ``data/write.lock``, apart from the feeds' ``run.lock``.

``write_one`` and ``run_loop`` are shared with undo, which writes records back the same careful way.
"""
from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ..client import FolioError, FolioUnreachable
from ..config import Site
from ..errors import FxError
from ..lock import RunLock
from . import account, ops, refdata, registry
from .client import WriteConflict, WriteForbidden, WriteUncertain
from .inputs import digest_of, norm_key, read_values
from .job import Job, load_job
from .log import WriteLog, site_audit
from .preview import PLAN_FORMAT, check_permissions
from .registry import RecordType

log = logging.getLogger(__name__)

FAILURES_IN_A_ROW = 5
DEFAULT_MAX_ERRORS = 10
UNCONFIRMED = "unconfirmed"
# After quickMARC's 202: the seconds to wait before each read of the record to see the change in it.
CONFIRM_WAITS = (0.0, 1.0, 2.0)
# How long after an unconfirmed save the record may still hold the old values before it's taken as not saved: a slow
# FOLIO can finish a save well after its answer was lost.
SETTLE_WAIT = timedelta(minutes=10)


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
                           ("conflict", "Saved by someone else"), ("failed", "Failed"),
                           (UNCONFIRMED, "Not confirmed")):
            if c.get(key):
                out.append(f"  {label + ':':<22} {c[key]:,}")
        if c.get(UNCONFIRMED):
            out.append("FOLIO didn't confirm every save. The next write apply or write undo reads those records back "
                       "and logs what it finds.")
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


_CREATED = re.compile(r'(?<!\\)"created":\s*"([^"\\]+)"')


def made(folder: Path) -> datetime:
    """When the preview in ``folder`` was made: its plan's ``created``. The folder's name is that time on the local
    clock, which doesn't put previews in order: an hour comes twice when clocks go back. A plan that can't be read
    goes by its folder's name, so apply still finds it and refuses it."""
    path = folder / "plan.json"
    try:
        with path.open(encoding="utf-8") as fh:
            found = _CREATED.search(fh.read(4096))      # it's near the top, and a plan can be large
        text = found.group(1) if found else json.loads(path.read_text(encoding="utf-8"))["created"]
        at = datetime.fromisoformat(text)
    except (OSError, ValueError, KeyError, TypeError):
        try:
            at = datetime.strptime(folder.name[:15], "%Y%m%d-%H%M%S")
        except ValueError:
            return datetime.min.replace(tzinfo=timezone.utc)
    return at.astimezone(timezone.utc)


def previews(site: Site, job: str) -> list[Path]:
    """A job's previews, oldest first, by when each was made."""
    base = site.write_runs_dir / job
    if not base.is_dir():
        return []
    return sorted((p for p in base.iterdir() if p.name[:1].isdigit() and (p / "plan.json").is_file()),
                  key=lambda p: (made(p), p.name))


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
    """Keeps saves at least ``1 / per_second`` apart. ``wait`` comes before a record is read and ``sent`` just before
    its save goes out, so the wait is never between the read and the save, where it would give someone else time to
    change the record. A record that isn't saved in the end doesn't hold up the next one."""

    def __init__(self, per_second: float, clock=time.monotonic, sleep=time.sleep) -> None:
        self.gap = 1.0 / float(per_second)
        self.clock, self.sleep = clock, sleep
        self.last: float | None = None

    def wait(self) -> None:
        if self.last is not None:
            left = self.gap - (self.clock() - self.last)
            if left > 0:
                self.sleep(left)

    def sent(self) -> None:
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
        todo = pending(plan, wl.held(prev))
    return job, folder, plan, prev, todo


# ------------------------------------------------------------------ one record, written the careful way
Outcome = tuple[str, str, "int | None", "dict | None"]      # status, message, version after, touched after


def write_one(client, t: RecordType, record_id: str, expected: str, fields: list[str],
              work: Callable[[dict], Worked], pacer: Pacer, *, done_status: str = "applied",
              changed: str = "changed since preview", read: Callable[[], dict] | None = None,
              put: Callable[[dict], None] | None = None, sending: Callable[[Worked], None] | None = None,
              confirm: bool = False) -> Outcome:
    """Read the record; skip it when its touched fields no longer match ``expected`` (their digest when the
    preview read them); else work the change out from it again and PUT the whole record with its ``_version``.
    One more try after a 409; a lost answer is read back, never resent. ``read`` and ``put`` replace the record's
    own GET and PUT (a marc_field job reads and saves through quickMARC). ``sending`` is called with the change
    just before its save is sent, so the log has it whatever happens next. ``confirm`` reads the record back after
    a save that was accepted, for quickMARC, whose answer doesn't say the record is saved."""
    path = t.path(record_id)
    read = read or (lambda: client.get(path))
    put = put or (lambda rec: client.request("PUT", t.path(record_id, write=True), json=rec))
    sent: Worked | None = None      # what the save that got a 409 held
    resent = False                  # the client sent that save twice (after a 429 or 503)
    for attempt in (1, 2):
        pacer.wait()                # before the read, so the save follows it at once
        try:
            rec = read()
        except WriteForbidden as exc:
            return "failed", f"403 reading the record: {exc}", None, None
        except FolioError as exc:
            if exc.status == 404:
                return "failed", "the record isn't in FOLIO any more", None, None
            return "failed", f"couldn't read the record: {exc}", None, None
        now = ops.touched(rec, fields)
        if sent is not None and ops.same(now, sent.after):
            # The record holds just what the refused save held. Sent twice, the first copy landed and the 409
            # answered the second; sent once, someone else made the same change first.
            if resent:
                return (done_status, "saved (FOLIO took the save, then answered 409 to a second copy of it; read "
                                     "back to check)", rec.get("_version"), sent.after)
            return "unchanged", "someone else saved the same change first", rec.get("_version"), sent.after
        if ops.digest(now) != expected:
            return "skipped", changed, None, None
        w = work(rec)
        if w.outcome == ops.DONE:
            return "unchanged", w.why or "already done", rec.get("_version"), w.after
        if w.outcome == ops.REFUSED:
            return "skipped", f"refused now: {w.why}", None, None
        if sending is not None:
            sending(w)
        pacer.sent()
        try:
            put(w.record)
        except WriteConflict as exc:
            if attempt == 1:
                sent, resent = w, bool(getattr(exc, "resent", False))
                continue
            if getattr(exc, "resent", False):
                # This save was sent twice (a 429 or 503 first), so the 409 may answer a copy of one that landed.
                return _resent_conflict(read, fields, w, done_status)
            return "conflict", "saved by someone else twice while this run worked on it; skipped", None, None
        except WriteForbidden as exc:
            return "failed", f"403: {exc}", None, None
        except WriteUncertain as exc:
            return _landed(read, fields, w, exc, done_status)
        except FolioError as exc:
            return "failed", str(exc), None, None
        if confirm:
            return _confirmed(read, fields, w, done_status, pacer)
        version = rec.get("_version")
        return done_status, w.why, (version + 1 if isinstance(version, int) else None), w.after
    raise AssertionError("unreachable")


def _landed(read: Callable[[], dict], fields: list[str], w: Worked, exc: Exception, done_status: str) -> Outcome:
    """A write whose answer never came: read the record back to see whether it landed. Still the old values doesn't
    mean it never will: a slow FOLIO can finish the save just after. So it stays ``unconfirmed``, as it does when the
    record can't be read, and the next run reads it back again (``settle``)."""
    try:
        rec = read()
    except FolioError:
        return UNCONFIRMED, f"no answer, and the record couldn't be read back to check: {exc}", None, w.after
    now = ops.touched(rec, fields)
    if ops.same(now, w.after):
        return done_status, "saved (the answer was lost; read back to check)", rec.get("_version"), w.after
    if ops.same(now, w.before):
        return (UNCONFIRMED, "no answer, and the record still held the old values when read back; the next write "
                             "run reads it again, in case FOLIO saved it late", None, w.after)
    return "failed", "the answer was lost and the record now holds something else; check it in FOLIO", None, None


def _resent_conflict(read: Callable[[], dict], fields: list[str], w: Worked, done_status: str) -> Outcome:
    """A 409 to a save that was sent twice: read the record back. When it holds the change, the first copy landed."""
    try:
        rec = read()
    except FolioError as exc:
        return UNCONFIRMED, f"409 to a second copy of the save, and the record couldn't be read back: {exc}", \
            None, w.after
    if ops.same(ops.touched(rec, fields), w.after):
        return (done_status, "saved (FOLIO took the save, then answered 409 to a second copy of it; read back to "
                             "check)", rec.get("_version"), w.after)
    return "conflict", "saved by someone else twice while this run worked on it; skipped", None, None


def _confirmed(read: Callable[[], dict], fields: list[str], w: Worked, done_status: str, pacer: Pacer) -> Outcome:
    """quickMARC accepted a save (202). From Trillium that means saved; before it, only that the save was taken to
    be done later. So the record is read back, a few times, to see the change in it. Only a record that holds just
    what was sent is logged as saved. One that holds something else in the end (quickMARC may keep a field in another
    form than it was sent) stays ``unconfirmed``: an undo that looked for the sent field wouldn't find it, and would
    put the old fields back beside it."""
    other = False
    for wait in CONFIRM_WAITS:
        if wait:
            pacer.sleep(wait)
        try:
            rec = read()
        except FolioError as exc:
            return UNCONFIRMED, f"accepted, but the record couldn't be read back to check: {exc}", None, w.after
        now = ops.touched(rec, fields)
        if ops.same(now, w.after):
            return done_status, w.why, rec.get("_version"), w.after
        other = not ops.same(now, w.before)
    if other:
        return (UNCONFIRMED, "quickMARC accepted the save, but the record holds something other than what was sent; "
                             "check it in FOLIO", None, w.after)
    return (UNCONFIRMED, f"quickMARC accepted the save, but the record didn't show it within "
                         f"{sum(CONFIRM_WAITS):g} seconds", None, w.after)


# ------------------------------------------------------------------ changes a run couldn't confirm
def unsettled(site: Site) -> bool:
    """Whether a run against this FOLIO left a change ``unconfirmed``."""
    if not site.writes_path.is_file():
        return False
    with WriteLog(site.writes_path) as wl:
        return bool(wl.unconfirmed(site.folio["base_url"], site.folio["tenant"]))


def settle(site: Site, client, *, now: datetime | None = None) -> list[str]:
    """Read back each record whose save a run couldn't confirm (it was cut off, or FOLIO never showed the change)
    and log what's there: applied or undone when the record holds the change; failed, "not saved", when it still
    holds the old values ``SETTLE_WAIT`` after the save, since a slow FOLIO can finish one late (before that, it
    stays ``unconfirmed``). One line for each, for the person. A record that can't be read now (a 403, FOLIO busy)
    stays ``unconfirmed`` too, and the run carries on. Until a row is settled no run sends that record's change again
    (``WriteLog.held``, ``undo.load_run``), so nothing is sent blind. Signing in or reaching FOLIO failing still
    stops it. Hold the write lock: a run in progress has such a row for the record it's saving."""
    if not unsettled(site):
        return []
    now = now or datetime.now(timezone.utc)
    out = []
    client.login()
    with WriteLog(site.writes_path) as wl:
        for c in wl.unconfirmed(site.folio["base_url"], site.folio["tenant"]):
            try:
                status, msg, version = _settled(client, c)
            except FolioUnreachable:
                raise
            except FolioError as exc:
                out.append(f"Run {c['run']}, line {c['line']} ({c['key']}): couldn't be read back ({exc}). It stays "
                           "unconfirmed, and the next write run tries again. Check the record in FOLIO.")
                continue
            if status == NOT_YET:
                sure = _sent(c) + SETTLE_WAIT
                if now < sure:
                    out.append(f"Run {c['run']}, line {c['line']} ({c['key']}): not saved so far. It stays unconfirmed "
                               f"in case FOLIO saves it late, and isn't sent again until a write run from "
                               f"{sure.astimezone():%Y-%m-%d %H:%M} on reads it back.")
                    continue
                status = "failed"
            wl.settle(c["id"], status, after=c["after"] if status != "failed" else None, version_after=version,
                      message=msg)
            wl.move_count(c["run"], UNCONFIRMED, status)
            audit(site, "write change settled", {"job": c["job"], "run": c["run"], "record": c["record_id"],
                                                 "status": status})
            out.append(f"Run {c['run']}, line {c['line']} ({c['key']}): {msg}.")
    return out


def _settled(client, c: dict) -> tuple[str, str, int | None]:
    t = registry.record_type(c["record_type"])
    before, after = c["before"] or {}, c["after"] or {}
    fields = list(after) or list(before)
    try:
        if any(f.startswith("marc:") for f in fields):
            from . import marc

            rec = marc.read_for(client, t, c["record_id"], lambda r: True)
        else:
            rec = client.get(t.path(c["record_id"]))
    except FolioError as exc:
        if exc.status != 404:
            raise
        return "failed", "the record isn't in FOLIO any more", None
    now = ops.touched(rec, fields)
    if ops.same(now, after):
        return ("undone" if c["kind"] == "undo" else "applied",
                "saved (not confirmed at the time; read back by the next run)", rec.get("_version"))
    if ops.same(now, before):
        return NOT_YET, "not saved (not confirmed at the time; read back by the next run)", None
    return "failed", "not confirmed at the time, and the record now holds something else; check it in FOLIO", None


NOT_YET = "not yet"         # _settled: the record still holds the old values


def _sent(c: dict) -> datetime:
    """When an unconfirmed change was last logged (just before its save went out, or when the run gave up on it)."""
    try:
        at = datetime.fromisoformat(c["at"])
    except (TypeError, ValueError):
        return datetime.min.replace(tzinfo=timezone.utc)
    return at if at.tzinfo else at.replace(tzinfo=timezone.utc)


IN_HAND = "the save that was being sent wasn't confirmed; the next write run reads that record back"


def run_loop(wl: WriteLog, run: int, record_type: str, entries: list[dict],
             one: Callable[[dict, Callable[[Worked], None]], Outcome], *, max_errors: int,
             stop: Callable[[], bool], counts: dict[str, int]) -> tuple[str, str]:
    """Write each entry with ``one`` and log it, keeping the stop rules. Returns (outcome, message).

    ``one`` is given ``sending``, which it calls just before a save goes out: the change is logged then, as
    ``unconfirmed``, and given its real status when ``one`` returns. Cut off in between, the row stays for
    ``settle``."""
    errors = in_a_row = 0
    open_row: list[int] = []        # the unconfirmed row of the entry in hand, while its save is out
    try:
        for entry in entries:
            if stop():
                return "stopped", "stopped when asked; nothing was left half done"

            def sending(w: Worked, entry: dict = entry) -> None:
                if not open_row:
                    open_row.append(wl.add(
                        run, record_type, entry["id"], UNCONFIRMED, line=entry.get("line"), key=entry.get("key"),
                        operations=entry.get("steps"), before=w.before, after=w.after,
                        version_before=entry.get("version"), message="being saved when the run was cut off"))

            status, msg, version_after, after = one(entry, sending)
            counts[status] = counts.get(status, 0) + 1
            if open_row:
                wl.settle(open_row.pop(), status, after=after, version_after=version_after, message=msg or None)
            else:
                wl.add(run, record_type, entry["id"], status, line=entry.get("line"), key=entry.get("key"),
                       operations=entry.get("steps"), before=entry.get("before"), after=after,
                       version_before=entry.get("version"), version_after=version_after, message=msg or None)
            if status in ("failed", "conflict", UNCONFIRMED):
                errors += 1
                in_a_row += status != "conflict"
            else:
                in_a_row = 0
            if status == "failed" and msg.startswith("403"):
                return "stopped", f"stopped at a refusal from FOLIO ({msg})"
            if errors >= max_errors:
                return "stopped", f"stopped after {errors} errors (limits.max_errors)"
            if in_a_row >= FAILURES_IN_A_ROW:
                return "stopped", f"stopped after {in_a_row} failures in a row"
    except KeyboardInterrupt:
        return "stopped", "stopped at once" + (f"; {IN_HAND}" if open_row else "")
    except FolioError as exc:
        return "stopped", f"stopped: {exc}" + (f"; {IN_HAND}" if open_row else "")
    return "finished", ""


# ------------------------------------------------------------------ apply
def apply(site: Site, job: Job, folder: Path, plan: dict, client, *, limit: int | None = None,
          stop: Callable[[], bool] = lambda: False, sleep=time.sleep, clock=time.monotonic) -> Result:
    """Apply a preview checked by ``prepare``. Hold the write lock while calling it (``locked``)."""
    t = job.type
    values = read_values(job)
    if values.digest != plan.get("values_digest"):      # read again here: it may have changed while apply asked
        raise ApplyRefused(f"The values file changed since the preview ({folder.name}). Preview it again: "
                           f"folio-exchange write preview {job.name}")
    cells = {norm_key(job, r.key): r.cells for r in values.rows}
    client.login()
    for line in settle(site, client):
        log.info("%s", line)
    check_permissions(client, job, strict=bool(site.writes.get("check_permissions", True)))
    refs = refdata.load(client, job.refdata_kinds())
    refdata.check(job, values, refs)
    fields = plan["touched"]
    pacer = Pacer(site.writes["max_per_second"], clock, sleep)
    counts = {"applied": 0, "unchanged": 0, "skipped": 0, "conflict": 0, "failed": 0}

    def one(entry: dict, sending: Callable[[Worked], None]) -> Outcome:
        row = cells[norm_key(job, entry["key"])]

        def work(rec: dict) -> Worked:
            p = ops.plan_record(job, rec, row, refs)
            return Worked(p.outcome, p.record, p.before, p.after, p.why if p.outcome == ops.REFUSED else "")
        if job.uses_marc():
            from . import marc

            return write_one(client, t, entry["id"], entry["digest"], fields, work, pacer,
                             read=lambda: marc.read_for(client, t, entry["id"], lambda r: ops.is_marc(job, r, refs)),
                             put=lambda view: marc.put_view(client, view), sending=sending, confirm=True)
        return write_one(client, t, entry["id"], entry["digest"], fields, work, pacer, sending=sending)

    with WriteLog(site.writes_path) as wl:
        wl.fail_unfinished()
        prev = plan.get("run")
        todo = pending(plan, wl.held(prev))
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
