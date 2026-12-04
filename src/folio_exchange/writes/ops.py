"""What a job's operations do to one record, worked out without sending anything.

``plan_record`` takes a record as FOLIO gave it and one row of the values file, and returns the record as it would
be saved, with each operation's step. A record is all or nothing: when one operation refuses, none is applied, so
the record can be put right in the file and previewed again.

Operations are idempotent: a note that is already there, a code already on the record, a field already holding the
value, each changes nothing. Only the touched fields are compared and logged, never the whole record.
"""
from __future__ import annotations

import copy
import dataclasses
import hashlib
import json
from dataclasses import dataclass
from typing import Any

from .. import dates
from .job import MAX_NOTE, Job, Operation, refdata_kind
from .refdata import Refs

CHANGE, DONE, NOTHING, REFUSED = "change", "done", "nothing", "refused"


@dataclass
class Step:
    op: Operation
    outcome: str                    # change | done (already so) | nothing (empty cell) | refused
    field: str = ""
    before: str = ""                # for people: what the record has
    after: str = ""                 # for people: what it will have
    detail: dict = dataclasses.field(default_factory=dict)      # for the log and undo: notes added and removed, old and new
    why: str = ""


@dataclass
class RecordPlan:
    outcome: str                    # change | done | refused
    steps: list[Step]
    record: dict                    # the record as it would be saved
    before: dict                    # the touched fields as read
    after: dict                     # the touched fields as they would be saved
    why: str = ""

    def summary(self) -> str:
        return "; ".join(f"{s.op.label}: {s.why or s.outcome}" for s in self.steps if s.outcome != NOTHING)


def touched_fields(job: Job) -> list[str]:
    out: list[str] = []
    for op in job.operations:
        f = {"add_note": "notes", "replace_note": "notes", "remove_note": "notes",
             "add_statistical_code": "statisticalCodeIds"}.get(op.kind) or str(op.settings.get("field"))
        if op.kind == "marc_field":
            from .marc import tag_of

            f = f"marc:{tag_of(op.settings['tag'])}"
        if f not in out:
            out.append(f)
    return out


def touched(record: dict, fields: list[str]) -> dict:
    """The touched fields' values; ``marc:590`` is the MARC record's 590 fields, in order."""
    out = {}
    for f in fields:
        if f.startswith("marc:"):
            out[f] = [copy.deepcopy(x) for x in record.get("fields") or [] if x.get("tag") == f[5:]]
        else:
            out[f] = copy.deepcopy(record.get(f))
    return out


def same(a: dict | None, b: dict | None) -> bool:
    """Whether two sets of touched fields hold the same. MARC fields compare on tag, indicators and content: what
    quickMARC gives back has keys of its own (``isProtected``) that a field the module made doesn't."""
    a, b = a or {}, b or {}
    if set(a) != set(b):
        return False
    for f in a:
        if f.startswith("marc:"):
            from .marc import same_field

            x, y = a[f] or [], b[f] or []
            if len(x) != len(y) or not all(same_field(m, n) for m, n in zip(x, y, strict=True)):
                return False
        elif a[f] != b[f]:
            return False
    return True


def digest(values: dict) -> str:
    """SHA-256 of the touched fields, as apply compares them with what the preview saw."""
    return hashlib.sha256(json.dumps(values, sort_keys=True, ensure_ascii=False,
                                     separators=(",", ":")).encode("utf-8")).hexdigest()


def is_marc(job: Job, record: dict, refs: Refs) -> bool:
    """Whether FOLIO takes this record's content from a MARC record (its source is MARC)."""
    if job.record_type == "instance":
        return "MARC" in str(record.get("source") or "").upper()
    if job.record_type == "holdings":
        return bool(record.get("sourceId")) and record.get("sourceId") == refs.marc_holdings_source()
    return False


def plan_record(job: Job, record: dict, cells: dict[str, str], refs: Refs) -> RecordPlan:
    fields = touched_fields(job)
    rec = copy.deepcopy(record)
    before = touched(record, fields)
    marc = record["_marc"] if "_marc" in record else is_marc(job, record, refs)
    steps = []
    for op in job.operations:
        try:
            steps.append(_apply(job, op, rec, cells, refs, marc))
        except _Refused as exc:
            steps.append(Step(op, REFUSED, why=str(exc)))
    refused = [s for s in steps if s.outcome == REFUSED]
    if refused:
        return RecordPlan(REFUSED, steps, copy.deepcopy(record), before, before,
                          why="; ".join(s.why for s in refused))
    after = touched(rec, fields)
    outcome = CHANGE if after != before else DONE
    return RecordPlan(outcome, steps, rec, before, after)


class _Refused(Exception):
    pass


