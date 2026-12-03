"""Write jobs: ``write-jobs/<job>.yaml`` in the site folder, loaded and checked before anything is read from FOLIO.

A job names one record type, how each row of its values file finds a record, and the operations to apply. Every
operation is written so that running it twice changes nothing the second time, and an empty cell means "nothing for
this record", never "clear the value".
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .. import dates
from ..config import Site, read_yaml, reject_secrets, unknown_keys
from ..errors import ConfigError
from . import registry

JOB_KEYS = {"job", "title", "record_type", "match", "input", "operations", "limits"}
MATCH_KEYS = {"key", "column"}
INPUT_KEYS = {"file"}
LIMIT_DEFAULTS = {"max_records": 10000, "max_errors": 10}
MAX_RECORDS_CEILING = 100000
NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")
# FOLIO refuses a note longer than this.
MAX_NOTE = 32000

# Each operation's own settings: (required, optional). ``from`` and ``value`` are the operation's text: one of them,
# where the operation takes text at all.
OPERATIONS: dict[str, tuple[set[str], set[str]]] = {
    "add_note": ({"type"}, {"from", "value", "staff_only", "check", "date_format"}),
    "replace_note": ({"type"}, {"from", "value", "staff_only", "check", "date_format"}),
    "remove_note": ({"type"}, {"from", "value"}),
    "set_field": ({"field"}, {"from", "value"}),
    "add_statistical_code": (set(), {"from", "value"}),
    "marc_field": ({"tag", "action"}, {"from", "value", "indicators", "subfield"}),
}
NEEDS_TEXT = {"add_note", "replace_note", "set_field", "add_statistical_code"}
CHECKS = {"date"}


class JobError(ConfigError):
    """A job file, or its values file, that can't be previewed. Nothing has been read from FOLIO."""


@dataclass(frozen=True)
class Operation:
    kind: str
    settings: dict[str, Any]
    index: int                      # 1-based, in the job's list

    @property
    def column(self) -> str | None:
        v = self.settings.get("from")
        return str(v) if v is not None else None

    @property
    def value(self) -> Any:
        return self.settings.get("value")

    def text(self, row: dict[str, str]) -> str | None:
        """This operation's text for one row: the column's cell, or the job's fixed value; None for nothing."""
        if self.column is not None:
            cell = (row.get(self.column) or "").strip()
            return cell or None
        v = self.value
        if v is None:
            return None
        if isinstance(v, bool):
            return "true" if v else "false"
        return str(v).strip() or None

    @property
    def label(self) -> str:
        s = self.settings
        what = s.get("type") or s.get("field") or s.get("tag") or ""
        return f"{self.kind} {what}".strip()


@dataclass
class Job:
    name: str
    title: str
    record_type: str
    match_key: str
    match_column: str
    input_file: Path
    operations: list[Operation]
    limits: dict[str, int]
    path: Path
    digest: str                     # SHA-256 of the job file's bytes
    raw: dict = field(default_factory=dict, repr=False)

    @property
    def type(self) -> registry.RecordType:
        return registry.record_type(self.record_type)

    def columns(self) -> list[str]:
        """The values file's columns the job reads: the key first, then each operation's, in order."""
        cols = [self.match_column]
        for op in self.operations:
            if op.column is not None and op.column not in cols:
                cols.append(op.column)
        return cols

    def refdata_kinds(self) -> list[str]:
        kinds: list[str] = []
        for op in self.operations:
            kind = _refdata_kind(self.type, op)
            if kind and kind not in kinds:
                kinds.append(kind)
        if self.record_type == "holdings" and "holdings_sources" not in kinds:
            kinds.append("holdings_sources")
        return kinds

    def uses_marc(self) -> bool:
        return any(op.kind == "marc_field" for op in self.operations)


def _refdata_kind(t: registry.RecordType, op: Operation) -> str | None:
    if op.kind in ("add_note", "replace_note", "remove_note"):
        return t.note_types
    if op.kind == "add_statistical_code":
        return "statistical_codes"
    if op.kind == "set_field":
        s = t.settable.get(str(op.settings.get("field")))
        return s.refdata if s else None
    return None


