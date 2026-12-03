"""What the write module may write, and nothing else.

Each record type names its endpoints, the FOLIO permission each needs, the reference data a job may look up for it
and the fields a job may set. ``ALLOWED`` is the list of method and path-template pairs built from it, and
``write_guard`` refuses anything not on it before a request is sent.

Settable fields are an allowlist, limited to fields with no business rule behind them. Never settable: an item's
status and barcode, any ID or HRID, anything FOLIO computes (effective location and call number, metadata), and
links between records (``holdingsRecordId``, ``instanceId``).
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from .. import reads
from ..client import FolioError
from ..errors import PatronDataRefused

UUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
# The write account's own record: the one patron path carved out. mod-users-keycloak asks no permission for it
# (none up to Trillium, "*" on master since Sept 2026), and with expandPermissions=true it lists the account's
# permissions as {"permissionName": ...}, Okapi-style names, under permissions.permissions.
SELF_PATH = "/users-keycloak/_self"
# The "MARC" holdings source (mod-inventory's InventoryConfigurationImpl); looked up by name, this ID as a fallback.
MARC_HOLDINGS_SOURCE = "036ee84a-6afd-4c3c-9ad3-4a12ab875f59"


@dataclass(frozen=True)
class RefData:
    kind: str
    path: str
    key: str            # response key that holds the records
    permission: str
    name_field: str = "name"


REFDATA: dict[str, RefData] = {r.kind: r for r in (
    RefData("item_note_types", "/item-note-types", "itemNoteTypes",
            "inventory-storage.item-note-types.collection.get"),
    RefData("holdings_note_types", "/holdings-note-types", "holdingsNoteTypes",
            "inventory-storage.holdings-note-types.collection.get"),
    RefData("instance_note_types", "/instance-note-types", "instanceNoteTypes",
            "inventory-storage.instance-note-types.collection.get"),
    RefData("statistical_codes", "/statistical-codes", "statisticalCodes",
            "inventory-storage.statistical-codes.collection.get", name_field="code"),
    RefData("loan_types", "/loan-types", "loantypes", "inventory-storage.loan-types.collection.get"),
    RefData("instance_statuses", "/instance-statuses", "instanceStatuses",
            "inventory-storage.instance-statuses.collection.get"),
    RefData("holdings_sources", "/holdings-sources", "holdingsRecordsSources",
            "inventory-storage.holdings-sources.collection.get"),
)}


@dataclass(frozen=True)
class Settable:
    """A field a job may set: ``text``, ``bool``, or ``ref`` (a name looked up in ``refdata``, stored as its ID)."""
    name: str           # the field in FOLIO's record
    kind: str = "text"
    refdata: str | None = None
    folio_controlled: bool = True     # still settable when the record's source is MARC


@dataclass(frozen=True)
class RecordType:
    name: str                       # item | holdings | instance
    label: str                      # in messages: "item", "holdings record", "instance"
    read_path: str                  # GET one record: {id}
    write_path: str                 # PUT one record: {id}
    collection_path: str            # GET by query, for matching by HRID or barcode
    collection_key: str
    read_permission: str
    write_permission: str
    collection_permission: str
    match_keys: tuple[str, ...]     # id | hrid | barcode
    note_type_field: str            # in each of the record's notes
    note_types: str                 # the reference data that names its note types
    settable: dict[str, Settable] = field(default_factory=dict)
    notes_folio_controlled: bool = True    # notes stay FOLIO's on a record whose source is MARC

    def path(self, record_id: str, *, write: bool = False) -> str:
        if not UUID.match(str(record_id)):
            raise FolioError(f"Refused: {record_id!r} isn't a FOLIO record ID.")
        return (self.write_path if write else self.read_path).replace("{id}", str(record_id))


def _fields(*items: Settable) -> dict[str, Settable]:
    return {s.name: s for s in items}


RECORD_TYPES: dict[str, RecordType] = {t.name: t for t in (
    RecordType(
        "item", "item", "/item-storage/items/{id}", "/item-storage/items/{id}", "/item-storage/items", "items",
        "inventory-storage.items.item.get", "inventory-storage.items.item.put",
        "inventory-storage.items.collection.get", ("id", "hrid", "barcode"), "itemNoteTypeId", "item_note_types",
        _fields(
            Settable("discoverySuppress", "bool"), Settable("copyNumber"), Settable("volume"),
            Settable("enumeration"), Settable("chronology"), Settable("numberOfPieces"),
            Settable("descriptionOfPieces"), Settable("itemIdentifier"), Settable("accessionNumber"),
            Settable("permanentLoanTypeId", "ref", "loan_types"), Settable("temporaryLoanTypeId", "ref", "loan_types"),
        )),
    RecordType(
        "holdings", "holdings record", "/holdings-storage/holdings/{id}", "/holdings-storage/holdings/{id}",
        "/holdings-storage/holdings", "holdingsRecords", "inventory-storage.holdings.item.get",
        "inventory-storage.holdings.item.put", "inventory-storage.holdings.collection.get", ("id", "hrid"),
        "holdingsNoteTypeId", "holdings_note_types",
        _fields(
            Settable("discoverySuppress", "bool"),
            # On a holdings record whose source is MARC, mod-inventory blocks copyNumber, shelvingTitle and the notes
            # (among others); the 008 policies come from the MARC record too, so a later MARC save would undo them.
            Settable("copyNumber", folio_controlled=False), Settable("shelvingTitle", folio_controlled=False),
            Settable("acquisitionMethod", folio_controlled=False), Settable("receiptStatus", folio_controlled=False),
            Settable("retentionPolicy", folio_controlled=False), Settable("digitizationPolicy", folio_controlled=False),
        ),
        notes_folio_controlled=False),
    RecordType(
        "instance", "instance", "/inventory/instances/{id}", "/inventory/instances/{id}",
        "/instance-storage/instances", "instances", "inventory.instances.item.get",
        "inventory.instances.item.put", "inventory-storage.instances.collection.get", ("id", "hrid"),
        "instanceNoteTypeId", "instance_note_types",
        _fields(
            Settable("discoverySuppress", "bool"), Settable("staffSuppress", "bool"),
            Settable("previouslyHeld", "bool"), Settable("statusId", "ref", "instance_statuses"),
        ),
        notes_folio_controlled=False),
)}

# quickMARC: MARC content of instances and holdings whose source is MARC (phase W6). mod-quick-marc's own names.
QUICKMARC_PATH = "/records-editor/records"
QUICKMARC_READ_PERMISSION = "marc-records-editor.item.get"
QUICKMARC_WRITE_PERMISSION = "marc-records-editor.item.put"


def _allowed() -> frozenset[tuple[str, str]]:
    pairs: set[tuple[str, str]] = {("POST", p) for p in reads.LOGIN_PATHS}
    for t in RECORD_TYPES.values():
        pairs |= {("GET", t.read_path), ("PUT", t.write_path), ("GET", t.collection_path)}
    pairs |= {("GET", r.path) for r in REFDATA.values()}
    pairs |= {("GET", SELF_PATH), ("GET", QUICKMARC_PATH), ("PUT", QUICKMARC_PATH + "/{id}")}
    return frozenset(pairs)


# Every method and path template the write client may send. A template's {id} matches a UUID and nothing else.
ALLOWED: frozenset[tuple[str, str]] = _allowed()


def _segments(path: str) -> list[str]:
    return [s for s in path.split("?", 1)[0].split("/") if s]


def _matches(template: str, path: str) -> bool:
    want, have = _segments(template), _segments(path)
    if len(want) != len(have):
        return False
    for w, h in zip(want, have, strict=True):
        if w == "{id}":
            if not UUID.match(h):
                return False
        elif w.lower() != h.lower():
            return False
    return True


def write_guard(method: str, path: str) -> None:
    """Refuse, before anything is sent: a patron path (all but the write account's own record), any DELETE, any
    POST but logging in, and any method and path not on ``ALLOWED``."""
    method = method.upper()
    clean = "/" + "/".join(_segments(path))
    if reads.is_patron_path(path) and not (method == "GET" and clean.lower() == SELF_PATH.lower()):
        raise PatronDataRefused(f"Refused {method} {clean}: the write module never reads or writes user or "
                                "patron data.")
    if method == "DELETE":
        raise FolioError(f"Refused DELETE {clean}: the write module never deletes anything.")
    if method == "POST" and clean.lower() not in {p.lower() for p in reads.LOGIN_PATHS}:
        raise FolioError(f"Refused POST {clean}: the write module never creates records.")
    if not any(m == method and _matches(t, path) for m, t in ALLOWED):
        raise FolioError(f"Refused {method} {clean}: not on the write module's list.")


def record_type(name: str) -> RecordType:
    try:
        return RECORD_TYPES[name]
    except KeyError:
        raise FolioError(f"{name!r} isn't a record type the write module writes "
                         f"({', '.join(RECORD_TYPES)}).") from None


def permissions_for(job) -> list[str]:
    """Every FOLIO permission a job needs, sorted: read and write its record type, find records by the job's key,
    and read the reference data its operations name. Eureka maps each to a capability (get -> view, put -> edit)."""
    t = record_type(job.record_type)
    perms = {t.read_permission}
    # A marc_field job saves through quickMARC, never through the record's own endpoint.
    perms |= {QUICKMARC_READ_PERMISSION, QUICKMARC_WRITE_PERMISSION} if job.uses_marc() else {t.write_permission}
    if job.match_key != "id":
        perms.add(t.collection_permission)
    for kind in job.refdata_kinds():
        perms.add(REFDATA[kind].permission)
    if job.record_type == "holdings":
        perms.add(REFDATA["holdings_sources"].permission)
    return sorted(perms)


def capability(permission: str) -> str:
    """The Eureka capability a permission name maps to, as FOLIO's own mapping names it: the last part's get
    becomes view, put becomes edit, and dots before it become underscores
    (inventory-storage.items.item.put -> inventory-storage_items_item.edit)."""
    head, _, action = permission.rpartition(".")
    verb = {"get": "view", "put": "edit", "post": "create"}.get(action, action)
    return f"{head.replace('.', '_')}.{verb}"
