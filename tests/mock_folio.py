"""A small in-process fake FOLIO used by the tests.

It implements just enough of the FOLIO APIs (login, CQL id-keyset paging,
updatedDate filters, ``field==("a" or "b")`` lookups, SRS lookup by instance id) to
exercise the tool end to end. Loans carry a userId, as FOLIO's do, so tests can prove
it is dropped.
"""
from __future__ import annotations

import copy
import json
import re
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

U = lambda n: str(uuid.UUID(int=n))  # noqa: E731 - deterministic UUIDs


def meta(created="2024-01-10T10:00:00.000+00:00", updated="2024-01-10T10:00:00.000+00:00"):
    return {"createdDate": created, "updatedDate": updated}


def marc_content(hrid, title, extra_949=False):
    fields = [
        {"001": hrid},
        {"008": "240110s2020    nyu           000 0 eng d"},
        {"020": {"ind1": " ", "ind2": " ", "subfields": [{"a": "9780000000001"}]}},
        {"050": {"ind1": " ", "ind2": "4", "subfields": [{"a": "QA76.73.P98"}, {"b": "L88 2020"}]}},
        {"100": {"ind1": "1", "ind2": " ", "subfields": [{"a": "Lutz, Mark."}]}},
        {"245": {"ind1": "1", "ind2": "0", "subfields": [{"a": title}, {"c": "Mark Lutz."}]}},
    ]
    if extra_949:
        fields.append({"949": {"ind1": " ", "ind2": " ", "subfields": [{"a": "OLD-LOCAL-DATA"}]}})
    fields.append({"999": {"ind1": "f", "ind2": "f", "subfields": [{"i": "x"}]}})
    return {"leader": "01000cam a2200277 i 4500", "fields": fields}


