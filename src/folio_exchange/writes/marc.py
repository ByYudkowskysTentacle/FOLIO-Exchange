"""``marc_field``: one MARC field on an instance or holdings record whose source is MARC, through quickMARC.

quickMARC (mod-quick-marc) is the only way the module changes MARC content; it never touches SRS or a MARC-sourced
record's FOLIO fields directly. The record is read with ``GET /records-editor/records?externalId=<id>`` and saved
whole with ``PUT /records-editor/records/<parsedRecordId>``, sending back what was read with the one field changed.
Both version checks are sent: ``sourceVersion`` (the SRS generation, checked from Trillium) and
``relatedRecordVersion`` (the instance's or holdings record's ``_version``, checked before Trillium). A stale one is
a 409, as for any record. The answer is a 202 with no body: from Trillium the record is saved by then, before it the
save is only accepted, so the engine reads the record back to see the change (``engine.write_one``'s ``confirm``).

Fields are limited to local notes and local fields (5XX and 900-998): never the control fields, 999 (FOLIO's own
IDs), or fields FOLIO requires or links to authorities. A data field's content is quickMARC's string form,
``"$a text"``, a literal ``$`` written as ``{dollar}``, and a blank indicator as a backslash.
"""
from __future__ import annotations

import copy
import re
from typing import Any

from . import registry

ACTIONS = ("add", "replace", "remove")
BLANK = "\\"
SETTINGS = {"tag", "action", "from", "value", "indicators", "subfield"}
SUBFIELD = re.compile(r"^[a-z0-9]$")
# The edit body's keys (quickMarcEdit), from mod-quick-marc's schema: nothing else the view holds is sent back.
EDIT_KEYS = ("parsedRecordId", "parsedRecordDtoId", "externalId", "externalHrid", "marcFormat", "leader", "fields",
             "suppressDiscovery", "sourceVersion", "relatedRecordVersion")


def tag_of(value: Any) -> str:
    if isinstance(value, int) and not isinstance(value, bool):
        return f"{value:03d}"
    return str(value or "").strip()


def tag_allowed(tag: str) -> bool:
    return bool(re.fullmatch(r"\d{3}", tag)) and ("500" <= tag <= "599" or "900" <= tag <= "998")


def indicators(value: Any) -> list[str]:
    inds = list(value) if isinstance(value, (list, tuple)) else [" ", " "]
    return [BLANK if str(i) in (" ", "", BLANK, "#") else str(i) for i in inds]


def check_settings(s: dict, where: str, t: registry.RecordType | None) -> list[str]:
    """The problems with one marc_field operation's settings."""
    out = []
    if t is not None and t.name not in ("instance", "holdings"):
        out.append(f"{where}: MARC fields are on instances and holdings records, not on a {t.label}")
    tag = tag_of(s.get("tag"))
    if not tag_allowed(tag):
        out.append(f"{where}.tag: {s.get('tag')!r} isn't a tag a job may change: local notes and fields only "
                   "(500 to 599, 900 to 998)")
    action = s.get("action")
    if action not in ACTIONS:
        out.append(f"{where}.action: must be add, replace or remove")
    elif action != "remove" and "from" not in s and "value" not in s:
        out.append(f"{where}: needs from (a column of the values file) or value")
    inds = s.get("indicators")
    if inds is not None and (not isinstance(inds, list) or len(inds) != 2 or
                             any(not isinstance(i, str) or len(i) != 1 for i in inds)):
        out.append(f"{where}.indicators: must be two characters, e.g. [' ', '0'] (a space or \\ for blank)")
    sub = s.get("subfield", "a")
    if not isinstance(sub, str) or not SUBFIELD.match(sub):
        out.append(f"{where}.subfield: must be one letter or digit, e.g. a")
    return out


def norm(text: str) -> str:
    return " ".join(str(text or "").split())


def content_for(subfield: str, text: str) -> str:
    return f"${subfield} " + norm(text).replace("$", "{dollar}")


def field_for(settings: dict, text: str) -> dict:
    return {"tag": tag_of(settings["tag"]), "indicators": indicators(settings.get("indicators")),
            "content": content_for(settings.get("subfield", "a"), text)}


def same_field(a: dict, b: dict) -> bool:
    return (a.get("tag") == b.get("tag") and indicators(a.get("indicators")) == indicators(b.get("indicators"))
            and norm(a.get("content")) == norm(b.get("content")))


def insert_field(fields: list[dict], field: dict) -> list[dict]:
    """``fields`` with ``field`` placed before the first field whose tag sorts after its own, or at the end."""
    out = list(fields)
    at = len(out)
    for i, f in enumerate(out):
        if str(f.get("tag") or "") > field["tag"]:
            at = i
            break
    out.insert(at, copy.deepcopy(field))
    return out


def show(fields: list[dict]) -> str:
    return " | ".join(f"{f.get('tag')} {''.join(indicators(f.get('indicators')))} {f.get('content')}"
                      for f in fields)


