"""Reference data a job names (note types, statistical codes, loan types and the like), looked up by name.

Every name the job file and its values file use is looked up when the preview starts. A name that isn't in FOLIO, or
that matches two records, stops the preview and says which. The module never creates reference data: staff do that
in FOLIO Settings.
"""
from __future__ import annotations

from ..client import FolioClient
from . import registry
from .inputs import Values
from .job import Job, JobError, refdata_kind


def _key(name: str) -> str:
    return " ".join(str(name).split()).casefold()


class Refs:
    def __init__(self, tables: dict[str, list[dict]]) -> None:
        self.tables = tables

    def matches(self, kind: str, name: str) -> list[dict]:
        r = registry.REFDATA[kind]
        want = _key(name)
        found = [rec for rec in self.tables.get(kind, []) if _key(rec.get(r.name_field) or "") == want]
        if not found and r.name_field != "name":    # a statistical code by its name, when no code matches
            found = [rec for rec in self.tables.get(kind, []) if _key(rec.get("name") or "") == want]
        return found

    def id_for(self, kind: str, name: str) -> str:
        found = self.matches(kind, name)
        what = WHAT[kind]
        if not found:
            raise JobError(f"There's no {what} named {name!r} in FOLIO. Add it in FOLIO Settings, or correct the "
                           "name.")
        if len(found) > 1:
            raise JobError(f"Two or more {what}s are named {name!r} in FOLIO; the job can't tell which is meant.")
        return found[0]["id"]

    def name_for(self, kind: str, record_id: str | None) -> str:
        if not record_id:
            return ""
        r = registry.REFDATA[kind]
        for rec in self.tables.get(kind, []):
            if rec.get("id") == record_id:
                return str(rec.get(r.name_field) or rec.get("name") or record_id)
        return str(record_id)

    def marc_holdings_source(self) -> str:
        """The ID of the "MARC" holdings source: by name, else the ID FOLIO ships it with."""
        found = [s for s in self.tables.get("holdings_sources", []) if _key(s.get("name") or "") == "marc"]
        return found[0]["id"] if len(found) == 1 else registry.MARC_HOLDINGS_SOURCE


WHAT = {
    "item_note_types": "item note type", "holdings_note_types": "holdings note type",
    "instance_note_types": "instance note type", "statistical_codes": "statistical code",
    "loan_types": "loan type", "instance_statuses": "instance status", "holdings_sources": "holdings source",
}


def load(client: FolioClient, kinds: list[str]) -> Refs:
    tables = {}
    for kind in kinds:
        r = registry.REFDATA[kind]
        tables[kind] = client.get_all(r.path, r.key)
    return Refs(tables)


def names_used(job: Job, values: Values) -> dict[str, set[str]]:
    """Every reference-data name the job and its values file use, by kind."""
    out: dict[str, set[str]] = {}
    for op in job.operations:
        kind = refdata_kind(job, op)
        if not kind:
            continue
        names = out.setdefault(kind, set())
        if op.kind in ("add_note", "replace_note", "remove_note"):
            names.add(str(op.settings["type"]).strip())
            continue
        if op.column is None:
            text = op.text({})
            if text:
                names.add(text)
        else:
            names |= {t for row in values.rows if (t := op.text(row.cells))}
    return out


def check(job: Job, values: Values, refs: Refs) -> None:
    """JobError naming every name that isn't in FOLIO or matches twice; nothing when all are found."""
    problems = []
    for kind, names in names_used(job, values).items():
        for name in sorted(names, key=str.casefold):
            try:
                refs.id_for(kind, name)
            except JobError as exc:
                problems.append(str(exc))
    if problems:
        raise JobError("The preview stopped before reading any record:\n" +
                       "\n".join(f"  - {p}" for p in problems))
