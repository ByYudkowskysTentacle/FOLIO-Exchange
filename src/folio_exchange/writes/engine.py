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

log = logging.getLogger(__name__)

FAILURES_IN_A_ROW = 5


class ApplyRefused(FxError):
    """Apply won't start: no preview, a stale one, or something changed since it was made."""


@dataclass
class Result:
    run: int
    outcome: str                # finished | stopped | limit
    counts: dict[str, int] = field(default_factory=dict)
    message: str = ""
    left: int = 0               # changes of the preview not applied yet

    def lines(self, job: str) -> list[str]:
        c = self.counts
        out = [f"Run {self.run}: {self.message}" if self.message else f"Run {self.run}: {self.outcome}.",
               f"  Applied:               {c.get('applied', 0):,}",
               f"  Already done:          {c.get('unchanged', 0):,}"]
        for key, label in (("skipped", "Changed since preview"), ("conflict", "Saved by someone else"),
                           ("failed", "Failed")):
            if c.get(key):
                out.append(f"  {label + ':':<22} {c[key]:,}")
        if self.left:
            out.append(f"{self.left:,} changes are still to apply. Run `folio-exchange write apply {job}` again to "
                       "carry on.")
        out.append(f"The changes are logged: folio-exchange write log {self.run}")
        return out


def previews(site: Site, job: str) -> list[Path]:
    base = site.write_runs_dir / job
    if not base.is_dir():
        return []
    return sorted((p for p in base.iterdir() if (p / "plan.json").is_file()), key=lambda p: p.name)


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
    f = plan.get("folio") or {}
    if (f.get("base_url"), f.get("tenant")) != (site.folio["base_url"], site.folio["tenant"]):
        raise ApplyRefused(f"The preview was made against {f.get('base_url')} ({f.get('tenant')}), and this site now "
                           f"connects to {site.folio['base_url']} ({site.folio['tenant']}).{again}")
    if plan.get("write_account") != account.account(site):
        raise ApplyRefused(f"The preview was made as {plan.get('write_account')}, and the write account is now "
                           f"{account.account(site)}.{again}")
    now = now or datetime.now(timezone.utc)
    made = datetime.fromisoformat(plan["created"])
    hours = int(site.writes["preview_valid_hours"])
    if now - made > timedelta(hours=hours):
        raise ApplyRefused(f"The preview is from {made.astimezone():%Y-%m-%d %H:%M}, more than {hours} hours ago "
                           f"(writes.preview_valid_hours), so FOLIO may have changed since.{again}")
    return folder, plan


def pending(plan: dict, done: dict[str, str]) -> list[dict]:
    return [r for r in plan["records"] if r["outcome"] == "change" and r["id"] not in done]


class _Pacer:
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
    site_audit(site.history_path, action, detail)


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
    max_errors = int(job.limits["max_errors"])
    pacer = _Pacer(site.writes["max_per_second"], clock, sleep)
    counts = {"applied": 0, "unchanged": 0, "skipped": 0, "conflict": 0, "failed": 0}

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
        errors = in_a_row = 0
        outcome, message = "finished", ""
        try:
            for entry in batch:
                if stop():
                    outcome, message = "stopped", "stopped when asked; nothing was left half done"
                    break
                status, msg, version_after, after = _one(client, job, t, entry, cells[norm_key(job, entry["key"])],
                                                         refs, fields, pacer)
                counts[status] += 1
                wl.add(run, job.record_type, entry["id"], status, line=entry["line"], key=entry["key"],
                       operations=entry["steps"], before=entry["before"], after=after,
                       version_before=entry["version"], version_after=version_after, message=msg)
                if status in ("failed", "conflict"):
                    errors += 1
                    in_a_row += status == "failed"
                else:
                    in_a_row = 0
                if msg.startswith("403"):
                    outcome, message = "stopped", f"stopped at a refusal from FOLIO ({msg})"
                    break
                if errors >= max_errors:
                    outcome, message = "stopped", f"stopped after {errors} errors (limits.max_errors)"
                    break
                if in_a_row >= FAILURES_IN_A_ROW:
                    outcome, message = "stopped", f"stopped after {in_a_row} failures in a row"
                    break
        except KeyboardInterrupt:
            outcome, message = "stopped", "stopped when asked"
        except FolioError as exc:
            outcome, message = "stopped", f"stopped: {exc}"
        finally:
            done = wl.done_in([*applies, run])
            left = len(pending(plan, done))
            if outcome == "finished" and left:
                outcome, message = "limit", f"applied the first {len(batch):,} changes (--limit)"
            elif outcome == "finished":
                message = "finished"
            wl.finish(run, outcome, counts, message)
            audit(site, "write apply", {"job": job.name, "run": run, "outcome": outcome, "counts": counts,
                                        "left": left})
    return Result(run, outcome, counts, message, left)


def _one(client, job: Job, t, entry: dict, cells: dict, refs, fields: list[str], pacer: _Pacer
         ) -> tuple[str, str, int | None, dict | None]:
    """Apply one record: (status, message, version after, touched fields after)."""
    path = t.path(entry["id"])
    for attempt in (1, 2):
        try:
            rec = client.get(path)
        except FolioError as exc:
            if isinstance(exc, WriteForbidden):
                return "failed", f"403 reading the record: {exc}", None, None
            return "failed", f"couldn't read the record: {exc}", None, None
        if ops.digest(ops.touched(rec, fields)) != entry["digest"]:
            return "skipped", "changed since preview", None, None
        plan = ops.plan_record(job, rec, cells, refs)
        if plan.outcome == ops.DONE:
            return "unchanged", "already done", rec.get("_version"), plan.after
        if plan.outcome == ops.REFUSED:
            return "skipped", f"refused now: {plan.why}", None, None
        pacer.wait()
        try:
            client.request("PUT", t.path(entry["id"], write=True), json=plan.record)
        except WriteConflict:
            if attempt == 1:
                continue
            return "conflict", "saved by someone else twice while this run worked on it; skipped", None, None
        except WriteForbidden as exc:
            return "failed", f"403: {exc}", None, None
        except WriteUncertain as exc:
            return _landed(client, path, fields, plan, exc)
        except FolioError as exc:
            return "failed", str(exc), None, None
        version = rec.get("_version")
        return "applied", "", (version + 1 if isinstance(version, int) else None), plan.after
    raise AssertionError("unreachable")


def _landed(client, path: str, fields: list[str], plan: ops.RecordPlan, exc: Exception
            ) -> tuple[str, str, int | None, dict | None]:
    """A write whose answer never came: read the record back to see whether it landed."""
    try:
        rec = client.get(path)
    except FolioError:
        return "failed", f"no answer, and the record couldn't be read back to check: {exc}", None, None
    now = ops.touched(rec, fields)
    if now == plan.after:
        return "applied", "saved (the answer was lost; read back to check)", rec.get("_version"), plan.after
    if now == plan.before:
        return "failed", "not saved (the answer was lost; read back to check)", None, None
    return "failed", "the answer was lost and the record now holds something else; check it in FOLIO", None, None


def locked(site: Site):
    return RunLock(site.write_lock_path)