def default_data() -> dict:
    lib_main, lib_sci = U(101), U(102)
    camp, inst = U(103), U(104)
    loc_stacks, loc_ref, loc_sci, loc_online = U(201), U(202), U(203), U(204)
    book, dvd = U(301), U(302)
    lt = U(311)
    lc = U(321)
    nt_count, nt_created = U(331), U(332)
    isbn = U(341)
    lcc = U(351)

    data = {
        "locations": [
            {"id": loc_stacks, "code": "MAIN-STACKS", "name": "Main Stacks", "libraryId": lib_main, "campusId": camp, "institutionId": inst},
            {"id": loc_ref, "code": "MAIN-REF", "name": "Main Reference", "libraryId": lib_main, "campusId": camp, "institutionId": inst},
            {"id": loc_sci, "code": "SCI-STACKS", "name": "Science Stacks", "discoveryDisplayName": "Science Library Stacks", "libraryId": lib_sci, "campusId": camp, "institutionId": inst},
            {"id": loc_online, "code": "ONLINE", "name": "Online", "libraryId": lib_main, "campusId": camp, "institutionId": inst},
        ],
        "loclibs": [{"id": lib_main, "code": "MAIN", "name": "Main Library"}, {"id": lib_sci, "code": "SCI", "name": "Science Library"}],
        "loccamps": [{"id": camp, "code": "C", "name": "Central Campus"}],
        "locinsts": [{"id": inst, "code": "U", "name": "Example University"}],
        "mtypes": [{"id": book, "name": "book"}, {"id": dvd, "name": "dvd"}],
        "loantypes": [{"id": lt, "name": "Can circulate"}],
        "callNumberTypes": [{"id": lc, "name": "Library of Congress classification"}],
        "itemNoteTypes": [{"id": nt_count, "name": "Legacy circ count"}, {"id": nt_created, "name": "Legacy created date"}],
        "identifierTypes": [{"id": isbn, "name": "ISBN"}],
        "classificationTypes": [{"id": lcc, "name": "LC"}],
    }

    instances = [
        {"id": U(1), "hrid": "in00000000001", "source": "MARC", "title": "Learning Python", "metadata": meta()},
        {"id": U(2), "hrid": "in00000000002", "source": "FOLIO", "title": "A FOLIO-only record",
         "contributors": [{"name": "Doe, Jane", "primary": True}, {"name": "Roe, Rick"}],
         "identifiers": [{"identifierTypeId": isbn, "value": "9781234567897"}],
         "classifications": [{"classificationTypeId": lcc, "classificationNumber": "Z678.9 .D64 2019"}],
         "publication": [{"publisher": "Example Press", "place": "Boston", "dateOfPublication": "c2019"}],
         "languages": ["eng"], "metadata": meta()},
        {"id": U(3), "hrid": "in00000000003", "source": "MARC", "title": "Suppressed title", "discoverySuppress": True, "metadata": meta()},
        {"id": U(4), "hrid": "in00000000004", "source": "MARC", "title": "MARC missing from SRS", "metadata": meta()},
        {"id": U(5), "hrid": "in00000000005", "source": "MARC", "title": "No items here", "metadata": meta()},
    ]
    holdings = [
        {"id": U(11), "hrid": "ho1", "instanceId": U(1), "permanentLocationId": loc_stacks, "metadata": meta()},
        {"id": U(12), "hrid": "ho2", "instanceId": U(2), "permanentLocationId": loc_sci, "metadata": meta()},
        {"id": U(13), "hrid": "ho3", "instanceId": U(3), "permanentLocationId": loc_stacks, "metadata": meta()},
        {"id": U(14), "hrid": "ho4", "instanceId": U(4), "permanentLocationId": loc_online, "metadata": meta()},
        {"id": U(15), "hrid": "ho5", "instanceId": U(5), "permanentLocationId": loc_stacks, "metadata": meta()},
    ]

    def item(n, h, barcode, status="Available", loc=loc_stacks, mtype=book, **kw):
        rec = {
            "id": U(n), "hrid": f"it{n}", "holdingsRecordId": h, "barcode": barcode,
            "status": {"name": status, "date": "2024-05-01T12:00:00.000+00:00"},
            "materialTypeId": mtype, "permanentLoanTypeId": lt, "effectiveLocationId": loc,
            "effectiveCallNumberComponents": {"callNumber": "QA76.73.P98 L88 2020", "typeId": lc},
            "metadata": meta(created="2023-08-01T09:00:00.000+00:00"),
        }
        rec.update(kw)
        return rec

    items = [
        item(21, U(11), "B0001", lastCheckIn={"dateTime": "2025-02-01T15:00:00.000+00:00"}, copyNumber="1",
             itemIdentifier="LEGACY-21", numberOfPieces="2", itemLevelCallNumber="QA76.73.P98 L88 2020"),
        item(22, U(11), "B0002", status="Checked out", volume="v.2"),
        item(23, U(12), "B0003", loc=loc_sci, mtype=dvd,
             effectiveCallNumberComponents={"prefix": "DVD", "callNumber": "PN1997 .X1", "typeId": lc},
             notes=[{"itemNoteTypeId": nt_count, "note": "42"}, {"itemNoteTypeId": nt_created, "note": "1998-03-15"}]),
        item(24, U(12), None, loc=loc_sci),
        item(25, U(12), "B0005", status="Withdrawn", loc=loc_sci),
        item(26, U(13), "B0006"),
        item(27, U(14), "B0007", loc=loc_online),
        item(28, U(11), "B0008", discoverySuppress=True),
    ]
    loans = [
        {"id": U(41), "itemId": U(21), "userId": U(901), "proxyUserId": U(902), "loanDate": "2023-09-01T10:00:00Z", "returnDate": "2023-09-20T10:00:00Z", "status": {"name": "Closed"}, "metadata": meta()},
        {"id": U(42), "itemId": U(21), "loanDate": "RECENT", "returnDate": "RECENT_RETURN", "status": {"name": "Closed"}, "renewalCount": 2, "metadata": meta()},
        {"id": U(43), "itemId": U(22), "userId": U(903), "loanDate": "RECENT", "dueDate": "2099-01-01T04:59:59Z", "status": {"name": "Open"}, "metadata": meta()},
        {"id": U(44), "itemId": U(23), "loanDate": "2020-01-05T10:00:00Z", "returnDate": "2020-01-25T10:00:00Z", "status": {"name": "Closed"}, "metadata": meta()},
    ]
    srs = {
        U(1): marc_content("in00000000001", "Learning Python /", extra_949=True),
        U(3): marc_content("in00000000003", "Suppressed title"),
        U(5): marc_content("in00000000005", "No items here"),
    }
    data.update({"instances": instances, "holdingsRecords": holdings, "items": items, "loans": loans, "srs": srs})
    # Reference data only the write module reads (the builders never do, so byte parity is untouched).
    data.update({
        "statisticalCodes": [{"id": U(361), "code": "LEGACY", "name": "Migrated from the old system"},
                             {"id": U(362), "code": "WEED", "name": "Weeding candidate"}],
        "holdingsNoteTypes": [{"id": U(371), "name": "Legacy holdings note"}, {"id": U(372), "name": "Binding"}],
        "instanceNoteTypes": [{"id": U(381), "name": "General note"}, {"id": U(382), "name": "Legacy bib note"}],
        "holdingsRecordsSources": [{"id": U(391), "name": "FOLIO", "source": "folio"},
                                   {"id": U(392), "name": "MARC", "source": "folio"}],
        "instanceStatuses": [{"id": U(395), "name": "Cataloged", "code": "cat"},
                             {"id": U(396), "name": "Uncataloged", "code": "uncat"}],
    })
    return data


