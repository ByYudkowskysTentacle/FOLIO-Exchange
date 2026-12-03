"""``write preview``: read every record a job names, work out each change, and write it down. Changes nothing.

The preview goes in ``write-runs/<job>/<stamp>/``:

- ``preview.csv``: one row per row of the values file, with what will change (before and after) or why nothing will;
- ``plan.json``: the job file's and values file's digests, the FOLIO address and tenant, and for each record its
  ``_version``, a digest of the touched fields and each operation's step, which apply works from;
- ``summary.txt``: what the screen showed.
"""
from __future__ import annotations

import csv
import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from ..client import FolioError
from ..config import Site
from . import account, ops, refdata, registry
from .inputs import Row, Values, norm_key, read_values
from .job import Job
from .log import WriteLog, site_audit
from .refdata import Refs

log = logging.getLogger(__name__)

PLAN_FORMAT = 1
# What each outcome is called in the preview and the log.
OUTCOMES = {
    "change": "will change", "done": "already done", "not_found": "not found", "no_match": "no match",
    "many": "more than one match", "refused": "refused", "bad_id": "not a record ID",
}
UNMATCHED = ("not_found", "no_match", "many", "bad_id")
# How each outcome is logged: a change is planned, the rest are logged as found.
LOGGED = {"change": "planned", "done": "unchanged", "not_found": "skipped", "no_match": "skipped", "many": "skipped",
          "refused": "skipped", "bad_id": "skipped"}
BATCH = 50


@dataclass
class Found:
    row: Row
    outcome: str                    # "" when the record was read; else not_found | no_match | many | bad_id
    record: dict | None = None
    why: str = ""


@dataclass
class Preview:
    job: Job
    folder: Path
    created: str
    records: list[dict]
    counts: dict[str, int]
    values: Values
    permissions_note: str | None = None     # why the write account's permissions aren't known to be enough
    plan: dict = field(default_factory=dict)
    run: int | None = None
    notice: str | None = None       # account.notice: the feeds' account writes

    @property
    def unknown_permissions(self) -> bool:
        return self.permissions_note is not None

    def summary_lines(self) -> list[str]:
        c = self.counts
        lines = [self.notice] if self.notice else []
        lines += [f"Preview of {self.job.name} ({self.job.title}): {len(self.records):,} rows in "
                 f"{self.job.input_file.name}, {self.job.type.label} records matched by {self.job.match_key}.",
                 f"  Will change:      {c.get('change', 0):,}",
                 f"  Already done:     {c.get('done', 0):,}"]
        unmatched = sum(c.get(k, 0) for k in UNMATCHED)
        if unmatched:
            parts = ", ".join(f"{OUTCOMES[k]} {c[k]:,}" for k in UNMATCHED if c.get(k))
            lines.append(f"  Can't be matched: {unmatched:,} ({parts})")
        if c.get("refused"):
            lines.append(f"  Refused:          {c['refused']:,} (preview.csv says why)")
        if self.permissions_note:
            lines.append(self.permissions_note)
        lines.append(f"Nothing was changed in FOLIO. The preview (run {self.run}) is in {self.folder}")
        if c.get("change"):
            lines.append(f"To apply it: folio-exchange write apply {self.job.name}")
        return lines


def stamp(now: datetime) -> str:
    return now.astimezone().strftime("%Y%m%d-%H%M%S")


def run_folder(site: Site, job: Job, now: datetime) -> Path:
    base = site.write_runs_dir / job.name
    folder = base / stamp(now)
    n = 2
    while folder.exists():
        folder = base / f"{stamp(now)}-{n}"
        n += 1
    return folder


FIRST_REFUSAL = "so a missing one will stop the run at its first refusal."


def check_permissions(client, job: Job, *, strict: bool = True) -> str | None:
    """Stop before reading records when FOLIO's list of the write account's permissions lacks one the job needs.
    A sentence for the summary when the list doesn't settle it, else None (see ``require_permissions``)."""
    return require_permissions(client, registry.permissions_for(job), strict=strict)


def require_permissions(client, needed: list[str], *, strict: bool = True) -> str | None:
    """AccountProblem when FOLIO lists what the write account may do and something needed isn't on the list.
    FOLIO's list isn't the last word (FOLIO itself refuses what the account may not do), so with ``strict`` false
    (``writes.check_permissions: false``) a miss is only said. Returns that sentence, or the one for a FOLIO that
    wouldn't say; None when everything needed is listed."""
    have = account.granted(client)
    if have is None:
        return f"FOLIO didn't say which permissions the write account has, {FIRST_REFUSAL}"
    lacking = account.missing(needed, have)
    if not lacking:
        return None
    if strict:
        listed = "\n".join(f"  - {p} (capability {registry.capability(p)})" for p in lacking)
        raise account.AccountProblem(
            f"The write account {client.username} lacks what this needs, by FOLIO's own list. Ask the FOLIO "
            f"administrator to add these to its role:\n{listed}\nIf the account does hold them, FOLIO's list is "
            "incomplete: set writes.check_permissions: false in site.yaml and run this again. FOLIO still refuses "
            "what the account may not do, and the run stops at the first refusal.")
    return (f"FOLIO doesn't list {', '.join(lacking)} for the write account, and writes.check_permissions is "
            f"false, {FIRST_REFUSAL}")


