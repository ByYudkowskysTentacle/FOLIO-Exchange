"""``write undo RUN``: reverse one apply run's own changes, record by record, from the change log.

It isn't a snapshot restore, so edits staff made after the run are kept:

- a note the run added is removed, matched on its type, text and staff-only flag; notes it removed come back;
- a field the run set goes back to its old value only when it still holds the value the run wrote;
- a statistical code the run added is removed;
- anything a person changed since is left alone and reported.

Undo works only from the log, never from the job file (which may have changed since), and is itself a logged run
with a preview and a typed confirmation. Run again after a stop, it carries on where it stopped.
"""
from __future__ import annotations

import copy
import csv
import json
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from ..client import FolioError
from ..config import Site
from . import account, marc, ops, registry
from .engine import DEFAULT_MAX_ERRORS, ApplyRefused, Pacer, Result, Worked, audit, run_loop, settle, write_one
from .log import WriteLog
from .preview import require_permissions, stamp


@dataclass
class UndoPlan:
    run: dict                       # the apply run
    record_type: str
    entries: list[dict]             # one per record the run applied and no undo has reversed yet
    folder: Path
    counts: dict[str, int] = field(default_factory=dict)
    via_marc: bool = False          # the run changed MARC fields through quickMARC

    def lines(self) -> list[str]:
        c = self.counts
        t = registry.record_type(self.record_type)
        out = [f"Undo of run {self.run['id']} ({self.run['job']}, applied {self.run['started'][:16].replace('T', ' ')} "
               f"by {self.run['windows_user']}): {len(self.entries):,} {t.label} records it changed.",
               f"  Will change back:  {c.get('change', 0):,}",
               f"  Nothing to undo:   {c.get('done', 0):,}"]
        if c.get("refused"):
            out.append(f"  Left as they are:  {c['refused']:,} (changed since the run; preview.csv says how)")
        if c.get("failed"):
            out.append(f"  Can't be read:     {c['failed']:,}")
        out.append(f"Nothing was changed in FOLIO yet. The undo's preview is in {self.folder}")
        return out


def _type_key(note: dict) -> str | None:
    return next((k for k in note if k.endswith("NoteTypeId")), None)


def _same_note(n: dict, want: dict) -> bool:
    k = _type_key(want)
    return (k is not None and n.get(k) == want.get(k) and str(n.get("note") or "").strip() ==
            str(want.get("note") or "").strip() and bool(n.get("staffOnly")) == bool(want.get("staffOnly")))


def touched_fields(steps: list[dict]) -> list[str]:
    out: list[str] = []
    for s in steps:
        if s.get("outcome") == "change" and s.get("field") and s["field"] not in out:
            out.append(s["field"])
    return out


def reverse(record: dict, steps: list[dict]) -> Worked:
    """The record with the run's steps reversed, as far as the record still holds what the run wrote."""
    fields = touched_fields(steps)
    rec = copy.deepcopy(record)
    before = ops.touched(record, fields)
    left: list[str] = []
    for s in reversed([s for s in steps if s.get("outcome") == "change"]):
        d = s.get("detail") or {}
        if s["kind"] in ("add_note", "replace_note", "remove_note"):
            notes = list(rec.get("notes") or [])
            added = d.get("added")
            if added:
                i = next((i for i, n in enumerate(notes) if _same_note(n, added)), None)
                if i is None:
                    left.append(f"the note {added.get('note')!r} isn't there any more")
                else:
                    notes.pop(i)
            there = list(notes)     # each note still there stands for one removed note like it, not for all
            at = d.get("at") or []
            back: list[tuple[int | None, dict]] = []
            for j, gone in enumerate(d.get("removed") or []):
                i = next((i for i, n in enumerate(there) if _same_note(n, gone)), None)
                if i is None:
                    back.append((at[j] if j < len(at) else None, gone))
                else:
                    there.pop(i)
            # Back where each was, so the notes are in their old order (and an apply of the same preview again
            # finds what it saw). Changes logged before "at" was kept go at the end.
            for k, gone in sorted(back, key=lambda b: (b[0] is None, b[0] or 0)):
                notes.insert(len(notes) if k is None else min(k, len(notes)), copy.deepcopy(gone))
            rec["notes"] = notes
        elif s["kind"] == "marc_field":
            note = marc.reverse(rec, d)
            if note:
                left.append(note)
        elif s["kind"] == "add_statistical_code":
            codes = list(rec.get("statisticalCodeIds") or [])
            if d.get("added") in codes:
                codes.remove(d["added"])
                rec["statisticalCodeIds"] = codes
        elif s["kind"] == "set_field":
            name, old, new = d["field"], d.get("old"), d.get("new")
            now = rec.get(name)
            if now == new:
                if d.get("had", True):
                    rec[name] = old
                else:
                    rec.pop(name, None)
            elif now != old:
                left.append(f"{name} holds {now!r} now, set since the run; left as it is")
        else:
            left.append(f"{s['kind']} can't be undone here")
    after = ops.touched(rec, fields)
    why = "; ".join(left)
    if after != before:
        return Worked(ops.CHANGE, rec, before, after, why)
    if left and not all("isn't there any more" in w for w in left):
        return Worked(ops.REFUSED, rec, before, after, why)
    return Worked(ops.DONE, rec, before, after, why or "nothing to undo")