PATHS = {
    "/locations": "locations", "/location-units/libraries": "loclibs", "/location-units/campuses": "loccamps",
    "/location-units/institutions": "locinsts", "/material-types": "mtypes", "/loan-types": "loantypes",
    "/call-number-types": "callNumberTypes", "/item-note-types": "itemNoteTypes",
    "/identifier-types": "identifierTypes", "/classification-types": "classificationTypes",
    "/instance-storage/instances": "instances", "/holdings-storage/holdings": "holdingsRecords",
    "/item-storage/items": "items", "/loan-storage/loans": "loans",
    "/statistical-codes": "statisticalCodes", "/holdings-note-types": "holdingsNoteTypes",
    "/instance-note-types": "instanceNoteTypes", "/holdings-sources": "holdingsRecordsSources",
    "/instance-statuses": "instanceStatuses",
}

# One record by ID, read and written (the write module): path prefix -> data key.
BY_ID = {"/item-storage/items/": "items", "/holdings-storage/holdings/": "holdingsRecords",
         "/inventory/instances/": "instances"}
# mod-inventory refuses a PUT to /inventory/instances/{id} that changes one of these on an instance whose source is
# MARC (its InstancesController's blocked-field list, as of Trillium).
MARC_BLOCKED_INSTANCE = ("hrid", "source", "title", "indexTitle", "alternativeTitles", "series", "identifiers",
                         "contributors", "editions", "physicalDescriptions", "instanceFormatIds", "languages",
                         "publication", "publicationFrequency", "publicationRange", "notes", "electronicAccess",
                         "subjects", "classifications", "instanceTypeId", "modeOfIssuanceId", "precedingTitles",
                         "succeedingTitles", "dates")
QUICKMARC = "/records-editor/records"


def quickmarc_fields(content: dict) -> list[dict]:
    """MARC-in-JSON fields as quickMARC shows them: data fields as "$a text $b text", blank indicators as \\."""
    out = []
    for f in content["fields"]:
        tag, v = next(iter(f.items()))
        if isinstance(v, str):
            out.append({"tag": tag, "content": v, "isProtected": tag in ("001", "005")})
            continue
        text = " ".join(f"${code} " + str(val).replace("$", "{dollar}") for sf in v["subfields"]
                        for code, val in sf.items())
        out.append({"tag": tag, "indicators": [v.get("ind1") if v.get("ind1", " ") != " " else "\\",
                                               v.get("ind2") if v.get("ind2", " ") != " " else "\\"],
                    "content": text, "isProtected": tag == "999"})
    return out