def _apply(job: Job, op: Operation, rec: dict, cells: dict[str, str], refs: Refs, marc: bool) -> Step:
    t = job.type
    text = op.text(cells)
    removes = op.kind == "remove_note" or (op.kind == "marc_field" and op.settings.get("action") == "remove")
    takes_text = not removes or op.column is not None or op.value is not None
    if text is None and takes_text:     # an empty cell: nothing for this record, never "clear" or "remove all"
        return Step(op, NOTHING, why="nothing in the file for this record")
    if op.kind in ("add_note", "replace_note", "remove_note"):
        if marc and not t.notes_folio_controlled:
            raise _Refused(f"its source is MARC, so its notes change in quickMARC (the {t.label}'s MARC record)")
        type_id = refs.id_for(t.note_types, op.settings["type"])
        return _note(op, rec, t.note_type_field, type_id, text)
    if op.kind == "marc_field":
        from . import marc as marc_ops

        if not marc:
            raise _Refused("its source isn't MARC, so it has no MARC record to change; set its FOLIO fields with "
                           "the other operations")
        if rec.get("_no_view"):
            raise _Refused("quickMARC has no MARC record for it (it may be missing from SRS)")
        outcome, before, after, detail, why = marc_ops.change(op.settings, rec, text)
        return Step(op, outcome, f"marc:{marc_ops.tag_of(op.settings['tag'])}", before, after, detail, why)
    if op.kind == "add_statistical_code":
        code_id = refs.id_for("statistical_codes", text or "")
        codes = list(rec.get("statisticalCodeIds") or [])
        shown = ", ".join(refs.name_for("statistical_codes", c) for c in codes)
        if code_id in codes:
            return Step(op, DONE, "statisticalCodeIds", shown, shown, why="already on the record")
        rec["statisticalCodeIds"] = codes + [code_id]
        return Step(op, CHANGE, "statisticalCodeIds", shown,
                    ", ".join(refs.name_for("statistical_codes", c) for c in rec["statisticalCodeIds"]),
                    {"added": code_id})
    if op.kind == "set_field":
        name = op.settings["field"]
        s = t.settable[name]
        if marc and not s.folio_controlled:
            raise _Refused(f"its source is MARC, so {name} comes from the MARC record")
        if s.kind == "bool":
            low = (text or "").lower()
            if low not in ("true", "false"):
                raise _Refused(f"{name} takes true or false, not {text!r}")
            new: Any = low == "true"
        elif s.kind == "ref":
            new = refs.id_for(refdata_kind(job, op) or "", text or "")
        else:
            new = text
        old = rec.get(name)
        shown_old = _shown(refs, s.refdata, old)
        if old == new:
            return Step(op, DONE, name, shown_old, shown_old, why="already set")
        had = name in rec                    # undo takes away a field the record didn't have
        rec[name] = new
        return Step(op, CHANGE, name, shown_old, _shown(refs, s.refdata, new),
                    {"field": name, "old": copy.deepcopy(old), "new": new, "had": had})
    raise _Refused(f"{op.kind} can't be applied to a {t.label}")


def _shown(refs: Refs, kind: str | None, value: Any) -> str:
    if value is None:
        return ""
    if kind:
        return refs.name_for(kind, value)
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _note_text(n: dict) -> str:
    return str(n.get("note") or "").strip()


def _show_notes(notes: list[dict]) -> str:
    return " | ".join(_note_text(n) + (" (staff only)" if n.get("staffOnly") else "") for n in notes)


def _note(op: Operation, rec: dict, type_field: str, type_id: str, text: str | None) -> Step:
    notes = list(rec.get("notes") or [])
    of_type = [n for n in notes if n.get(type_field) == type_id]
    if op.kind == "remove_note":
        gone = [n for n in of_type if text is None or _note_text(n) == text]
        if not gone:
            return Step(op, DONE, "notes", _show_notes(of_type), _show_notes(of_type), why="no such note")
        rec["notes"] = [n for n in notes if not any(n is g for g in gone)]
        left = [n for n in of_type if not any(n is g for g in gone)]
        return Step(op, CHANGE, "notes", _show_notes(of_type), _show_notes(left),
                    {"removed": copy.deepcopy(gone), "at": _places(notes, gone)})
    assert text is not None
    if op.settings.get("check") == "date" and not dates.legacy(text, None, op.settings.get("date_format")):
        raise _Refused(f"{text!r} isn't a date")
    if len(text) > MAX_NOTE:
        raise _Refused(f"the note is longer than FOLIO takes ({MAX_NOTE:,} characters)")
    staff = bool(op.settings.get("staff_only", True))
    note = {type_field: type_id, "note": text, "staffOnly": staff}
    same = [n for n in of_type if _note_text(n) == text and bool(n.get("staffOnly")) == staff]
    if op.kind == "add_note":
        if same:
            return Step(op, DONE, "notes", _show_notes(of_type), _show_notes(of_type), why="already there")
        rec["notes"] = notes + [note]
        return Step(op, CHANGE, "notes", _show_notes(of_type), _show_notes(of_type + [note]), {"added": note})
    # replace_note: the record's notes of this type become exactly this one.
    if len(of_type) == 1 and same:
        return Step(op, DONE, "notes", _show_notes(of_type), _show_notes(of_type), why="already so")
    rec["notes"] = [n for n in notes if n.get(type_field) != type_id] + [note]
    return Step(op, CHANGE, "notes", _show_notes(of_type), _show_notes([note]),
                {"added": note, "removed": copy.deepcopy(of_type), "at": _places(notes, of_type)})


def _places(items: list[dict], gone: list[dict]) -> list[int]:
    """Where each of ``gone`` was in ``items``, so undo can put it back there (the note order is compared)."""
    return [i for i, n in enumerate(items) if any(n is g for g in gone)]
