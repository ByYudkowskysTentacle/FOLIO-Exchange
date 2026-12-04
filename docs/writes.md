# Changing FOLIO records with a write job

_The operator guide to the write module, for staff who load values into FOLIO from a file. [writes-plan.md](writes-plan.md) is the plan behind it and [design.md](design.md) the build contract._

Everything else in FOLIO-Exchange reads FOLIO. The write module changes it: a **write job** sets values on item, holdings or instance records from a file you prepared, after you've read a preview of every change and typed the job's name. Each change is logged, and a run can be undone.

It's off until you turn it on, and the feeds never use it.

## Before the first job

1. **A FOLIO account for writing (recommended).** Ask your FOLIO administrator for an account made only for this, with a role that holds just what your jobs need (below). Then the account your feeds read with never needs write permissions. Without one, jobs write as the feeds' account, which then needs the permissions below too, and every preview, apply and undo says so.
2. **Its password**, stored on this computer by you, as the Windows user who'll run the jobs:

   ```
   folio-exchange secret set folio-write
   ```

   Or set `FOLIO_WRITE_PASSWORD` in the environment. The password never goes in a file. Without an account of its own, the feeds' password is used, from wherever the feeds get it.
3. **Turn writing on** in `site.yaml`:

   ```yaml
   writes:
     enabled: true
     username: fx-writer          # the account made for writing; left out, the feeds' account writes
   ```

   The other settings, `max_per_second` (5), `preview_valid_hours` (24) and `check_permissions` (true), rarely need changing.
4. **Check it:**

   ```
   folio-exchange write status
   ```

   It names the write account, says where its password comes from, and lists anything still missing.

### What the account needs

Each job needs to read and write its record type and to read the reference data it names. `write preview` checks this before it reads any record, and names any permission the account lacks along with the capability Eureka calls it. The check reads FOLIO's own list of what the account may do. If the account does hold a permission the check says is missing, that list is incomplete: set `check_permissions: false` under `writes` in `site.yaml` and preview again. The preview then only mentions it, and FOLIO still refuses anything the account may not do. For a job that adds item notes from a file keyed by item ID:

| Permission | Eureka capability |
| --- | --- |
| `inventory-storage.items.item.get` | `inventory-storage_items_item.view` |
| `inventory-storage.items.item.put` | `inventory-storage_items_item.edit` |
| `inventory-storage.item-note-types.collection.get` | `inventory-storage_item-note-types_collection.view` |

Matching by HRID or barcode adds the record type's collection read (`inventory-storage.items.collection.get` for items). Holdings use `inventory-storage.holdings.item.get` and `.put`; instances use `inventory.instances.item.get` and `.put`.

## A job

A job is a file in the site's `write-jobs` folder. `examples/write-jobs/legacy-history.yaml` is a full one, with comments:

```yaml
job: legacy-history                 # the same as the file's name
title: Legacy history notes
record_type: item                   # item, holdings or instance
match:
  key: id                           # id, hrid or barcode (barcode: items only)
  column: item_id
input:
  file: inputs/legacy-history.csv
operations:
  - add_note:
      type: Legacy date added       # a note type made in FOLIO Settings first
      from: date_added
      staff_only: true
      check: date
limits:
  max_records: 6000
  max_errors: 10
```

Each operation takes its text `from` a column of the values file, or one `value` for every record:

| Operation | Does |
| --- | --- |
| `add_note` | Makes sure the record has a note of that type with that text. Notes are staff only unless the job says `staff_only: false`. |
| `replace_note` | Makes the record's notes of that type exactly this one. |
| `remove_note` | Removes the notes of that type with that text, or with no `from` or `value`, every note of that type. |
| `set_field` | Sets a field the record type allows, such as an item's `volume`, `copyNumber` or `temporaryLoanTypeId` (by the loan type's name). |
| `add_statistical_code` | Makes sure the statistical code (by its code or name) is on the record. |
| `marc_field` | Adds, replaces or removes one local field in the MARC record of an instance or holdings record, through quickMARC. See "MARC fields" below. |

An empty cell means nothing for that record. It never clears a value or removes anything.

Running an operation twice changes nothing the second time, so a job can safely be run again.

`check: date` refuses a record whose text your feeds wouldn't read as a date. When the dates aren't written as `1998-03-15`, add `date_format` as in a feed's legacy settings, such as `date_format: '%m/%d/%Y'`.

Some fields can never be set: an item's status and barcode, any ID or HRID, anything FOLIO works out itself, and the links between records. On a holdings record or instance whose source is MARC, fields that come from the MARC record can't be set either; change those in the MARC record.

### MARC fields

`marc_field` changes the MARC record behind an instance or holdings record whose source is MARC, the same way a cataloger's save in quickMARC does:

```yaml
operations:
  - marc_field:
      tag: 590                      # 500 to 599 or 900 to 998
      action: add                   # add, replace or remove
      from: local_note
      indicators: [' ', ' ']        # optional; blank unless you say
      subfield: a                   # optional; a unless you say
```

- `add` makes sure the record has that field with that text.
- `replace` makes it the record's only field with that tag.
- `remove` removes the fields with that tag and text, or with no `from` or `value`, every field with that tag.

