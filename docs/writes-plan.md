# Write module plan

_The plan for a separate, clearly marked part of FOLIO-Exchange that writes into a library's FOLIO. Written on 2 December 2026 after the maintainer's brief and five decisions of that day. Nothing here is built yet. Phase W0 changes the spec and the rules; R1 and W1 to W6 are the first build series, reviewed together when W6 is done; W7 and W8 follow. Where this plan and [design.md](design.md) disagree once code exists, design.md is right and this file is history._

## Why

FOLIO's own tools leave gaps that libraries fill with one-off scripts run under an administrator's login:

- **Bulk Edit** sets one value on every record it's given. It can't set a different value on each record from a file, it matches on a fixed list of identifiers, and it has no undo.
- **Data Import** is built around MARC and job profiles. A simple "put this value on that item" load takes a profile, a mapping and a match, and its log doesn't say what each record held before.

The write module does what they can't:

1. Set a different value on each record from a file.
2. Match records on a key the library chooses (ID, HRID or barcode).
3. Show every change before it's made.
4. Undo a run.
5. Keep a log of who changed what, with before and after.
6. Run the same job again safely.

## Decisions (2 December 2026)

| Question | Decision |
| --- | --- |
| Who approves a run | One person, in two steps: preview, then apply that exact preview after typing a confirmation. Both steps go in the audit log with the Windows user. A second approver is needed only for jobs that touch patron data, which this plan doesn't build. |
| How it's switched on | Always installed, and off until a plain toggle is turned on: `writes.enabled` in `site.yaml`, later a switch in the app. Beside the toggle, the text recommends a FOLIO account made for writing. |
| The write account | An account of its own is recommended, not required. With `writes.username` set, the module signs in as that account, with its own keyring entry. Without it, the module signs in as the feeds' account and says so at every preview and confirmation. |
| First scope | Items, holdings and instances, including instances and holdings whose source is MARC, through quickMARC. |
| Roadmap | "Write module" becomes a roadmap phase of its own, started now. "Inbound loads" (student-system and e-book loads on a schedule) stays behind the three-libraries gate and builds on this module. |

## What stays true

- **Feeds never write to FOLIO.** The read client, its registry (`reads.py`) and `client.guard()` don't change. Recipes, feeds, the runner, the scheduler, the page and the desktop app's feed screens can't reach the write module, and tests prove it.
- **Patron and user records stay refused**, for reading and for writing, until a job declares them and an admin approves, which is later work with a second approver.
- **Nothing is deleted.** The write module has no DELETE call, and never creates records or reference data.
- **Jobs are declarative.** A write job holds no code, no templates and no expressions.
- **Secrets** come from the environment or the OS keyring, never from a job, a settings file or a log.
- **Eureka first.** Okapi works only where the same code serves both.
- **No test writes to a real tenant.** Tests run against the mock FOLIO. Nobody, AI included, signs in to a library's tenant; the operator runs the commands.

## Design

### The boundary

A new package, `src/folio_exchange/writes/`:

| Module | Holds |
| --- | --- |
| `registry.py` | The record types the module may write (item, holdings, instance), and for each: the read and write endpoints, the FOLIO permission each needs, the reference data it may look up, and the fields a job may set. `ALLOWED` is the list of method and path-template pairs built from it. `permissions_for(job)` lists what a job needs. |
| `client.py` | `WriteClient`, a subclass of `FolioClient` that overrides only `request()`, to call `write_guard()` in place of `client.guard()`. Login is inherited and unchanged. |
| `account.py` | The `writes:` settings, the write account's password, and the capability check. |
| `job.py` | Loads and checks a job file into a `Job`; `schemas/write-job.schema.json`. |
| `inputs.py` | Reads the values file. |
| `refdata.py` | Looks reference data up by name. |
| `ops.py` | The operations as pure functions: `plan(record, row, job, ref)` returns the changed record and a list of changes; `invert(change, current)` returns the undo of one change. |
| `log.py` | `WriteLog` over `data/writes.sqlite`. |
| `engine.py` | `preview()`, `apply()` and `undo()`. |
| `cli.py` | The `write` command's parser and handlers. |

**The guard.** `write_guard(method, path)`:

1. Refuses a patron path first (`reads.is_patron_path`), whatever the method, with `PatronDataRefused`. One exact path is carved out: `GET /users-keycloak/_self`, the write account's own record, used only by the capability check, which keeps only the ID and the permission names from it.
2. Allows a pair only when it matches `ALLOWED`. A template's ID segment matches a UUID and nothing else, so `/item-storage/items/{id}` can't be made to reach another path.
3. Never allows DELETE, and never POST except login.

**Retries.** A GET retries as the read client does. A PUT is never sent blind a second time: after a timeout or a dropped connection the engine reads the record again and compares it with what it meant to write. 429 and 503 wait as `Retry-After` says. A 401 signs in again once; a 403 stops the run.