def refdata_kind(job: Job, op: Operation) -> str | None:
    return _refdata_kind(job.type, op)


def job_path(site: Site, name: str) -> Path:
    if not NAME.match(name or ""):
        raise JobError(f"{name!r} isn't a job name: use lowercase letters, digits, - and _ (the file "
                       f"write-jobs/<name>.yaml).")
    return site.write_jobs_dir / f"{name}.yaml"


def list_jobs(site: Site) -> list[str]:
    folder = site.write_jobs_dir
    return sorted(p.stem for p in folder.glob("*.yaml")) if folder.is_dir() else []


def load_job(site: Site, name: str) -> Job:
    """Read and check ``write-jobs/<name>.yaml``. JobError says every problem found, one per line."""
    path = job_path(site, name)
    if not path.is_file():
        have = list_jobs(site)
        hint = f" Jobs in {site.write_jobs_dir}: {', '.join(have)}." if have else (
            f" Write jobs go in {site.write_jobs_dir}.")
        raise JobError(f"No write job named {name!r}.{hint}")
    raw_bytes = path.read_bytes()
    where = f"write-jobs/{path.name}"
    try:
        data = read_yaml(path, where)
        reject_secrets(data, where)
    except JobError:
        raise
    except ConfigError as exc:
        raise JobError(str(exc)) from None
    problems = validate(data, name)
    if problems:
        raise JobError(f"{where} can't be used:\n" + "\n".join(f"  - {p}" for p in problems))
    t = registry.record_type(data["record_type"])
    limits = {**LIMIT_DEFAULTS, **(data.get("limits") or {})}
    file = Path(str(data["input"]["file"]))
    if not file.is_absolute():
        file = site.write_jobs_dir / file
    ops = [Operation(k, dict(v or {}), i) for i, (k, v) in
           enumerate(((next(iter(o)), next(iter(o.values()))) for o in data["operations"]), start=1)]
    for op in ops:
        if op.kind in ("add_note", "replace_note") and "staff_only" not in op.settings:
            op.settings["staff_only"] = True
    return Job(name=name, title=str(data.get("title") or name), record_type=t.name,
               match_key=data["match"]["key"], match_column=str(data["match"]["column"]), input_file=file,
               operations=ops, limits=limits, path=path, digest=hashlib.sha256(raw_bytes).hexdigest(), raw=data)


def validate(data: dict, name: str | None = None) -> list[str]:
    """Every problem with a job's settings, as sentences naming the setting; [] when it can be used."""
    out = unknown_keys(data, JOB_KEYS, "job")
    out = [p.replace("job.", "", 1) for p in out]
    job = data.get("job")
    if not isinstance(job, str) or not NAME.match(job):
        out.append("job: must be the job's name (lowercase letters, digits, - and _)")
    elif name is not None and job != name:
        out.append(f"job: is {job!r}, but the file is {name}.yaml; they must match")
    if "title" in data and not isinstance(data["title"], str):
        out.append("title: must be text")
    rt = data.get("record_type")
    t = registry.RECORD_TYPES.get(rt) if isinstance(rt, str) else None
    if t is None:
        out.append(f"record_type: must be one of {', '.join(registry.RECORD_TYPES)}")
    match = data.get("match")
    if not isinstance(match, dict):
        out.append("match: must say key and column, e.g. {key: id, column: item_id}")
    else:
        out += unknown_keys(match, MATCH_KEYS, "match")
        keys = t.match_keys if t else ("id", "hrid", "barcode")
        if match.get("key") not in keys:
            what = f"a {t.label}" if t else "a record"
            out.append(f"match.key: must be one of {', '.join(keys)} for {what}")
        if not _text(match.get("column")):
            out.append("match.column: must name a column of the values file")
    inp = data.get("input")
    if not isinstance(inp, dict) or not _text(inp.get("file")):
        out.append("input.file: must name the values file (CSV, relative to write-jobs/)")
    else:
        out += unknown_keys(inp, INPUT_KEYS, "input")
        if not str(inp["file"]).lower().endswith(".csv"):
            out.append("input.file: must be a .csv file")
    limits = data.get("limits") or {}
    if not isinstance(limits, dict):
        out.append("limits: must be a mapping (max_records, max_errors)")
    else:
        out += unknown_keys(limits, LIMIT_DEFAULTS, "limits")
        mr = limits.get("max_records", 1)
        if isinstance(mr, bool) or not isinstance(mr, int) or not 1 <= mr <= MAX_RECORDS_CEILING:
            out.append(f"limits.max_records: must be a whole number from 1 to {MAX_RECORDS_CEILING}")
        me = limits.get("max_errors", 1)
        if isinstance(me, bool) or not isinstance(me, int) or me < 1:
            out.append("limits.max_errors: must be a whole number, 1 or more")
    ops = data.get("operations")
    if not isinstance(ops, list) or not ops:
        out.append("operations: must list at least one operation")
        return out
    for i, op in enumerate(ops, start=1):
        out += _check_op(op, i, t)
    kinds = {next(iter(o)) for o in ops if isinstance(o, dict) and len(o) == 1}
    if "marc_field" in kinds and len(kinds) > 1:
        out.append("operations: a job with marc_field changes MARC fields only (through quickMARC); put the other "
                   "operations in a job of their own")
    return out


