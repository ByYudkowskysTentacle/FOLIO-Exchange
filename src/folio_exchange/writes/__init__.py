"""The write module: sets per-record values in FOLIO from a file, with a preview, a typed confirmation, a change
log and undo. Deliberately apart from the feeds.

Nothing outside this package imports it, except one lazy import in the ``write`` command of ``folio_exchange.cli``;
recipes, feeds, the runner, the scheduler, the page and the desktop app can't reach it (tests/test_writes_boundary.py
proves it). Feeds keep reading through ``folio_exchange.client.guard()``, which still refuses every write.

It is off until ``writes.enabled: true`` in ``site.yaml``. A FOLIO account of its own is recommended, not required:
without ``writes.username`` it signs in as the feeds' account, and says so. It never deletes, never creates records
or reference data, and never touches user or patron data.
"""
