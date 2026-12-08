# FOLIO-Exchange documentation

## For library staff

- [Windows installer](../installer/README.md) – install FOLIO-Exchange on a library PC, update it or remove it.
- [Dry-run guide](dry-run.md) – try FOLIO-Exchange against your own FOLIO tenant without sending anything to a vendor, then go on to the first real delivery and to updates.
- [collectionHQ setup guide](https://github.com/ByYudkowskysTentacle/cHQ-FOLIO-Exchange-Recipe/blob/main/docs/setup.md) and [file layout](https://github.com/ByYudkowskysTentacle/cHQ-FOLIO-Exchange-Recipe/blob/main/docs/layout.md) – every step to a live collectionHQ Academic feed, and what its files hold. They live in cHQ FOLIO Exchange Recipe, the home of that recipe.
- [Changing FOLIO records with a write job](writes.md) – the operator guide to the write module: turning it on, writing a job and its values file, reading a preview, applying it and undoing a run.

## For vendors and recipe authors

- [What a recipe holds](spec.md#what-an-integration-recipe-holds) – the shared recipe and a library's local settings, in brief.
- [Recipes in the build design](design.md#recipes) – the full recipe and feed file format, and the versioning rules.
- [`examples/`](../examples/) – a commented site and feed file. The JSON Schemas in [`src/folio_exchange/schemas/`](../src/folio_exchange/schemas/) let an editor check them.

## For developers and contributors

- [Contributing](../CONTRIBUTING.md) – setup, tests, ground rules and how to send a change.
- [Build design](design.md) – the v1 build contract: files, modules, the command line and tests.
- [Wording guide](wording.md) – how text in the desktop app should read.
- [Security policy](../SECURITY.md) – how to report a security problem privately.
- [Release checklist](updates-plan.md#release-checklist) – how the maintainer makes a release that installs can update to, with [`tools/release.py`](../tools/release.py): `prepare` makes the source zip and `SHA256SUMS` from the tag, the maintainer signs `SHA256SUMS` offline as [Signing a release](updates-plan.md#signing-a-release) says (the offline computer, the backup, each step, and what to do if the key is lost or stolen), and `verify` checks the signed folder with the app's own code before anything is attached.

## Direction and status

- [Spec sheet](spec.md) – goals, who it's for, the feeds it aims to cover, requirements, safety rules and roadmap. It's a snapshot of a working copy; the working notes have the current status.
- [Working notes](notes.md) – where things stand, the decisions so far and why, and what's been learned about FOLIO and collectionHQ.
- [Desktop app plan](desktop-plan.md) – why and how a Windows app replaces the browser page, in phases D1 to D8.
- [In-app updates plan](updates-plan.md) – how the app tells a library that a new version is out (U0, built) and will install it after a yes, in phases U0 to U3 (D7 of the desktop plan), with the release checklist.
- [Updating in place](updates-inplace.md) – an update route for installs made by `install.ps1`, without the one-file installer or code signing: a signed download, a new program folder built beside the old one, and a swap that puts the old one back if anything fails.
- [Services and destinations plan](services-plan.md) – a proposal, not started, to make the services a library sends data to, and the places they receive it, objects of their own, in phases S1 to S5.
- [Write module plan](writes-plan.md) – the one part of FOLIO-Exchange that writes into FOLIO: per-record changes from a file, with a preview, a change log and undo, kept apart from feeds, in phases W0 to W8.
- [Improvement plan](improvement-plan.md) – the work planned after the October 2026 review, in batches, with what's done.

## History

- [Design and function review, 27 October 2026](review-2026-10-27.md) – the first full review's 71 verified findings, kept as a record.
- [Second review round, 27 October 2026](review-2026-10-27-round-2.md) – 19 findings in areas the first round covered thinly, all fixed.

## Terms

- **Site** – a folder that holds one FOLIO tenant's connection settings, its feeds, a local cache, run history and alerts.
- **Feed** – one scheduled export to one vendor, set up from a recipe plus the library's own choices.
- **Recipe** – a vendor's file layout, shared and versioned, such as `chq-academic@^1.0`. A recipe is declarative: it holds no code.
- **Custom recipe** – a recipe a library builds for itself in the desktop app, from nothing or from a copy of an installed one, for a vendor that has published none. It stays on the site and can be changed there.
- **Service** – a third-party platform the library sends data to, such as collectionHQ.
- **Destination** – where a service receives the data: today an SFTP server, folder and account, or a local folder.
- **Dry run** – a run that builds and checks files but sends nothing: a feed with no delivery set up yet, or `run --no-deliver`.
- **Held delivery, release** – the first delivery to a destination, or the first after a change to the files' layout, waits until a person reviews and releases it.
- **The page, the app** – the local browser page (`folio-exchange ui`) and the desktop app (`folio-exchange-app`) that is to replace it.
- **collectionHQ (cHQ)** – a collection-analysis service for libraries, and the first vendor FOLIO-Exchange sends files to.
- **cHQ FOLIO Exchange Recipe** – the repository that holds the collectionHQ Academic recipe and its setup guide. It was called FOLIOHQ until 28 October 2026.
- **The legacy tool** – folio-chq-extract, the original collectionHQ-only tool (phase 0), retired on 8 Dec 2026. It was the fallback until FOLIO-Exchange's first delivery, and was then removed from the `legacy/` folder of cHQ FOLIO Exchange Recipe; its last version is in that repository's commit 18b9767.
- **Byte parity** – the recipe and the legacy tool writing identical files from the same data, which that repository's CI checked while the tool was kept.
- **Eureka, Okapi** – FOLIO's newer and older platforms. FOLIO-Exchange targets Eureka; Okapi works only where the same code covers both.
- **Kong** – the API gateway in front of Eureka-based FOLIO. Its address is the FOLIO API address FOLIO-Exchange connects to.
- **SRS** – Source Record Storage, where FOLIO keeps MARC records.
- **HRID** – the short, human-readable ID FOLIO gives each instance, holdings record and item.
- **999 ff $i** – the MARC field where FOLIO stores an instance's UUID. collectionHQ links items to bibs on it.
- **ECS** – Enhanced Consortial Support, FOLIO's setup for consortium member tenants that share records from a central tenant.
- **Flower release** – FOLIO's named releases (Sunflower, Trillium and so on), about two a year.
- **Phases and gates** – the roadmap in the [spec sheet](spec.md#roadmap). Gate 1 is collectionHQ accepting a library's first delivery; gate 2 is a second vendor's recipe that needs no core code change.
- **The pilot library** – the first library setting up FOLIO-Exchange. It isn't named in these docs.
- **Batches 1 to 5, D1 to D8, U0 to U3, W0 to W8** – work packages in the [improvement plan](improvement-plan.md), the desktop app's phases in its [plan](desktop-plan.md), the in-app updates' phases in [theirs](updates-plan.md), and the write module's in [its plan](writes-plan.md), where R1 is a small change to how feeds read legacy notes.
- **Release key** – the project's Ed25519 key pair. The maintainer keeps the private half offline and signs each release's `SHA256SUMS` with it; the public half, in `updates.RELEASE_KEY`, checks that signature before an update installs.
- **The tray** – the FOLIO-Exchange icon in the Windows taskbar's notification area. It shows each watched site's feeds and tells you when a scheduled run is held, blocked or fails, with no window open.
- **Write module** – the separate part of FOLIO-Exchange that changes records in FOLIO. Feeds never write; the write module is off until an admin turns it on for a site.
- **Write job** – one set of changes, as a YAML file: the record type, the key that matches each record, the operations and the values file. Like a recipe, it holds no code.
- **Values file** – the CSV a write job reads, with one row per record: the match key and the values to set.
- **Preview, apply** – a write run's two steps. Preview works out every change and saves it without touching FOLIO; apply makes exactly those changes after a typed confirmation.
- **Write run** – one preview, apply or undo of a write job. Each has its own folder under the site's `write-runs/` and its own entry in the change log.
- **Change log** – the write module's record of every change it made, with the value before and after. It's kept in the site's `data/writes.sqlite`.
- **Undo** – reversing one write run's own changes from the change log. Edits staff made since are left alone.
- **Write account** – the FOLIO account the write module signs in with. One of its own is recommended, apart from the read-only account feeds use.
- **Version check (`_version`)** – FOLIO's optimistic locking: a save must carry the record's current version number, so it can't overwrite a change someone else made in between.
- **quickMARC** – FOLIO's MARC editor and its API. Records whose source is MARC change through it, not through the inventory record.
- **Bulk Edit, Data Import** – FOLIO's own tools for changing many records and for loading files. The write module covers what they don't: a different value on each record, with a preview and undo.