def _text(v: Any) -> bool:
    return isinstance(v, str) and bool(v.strip())


def _check_op(op: Any, i: int, t: registry.RecordType | None) -> list[str]:
    where = f"operations[{i}]"
    if not isinstance(op, dict) or len(op) != 1:
        return [f"{where}: must be one operation, e.g. add_note: {{type: ..., from: ...}}"]
    kind, s = next(iter(op.items()))
    if kind not in OPERATIONS:
        return [f"{where}: {kind!r} isn't an operation ({', '.join(OPERATIONS)})"]
    where = f"{where}.{kind}"
    if s is None:
        s = {}
    if not isinstance(s, dict):
        return [f"{where}: must be a mapping of its settings"]
    required, optional = OPERATIONS[kind]
    out = [f"{where}.{k}: unknown setting" for k in s if k not in required | optional]
    out += [f"{where}.{k}: is missing" for k in sorted(required) if k not in s]
    has_from, has_value = "from" in s, "value" in s
    if has_from and has_value:
        out.append(f"{where}: give from (a column) or value (the same on every record), not both")
    if kind in NEEDS_TEXT and not (has_from or has_value):
        out.append(f"{where}: needs from (a column of the values file) or value")
    if has_from and not _text(s["from"]):
        out.append(f"{where}.from: must name a column")
    if has_value and (s["value"] is None or isinstance(s["value"], (dict, list))
                      or (isinstance(s["value"], str) and not s["value"].strip())):
        out.append(f"{where}.value: must be text")
    if "type" in s and not _text(s["type"]):
        out.append(f"{where}.type: must be a note type's name")
    if "staff_only" in s and not isinstance(s["staff_only"], bool):
        out.append(f"{where}.staff_only: must be true or false")
    if "check" in s and s["check"] not in CHECKS:
        out.append(f"{where}.check: must be date")
    if "date_format" in s:
        problem = dates.legacy_format_problem(s["date_format"])
        if problem:
            out.append(f"{where}.date_format: {problem}")
        elif s.get("check") != "date":
            out.append(f"{where}.date_format: only goes with check: date")
    if has_value and s.get("check") == "date" and isinstance(s["value"], str) and not dates.legacy(
            s["value"], None, s.get("date_format")):
        out.append(f"{where}.value: {s['value']!r} isn't a date")
    if kind in ("add_note", "replace_note") and has_value and len(str(s["value"])) > MAX_NOTE:
        out.append(f"{where}.value: FOLIO takes notes of at most {MAX_NOTE:,} characters")
    if kind == "set_field" and t is not None and "field" in s:
        f = s["field"]
        if f not in t.settable:
            out.append(f"{where}.field: {f!r} isn't a field a job may set on a {t.label} "
                       f"({', '.join(t.settable)})")
        elif t.settable[f].kind == "bool" and has_value and not isinstance(s["value"], bool):
            out.append(f"{where}.value: {f} takes true or false")
    if kind == "marc_field":
        from . import marc

        out += marc.check_settings(s, where, t)
    return out