def find_records(client, job: Job, values: Values, refs: Refs | None = None) -> list[Found]:
    """Each row's record, read by ID (one GET each, with its _version). By HRID or barcode, the IDs are found first
    with batched queries; no match and more than one match are reported, never guessed."""
    t = job.type
    ids: dict[str, list[str]] = {}
    if job.match_key != "id":
        keys = [r.key for r in values.rows]
        for i in range(0, len(keys), BATCH):
            chunk = keys[i:i + BATCH]
            for rec in client.iter_where_in(t.collection_path, t.collection_key, job.match_key, chunk, batch=BATCH):
                k = rec.get(job.match_key)
                if isinstance(k, str) and k in chunk:
                    ids.setdefault(k, [])
                    if rec["id"] not in ids[k]:
                        ids[k].append(rec["id"])
    out = []
    for row in values.rows:
        if job.match_key == "id":
            rid = row.key
            if not registry.UUID.match(rid):
                out.append(Found(row, "bad_id", why=f"{rid!r} isn't a FOLIO record ID"))
                continue
        else:
            found = ids.get(row.key, [])
            if not found:
                out.append(Found(row, "no_match", why=f"no {t.label} has {job.match_key} {row.key!r}"))
                continue
            if len(found) > 1:
                out.append(Found(row, "many", why=f"{len(found)} {t.label}s have {job.match_key} {row.key!r}"))
                continue
            rid = found[0]
        try:
            rec = client.get(t.path(rid))
        except FolioError as exc:
            if exc.status == 404:
                out.append(Found(row, "not_found", why=f"no {t.label} has ID {rid}"))
                continue
            raise
        if job.uses_marc():
            from . import marc

            rec = marc.view_for(client, rec, ops.is_marc(job, rec, refs))
        out.append(Found(row, "", rec))
    return out


def plan_entry(job: Job, found: Found, refs: Refs) -> dict:
    row = found.row
    entry = {"line": row.line, "key": row.key, "id": None, "hrid": None, "outcome": found.outcome,
             "version": None, "digest": None, "why": found.why, "steps": [], "before": None, "after": None}
    if found.record is None:
        return entry
    rec = found.record
    p = ops.plan_record(job, rec, row.cells, refs)
    entry.update(id=rec.get("id"), hrid=rec.get("hrid"), outcome=p.outcome, version=rec.get("_version"),
                 digest=ops.digest(p.before), why=p.why, before=p.before, after=p.after,
                 steps=[{"op": s.op.index, "kind": s.op.kind, "label": s.op.label, "outcome": s.outcome,
                         "field": s.field, "before": s.before, "after": s.after, "detail": s.detail, "why": s.why}
                        for s in p.steps])
    return entry


def run_preview(site: Site, job: Job, client, *, now: datetime | None = None) -> Preview:
    """Read, work out, write down. JobError or AccountProblem before any record is read; FolioError if FOLIO
    fails partway (nothing is written then)."""
    now = now or datetime.now(timezone.utc)
    values = read_values(job)
    client.login()
    unknown = check_permissions(client, job, strict=bool(site.writes.get("check_permissions", True)))
    refs = refdata.load(client, job.refdata_kinds())
    refdata.check(job, values, refs)
    found = find_records(client, job, values, refs)
    records = [plan_entry(job, f, refs) for f in found]
    counts: dict[str, int] = {}
    for r in records:
        counts[r["outcome"]] = counts.get(r["outcome"], 0) + 1
    folder = run_folder(site, job, now)
    pv = Preview(job, folder, now.isoformat(timespec="seconds"), records, counts, values, unknown,
                 notice=account.notice(site))
    pv.plan = {
        "format": PLAN_FORMAT, "job": job.name, "title": job.title, "record_type": job.record_type,
        "match": {"key": job.match_key, "column": job.match_column}, "created": pv.created,
        "job_file": str(job.path), "job_digest": job.digest,
        "values_file": str(job.input_file), "values_digest": values.digest,
        "folio": {"base_url": site.folio["base_url"], "tenant": site.folio["tenant"]},
        "write_account": account.account(site), "touched": ops.touched_fields(job),
        "counts": counts, "records": records,
    }
    with WriteLog(site.writes_path) as wl:
        run = wl.start(job.name, "preview", account=account.account(site), folio=site.folio["base_url"],
                       tenant=site.folio["tenant"], job_digest=job.digest, values_digest=values.digest,
                       folder=str(folder))
        for r in records:
            wl.add(run, job.record_type, r["id"], LOGGED[r["outcome"]], line=r["line"], key=r["key"],
                   operations=r["steps"] or None, before=r["before"], after=r["after"], version_before=r["version"],
                   message=r["why"] or None, commit=False)
        wl.finish(run, "finished", counts)
    pv.plan["run"] = pv.run = run
    write_files(pv)
    site_audit(site.history_path, "write preview", {"job": job.name, "run": run, "folder": folder.name,
                                                    "counts": counts, "account": account.account(site)})
    return pv


def write_files(pv: Preview) -> None:
    pv.folder.mkdir(parents=True, exist_ok=True)
    (pv.folder / "plan.json").write_text(json.dumps(pv.plan, indent=1, ensure_ascii=False), encoding="utf-8")
    with (pv.folder / "preview.csv").open("w", encoding="utf-8-sig", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["line", pv.job.match_column, "record_id", "hrid", "outcome", "what changes", "before", "after",
                    "why"])
        for r in pv.records:
            changing = [s for s in r["steps"] if s["outcome"] == "change"]
            w.writerow([r["line"], r["key"], r["id"] or "", r["hrid"] or "", OUTCOMES[r["outcome"]],
                        " | ".join(s["label"] for s in changing),
                        " | ".join(s["before"] for s in changing), " | ".join(s["after"] for s in changing),
                        r["why"] or ("" if r["outcome"] == "change" else
                                     "; ".join(s["why"] for s in r["steps"] if s["why"]))])
    (pv.folder / "summary.txt").write_text("\n".join(pv.summary_lines()) + "\n", encoding="utf-8")


def keyed(pv_records: list[dict], job: Job) -> dict[str, dict]:
    return {norm_key(job, r["key"]): r for r in pv_records}
