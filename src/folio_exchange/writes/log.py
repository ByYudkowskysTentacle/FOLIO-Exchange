"""The write module's change log: ``data/writes.sqlite``.

- ``runs``: each preview, apply and undo (who, which account, the digests, counts and outcome);
- ``changes``: each record a run looked at: the operations, before and after of the touched fields only, the
  ``_version`` before and after, its status and a message.

Undo depends on it, so it's never pruned, and the in-place updater copies it with the site. It never holds a
secret, nor a whole record.
"""
from __future__ import annotations

import json
import logging
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..errors import FxError, NewerData, damaged_database
from ..history import History, current_user, newer_words

log = logging.getLogger(__name__)

# writes.sqlite's format (SQLite's user_version), raised only for a change the version before can't read.
FORMAT = 1
KINDS = ("preview", "apply", "undo")
STATUSES = ("planned", "applied", "skipped", "unchanged", "conflict", "failed", "undone")
SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job TEXT NOT NULL, kind TEXT NOT NULL, started TEXT NOT NULL, ended TEXT,
    windows_user TEXT, write_account TEXT, folio TEXT, tenant TEXT,
    job_digest TEXT, values_digest TEXT, folder TEXT, of_run INTEGER,
    counts TEXT, outcome TEXT NOT NULL DEFAULT 'running', message TEXT);
CREATE INDEX IF NOT EXISTS runs_job ON runs(job, started);
CREATE TABLE IF NOT EXISTS changes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run INTEGER NOT NULL REFERENCES runs(id), at TEXT NOT NULL,
    line INTEGER, key TEXT, record_type TEXT NOT NULL, record_id TEXT,
    operations TEXT, before TEXT, after TEXT, version_before INTEGER, version_after INTEGER,
    status TEXT NOT NULL, message TEXT);
CREATE INDEX IF NOT EXISTS changes_run ON changes(run);
CREATE INDEX IF NOT EXISTS changes_record ON changes(record_id);
"""


class WriteLogDamaged(FxError):
    """data/writes.sqlite is damaged."""


def site_audit(history_path: Path, action: str, detail: dict) -> None:
    """A line in the site's audit log (data/history.sqlite) for a preview, apply or undo. The write log has the
    whole run; this is the copy the site's own history shows."""
    try:
        with History(history_path) as h:
            h.audit(None, None, action, detail)
    except (FxError, OSError, sqlite3.Error) as exc:
        log.warning("Couldn't add %r to the site's audit log: %s", action, exc)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _js(value: Any) -> str | None:
    return None if value is None else json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


class WriteLog:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path)
        try:
            found = self.db.execute("PRAGMA user_version").fetchone()[0]
            if found > FORMAT:
                raise NewerData(newer_words(self.path, "write log", found, FORMAT))
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.executescript(SCHEMA)
            if found < FORMAT:
                self.db.execute(f"PRAGMA user_version = {FORMAT}")
            self.db.commit()
        except NewerData:
            self.db.close()
            raise
        except sqlite3.DatabaseError as exc:
            self.db.close()
            if damaged_database(exc):
                raise WriteLogDamaged(f"The write log ({self.path}) is damaged ({exc}). Undo depends on it: restore "
                                      "it from a backup, or from the copy an update made, before writing again.") \
                    from None
            raise

    def close(self) -> None:
        self.db.close()

    def __enter__(self) -> WriteLog:
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def _rows(self, sql: str, params: tuple = ()) -> list[dict]:
        cur = self.db.execute(sql, params)
        names = [d[0] for d in cur.description]
        out = []
        for row in cur.fetchall():
            d = dict(zip(names, row, strict=True))
            for k in ("counts", "operations", "before", "after"):
                if isinstance(d.get(k), str):
                    d[k] = json.loads(d[k])
            out.append(d)
        return out

    # ---------------------------------------------------------------- runs
    def start(self, job: str, kind: str, *, account: str, folio: str, tenant: str, job_digest: str | None = None,
              values_digest: str | None = None, folder: str | None = None, of_run: int | None = None) -> int:
        assert kind in KINDS
        cur = self.db.execute(
            "INSERT INTO runs(job, kind, started, windows_user, write_account, folio, tenant, job_digest, "
            "values_digest, folder, of_run) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (job, kind, _now(), current_user(), account, folio, tenant, job_digest, values_digest, folder, of_run))
        self.db.commit()
        return int(cur.lastrowid)

    def finish(self, run_id: int, outcome: str, counts: dict | None = None, message: str | None = None) -> None:
        self.db.execute("UPDATE runs SET ended=?, outcome=?, counts=?, message=? WHERE id=?",
                        (_now(), outcome, _js(counts or {}), message, run_id))
        self.db.commit()

    def set_folder(self, run_id: int, folder: str) -> None:
        self.db.execute("UPDATE runs SET folder=? WHERE id=?", (folder, run_id))
        self.db.commit()

    def run(self, run_id: int) -> dict | None:
        rows = self._rows("SELECT * FROM runs WHERE id=?", (run_id,))
        return rows[0] if rows else None

    def runs(self, job: str | None = None, limit: int = 50) -> list[dict]:
        if job:
            return self._rows("SELECT * FROM runs WHERE job=? ORDER BY id DESC LIMIT ?", (job, limit))
        return self._rows("SELECT * FROM runs ORDER BY id DESC LIMIT ?", (limit,))

    def runs_of(self, run_id: int, kind: str) -> list[dict]:
        """The runs of ``kind`` made from run ``run_id`` (the applies of a preview, the undos of an apply)."""
        return self._rows("SELECT * FROM runs WHERE of_run=? AND kind=? ORDER BY id", (run_id, kind))

    def fail_unfinished(self) -> int:
        """Runs left 'running' by a process that ended (the lock is held by now, so none is running)."""
        cur = self.db.execute("UPDATE runs SET outcome='stopped', ended=?, message=COALESCE(message, "
                              "'the program ended before the run finished') WHERE outcome='running'", (_now(),))
        self.db.commit()
        return cur.rowcount

    # ---------------------------------------------------------------- changes
    def add(self, run_id: int, record_type: str, record_id: str | None, status: str, *, line: int | None = None,
            key: str | None = None, operations: Any = None, before: Any = None, after: Any = None,
            version_before: int | None = None, version_after: int | None = None, message: str | None = None,
            commit: bool = True) -> None:
        assert status in STATUSES, status
        self.db.execute(
            "INSERT INTO changes(run, at, line, key, record_type, record_id, operations, before, after, "
            "version_before, version_after, status, message) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (run_id, _now(), line, key, record_type, record_id, _js(operations), _js(before), _js(after),
             version_before, version_after, status, message))
        if commit:
            self.db.commit()

    def commit(self) -> None:
        self.db.commit()

    def changes(self, run_id: int, status: str | None = None) -> list[dict]:
        if status:
            return self._rows("SELECT * FROM changes WHERE run=? AND status=? ORDER BY id", (run_id, status))
        return self._rows("SELECT * FROM changes WHERE run=? ORDER BY id", (run_id,))

    def done_in(self, run_ids: list[int], statuses: tuple[str, ...] = ("applied", "unchanged")) -> dict[str, str]:
        """Record ID -> status for records these runs finished with (applied or found already done, by default),
        so a run started again carries on."""
        if not run_ids:
            return {}
        marks = ",".join("?" * len(run_ids))
        smarks = ",".join("?" * len(statuses))
        rows = self.db.execute(f"SELECT record_id, status FROM changes WHERE run IN ({marks}) AND status IN "
                               f"({smarks})", (*run_ids, *statuses)).fetchall()
        return {r[0]: r[1] for r in rows}
