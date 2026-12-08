# CLAUDE.md

Guidance for Claude Code (and humans) working in this repository.

## What this is

FOLIO-Exchange is an open-source platform, with v1 in development, for scheduled data exchanges between the FOLIO library services platform and vendor platforms. collectionHQ comes first; OCLC, other analytics tools and discovery layers are candidates after it. Each feed is a declarative **recipe**: a shared, versioned layout plus a library's local settings. Staff set feeds up and run them without code.

Start with:
- `docs/spec.md`: the spec sheet (goals, roles, catalogue, requirements, recipe format, safety, roadmap, open questions).
- `docs/design.md`: the v1 build contract – site and feed files, recipe format, every module's signatures, the CLI, testing, and what is deliberately left out. Keep code and this file in step in the same change.
- `docs/writes-plan.md`: the plan for the write module, the one part that writes into FOLIO – its boundary, write jobs, preview and apply, the change log and undo, and phases W0 to W8.
- `docs/notes.md`: decisions so far, lessons from folio-chq-extract, collectionHQ and FOLIO facts, and next steps.
- `docs/wording.md`: how the desktop app's text reads – voice, habits to avoid, and the rules for control names, label in name and safety facts. Follow it for any text you add or change in the app.
- `docs/README.md`: the docs index by reader, and the glossary of terms. Add new docs and terms there.
- `CONTRIBUTING.md` and `SECURITY.md`: the ground rules and conventions below, written for outside contributors, and how to report a vulnerability. Keep them in step with this file.

Code lives in `src/folio_exchange/` (bundled recipes in `recipes/<id>/<version>.yaml`, JSON Schemas in `schemas/`). Run the tests with `.venv/Scripts/python -m pytest -q` and lint with `.venv/Scripts/ruff check .` (dev setup: `py -3.12 -m venv .venv`, then `.venv/Scripts/python -m pip install -c constraints.txt -e ".[dev,desktop]"`; Qt needs a python.org Python).

## The live spec

The editable spec is a Claude Docs document owned by the maintainer: https://claude.ai/artifact/JiPszXhwh6zTMTRP8xzf5Q. Read and edit it through the Claude Docs connector, never by web fetch. `docs/spec.md` is a snapshot of it. After changing the live copy, refresh the snapshot and its two diagrams in `docs/images/`.

## Relation to cHQ FOLIO Exchange Recipe

[cHQ FOLIO Exchange Recipe](https://github.com/ByYudkowskysTentacle/cHQ-FOLIO-Exchange-Recipe) (called FOLIOHQ until 28 Oct 2026) is the home of the collectionHQ Academic recipe and its setup guide. Its `recipes/chq-academic/` is the source of the bundled `src/folio_exchange/recipes/chq-academic/`: change the recipe there first, then copy the folder here unchanged (its tests fail when the two differ). Its `docs/setup.md` and `docs/layout.md` are the collectionHQ documentation; keep commands and behaviour they describe in step with this code.

Its original tool, `folio-chq-extract` (phase 0), was retired on 8 Dec 2026, after FOLIO-Exchange's first real delivery. It's no longer a fallback, all development goes into FOLIO-Exchange, and a change to the files doesn't have to match the old tool. FOLIO-Exchange's client, sync and cache, field registry, MARC and delimited builders, delivery and credentials were adapted from it and are this project's own code now (see `NOTICE.md`). That repository has removed `legacy/`; its CI compares the recipe's files byte for byte with saved copies in its `tests/expected/`, using FOLIO-Exchange's main branch, so a deliberate change to the files means updating those copies there.

cHQ FOLIO Exchange Recipe's `CLAUDE.md` lists the FOLIO API facts that code depends on.

## Ground rules

- **Eureka first.** Okapi-based FOLIO keeps working only while the same code serves both; no Okapi-only fixes, features or tests.
- **Never read or export patron data** unless a recipe declares it and an admin approves it. Do not add user or patron endpoints casually.
- **Feeds never write to FOLIO.** `client.guard()` and `reads.py` stay read-only. Only the write module (`src/folio_exchange/writes/`) writes: through its own client and allowlist, off until `writes.enabled`, with an account of its own recommended (not required). Recipes, feeds, the runner, the scheduler, the page and the app's feed screens never import it. No DELETE, no creating records or reference data, no patron or user records. Do not weaken preview-then-apply, the `_version` check, the change log or undo.
- **Never write to a real tenant.** Tests write only to the mock FOLIO. The operator runs `write preview`, `write apply` and `write undo` against their own tenant; read only the output.
- **Secrets** come only from environment variables or the OS keyring. The one exception is an SFTP private key saved from the page or the desktop app: too large for Credential Manager, it is a file in the site's `keys` folder that only the Windows user can read. Never put secrets in recipes, config, logs, commits or chat. Tests never touch the real keyring.
- **Signing in:** do not sign in to a production service (FOLIO tenant, vendor SFTP) with a password yourself. Give the person a command to run, and read only its output.
- **This repo is public.** Never commit credentials, a library's site files (`site.yaml`, `feeds/`, `keys/`), `config.yaml`, `.env`, cache data, output files, a write job's values file or its run folders, or personal names and emails. Commits use the GitHub noreply address.
- **Recipes and write jobs stay declarative:** no executable code in either.

## Conventions (carried over from folio-chq-extract)

- Python 3.10+, type hints, small modules, no heavy dependencies without reason.
- Tests run offline against a mock FOLIO; every bug fix gets a regression test.
- Docs style: use en dashes ( – ) for asides, never em dashes.
- App text style: plain US English with contractions, brief, per `docs/wording.md`.