def read(client, t: registry.RecordType, record_id: str, via_marc: bool) -> dict:
    if via_marc:
        return marc.read_for(client, t, record_id, lambda r: True)
    return client.get(t.path(record_id))


def load_run(site: Site, run_id: int) -> tuple[dict, list[dict], list[int]]:
    """The apply run, its applied changes, and the undo runs already made of it."""
    if not site.writes_path.is_file():
        raise ApplyRefused("There are no write runs to undo on this site.")
    with WriteLog(site.writes_path) as wl:
        run = wl.run(run_id)
        if run is None:
            raise ApplyRefused(f"There's no write run {run_id}. `folio-exchange write log` lists them.")
        if run["kind"] != "apply":
            raise ApplyRefused(f"Run {run_id} is a {run['kind']}, not an apply; only an apply can be undone.")
        if (run["folio"], run["tenant"]) != (site.folio["base_url"], site.folio["tenant"]):
            raise ApplyRefused(f"Run {run_id} wrote to {run['folio']} ({run['tenant']}), and this site connects to "
                               f"{site.folio['base_url']} ({site.folio['tenant']}).")
        undos = [r["id"] for r in wl.runs_of(run_id, "undo")]
        # An undo whose save isn't confirmed yet may still land: not sent again until it's settled.
        done = wl.done_in(undos, statuses=("undone", "unchanged", "unconfirmed"))
        changes = [c for c in wl.changes(run_id, "applied") if c["record_id"] not in done]
    return run, changes, undos


def prepare(site: Site, run_id: int, client, *, now: datetime | None = None) -> UndoPlan:
    """Read each record the run changed and work out its reversal; write the undo's preview. Changes nothing in
    FOLIO. Hold the write lock: a save an earlier run couldn't confirm is read back and logged first."""
    account.require_enabled(site)
    run, changes, _undos = load_run(site, run_id)
    client.login()
    if settle(site, client):
        run, changes, _undos = load_run(site, run_id)
    record_type = changes[0]["record_type"] if changes else "item"
    t = registry.record_type(record_type)
    via_marc = any(s.get("kind") == "marc_field" for c in changes for s in c["operations"] or [])
    require_permissions(client, sorted({t.read_permission} | (
        {registry.QUICKMARC_READ_PERMISSION, registry.QUICKMARC_WRITE_PERMISSION} if via_marc
        else {t.write_permission})), strict=bool(site.writes.get("check_permissions", True)))
    entries, counts = [], {}
    for c in changes:
        steps = c["operations"] or []
        fields = touched_fields(steps)
        entry = {"id": c["record_id"], "key": c["key"], "line": c["line"], "steps": steps, "fields": fields}
        try:
            rec = read(client, t, c["record_id"], via_marc)
        except FolioError as exc:
            if exc.status != 404:
                raise
            entry.update(outcome="failed", why="the record isn't in FOLIO any more", version=None, digest=None,
                         before=None, after=None)
        else:
            w = reverse(rec, steps)
            entry.update(outcome=w.outcome, why=w.why, version=rec.get("_version"),
                         digest=ops.digest(ops.touched(rec, fields)), before=w.before, after=w.after)
        counts[entry["outcome"]] = counts.get(entry["outcome"], 0) + 1
        entries.append(entry)
    now = now or datetime.now(timezone.utc)
    base = site.write_runs_dir / run["job"]
    folder = base / f"undo-{run_id}-{stamp(now)}"
    n = 2
    while folder.exists():
        folder = base / f"undo-{run_id}-{stamp(now)}-{n}"
        n += 1
    plan = UndoPlan(run, record_type, entries, folder, counts, via_marc)
    _write_files(plan, now)
    return plan