# Fields storage works out itself: what a PUT sends for them is dropped and the stored value kept.
COMPUTED = ("effectiveCallNumberComponents", "effectiveShelvingOrder", "effectiveLocationId", "metadata")


class MockFolio:
    def __init__(self, data: dict | None = None) -> None:
        self.data = data or default_data()
        self.lock = threading.Lock()
        self.requests: list[str] = []
        self.fail_next: list[int] = []   # status codes to return for the next N data requests
        self.fail_login: list[int] = []  # status codes to return for the next N logins
        self.legacy_login = 404          # what the legacy /authn/login answers: a missing route, as in real Okapi
        self.expire_tokens = False
        self.valid_tokens: set[str] = set()
        self.password = "secret"         # what a login must give (a test may make it more distinctive)
        self.passwords = {"fx-writer": "write-secret"}   # other accounts' passwords (the write module's)
        self.token_users: dict[str, str] = {}
        # The write module's side: versions of records read or written by ID, what was written, and hooks.
        self.versions: dict[str, int] = {}
        self.writes: list[dict] = []      # {"method", "path", "body", "user"} of every write received
        self.fail_put: list[int] = []     # status codes to answer the next N PUTs with (nothing saved)
        self.drop_put: list[bool] = []    # drop the next N PUTs' connections, after saving (True) or not
        self.late_put: list[int] = []     # status codes to answer the next N PUTs with after saving (a gateway's 503)
        self.before_put = None            # callable(key, record_id): another person's edit between read and write
        self.forbid: set[str] = set()     # path prefixes answered 403 (a permission the account lacks)
        self.self_permissions: list[str] | None = None    # /users-keycloak/_self's list; None: no list given
        self.self_status = 200            # what /users-keycloak/_self answers
        # quickMARC (mod-quick-marc v8, Trillium): each record's editor view by its instance or holdings ID, made from
        # the SRS content on first read (or put here by a test). sourceVersion is the SRS generation.
        self.marc_views: dict[str, dict] = {}
        # quickMARC before Trillium: a save is accepted (202) at once and shows on the Nth read after it.
        self.marc_lag = 0
        self.marc_waiting: dict[str, list] = {}     # external ID -> [reads left, the fields, the leader]
        self.marc_rewrite = None          # callable(fields) -> fields: quickMARC keeping a field in another form
        handler = self._handler()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()

    # ------------------------------------------------------------ CQL subset
    @staticmethod
    def apply_query(records: list[dict], cql: str) -> list[dict]:
        body, _, sort = cql.partition(" sortBy ")
        out = list(records)
        m = re.search(r'id>"([^"]+)"', body)
        if m:
            out = [r for r in out if r["id"] > m.group(1)]
        m = re.search(r'metadata\.updatedDate>="([^"]+)"', body)
        if m:
            since = m.group(1).replace(".000Z", "")
            out = [r for r in out if (r.get("metadata") or {}).get("updatedDate", "")[:19] >= since[:19]]
        m = re.search(r'(\w+)==\(([^)]*)\)', body)
        if m:
            wanted = set(re.findall(r'"([^"]*)"', m.group(2)))
            out = [r for r in out if r.get(m.group(1)) in wanted]
        if sort.strip() == "id":
            out.sort(key=lambda r: r["id"])
        return out

    def find(self, key: str, record_id: str) -> dict | None:
        return next((r for r in self.data[key] if r.get("id") == record_id), None)

    def version(self, record_id: str) -> int:
        return self.versions.setdefault(record_id, 1)

    def quickmarc_view(self, external_id: str) -> dict | None:
        if external_id not in self.marc_views:
            content = self.data["srs"].get(external_id)
            inst = self.find("instances", external_id)
            if not content or inst is None:
                return None
            self.marc_views[external_id] = {
                "parsedRecordId": str(uuid.uuid5(uuid.NAMESPACE_URL, f"parsed/{external_id}")),
                "parsedRecordDtoId": str(uuid.uuid5(uuid.NAMESPACE_URL, f"dto/{external_id}")),
                "externalId": external_id, "externalHrid": inst.get("hrid"), "marcFormat": "BIBLIOGRAPHIC",
                "leader": content["leader"], "fields": quickmarc_fields(content), "suppressDiscovery": False,
                "updateInfo": {"recordState": "ACTUAL", "updateDate": "2026-01-01T00:00:00Z"}, "sourceVersion": 1}
        return self.marc_views[external_id]

    def _save_marc(self, view: dict, fields: list[dict], leader: str | None) -> None:
        """A quickMARC save lands. What quickMARC gives back carries ``isProtected`` on every field."""
        if self.marc_rewrite:
            fields = self.marc_rewrite(copy.deepcopy(fields))
        view["fields"] = [{**copy.deepcopy(f), "isProtected": bool(f.get("isProtected"))} for f in fields]
        view["leader"] = leader or view["leader"]
        view["sourceVersion"] += 1
        self.versions[view["externalId"]] = self.version(view["externalId"]) + 1

    def edit_marc(self, external_id: str, change) -> None:
        """Another person's save in quickMARC: ``change(view)`` edits it; the SRS generation and the inventory
        record's version go up."""
        with self.lock:
            view = self.quickmarc_view(external_id)
            change(view)
            view["sourceVersion"] += 1
            self.versions[external_id] = self.version(external_id) + 1

    def edit(self, key: str, record_id: str, change) -> None:
        """Another person's save in FOLIO: ``change(record)`` edits it, and its version goes up."""
        with self.lock:
            change(self.find(key, record_id))
            self.versions[record_id] = self.version(record_id) + 1

    def _handler(self):
        mock = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, obj=None, headers=None):
                body = json.dumps(obj).encode() if obj is not None else b""
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(body)

            def _authed(self):
                tok = self.headers.get("x-okapi-token")
                return tok in mock.valid_tokens and not mock.expire_tokens

            def _text(self, code, text):
                body = text.encode()
                self.send_response(code)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _user(self):
                return mock.token_users.get(self.headers.get("x-okapi-token") or "", "")

            def _by_id(self, path):
                for prefix, key in BY_ID.items():
                    if path.startswith(prefix) and path.count("/") == prefix.count("/"):
                        return key, path[len(prefix):]
                return None, None

            def do_PUT(self):
                u = urlparse(self.path)
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length)
                mock.requests.append(f"PUT {u.path}")
                if not self._authed():
                    return self._send(401, {"error": "unauthorized"})
                if any(u.path.startswith(p) for p in mock.forbid):
                    return self._text(403, "Access requires permission: inventory-storage.items.item.put")
                if u.path.startswith(QUICKMARC + "/"):
                    return self._quickmarc_put(u.path[len(QUICKMARC) + 1:], json.loads(raw or b"null"))
                key, rid = self._by_id(u.path)
                if key is None:
                    return self._send(404, {"error": "not found"})
                body = json.loads(raw or b"null")
                mock.writes.append({"method": "PUT", "path": u.path, "body": copy.deepcopy(body),
                                    "user": self._user()})
                if mock.fail_put:
                    code = mock.fail_put.pop(0)
                    return self._text(code, f"mock failure {code}")
                if mock.before_put:
                    mock.before_put(key, rid)
                drop = mock.drop_put.pop(0) if mock.drop_put else None
                with mock.lock:
                    stored = mock.find(key, rid)
                    if stored is None:
                        return self._text(404, f"Not found: {rid}")
                    if not isinstance(body, dict) or body.get("id") != rid:
                        return self._text(400, "The record's id does not match the path")
                    if body.get("hrid") != stored.get("hrid"):
                        return self._text(400, "The HRID can not be changed")
                    if key == "instances" and "MARC" in str(stored.get("source") or ""):
                        changed = [f for f in MARC_BLOCKED_INSTANCE if body.get(f) != stored.get(f)]
                        if changed:
                            return self._send(422, {"errors": [{"message": "Instance is controlled by MARC record, "
                                                                "these fields are blocked and can not be updated: "
                                                                + ",".join(changed)}]})
                    current = mock.version(rid)
                    if body.get("_version") != current:
                        return self._text(409, f"Cannot update record {rid} because it has been changed "
                                               f"(optimistic locking): Stored _version is {current}, _version of "
                                               f"request is {body.get('_version')}")
                    if drop is False:
                        self.close_connection = True
                        return None
                    new = {k: v for k, v in body.items() if k != "_version" and k not in COMPUTED}
                    for k in COMPUTED:
                        if k in stored:
                            new[k] = copy.deepcopy(stored[k])
                    new.setdefault("metadata", {})["updatedDate"] = "2026-12-02T10:00:00.000+00:00"
                    stored.clear()
                    stored.update(new)
                    mock.versions[rid] = current + 1
                if drop:
                    self.close_connection = True
                    return None
                if mock.late_put:
                    code = mock.late_put.pop(0)
                    return self._text(code, f"mock gateway {code}", )
                return self._send(204)

            def _quickmarc_put(self, rid, body):
                mock.writes.append({"method": "PUT", "path": f"{QUICKMARC}/{rid}", "body": copy.deepcopy(body),
                                    "user": self._user()})
                if mock.fail_put:
                    code = mock.fail_put.pop(0)
                    return self._text(code, f"mock failure {code}")
                if not isinstance(body, dict) or body.get("parsedRecordId") != rid:
                    return self._send(400, {"message": "Request id and entity id are not equal", "type": "-1"})
                ext = body.get("externalId")
                if mock.before_put:
                    mock.before_put("quickmarc", ext)
                drop = mock.drop_put.pop(0) if mock.drop_put else None
                with mock.lock:
                    view = mock.quickmarc_view(ext) if ext else None
                    if view is None or view["parsedRecordId"] != rid:
                        return self._send(404, {"message": f"Record {rid} not found"})
                    if body.get("sourceVersion") != view["sourceVersion"]:
                        return self._send(409, {"message": f"Cannot update record {rid} because it has been changed "
                                                           f"(optimistic locking): Stored _version is "
                                                           f"{view['sourceVersion']}, _version of request is "
                                                           f"{body.get('sourceVersion')}", "type": "-1",
                                                "code": "OPTIMISTIC_LOCKING"})
                    tags = [f.get("tag") for f in body.get("fields") or []]
                    if tags.count("001") != 1 or (view["marcFormat"] == "BIBLIOGRAPHIC" and tags.count("245") != 1):
                        return self._send(422, {"message": "Is unique tag", "type": "-1", "code": "ILLEGAL_FIELDS"})
                    if drop is False:
                        self.close_connection = True
                        return None
                    if mock.marc_lag:
                        mock.marc_waiting[ext] = [mock.marc_lag, copy.deepcopy(body["fields"]), body.get("leader")]
                    else:
                        mock._save_marc(view, body["fields"], body.get("leader"))
                if drop:
                    self.close_connection = True
                    return None
                self.send_response(202)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return None

            def do_DELETE(self):
                path = urlparse(self.path).path
                mock.requests.append(f"DELETE {path}")
                mock.writes.append({"method": "DELETE", "path": path, "body": None, "user": self._user()})
                return self._send(405, {"error": "not allowed"})

            def do_POST(self):
                u = urlparse(self.path)
                length = int(self.headers.get("Content-Length") or 0)
                payload = json.loads(self.rfile.read(length) or b"null")
                mock.requests.append(f"POST {u.path}")
                if u.path == "/authn/login-with-expiry":
                    if mock.fail_login:
                        return self._send(mock.fail_login.pop(0), {"error": "gateway busy"})
                    user = (payload or {}).get("username") or ""
                    if payload.get("password") != mock.passwords.get(user, mock.password):
                        return self._send(422, {"errors": [{"message": "bad password"}]})
                    tok = uuid.uuid4().hex
                    mock.valid_tokens.add(tok)
                    mock.token_users[tok] = user
                    mock.expire_tokens = False
                    return self._send(201, {"accessTokenExpiration": "2099-01-01T00:00:00Z"},
                                      {"Set-Cookie": f"folioAccessToken={tok}; Path=/"})
                if u.path == "/authn/login":                # the legacy endpoint (no module serves it by default)
                    return self._send(mock.legacy_login, {"error": "No suitable module found for path /authn/login"})
                if not self._authed():
                    return self._send(401, {"error": "unauthorized"})
                if u.path == "/source-storage/source-records":
                    recs = []
                    for iid in payload:
                        content = mock.data["srs"].get(iid)
                        if content:
                            recs.append({"recordId": U(9000), "externalIdsHolder": {"instanceId": iid},
                                         "parsedRecord": {"content": content}, "deleted": False})
                    return self._send(200, {"sourceRecords": recs, "totalRecords": len(recs)})
                return self._send(404, {"error": "not found"})

            def do_GET(self):
                u = urlparse(self.path)
                q = {k: v[0] for k, v in parse_qs(u.query).items()}
                mock.requests.append(f"GET {u.path}?{u.query}")
                if not self._authed():
                    return self._send(401, {"error": "unauthorized"})
                if mock.fail_next:
                    return self._send(mock.fail_next.pop(0), {"error": "transient"})
                if any(u.path.startswith(p) for p in mock.forbid):
                    return self._text(403, "Access requires permission")
                if u.path == QUICKMARC:
                    with mock.lock:
                        view = mock.quickmarc_view(q.get("externalId", ""))
                        waiting = mock.marc_waiting.get(q.get("externalId", ""))
                        if view and waiting:
                            waiting[0] -= 1
                            if waiting[0] <= 0:
                                mock._save_marc(view, waiting[1], waiting[2])
                                del mock.marc_waiting[q["externalId"]]
                        view = copy.deepcopy(view) if view else None
                    if view is None:
                        return self._send(404, {"message": "Record not found"})
                    return self._send(200, view)
                if u.path == "/users-keycloak/_self":
                    if mock.self_status != 200:
                        return self._send(mock.self_status, {"error": "refused"})
                    out = {"user": {"id": U(990), "username": self._user(), "active": True,
                                    "personal": {"lastName": "Writer", "email": "writer@example.org"}}}
                    if mock.self_permissions is not None and q.get("expandPermissions") == "true":
                        out["permissions"] = {"permissions": list(mock.self_permissions)}
                    return self._send(200, out)
                key, rid = self._by_id(u.path)
                if key is not None:
                    with mock.lock:
                        rec = mock.find(key, rid)
                        if rec is None:
                            return self._text(404, f"Not found: {rid}")
                        out = copy.deepcopy(rec)
                        out["_version"] = mock.version(rid)
                    return self._send(200, out)
                if u.path == "/source-storage/source-records":
                    return self._send(200, {"sourceRecords": [], "totalRecords": len(mock.data["srs"])})
                key = PATHS.get(u.path)
                if not key:
                    return self._send(404, {"error": "not found"})
                with mock.lock:
                    recs = mock.apply_query(mock.data[key], q.get("query", "cql.allRecords=1"))
                limit, offset = int(q.get("limit", 10)), int(q.get("offset", 0))
                return self._send(200, {key: copy.deepcopy(recs[offset: offset + limit]), "totalRecords": len(recs)})

        return H