Only local notes and fields can be changed: 500 to 599 and 900 to 998. A job with `marc_field` holds only `marc_field` operations; put changes to FOLIO fields in a job of their own. A record whose source isn't MARC is refused, and so is one with no MARC record in FOLIO.

The write account needs `marc-records-editor.item.get` and `marc-records-editor.item.put`, and can read the record type. It doesn't need to write instances or holdings records directly. Preview, apply, undo and the log work as for any job. After each save, apply reads the record back to see the change in it, since quickMARC's answer alone doesn't say it's saved. If the record then holds something other than what was sent, the change isn't logged as applied: it stays `unconfirmed`, and the next run logs it as one to check in FOLIO.

### The values file

CSV with a header row, saved as UTF-8 (Excel's "CSV UTF-8" is fine). One row per record, with the key in the column `match.column` names. The preview stops, naming the line the row starts on, when a key is blank or listed twice, a column the job reads is missing, or there are more rows than `max_records`.

Reference data is looked up by name: note types, statistical codes, loan types. A name that isn't in FOLIO, or that two records share, stops the preview. Make it in FOLIO Settings first; the write module never creates reference data.

## Preview, apply, undo

**Preview** reads every record and works out each change. It changes nothing.

```
folio-exchange write preview legacy-history
```

It says how many records will change, how many are already done and how many can't be matched, and writes the details to `write-runs/legacy-history/<date-time>/`. Open `preview.csv` in a spreadsheet: one row per row of your file, with what will change, before and after, or why nothing will.

**Apply** applies the newest preview, after you type the job's name (at the keyboard; apply and undo won't take it from a file or a script):

```
folio-exchange write apply legacy-history --limit 10
```

Start with `--limit 10`, check those records in FOLIO, then apply the rest with the same command and no `--limit`. A run that stops, for any reason, carries on from where it stopped when you run it again. After an undo, the same command applies the undone records again.

Apply won't use a preview when the job file, the values file, the FOLIO address or the write account has changed since, or the preview is more than 24 hours old. Preview again then.

For each record, apply reads it again first. A record someone changed since the preview is skipped, never overwritten. If someone saves it in the moment between, apply reads it again and tries once more, then skips it. The run stops after `max_errors` failures, after five failures in a row, at the first refusal from FOLIO, or when you press Ctrl+C (it finishes the record in hand first; a second Ctrl+C stops at once). Run the same command again to try the records that didn't save; preview again to include the ones that changed. Only one write run at a time works on a site; feeds keep running meanwhile.

Each change is written to the log just before it's sent to FOLIO. If a run is cut off in the middle of a save (the computer shuts down, or you press Ctrl+C twice), or FOLIO never confirms one, the log shows that change as `unconfirmed`. A save whose answer was lost and that hadn't shown when apply read the record back stays `unconfirmed` too, since a slow FOLIO can finish it a moment later. The next `write apply` or `write undo` reads that record back first and says what it found: saved, or not saved. A save that hasn't shown is only taken as not saved 10 minutes after it was sent, and isn't sent again before then. You don't need to do anything else. If the record can't be read then (FOLIO refuses it, or is busy), it says so and stays `unconfirmed` until a later run can read it; the run carries on with the other records. Check that record in FOLIO.

**Undo** reverses one apply run's own changes:

```
folio-exchange write log
folio-exchange write undo 12
```

It shows a preview of what it will change back, then asks for the job's name. Notes the run added are removed, notes it removed come back where they were (every one, when several read the same), a MARC field the run added comes out and the ones it removed or replaced come back in their old order, and a field goes back to its old value only if it still holds the run's value. Anything someone changed since is left as it is, and the preview says so. An apply done in two parts (`--limit`, then the rest) is two runs, each undone on its own.

## The log

```
folio-exchange write log
folio-exchange write log 12
folio-exchange write log 12 --csv > run-12.csv
```

Every preview, apply and undo is a numbered run in `data/writes.sqlite`, with who ran it, as which account, and for each record what changed before and after. It works while writing is off. Keep the log: undo depends on it. It's never pruned, and an update copies it along with the site. Each run also adds a line to the site's activity log.

## The pilot

The first job is the pilot library's legacy history load: two staff-only item notes, "Legacy date added" and "Legacy last checkout", on about 5,800 items, from a file keyed by item ID. Before it runs, the operator needs:

1. the values file, with how its dates are written and where they came from;
2. the two item note types, made in FOLIO Settings;
3. the write account, with a role holding the three permissions above;
4. its password, stored with `folio-exchange secret set folio-write`.

Then: preview, read `preview.csv`, apply with `--limit 10`, check those ten in FOLIO, apply the rest, and note the run numbers in case of undo. Afterward the collectionHQ feed reads the new notes:

```yaml
legacy:
  created_date_note_type: [Legacy date added, Migrated date]
  last_circ_date_note_type: Legacy last checkout
```

## What it never does

- Write while `writes.enabled` is false, or as the account your feeds use without saying so.
- Delete a record, create one, or create reference data.
- Change a MARC field other than a local one (500 to 599, 900 to 998), or change MARC anywhere but through quickMARC.
- Read or write user or patron data.
- Apply anything without a preview and your typed confirmation; there's no `--yes`, and the job's name has to be typed at the keyboard, not sent from a file or a script.
- Send a change a second time without reading the record first.
- Keep a password anywhere but the system keyring or the environment.