def _write_files(plan: UndoPlan, now: datetime) -> None:
    plan.folder.mkdir(parents=True, exist_ok=True)
    words = {"change": "will change back", "done": "nothing to undo", "refused": "left as it is",
             "failed": "can't be read"}
    with (plan.folder / "preview.csv").open("w", encoding="utf-8-sig", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["line", "key", "record_id", "outcome", "before", "after", "why"])
        for e in plan.entries:
            w.writerow([e["line"], e["key"], e["id"], words[e["outcome"]],
                        json.dumps(e["before"], ensure_ascii=False, sort_keys=True) if e["before"] else "",
                        json.dumps(e["after"], ensure_ascii=False, sort_keys=True) if e["after"] else "", e["why"]])
    (plan.folder / "plan.json").write_text(json.dumps({
        "undo_of": plan.run["id"], "job": plan.run["job"], "created": now.isoformat(timespec="seconds"),
        "record_type": plan.record_type, "counts": plan.counts, "records": plan.entries}, indent=1,
        ensure_ascii=False), encoding="utf-8")
    (plan.folder / "summary.txt").write_text("\n".join(plan.lines()) + "\n", encoding="utf-8")


def apply(site: Site, plan: UndoPlan, client, *, stop: Callable[[], bool] = lambda: False,
          sleep=time.sleep, clock=time.monotonic, max_errors: int = DEFAULT_MAX_ERRORS) -> Result:
    """Write the reversals the undo's preview showed, each re-read first. Hold the write lock."""
    t = registry.record_type(plan.record_type)
    pacer = Pacer(site.writes["max_per_second"], clock, sleep)
    counts = {"undone": 0, "unchanged": 0, "skipped": 0, "conflict": 0, "failed": 0}
    todo = [e for e in plan.entries if e["outcome"] == "change"]
    run_id = plan.run["id"]

    def one(entry: dict, sending):
        extra = {}
        if plan.via_marc:
            extra = {"read": lambda: read(client, t, entry["id"], True), "put": lambda v: marc.put_view(client, v),
                     "confirm": True}
        return write_one(client, t, entry["id"], entry["digest"], entry["fields"],
                         lambda rec: reverse(rec, entry["steps"]), pacer, done_status="undone",
                         changed="changed since the undo's preview", sending=sending, **extra)

    with WriteLog(site.writes_path) as wl:
        wl.fail_unfinished()
        run = wl.start(plan.run["job"], "undo", account=account.account(site), folio=site.folio["base_url"],
                       tenant=site.folio["tenant"], folder=str(plan.folder), of_run=run_id)
        audit(site, "write undo started", {"job": plan.run["job"], "run": run, "undo_of": run_id,
                                           "records": len(todo)})
        outcome, message = "stopped", "stopped"
        try:
            outcome, message = run_loop(wl, run, plan.record_type, todo, one, stop=stop, counts=counts,
                                        max_errors=max_errors)
        finally:
            left = len(todo) - sum(counts.values())
            if outcome == "finished":
                message = f"finished undoing run {run_id}"
            wl.finish(run, outcome, counts, message)
            audit(site, "write undo", {"job": plan.run["job"], "run": run, "undo_of": run_id, "outcome": outcome,
                                       "counts": counts, "left": left})
    return Result(run, outcome, counts, message, left, command="undo")