def change(settings: dict, view: dict, text: str | None) -> tuple[str, str, str, dict, str]:
    """Apply one marc_field operation to ``view`` (in place): (outcome, before, after, detail, why)."""
    tag = tag_of(settings["tag"])
    fields = list(view.get("fields") or [])
    of_tag = [f for f in fields if f.get("tag") == tag]
    action = settings["action"]
    if action == "remove":
        want = None if text is None else content_for(settings.get("subfield", "a"), text)
        gone = [f for f in of_tag if want is None or norm(f.get("content")) == norm(want)]
        if not gone:
            return "done", show(of_tag), show(of_tag), {}, "no such field"
        view["fields"] = [f for f in fields if not any(f is g for g in gone)]
        left = [f for f in of_tag if not any(f is g for g in gone)]
        at = [k for k, f in enumerate(of_tag) if any(f is g for g in gone)]
        return "change", show(of_tag), show(left), {"removed": copy.deepcopy(gone), "at": at}, ""
    assert text is not None
    new = field_for(settings, text)
    if action == "add":
        if any(same_field(f, new) for f in of_tag):
            return "done", show(of_tag), show(of_tag), {}, "already there"
        view["fields"] = insert_field(fields, new)
        return "change", show(of_tag), show(of_tag + [new]), {"added": new}, ""
    if len(of_tag) == 1 and same_field(of_tag[0], new):                     # replace
        return "done", show(of_tag), show(of_tag), {}, "already so"
    kept = [f for f in fields if f.get("tag") != tag]
    view["fields"] = insert_field(kept, new)
    return ("change", show(of_tag), show([new]),
            {"added": new, "removed": copy.deepcopy(of_tag), "at": list(range(len(of_tag)))}, "")


def reverse(view: dict, detail: dict) -> str | None:
    """Undo one change in ``view`` (in place). A note why something couldn't be, or None."""
    fields = list(view.get("fields") or [])
    note = None
    added = detail.get("added")
    popped: int | None = None       # where the added field was
    if added:
        i = next((i for i, f in enumerate(fields) if same_field(f, added)), None)
        if i is None:
            note = f"the {added['tag']} field {added['content']!r} isn't there any more"
        else:
            fields.pop(i)
            popped = i
    there = list(fields)            # each field still there stands for one removed field like it, not for all
    at = detail.get("at") or []
    for j, gone in enumerate(detail.get("removed") or []):
        i = next((i for i, f in enumerate(there) if same_field(f, gone)), None)
        if i is None:
            fields = put_back(fields, gone, at[j] if j < len(at) else None, popped)
        else:
            there.pop(i)
    view["fields"] = fields
    return note


def put_back(fields: list[dict], field: dict, k: int | None, popped: int | None = None) -> list[dict]:
    """``fields`` with a removed ``field`` back as the ``k``-th field of its tag, where it was (the order of a tag's
    fields is compared). With none of its tag left, where the field that replaced it was, or else in tag order.
    Changes logged before ``at`` was kept have no ``k``: those go in tag order."""
    same = [i for i, f in enumerate(fields) if f.get("tag") == field["tag"]]
    if k is None or not same:
        if k is not None and popped is not None:
            out = list(fields)
            out.insert(min(popped, len(out)), copy.deepcopy(field))
            return out
        return insert_field(fields, field)
    out = list(fields)
    out.insert(same[k] if k < len(same) else same[-1] + 1, copy.deepcopy(field))
    return out


# ------------------------------------------------------------------ reading and saving through quickMARC
def view_for(client, rec: dict, is_marc: bool) -> dict:
    """What a marc_field job works on for one record: its quickMARC view, with the instance's or holdings record's
    ID, HRID and ``_version`` (also sent as ``relatedRecordVersion``). A record whose source isn't MARC has no view:
    it gets a stand-in, and the operation refuses it."""
    base = {"id": rec.get("id"), "hrid": rec.get("hrid"), "_version": rec.get("_version"), "_marc": is_marc}
    if not is_marc:
        return {**base, "fields": []}
    from ..client import FolioError

    try:
        view = client.get(registry.QUICKMARC_PATH, {"externalId": rec["id"]})
    except FolioError as exc:
        if exc.status != 404:
            raise
        return {**base, "fields": [], "_no_view": True}
    view.update(base)
    view["relatedRecordVersion"] = str(rec["_version"]) if rec.get("_version") is not None else None
    return view


def read_for(client, t: registry.RecordType, record_id: str, is_marc) -> dict:
    """Read the instance or holdings record, then its quickMARC view (``is_marc(record)`` says whether it has one)."""
    rec = client.get(t.path(record_id))
    return view_for(client, rec, bool(is_marc(rec)))


def edit_body(view: dict) -> dict:
    return {k: copy.deepcopy(view[k]) for k in EDIT_KEYS if view.get(k) is not None}


def put_view(client, view: dict) -> None:
    parsed = view.get("parsedRecordId")
    if not registry.UUID.match(str(parsed or "")):
        from ..client import FolioError

        raise FolioError(f"quickMARC gave no record ID for {view.get('externalId')}; nothing was sent.")
    client.request("PUT", f"{registry.QUICKMARC_PATH}/{parsed}", json=edit_body(view))
