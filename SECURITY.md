# Security policy

FOLIO-Exchange holds a library's FOLIO login and vendor SFTP credentials, and sends library data to outside servers on a schedule. Its write module, when a library turns it on, also changes records in FOLIO. A security problem in it affects every library that runs it, so please report one privately.

## Supported versions

Every release so far is a pre-release. Fixes go to the `main` branch and into the next release, not into earlier ones. Installs from the [installer](installer/README.md) or the guides take `main` unless given a tag. Once there are full releases, this section will say which ones get fixes.

## Reporting a vulnerability

Please don't open a public issue. Report it privately through GitHub: on the repository's **Security** tab, choose **Report a vulnerability**. If that option isn't there, open an issue that asks for a private contact and leave out every detail of the problem.

Include what you found, how to reproduce it (against the mock FOLIO in `tests/mock_folio.py` or one of FOLIO's public reference systems, if you can) and what it could expose. Never send real passwords, keys or patron data, even your own.

We aim to reply within a week, keep you posted while it's fixed, and credit you in the fix unless you'd rather not be named.

## What counts

Anything that could, for example:

- expose a password, token or private key (in files, logs, run history, alerts or the app);
- read patron or user data from FOLIO;
- write to FOLIO from anywhere but the write module: a feed, a recipe, the scheduler, the browser page or the app;
- make the write module do more than [its rules](#the-write-module) allow, or get around its preview, its version check or its change log;
- send files to a destination the library didn't set up, or log in to an SFTP server whose key isn't the one pinned for it;
- get a delivery past the first-delivery or layout-change hold, or the checks that block a run;
- let another user or a web page on the same computer use the local browser page or the desktop app;
- let a shared recipe run code or change where files go.

## The write module

Feeds only read from FOLIO. One separate part, the write module, changes records, and only under the rules below. It's part of every release from 0.4.0 ([guide](docs/writes.md), [plan](docs/writes-plan.md)), and stays off until a library turns it on. A way around any of these rules is a vulnerability.

**What it may write**

- Items, holdings and instances that already exist: notes, statistical codes and a short list of plain fields, through a fixed list of FOLIO calls. MARC content changes only through quickMARC.
- It never creates or deletes a record, never creates reference data, never changes an item's status or barcode, and never reads or writes patron or user records.

**How it's held to that**

- It's off until an admin turns it on for a site (`writes.enabled`).
- It should sign in with a FOLIO account of its own, which holds only the capabilities its jobs need and has its own keyring entry. That's recommended, not required: when it uses the feeds' account, every preview and confirmation says so.
- It has its own client and its own list of allowed calls, with no delete. The feeds' client still refuses every write, and recipes, feeds, the runner and the scheduler can't load the write module.
- A write job is data, like a recipe: no code, and it can't name a path, only a record type and a field from a fixed list.
- A run is a preview first, which changes nothing. Applying is a separate step that applies exactly that preview, after a typed confirmation, and refuses when the job, its values file or the FOLIO address changed since.
- Every save carries FOLIO's version number for the record, so a run never overwrites someone else's edit, and a record changed since the preview is skipped.
- A rate limit, a cap on records and on errors, and a stop at the first refused permission.
- Every change is logged with before and after and the Windows user, and a run can be undone from that log.

**What it guards against**

| Threat | Guard |
| --- | --- |
| A feed, a recipe or a scheduled run is made to write | A separate package, client and allowlist; the read guard is unchanged; tests check that nothing else loads the write module |
| A wrong or altered job or values file changes records nobody meant to | The preview shows every change; apply is bound to that preview by digests; a cap on records; undo |
| A run overwrites an edit staff made in the meantime | FOLIO's version check on every save; a changed record is skipped and reported |
| The write account is stolen, or holds too much | The capabilities a job needs are named before a run, so the account can hold only those; the password is only in the keyring or the environment. With the recommended separate account, the feeds' account never holds a write capability |
| A run goes wrong partway | Stop limits; the change log; a rerun carries on where it stopped; undo |
| Patron data is read or changed | Patron and user paths are refused before any request is sent, and a job can't name them |
| A job file from somewhere else runs code or reaches another path | Jobs are checked against a schema and hold no code; an ID in a path must be a UUID |
| A run is applied unattended | Apply asks for a typed confirmation and has no flag to skip it |

It doesn't guard against a values file that's wrong but looks right to the person who approves it, or against someone who can sign in to Windows as the operator: that person can already run every feed. A library that lets the feeds' account write gives up one layer: that account's password then opens write access to anything else that learns it, though feeds themselves still can't write.

## Testing safely

Test against the mock FOLIO, FOLIO's public reference systems, or a tenant and SFTP server you own. Test the write module against the mock FOLIO or a tenant you own, never one that others rely on. Don't test against another library's FOLIO tenant or a vendor's servers without their permission.