**Nothing else can reach it.** Tests check that:

- only `folio_exchange/writes/` and one lazy import in the `write` command of the main `cli.py` import `folio_exchange.writes`;
- `runner`, `schedule`, `recipe`, `sync`, `jobs`, `ui`, `views` and the desktop app never import it;
- `folio-exchange run --due` never loads it (a subprocess test, like the one for `updates`);
- the recipe and feed schemas have no way to name a write job;
- `client.guard()` still refuses every write, and `write_guard()` refuses every pair not on its list, every patron path and every DELETE.

### The toggle and the account

In `site.yaml`:

```yaml
writes:
  enabled: false            # the toggle
  username: fx-writer       # recommended; left out, the feeds' account writes
  secret: keyring           # or env
  max_per_second: 5
  preview_valid_hours: 24
```

- With `enabled: false`, every `write` command stops with one sentence saying how to turn it on. `write log` still works, so past runs stay readable.
- **A separate account (recommended).** With `writes.username` set to a name other than `folio.username`, the module signs in as that account. Its password is in the keyring under service `folio-exchange/folio-write`, account `user@tenant`, or in `FOLIO_WRITE_PASSWORD`. `folio-exchange secret set folio-write` stores it; the operator runs that themselves. The feeds' account then never holds a write capability.
- **The feeds' account.** With `writes.username` left out, or the same as `folio.username`, the module signs in as the feeds' account, with that account's own password source. It isn't refused, but it's said plainly each time: in `write status`, at the top of a preview's summary, and before the typed confirmation of an apply or an undo. The feeds' own client still refuses every write, whichever account it signs in with.
- `password` and the like stay refused in files.
- Every `write` command signs in with the account that will write, preview included, so preview also proves the account can read what it's about to change. The run record and the audit line name that account.
- **Least privilege.** The docs name the exact capabilities a job needs, from `permissions_for(job)`. For the pilot: view and edit on item storage, and view on item note types.
- **The capability check** runs before preview and before apply. It asks FOLIO what the write account may do and stops, naming what's missing, before any record is read. If FOLIO won't say (the field isn't there, or the call is refused), the run goes on, and the first 403 stops it and names the permission. Since FOLIO's list may be incomplete, `writes.check_permissions: false` turns the stop into a sentence in the preview (added after the review of 3 December 2026).

### Write jobs

A job is a file in the site's `write-jobs/` folder:

```yaml
job: legacy-history
title: Legacy history notes
record_type: item               # item | holdings | instance
match:
  key: id                       # id | hrid | barcode (barcode: items only)
  column: item_id
input:
  file: inputs/legacy-history.csv
operations:
  - add_note:
      type: Legacy date added   # a note type's name, looked up in FOLIO
      from: date_added          # a column, or `value:` for the same text on every record
      staff_only: true
      check: date               # refuse a value that isn't a date
  - add_note:
      type: Legacy last checkout
      from: last_checkout
      staff_only: true
      check: date
limits:
  max_records: 6000
  max_errors: 10
```

**Operations**, each written so that running it twice changes nothing the second time:

| Operation | Does |
| --- | --- |
| `add_note` | Makes sure a note of that type with that text exists. |
| `replace_note` | Makes the record's notes of that type exactly this one. |
| `remove_note` | Removes the notes of that type, or only the one with this text. |
| `set_field` | Sets one of the record type's settable fields. A reference field takes a name, looked up. |
| `add_statistical_code` | Makes sure the code is on the record. |
| `marc_field` (W6) | Adds, replaces or removes one MARC field on a record whose source is MARC, through quickMARC. |

An empty cell means "nothing for this record", never "clear the value".

**Settable fields** are an allowlist per record type in `registry.py`, limited to fields with no business rule behind them. Never settable: an item's status and barcode, any ID or HRID, anything FOLIO computes (effective location and call number, metadata), and links between records (`holdingsRecordId`, `instanceId`).

**The values file** is CSV, UTF-8 with or without a byte-order mark, with a header row. A blank or repeated key, a missing column, or more rows than `max_records` stops the preview. The file's SHA-256 goes in the plan.

**Reference data** (note types, statistical codes, loan types and the like) is looked up by name when the preview starts. A name that isn't there, or that matches twice, stops the preview and says which. The module never creates reference data: staff do that in FOLIO Settings.

**Matching.** By ID, one GET per record. By HRID or barcode, a query per record; no match and more than one match are both reported and skipped, never guessed.

### Preview, then apply

`write preview <job>` reads every record, works out each change, and writes to `write-runs/<job>/<stamp>/`:

- `preview.csv` – one row per record: its key, what will change (before and after), or why nothing will ("already done", "not found", "refused");
- `plan.json` – the job file's digest, the values file's digest, the FOLIO address and tenant, and for each record its `_version` and a digest of the touched fields;
- a summary on screen: how many change, how many are already done, how many can't be matched.

Preview changes nothing in FOLIO.

`write apply <job>` applies the newest preview:

- It refuses when the job file, the values file or the FOLIO address changed since, or the preview is older than `preview_valid_hours`.
- It shows the summary and asks the person to type the job's name. There's no `--yes` in the first build.
- `--limit N` applies only the first N changes, so a run can start with a handful to check in FOLIO.
- For each record it reads the record again. If the touched fields aren't what the preview saw, the record is skipped as "changed since preview". Otherwise it sends the whole record back with its `_version`.
- A 409 means someone saved the record in between: read again, work the change out again, try once more, then skip and report.
- It stops when errors reach `max_errors`, after 5 failures in a row, at the first 403, and cleanly on Ctrl+C. It keeps to `max_per_second`.
- Run again after a stop, it skips what's applied and carries on.
- It holds `data/write.lock`, apart from the feeds' `run.lock`, so a long write run doesn't make the hourly feed pass skip.

### The change log and undo

`data/writes.sqlite` (with a format number, like the history):

- `runs` – ID, job, kind (preview, apply, undo), when it started and ended, the Windows user, the write account, the digests, counts and outcome.
- `changes` – run, record type, record ID, the operation, before and after of the touched fields only, `_version` before and after, status (planned, applied, skipped, unchanged, conflict, failed, undone) and a message.

Only the touched fields are stored, never the whole record. The log is never pruned, and the in-place updater copies it with the site, because undo depends on it.

`write log` lists runs; `write log <run>` lists a run's changes, with `--csv`.

`write undo <run>` reverses that run's own changes, one by one, and is itself a logged run with a preview and a typed confirmation:

- a note the run added is removed, matched on type, text and staff-only flag;
- a field the run set goes back to its old value, only when it still holds the value the run wrote;
- anything a person changed since is left alone and reported.

It isn't a snapshot restore, so edits staff made after the run are kept.

Preview, apply and undo each add a line to the site's audit log.

### FOLIO endpoints

| Record | Read | Write | Why |
| --- | --- | --- | --- |
| Item | `GET /item-storage/items/{id}` | `PUT /item-storage/items/{id}` | The record comes back in the shape it was read, and `_version` is enforced: a stale or missing version is a 409. Storage skips the barcode and status rules, which is why those fields aren't settable. |
| Holdings | `GET /holdings-storage/holdings/{id}` | `PUT /holdings-storage/holdings/{id}` | The same. A holdings record whose source is MARC takes only FOLIO-controlled fields here. |
| Instance | `GET /inventory/instances/{id}` | `PUT /inventory/instances/{id}` | The business endpoint refuses a change to a MARC-controlled field on an instance whose source is MARC, so FOLIO itself backs up the module's own check. |
| MARC content | quickMARC (`/records-editor/records`) | quickMARC | Instances and holdings sourced from MARC change through quickMARC, never through instance or holdings storage. |

- **Per-record PUT first, batch later.** `POST /item-storage/batch/synchronous?upsert=true` is all-or-nothing and reports a conflict as plain text, so one stale record fails a whole batch without clearly naming itself. At 5 records a second, 5,800 items take about 20 minutes. W7 adds the batch call with a per-record fallback.
- **PATCH** exists only from Trillium (R1 2026) and isn't used.
- **Capabilities** on Eureka: `inventory-storage.items.item.put` is the capability `inventory-storage_items_item.edit`, and so on (get → view, put → edit).

**Settled during the build**, from FOLIO's module source ([notes.md](notes.md) has the facts): the field of `GET /users-keycloak/_self` that lists the account's permissions, quickMARC's read and update flow with its version check, and the MARC-controlled fields on a holdings record whose source is MARC. The code doesn't depend on the 409's text.

**Not yet verified** against a real FOLIO (coded the cautious way, and the mock matches):

- whether `PUT /inventory/instances/{id}` takes the GET body back whole, read-only fields included;
- whether quickMARC v8 accepts `relatedRecordVersion`, which isn't in its schema (both versions are sent), and whether a left-out `sourceVersion` is a 409 there;
- whether quickMARC takes the view-only keys inside `fields` sent back as read;
- quickMARC's own rules for a MARC holdings record (004 and 852), which the mock doesn't model;
- the Eureka capability names shown beside a missing permission, which follow the naming pattern.

### The mock FOLIO

`tests/mock_folio.py` gains:

- `GET` by ID and `PUT` for items, holdings and instances, with `_version` raised on each save and a plain-text 409 on a stale or missing one;
- `/statistical-codes`, `/holdings-note-types`, `/instance-note-types`, holdings sources and `/users-keycloak/_self`;
- quickMARC's endpoints (W6);
- hooks to fail a PUT, to answer 403, and to change a record between the read and the write, as another person would;
- `mock.writes`, the list of writes it received.

Its default records stay as they are wherever the builders read them, so byte parity with cHQ FOLIO Exchange Recipe holds.

### Tests

Every phase's tests run offline. They cover: a path not on the list, a patron path and a DELETE refused; the read guard still refusing writes; the isolation checks above; the toggle off; a separate account that never reads the feeds' password; the feeds' account writing, with its notice; a stale `_version`; a record changed since the preview; a run that fails partway and resumes; the stop limits; a second run that changes nothing; undo, and undo after a person's edit; the capability check; a job with an unknown key, an unsettable field or a missing note type; and no secret in any log or output.

## Phases

One commit series per phase, tests and lint green at each.

R1 and W1 to W6 were built on 2 December 2026 and are waiting for the maintainer's review. Where the build departs from this plan, [design.md](design.md) is the contract for what was built and the decision rows in [notes.md](notes.md) say why.

| Phase | Holds | Done when |
| --- | --- | --- |
| **W0** Spec and rules | The live spec, then the `spec.md` snapshot and its diagrams; decisions in `notes.md`; `SECURITY.md`, `CONTRIBUTING.md`, the ground rules in `CLAUDE.md`; the glossary; this plan. | The docs say what the module may write, and the rules cover it. |
| **R1** Read side | `legacy.created_date_note_type` takes one note type's name or a list, read in order: the first note that reads as a date wins. Schema, forms, wizard, page, example feed, design.md, tests. | A feed can read the date from either of two note types. |
| **W1** Boundary | The package, `registry.py`, `WriteClient` and `write_guard`, the `writes:` settings and toggle, the `folio-write` secret, the mock's write endpoints, the isolation tests, `write status`. | Nothing but the write module can write, and the write module can write only what's listed. |
| **W2** Jobs and preview | The job schema and loader, the values file, matching, reference data, the note, field and statistical-code operations for items, the capability check, `write preview`. | A preview of the pilot job against the mock is right, record by record. |
| **W3** Apply and log | The change log, `write apply` with `_version`, the limits, resume and `--limit`, `write log`, the audit lines, the updater's copy of `writes.sqlite`. | A stopped run resumes; a conflict is never overwritten. |
| **W4** Undo and the pilot | `write undo`, an example job with made-up data in `examples/`, and an operator guide (`docs/writes.md`). | The pilot can run. |
| **W5** Holdings and instances | The same operations on holdings and instances, aware of each record's source. | FOLIO-controlled fields change on all three record types. |
| **W6** MARC through quickMARC | `marc_field` for instances and holdings sourced from MARC, after reading quickMARC's source and API. | A MARC field changes through quickMARC against the mock, with the same preview, log and undo. |
| **W7** Speed and query input | Batch upsert with a per-record fallback; `input.query`, a FOLIO query in place of a file. | |
| **W8** Desktop screens | Write screens in the app, set apart from the feed screens, per [wording.md](wording.md). | |
| Later | Patron-data jobs with a second approver; scheduled inbound loads (the roadmap's own phase). | |

The pilot needs items only, so it can run after W4 while W5 and W6 go on.

## The pilot

The pilot library's legacy history load: two staff-only item notes, "Legacy date added" and "Legacy last checkout", on about 5,800 items, from a values file keyed by item ID.

From the operator, before it runs:

1. The values file: its columns, how its dates are written, and where the dates came from.
2. The two item note types, made in FOLIO Settings.
3. A role with the capabilities the job names, and, as recommended, an account that holds only that role.
4. That account's password, stored by the operator with `folio-exchange secret set folio-write`.

Then: preview, read the preview, apply with `--limit 10`, check those ten in FOLIO, apply the rest, and keep the run's ID for undo.

Afterward the collectionHQ feed reads the new notes (R1):

```yaml
legacy:
  created_date_note_type: [Legacy date added, Migrated date]
  last_circ_date_note_type: Legacy last checkout
```

## Open questions

1. **A trial against FOLIO's public Eureka snapshot** would be the first real write. It needs the maintainer's go-ahead, since no test writes to a real tenant.
2. **`--yes` for apply.** Left out so that no script can apply a run unattended. A scheduled inbound load will need an answer.
3. **How long a preview stays valid.** 24 hours here.
4. **The tags `marc_field` may change.** 500 to 599 and 900 to 998 as built. Widen it, or keep it?
5. **Holdings records whose source is MARC.** The build refuses four fields FOLIO itself would accept (`acquisitionMethod`, `receiptStatus`, `retentionPolicy`, `digitizationPolicy`), since a MARC save would undo them. Keep that?
