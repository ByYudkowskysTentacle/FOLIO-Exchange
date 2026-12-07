"""The pipeline for a feed: sync, build, check, hold or deliver, record, alert.

Every run gets a folder ``out/<feed>/<YYYYMMDD-HHMMSS>`` with its files and
``run-report.json``, a row in the run history, and (when it ends badly, or on the
site's alert setting) an alert. Nothing here ever reads, logs or reports a secret.
"""
from __future__ import annotations

import dataclasses
import json
import logging
import sqlite3
import traceback
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import __version__, checks, credentials, delivery, notify, schedule
from .build import BuildReport, build, legacy_warnings
from .cache import Cache
from .client import FolioClient, FolioError, LoginFailed, tls_verify
from .config import BUNDLED_RECIPES, Site, read_yaml
from .dates import now_utc
from .errors import (
    ConfigError,
    DeliveryError,
    DeliveryLoginRefused,
    FxError,
    LockBusy,
    SafetyCheckFailed,
    damaged_database,
)
from .history import History, current_user, file_digest
from .lock import RunLock
from .recipe import (
    Feed,
    collision_with,
    feed_paths,
    key_text,
    layout_changes,
    layout_signature,
    load_all,
    recipe_digest,
)
from .sync import Syncer, reads_to_sync

log = logging.getLogger(__name__)

UPGRADE_META = "upgrade:"            # history meta: upgrade:<feed> = {"to": version, "changes": [...]}
SETTINGS_AUDITED = "settings_audited"  # history meta: set once the first settings audit stored its snapshots
CODES = {"success": 0, "built": 0, "preview": 0, "blocked": 2, "held": 2, "failed": 1}
RELEASABLE = {"held", "blocked", "built"}


@dataclass
class RunOptions:
    full: bool = False
    no_deliver: bool = False
    skip_sync: bool = False
    force: bool = False
    trigger: str = "manual"


@dataclass
class RunResult:
    feed: str
    status: str
    code: int
    run_dir: Path | None
    report: dict = field(default_factory=dict)


def as_dict(obj) -> dict:
    if dataclasses.is_dataclass(obj):
        return {f.name: (dict(v) if isinstance(v := getattr(obj, f.name), dict) else v)
                for f in dataclasses.fields(obj)}
    return dict(obj)


def worst_code(results: list[RunResult]) -> int:
    codes = {r.code for r in results}
    return 1 if 1 in codes else 2 if 2 in codes else 0


def client_for(site: Site) -> FolioClient:
    f = site.folio
    return FolioClient(
        f["base_url"], f["tenant"], f["username"], site.folio_password() or "",
        timeout=float(f["timeout_seconds"]), max_retries=int(f["max_retries"]), verify_tls=tls_verify(f, site.root),
    )


def _new_run_dir(base: Path, prefix: str = "", hist: History | None = None) -> Path:
    """A new run folder named by the UTC time. Names are never reused, even after an old folder was pruned
    (history still names it), and runs within one second get -02, -03 ... so names sort oldest first."""
    stamp = now_utc().strftime("%Y%m%d-%H%M%S")
    path = base / f"{prefix}{stamp}"
    n = 1
    while path.exists() or (hist is not None and hist.run_by_dir(path) is not None):
        n += 1
        path = base / f"{prefix}{stamp}-{n:02d}"
    return path


def _write_report(run_dir: Path | None, report: dict) -> None:
    """Write run-report.json. A file that can't be written (a full disk, a locked file) is logged and never
    stops the caller: the history row, which holds the same report, must still be finished, or a run whose files
    were sent would stay `running` and the next pass would fail it and send them again."""
    if run_dir is not None and run_dir.exists():
        try:
            (run_dir / "run-report.json").write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
        except OSError as exc:
            log.warning("Couldn't write run-report.json in %s (%s). The run history still has the report.",
                        run_dir, exc)


def _major(version: str | None) -> str | None:
    return str(version).split(".", 1)[0] if version else None


def hold_reason(hist: History, feed: Feed, source: str | None = None) -> str | None:
    """Why the next delivery must wait for a person, or None. A first delivery to a destination, the first
    after a major recipe version change, the first whose layout differs from the last delivery to that
    destination, and the first from another FOLIO (``source``, as ``folio_source`` gives it) are held. A
    delivery recorded before layouts or sources were kept has none: that alone never holds."""
    dest = delivery.destination_key(feed.delivery)
    last = hist.last_delivered(feed.name, dest)
    if last is None:
        return f"first delivery to {dest}"
    reasons = []
    before = last.get("folio_source") or (last.get("report") or {}).get("folio_source")
    if source and before and source != before:
        reasons.append(f"first delivery from FOLIO {source}; the last came from {before}")
    if _major(last.get("recipe_version")) != _major(feed.recipe.version_str):
        reasons.append(f"first delivery on recipe {feed.recipe.ref} (the last delivery used version "
                       f"{last.get('recipe_version')})")
        reasons += upgrade_review(hist, feed)
    note = layout_note(last, layout_signature(feed))
    if note:
        reasons.append(note)
    return "; ".join(reasons) or None


def upgrade_review(hist: History, feed: Feed) -> list[str]:
    """What `upgrade` found the new major version changes in the feed's settings, when it moved to this major."""
    try:
        stored = json.loads(hist.get_meta(f"{UPGRADE_META}{feed.name}") or "{}")
    except ValueError:
        return []
    if _major(stored.get("to")) != _major(feed.recipe.version_str) or not stored.get("changes"):
        return []
    return ["the new version changes: " + "; ".join(map(str, stored["changes"]))]


def layout_note(last: dict | None, layout: object) -> str | None:
    """What changed in the files' layout since the delivery ``last``, or None when nothing did, or when either
    side has no recorded layout (runs from before layouts were kept)."""
    before = ((last or {}).get("report") or {}).get("layout")
    if not isinstance(before, dict) or not isinstance(layout, dict):
        return None
    changes = layout_changes(before, layout)
    if not changes:
        return None
    when = _local((last or {}).get("started"))
    return f"the files' layout changed since the last delivery on {when}: " + "; ".join(changes)


def _local(iso: str | None) -> str:
    try:
        return datetime.fromisoformat(str(iso)).astimezone().strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return str(iso)


def next_step(feed: Feed, status: str, run_dir: Path | None) -> str:
    where = f" {run_dir}" if run_dir else ""
    if status == "held":
        return f"Check the files in{where}, then run: folio-exchange release {feed.name}"
    if status == "blocked":
        return (f"Look at the files and the reason above. If they are right to send as they are, run: "
                f"folio-exchange release {feed.name}")
    if status == "failed":
        return f"Fix the problem above, then run: folio-exchange run {feed.name}"
    if status in ("built", "success") and not feed.delivers:
        return (f"Dry run: nothing was sent. The files are in{where}; `folio-exchange history {feed.name}` "
                "lists the runs. This feed has no delivery set up yet: when the vendor's details are ready, run "
                "`folio-exchange init` again and choose how the files are delivered.")
    if status == "built":
        return f"To send these files, run: folio-exchange release {feed.name}"
    return ""


# ------------------------------------------------------------------ alerts
def alert(site: Site, feed: str | None, status: str, text: str, *, force: bool = False) -> list[str]:
    if not force and not notify.should_alert(site.alerts, status):
        return []
    subject = f"FOLIO-Exchange [{site.name}]{f' {feed}' if feed else ''}: {status.upper()}"
    sent = notify.send(site.alerts, subject, text, account=site.name)
    if not sent and status != "test" and notify.has_channel(site.alerts):
        _keep_unsent(site, subject, text)          # a test is for the person waiting on it, never for later
    return sent


UNSENT = "unsent_alerts"          # history meta: alerts no channel took, sent again by a later pass
UNSENT_KEEP = 20


def _keep_unsent(site: Site, subject: str, text: str) -> None:
    """Keep an alert that no channel took, to send on a later pass. Never raises: when the history cannot be
    written (perhaps why the pass failed), only the copy is lost."""
    try:
        with History(site.history_path) as hist:
            kept = _unsent(hist)
            kept.append({"subject": subject, "text": text, "raised": now_utc().isoformat(timespec="seconds")})
            hist.set_meta(UNSENT, json.dumps(kept[-UNSENT_KEEP:]))
    except (sqlite3.Error, OSError, FxError) as exc:       # FxError: a damaged history, or a newer version's
        log.warning("Could not keep the unsent alert to send later: %s", type(exc).__name__)


def _unsent(hist: History) -> list[dict]:
    try:
        kept = json.loads(hist.get_meta(UNSENT) or "[]")
    except ValueError:
        return []
    return [a for a in kept if isinstance(a, dict)] if isinstance(kept, list) else []


def resend_alerts(site: Site, hist: History) -> int:
    """Send the alerts that could not be sent before, oldest first, each saying when it was first raised. Stops
    at the first that still fails (the channel is still out of reach). Returns how many were sent.

    Each is taken off the list in history before it is sent, and put back if the send fails, so a history that
    cannot be written (a full disk) sends nothing rather than the same alerts again on every pass."""
    if not notify.has_channel(site.alerts):
        return 0
    done = 0
    while kept := _unsent(hist):
        a, rest = kept[0], kept[1:]
        try:
            hist.set_meta(UNSENT, json.dumps(rest) if rest else None)
        except sqlite3.Error as exc:
            log.warning("Could not update the alerts kept to send later, so none is sent now: %s",
                        type(exc).__name__)
            break
        subject = str(a.get("subject"))
        if subject.endswith(": TEST"):
            continue                                   # kept by an older version; a test is never sent late
        text = f"First raised {_local(a.get('raised'))}, when it could not be sent.\n{a.get('text', '')}"
        if not notify.send(site.alerts, subject, text, account=site.name):
            try:
                hist.set_meta(UNSENT, json.dumps([a, *_unsent(hist)][-UNSENT_KEEP:]))
            except sqlite3.Error as exc:
                log.warning("Could not keep the unsent alert to send later: %s", type(exc).__name__)
            break
        done += 1
    return done


def start_pass(site: Site, hist: History) -> None:
    """What every pass does first, with the run lock held: send the alerts that could not be sent before, and
    mark runs left 'running' by a process that stopped as failed (with one alert). ``run_many`` starts each
    feed's run before the sync, so a pass ended during a long sync (Task Scheduler's 12-hour limit, a power cut)
    is found here too, and its runs count as the slot's attempts."""
    resend_alerts(site, hist)
    stale = hist.stale_runs()
    if not hist.fail_stale() or not stale:
        return
    names = sorted({r["feed"] for r in stale})
    first = _local(min(r["started"] for r in stale))
    log.warning("The run(s) of %s that started %s never finished; marked failed", ", ".join(names), first)
    what = f"The run of {names[0]}" if len(names) == 1 else f"The runs of {', '.join(names)}"
    alert(site, None, "failed",
          f"{what} that started {first} stopped without finishing. Task Scheduler may have ended it after 12 hours, "
          f"or the computer restarted. {'It was' if len(names) == 1 else 'They were'} marked failed. If this keeps "
          "happening during a first full download, run `folio-exchange sync` by hand once. See "
          "logs/folio-exchange.log for details.")


def repeat_failure(site: Site, feed: Feed, status: str, trigger: str | None, error: str | None,
                   previous: dict | None) -> bool:
    """Whether a run that ended ``status`` is a scheduled retry that failed with the same ``error`` as the
    scheduled attempt just before it (``previous``), in the same slot. Its alert would say again what the first
    one said, so it is not sent: the slot's given-up alert (``report_given_up``) follows if every attempt fails.
    A different error, or a failure in a new slot, is alerted as usual."""
    if status != "failed" or trigger != "schedule" or not previous:
        return False
    if previous.get("trigger") != "schedule" or previous.get("status") != "failed":
        return False
    if (previous.get("error") or "") != (error or ""):
        return False
    slot = schedule.last_slot(schedule.parse(feed.schedule), now_utc(), site.timezone)
    try:
        started = datetime.fromisoformat(previous.get("started") or "")
    except ValueError:
        return False
    return slot is not None and started >= slot


def _alert_run(site: Site, feed: Feed, res: RunResult, previous: dict | None) -> None:
    b = res.report.get("build") or {}
    lines = [f"Feed {feed.name} ({feed.title}), recipe {feed.recipe.ref}: {res.status}."]
    if b:
        lines.append(f"Bibs {b.get('bibs_written', 0):,}, items {b.get('items_written', 0):,}.")
    if res.report.get("error"):
        lines.append(str(res.report["error"]))
    if res.report.get("held"):
        lines.append(f"Held: {res.report['held']}.")
    lines.extend(f"Warning: {w}" for w in res.report.get("warnings") or [])
    if res.run_dir:
        lines.append(f"Run folder: {res.run_dir}")
    step = next_step(feed, res.status, res.run_dir)
    if step:
        lines.append(step)
    text = "\n".join(lines)
    if repeat_failure(site, feed, res.status, res.report.get("trigger"), res.report.get("error"), previous):
        log.info("Feed %s: the scheduled retry failed as the attempt before it did; that was alerted already, "
                 "and an alert follows if the slot is given up", feed.name)
    elif notify.should_alert(site.alerts, res.status):
        alert(site, feed.name, res.status, text)
    elif res.status in ("success", "built") and previous and previous.get("status") in ("failed", "blocked"):
        alert(site, feed.name, "recovered", text, force=site.alerts.get("on") != "never")
    elif res.report.get("warnings") and res.report.get("warnings") != ((previous or {}).get("report") or {}).get(
            "warnings"):
        alert(site, feed.name, "warning", text)          # once, when a warning first appears or changes


# --------------------------------------------------------- settings audit
def redact(data, key: str = ""):
    """A copy of settings that is safe to store: secret-looking keys, and secret references that hold
    something other than a reference (someone typed the secret itself), are masked."""
    if isinstance(data, dict):
        return {k: redact(v, str(k)) for k, v in data.items()}
    if isinstance(data, list):
        return [redact(v, key) for v in data]
    if key.lower() in credentials.SECRET_KEYS:
        return "[removed: secrets never go in files]"
    if (key in ("private_key", "known_hosts") and key_text(data)) or (isinstance(data, str) and "PRIVATE KEY" in data):
        return "[removed: key text, not the path of a key file]"
    if key in ("secret", "webhook", "heartbeat") and data is not None and not credentials.is_secret_ref(data):
        return "[removed: not keyring or env:NAME]"
    return data


def _flatten(data, prefix: str = "") -> dict[str, object]:
    out: dict[str, object] = {}
    if isinstance(data, dict):
        for k, v in data.items():
            out.update(_flatten(v, f"{prefix}.{k}" if prefix else str(k)))
    elif isinstance(data, list) and any(isinstance(v, dict) for v in data):    # e.g. outputs, columns
        for i, v in enumerate(data):
            out.update(_flatten(v, f"{prefix}[{i}]"))
    else:
        out[prefix] = data
    return out


def site_recipe_paths(site: Site) -> list[Path]:
    """The recipe files in the site's own recipe folders (not the ones bundled with the program)."""
    bundled = BUNDLED_RECIPES.resolve()
    skip = {bundled, site.root.resolve()}
    return [p for d in site.recipe_dirs if d.is_dir() and d.resolve() not in skip
            for p in sorted(d.glob("*/*.yaml")) if p.is_file()]


def _site_rel(site: Site, path: Path) -> str:
    return path.relative_to(site.root).as_posix() if path.is_relative_to(site.root) else str(path)


def audit_settings(site: Site, hist: History, written: set[str] | None = None) -> list[str]:
    """Audit hand edits to site.yaml, the feed files and the site's own recipe files since the last check (the
    files hold no secrets). A file added or removed is audited with its settings, except on a new site's first
    audit, which only records what is there, and a file in ``written`` (site-relative paths the caller just
    wrote and audited itself), whose first snapshot is stored silently."""
    changed: list[str] = []
    written = {Path(p).as_posix() for p in written or ()}
    feeds = feed_paths(site)
    known = dict(hist.db.execute("SELECT key, value FROM meta WHERE key GLOB 'settings:*' AND value IS NOT NULL"))
    established = bool(known) or hist.get_meta(SETTINGS_AUDITED) is not None
    present: set[str] = set()
    for path in [site.root / "site.yaml", *feeds, *site_recipe_paths(site)]:
        rel = _site_rel(site, path)
        key = f"settings:{rel}"
        present.add(key)
        try:
            current = redact(read_yaml(path))
        except ConfigError:
            continue
        stored = known.get(key)
        snapshot = json.dumps(current, sort_keys=True, default=str)
        if stored == snapshot:
            continue
        hist.set_meta(key, snapshot)
        if stored is None:
            if established and rel not in written:
                hist.audit(None, path.stem if path in feeds else None, "settings file added",
                           {"file": rel, "settings": current})
                changed.append(rel)
            continue
        before, after = _flatten(redact(json.loads(stored))), _flatten(current)
        diff = {k: {"from": before.get(k), "to": after.get(k)}
                for k in sorted(set(before) | set(after)) if before.get(k) != after.get(k)}
        if not diff:
            continue                          # only masked in a snapshot stored before the mask
        hist.audit(None, path.stem if path in feeds else None, "settings changed",
                   {"file": rel, "changes": diff})
        changed.append(rel)
    feeds_rel = _site_rel(site, site.feeds_dir)
    for key in sorted(set(known) - present):
        rel = key.removeprefix("settings:")
        feed = Path(rel).stem if Path(rel).parent == Path(feeds_rel) else None
        hist.audit(None, feed, "settings file removed",
                   {"file": rel, "settings": redact(json.loads(known[key]))})
        hist.db.execute("DELETE FROM meta WHERE key=?", (key,))
        hist.db.commit()
        changed.append(rel)
    if not established:
        hist.set_meta(SETTINGS_AUDITED, datetime.now(timezone.utc).isoformat(timespec="seconds"))
    for path in feed_paths(site):
        key = f"feed_seen:{path.stem}"
        if hist.get_meta(key) is None:
            hist.set_meta(key, datetime.now(timezone.utc).isoformat(timespec="seconds"))
    return changed


def feed_created(hist: History, feed: Feed) -> datetime:
    """When this site first saw the feed (its first scheduled slot comes after that)."""
    seen = hist.get_meta(f"feed_seen:{feed.name}")
    if seen:
        return datetime.fromisoformat(seen)
    return datetime.fromtimestamp(feed.path.stat().st_mtime, timezone.utc)


def delivery_clash(site: Site, feed: Feed) -> str | None:
    """For a paused feed run or released by hand: another feed of the site, paused or not, that sends one of
    its file names to the same place. Loading compares enabled feeds only (a clash there stops both), so an
    enabled feed owns its file names and keeps running; the paused copy is refused here."""
    return None if feed.enabled else collision_with(feed, load_all(site)[0])


# ------------------------------------------------------------------ runs
def run_feed(site: Site, feed: Feed, opts: RunOptions, *, hist: History,
             sync_report: dict | None = None, run_id: int | None = None) -> RunResult:
    """One feed, with the site lock already held by the caller (see run_many). ``run_id``: the feed's run,
    already started (before the sync), which this one finishes."""
    out_base = site.out_dir / feed.name
    run_dir = _new_run_dir(out_base, hist=hist)
    dest = delivery.destination_key(feed.delivery)
    # what the alerts compare with: never a preview, whose warnings come from a sample, nor this run itself
    previous = next((r for r in hist.runs(feed.name, 100) if r.get("status") != "preview" and r["id"] != run_id),
                    None)
    source = folio_source(site)
    if run_id is None:
        run_id = hist.start_run(feed.name, feed.recipe.id, feed.recipe.version_str, opts.trigger, run_dir, dest,
                                folio_source=source)
    else:
        hist.set_run_dir(run_id, run_dir, folio_source=source)
    report: dict = {
        "version": __version__, "feed": feed.name, "recipe": feed.recipe.id,
        "recipe_version": feed.recipe.version_str, "trigger": opts.trigger, "started": now_utc().isoformat(),
        "run_dir": str(run_dir), "destination": delivery.describe_destination(feed.delivery),
        "recipe_sha256": recipe_digest(feed.recipe), "layout": layout_signature(feed), "folio_source": source,
    }
    if site.folio.get("verify_tls") is False:
        report["tls_unchecked"] = True                 # FOLIO's certificate was not checked (folio.verify_tls)
    status, code, error = "success", 0, None
    rep: BuildReport | None = None
    digests: list[dict] = []
    sent: list[str] = []
    would_hold: str | None = None          # why a delivery would wait; kept on built and blocked runs too
    skipped: dict | None = None            # --force skipped the item-count check: audited however the run ends
    try:
        if sync_report is not None:
            report["sync"] = sync_report
        elif not opts.skip_sync:
            report["sync"] = sync(site, set(feed.reads), opts.full)
        cache = None
        try:
            cache = Cache(site.cache_path)
            other = other_folio(cache, site)
            if other:
                raise FxError(f"The local cache holds records from {other}, not {folio_source(site)}. Run the feed "
                              "without --skip-sync (or `folio-exchange sync`) to download this FOLIO's records.")
            not_ready = cache_not_ready(cache, feed)
            if not_ready:
                raise FxError(f"The cache cannot be used for feed {feed.name} yet ({not_ready}). Run it without "
                              "--skip-sync, or run `folio-exchange sync` first.")
            rep = build(cache, feed, run_dir)
        except sqlite3.DatabaseError as exc:
            if cache is not None:
                cache.close()
            if not cache_damaged(exc):
                raise FxError(cache_problem(site, exc)) from None
            moved = quarantine_cache(site)
            raise FxError(f"The local cache was damaged ({exc}); it was moved aside to {moved.name}. Run the feed "
                          "again without --skip-sync to download everything afresh.") from None
        finally:
            if cache is not None:
                cache.close()
        report["build"] = as_dict(rep)
        warnings = marc_warnings(site, rep) + legacy_warnings(rep, feed.legacy)
        if warnings:
            report["warnings"] = warnings
            for w in warnings:
                log.warning("%s", w)
        digests = [file_digest(run_dir / name) for name in rep.files]
        report["files"] = digests
        would_hold = hold_reason(hist, feed, source) if feed.delivers else None
        checks.required_fields(feed, rep)
        last = hist.last_delivered(feed.name, dest)
        report["last_delivered_items"] = last.get("items") if last else None
        if opts.force:
            skipped = {"run_dir": str(run_dir), "items": rep.items_written,
                       "previous_items": last.get("items") if last else None}
        else:
            checks.item_ratio(feed, rep.items_written, last.get("items") if last else None)
        if opts.no_deliver:
            status = "built"
            if would_hold:
                report["would_hold"] = would_hold
            log.info("--no-deliver: files left in %s", run_dir)
        elif not feed.delivers:
            log.info("Feed %s has transport none; files stay in %s", feed.name, run_dir)
        else:
            clash = delivery_clash(site, feed)
            if clash:
                raise FxError(f"Nothing was sent: {clash}")
            if would_hold:
                status, code = "held", 2
                report["held"] = would_hold
                log.warning("Held for review (%s). %s", would_hold, next_step(feed, "held", run_dir))
            else:
                sent = delivery.deliver([run_dir / n for n in rep.files], feed.delivery, feed.name)
                report["delivered"] = sent
    except SafetyCheckFailed as exc:
        status, code = "blocked", 2
        also = ""
        if would_hold:
            report["would_hold"] = would_hold
            also = f" It would also have been held for review: {would_hold}."
        error = (f"{exc}{also} The files are in {run_dir}. A later run of {feed.name} replaces this one, which "
                 "is then never sent.")
        log.error("%s", error)
    except DeliveryError as exc:
        status, code, error = "failed", 1, str(exc)
        report["partially_delivered"] = exc.sent
        hist.audit(None, feed.name, "partial delivery", {"run_dir": str(run_dir), "sent": exc.sent,
                                                          "destination": dest})
        log.error("Run failed: %s", exc)
    except FxError as exc:
        status, code, error = "failed", 1, str(exc)
        if isinstance(exc, (LoginFailed, DeliveryLoginRefused)):
            report["no_retry"] = True                # another try with the same password could lock the account
        log.error("Run failed: %s", exc)
    except Exception as exc:  # noqa: BLE001 - top level: report every failure
        status, code, error = "failed", 1, f"{type(exc).__name__}: {exc}"
        log.error("Run failed: %s", error)
        log.warning("%s", traceback.format_exc())     # a bug: the traceback goes in the library's log
    if error:
        report["error"] = error
    report["status"] = status
    report["finished"] = now_utc().isoformat()
    if status not in ("success",) or not feed.delivers:
        step = next_step(feed, status, run_dir if run_dir.exists() else None)
        if step:
            report["next"] = step
    _write_report(run_dir, report)
    hist.finish_run(
        run_id, status, items=rep.items_written if rep else None, bibs=rep.bibs_written if rep else None,
        files=digests, delivered=sent, error=error, report=report,
    )
    if skipped is not None:
        # Every run that got past the check without it, whatever its status: a held run's release does not
        # check the count again, so this is the only record that it was never checked.
        hist.audit(None, feed.name, "safety check skipped (--force)", {**skipped, "status": status})
    _prune(site, feed, hist)
    res = RunResult(feed.name, status, code, run_dir if run_dir.exists() else None, report)
    _alert_run(site, feed, res, previous)
    return res


def marc_warnings(site: Site, rep: BuildReport) -> list[str]:
    """Plain warnings when bibs that should carry full MARC were sent as brief records."""
    out = []
    examples = ", ".join(rep.marc_problem_hrids[:5])
    if rep.bibs_marc_missing:
        text = (f"{rep.bibs_marc_missing:,} bibs whose source is MARC had no record in Source Record Storage and "
                f"were sent as brief records (for example {examples}).")
        if rep.bibs_marc_missing_consortium and not site.folio.get("srs_include_shared"):
            text += (" Some are shared consortium records: this looks like an ECS member tenant, so set "
                     "folio.srs_include_shared: true in site.yaml.")
        out.append(text)
    if rep.marc_unreadable:
        out.append(f"{rep.marc_unreadable:,} MARC records could not be read or written and were sent as brief records "
                   f"(for example {examples}); see the log.")
    return out + marc_size_warnings(rep)


def marc_size_warnings(rep: BuildReport) -> list[str]:
    """Plain warnings when MARC records were too big: bibs left out of the MARC file, bibs that carry only some of
    their items, and fields cut short. Previews show these too."""
    ex = rep.marc_size_examples or {}
    others = len(rep.outputs) > 1          # the delimited files still have every item
    out = []
    if rep.marc_oversize_skipped:
        out.append(f"{rep.marc_oversize_skipped:,} bibs were too big for a MARC record (over 99,999 bytes) and were "
                   f"left out of the MARC file (for example {', '.join(ex.get('oversize', []))})."
                   + (" Their items are still in the other files." if others else ""))
    if rep.marc_items_truncated:
        out.append(f"{rep.marc_items_truncated:,} bibs had more items than fit in one MARC record, so some items were "
                   f"left out of it (for example {', '.join(ex.get('truncated', []))})."
                   + (" Every item is still in the other files." if others else ""))
    if rep.marc_long_fields_truncated:
        out.append(f"{rep.marc_long_fields_truncated:,} MARC fields were longer than 9,999 bytes and were cut short "
                   f"(for example in {', '.join(ex.get('long_fields', []))}).")
    return out


def cache_not_ready(cache: Cache, feed: Feed) -> str | None:
    """Why the cache cannot be built from for ``feed`` (a read never fully synced), else None."""
    for entity in ("instances", "holdings", "items", "loans"):
        if entity in feed.reads:
            state = cache.sync_state(entity)
            if state:
                return f"{entity}: {state}"
    if "marc" in feed.reads and cache.get_meta("instances.marc") != "1":
        return "MARC records have not been fetched"
    return None


def _prune(site: Site, feed: Feed, hist: History) -> None:
    last = hist.last_delivered(feed.name)
    # Runs waiting for release are kept; once a later delivery supersedes them they can be pruned.
    protect = {run_path(site, r["run_dir"]) for r in hist.runs(feed.name, 200)
               if r.get("run_dir") and r.get("status") in ("held", "blocked")
               and (not last or r["id"] > last["id"])}
    if last and last.get("run_dir"):
        protect.add(run_path(site, last["run_dir"]))
    delivery.prune_runs(site.out_dir / feed.name, int(site.runs["keep_local_runs"]), protect)


def run_path(site: Site, stored: str | Path) -> Path:
    """Where a run's folder is now. History may hold the absolute path from before the site folder moved, so the
    folder is looked for as <out>/<feed>/<stamp> under the site's current output folder (the old place only
    while it still exists and the new one does not)."""
    path = Path(stored)
    if not path.is_absolute():
        return site.out_dir / path
    here = site.out_dir / path.parent.name / path.name
    return here if here.exists() or not path.exists() else path


def cache_damaged(exc: sqlite3.DatabaseError) -> bool:
    """True only when SQLite says the file itself is damaged or is not a database (``errors.damaged_database``). A
    full disk, an I/O error, a lock or a file that cannot be opened is not damage: moving a healthy cache aside
    then loses it."""
    return damaged_database(exc)


def cache_problem(site: Site, exc: sqlite3.DatabaseError) -> str:
    """A cache error that is not damage, in words that say what to look at. The cache is left as it is."""
    text, where = str(exc).lower(), site.cache_path.parent
    kept = "The cache was left as it is, so the next run carries on from it."
    if "full" in text:
        return (f"The disk is full ({exc}). Free some space on the drive that holds {where} (and on the system "
                f"drive, where large builds keep temporary files), then run again. {kept}")
    if "locked" in text or "busy" in text:
        return (f"The local cache is in use by another program ({exc}), perhaps a backup or a virus scan. Run "
                f"again later. {kept}")
    if "unable to open" in text:
        return (f"The local cache could not be opened ({exc}). Check that {where} exists and that this Windows "
                "account may change it, then run again.")
    return f"The local cache could not be read or written ({exc}). Check the disk that holds {where}. {kept}"


def quarantine_cache(site: Site, kind: str = "broken") -> Path:
    """Move a damaged cache, or one filled from another FOLIO (``kind="other-folio"``), and its -wal/-shm
    files aside; the next sync starts afresh with a full download. History is never touched. Names are never
    reused, so one quarantine never replaces another."""
    stamp = now_utc().strftime("%Y%m%d-%H%M%S")
    moved = site.cache_path.with_name(f"cache.{kind}-{stamp}.sqlite")
    n = 1
    while any(moved.with_name(moved.name + s).exists() for s in ("", "-wal", "-shm")):
        n += 1
        moved = site.cache_path.with_name(f"cache.{kind}-{stamp}-{n:02d}.sqlite")
    for suffix in ("", "-wal", "-shm"):
        src = site.cache_path.with_name(site.cache_path.name + suffix)
        if src.exists():
            src.replace(moved.with_name(moved.name + suffix))
    return moved


def folio_source(site: Site) -> str:
    """Which FOLIO the cache's records come from: the API address and the tenant."""
    return source_of(site.folio)


def source_of(folio: dict) -> str:
    """``folio_source`` for a site.yaml ``folio:`` section."""
    return f"{str(folio.get('base_url') or '').rstrip('/').lower()} tenant {folio.get('tenant')}"


def source_change_note(before: dict | None, after: dict) -> str | None:
    """What a person should know when a site is pointed at another FOLIO (address or tenant), or None."""
    if not before or not before.get("base_url") or source_of(before) == source_of(after):
        return None
    return (f"This site now reads from {source_of(after)} instead of {source_of(before)}. Each feed that has "
            "delivered files before holds its next run for review, so the files from this FOLIO are looked at "
            "before they reach the vendor (send them with `folio-exchange release <feed>`, or Release on the page).")


UNKNOWN_SOURCE = "an unknown FOLIO"


def other_folio(cache: Cache, site: Site) -> str | None:
    """The FOLIO a cache was filled from, when it is not this site's (a changed address or tenant). A cache
    that holds anything but records no source is UNKNOWN_SOURCE: ``sync`` stamps the source before its first
    download, so only a version from before it (or one whose every sync failed) leaves such a cache, and it may
    hold another FOLIO's records."""
    have = cache.get_meta("folio_source")
    if have is None:
        return None if cache.is_empty() else UNKNOWN_SOURCE
    return have if have != folio_source(site) else None


def sync(site: Site, reads: set[str], full: bool = False) -> dict:
    """Update the shared cache. A damaged cache is moved aside once and rebuilt with a full download, and so is
    one filled from another FOLIO (or an unknown one): a delta on top of it would mix two catalogues. An empty
    cache is stamped with this FOLIO before anything is downloaded, so a sync that fails part way and a change
    of address or tenant before the next one can't mix them either, and the next sync against the same FOLIO
    carries on from what finished."""
    for attempt in (1, 2):
        cache = None
        try:
            cache = Cache(site.cache_path)
            other = other_folio(cache, site)
            if other:
                cache.close()
                moved = quarantine_cache(site, "other-folio")
                log.warning("The local cache holds records from %s, not %s; moved aside to %s, downloading "
                            "everything from this FOLIO", other, folio_source(site), moved.name)
                cache, full = Cache(site.cache_path), True
            if cache.get_meta("folio_source") is None:
                cache.set_meta("folio_source", folio_source(site))
            result = Syncer(client_for(site), cache, site).run(reads, force_full=full)
            return as_dict(result)
        except sqlite3.DatabaseError as exc:
            if cache is not None:
                cache.close()
                cache = None
            if not cache_damaged(exc):
                raise FxError(cache_problem(site, exc)) from None
            moved = quarantine_cache(site)
            if attempt == 2:
                raise FxError(f"The local cache is damaged ({exc}) and could not be rebuilt; it was moved aside to "
                              f"{moved.name}. Check the disk, then run again.") from None
            log.warning("The local cache was damaged (%s); moved aside to %s, downloading everything again",
                        exc, moved.name)
            full = True
        finally:
            if cache is not None:
                cache.close()
    raise AssertionError("unreachable")


def run_many(site: Site, feeds: list[Feed], opts: RunOptions, *, all_feeds: list[Feed] | None = None,
             bad_feeds: dict[str, str] | None = None) -> list[RunResult]:
    """Run ``feeds`` under one lock and one sync. The sync covers every enabled feed's reads (and the
    feeds being run), so the shared cache never goes stale for another feed."""
    results: list[RunResult] = []
    with RunLock(site.lock_path), History(site.history_path) as hist:
        start_pass(site, hist)
        audit_settings(site, hist)
        hist.prune(int(site.runs["history_months"]))
        for name, err in (bad_feeds or {}).items():
            log.error("Feed %s was not run: %s", name, err)
            if hist.get_meta(f"problem:{name}") != err:      # alert once per new problem, not every hour
                hist.set_meta(f"problem:{name}", err)
                alert(site, name, "failed", f"Feed {name} was not run because its file has a problem:\n{err}")
            results.append(RunResult(name, "failed", 1, None, {"error": err}))
        for f in all_feeds or feeds:
            if hist.get_meta(f"problem:{f.name}") is not None:
                hist.set_meta(f"problem:{f.name}", None)
        if not feeds:
            return results
        sync_report = None
        started: dict[str, int] = {}
        if not opts.skip_sync:
            reads = reads_to_sync(all_feeds or feeds) | reads_to_sync([dataclasses.replace(f, enabled=True)
                                                                         for f in feeds])
            before = {f.name: next((r for r in hist.runs(f.name, 100) if r.get("status") != "preview"), None)
                      for f in feeds}
            # Each feed's run starts before the sync, which can take hours: a pass ended during it leaves these
            # rows 'running', and the next pass's start_pass fails them, alerts, and counts the attempts.
            started = {f.name: hist.start_run(f.name, f.recipe.id, f.recipe.version_str, opts.trigger, None,
                                              delivery.destination_key(f.delivery)) for f in feeds}
            try:
                sync_report = sync(site, reads, opts.full)
            except Exception as exc:  # noqa: BLE001 - every feed fails the same way; report it once per feed
                err = str(exc) if isinstance(exc, FxError) else f"{type(exc).__name__}: {exc}"
                log.error("Sync failed: %s", err)
                for f in feeds:
                    rep = {"error": f"Sync failed: {err}", "status": "failed",
                           "next": "Fix the problem above, then run: folio-exchange check"}
                    if isinstance(exc, LoginFailed):
                        rep["no_retry"] = True
                    hist.finish_run(started[f.name], "failed", error=f"Sync failed: {err}", report=rep)
                    results.append(RunResult(f.name, "failed", 1, None, rep))
                advice = ("Run `folio-exchange check` to test the connection." if isinstance(exc, FolioError)
                          else "See logs/folio-exchange.log for details.")
                if all(repeat_failure(site, f, "failed", opts.trigger, f"Sync failed: {err}", before[f.name])
                       for f in feeds):
                    log.info("The scheduled retry failed as the attempt before it did; that was alerted already")
                else:
                    alert(site, ", ".join(f.name for f in feeds), "failed",
                          f"Could not update the cache from FOLIO, so no feed ran.\n{err}\n{advice}")
                return results
        for f in feeds:
            results.append(run_feed(site, f, opts, hist=hist, sync_report=sync_report, run_id=started.get(f.name)))
    return results


def active_problems(site: Site, errors: dict[str, str]) -> dict[str, str]:
    """Problems with feed files that are not paused (a paused file with a problem is shown by `feeds` and
    `check`, but does not fail scheduled runs)."""
    out = {}
    for name, err in errors.items():
        try:
            raw = read_yaml(site.feeds_dir / f"{name}.yaml")
        except ConfigError:
            raw = {}
        if raw.get("enabled") is not False:
            out[name] = err
    return out


def due_feeds(site: Site, feeds: list[Feed], now: datetime, hist: History) -> list[Feed]:
    out = []
    for f in feeds:
        if not f.enabled:
            continue
        s = schedule.parse(f.schedule)
        slot = schedule.last_slot(s, now, site.timezone)
        runs = hist.runs_since(f.name, slot) if slot else []
        if schedule.is_due(s, now, site.timezone, runs, int(site.runs["max_attempts_per_slot"]),
                           feed_created(hist, f)):
            out.append(f)
    return out


def overdue(site: Site, feed: Feed, hist: History, now: datetime) -> str | None:
    """A warning when a scheduled feed's last success is older than two slots (the scheduler may have stopped)."""
    s = schedule.parse(feed.schedule)
    if s.kind == "manual" or not feed.enabled:
        return None
    slot = schedule.last_slot(s, now, site.timezone)
    if slot is None:
        return None
    before = schedule.last_slot(s, slot - timedelta(seconds=1), site.timezone)
    if before is None or before <= feed_created(hist, feed):
        return None
    good = [r for r in hist.runs(feed.name, 500)
            if r.get("status") == "success" or (r.get("trigger") == "schedule" and r.get("status") in schedule.SETTLED)]
    last_ok = datetime.fromisoformat(good[0]["started"]) if good else None
    if last_ok is None or last_ok < before:
        when = f"last success {last_ok:%Y-%m-%d %H:%M} UTC" if last_ok else "no successful run yet"
        return f"overdue: {when}; check that the hourly `run --due` task is still running"
    return None


def _all_failed(runs: list[dict]) -> list[dict] | None:
    """A slot's scheduled runs when there is at least one and every one failed, with no delivery by hand."""
    tries = [r for r in runs if r.get("trigger") == "schedule"]
    if not tries or any(r.get("status") != "failed" for r in tries) or any(r.get("status") == "success"
                                                                            for r in runs):
        return None
    return tries


def given_up(site: Site, feed: Feed, hist: History, now: datetime) -> tuple[datetime, list[dict]] | None:
    """The feed's latest slot and its scheduled runs when every attempt the slot allows has failed (or the
    login was refused, or no hourly start is left before the next slot), so nothing more is tried until the
    next slot; else None."""
    if not feed.enabled:
        return None
    s = schedule.parse(feed.schedule)
    slot = schedule.last_slot(s, now, site.timezone)
    created = feed_created(hist, feed)
    if slot is None or slot <= created:
        return None
    tries = _all_failed(hist.runs_since(feed.name, slot))
    if tries is None:
        return None
    if not schedule.out_of_attempts(tries, int(site.runs["max_attempts_per_slot"]),
                                    schedule.next_slot(s, now, site.timezone)):
        return None                            # attempts are left: the next waits for its retry gap
    return slot, tries


def missed_slot(site: Site, feed: Feed, hist: History, now: datetime) -> tuple[datetime, list[dict]] | None:
    """The slot before the latest and its scheduled runs when they all failed and the slot ended with attempts
    left (the computer was off or asleep, say), so its given-up alert would otherwise never be sent; else None."""
    if not feed.enabled:
        return None
    s = schedule.parse(feed.schedule)
    latest = schedule.last_slot(s, now, site.timezone)
    if latest is None:
        return None
    slot = schedule.last_slot(s, latest - timedelta(seconds=1), site.timezone)
    if slot is None or slot <= feed_created(hist, feed):
        return None
    runs = [r for r in hist.runs_since(feed.name, slot) if (_started_at(r) or latest) < latest]
    tries = _all_failed(runs)
    return (slot, tries) if tries else None


def _started_at(run: dict) -> datetime | None:
    try:
        return datetime.fromisoformat(run.get("started") or "")
    except ValueError:
        return None


def report_given_up(site: Site, feeds: list[Feed], hist: History, now: datetime) -> None:
    """Alert once (remembered in history meta) when a feed's slot is given up after its last allowed attempt,
    or when the slot before the latest ended with every attempt failed and no such alert sent."""
    for f in feeds:
        key = f"slot_given_up:{f.name}"
        told = hist.get_meta(key) or ""
        hit = given_up(site, f, hist, now)
        if hit is None or hit[0].isoformat() <= told:
            hit = missed_slot(site, f, hist, now)
        if hit is None or hit[0].isoformat() <= told:
            continue
        slot, tries = hit
        hist.set_meta(key, slot.isoformat())
        nxt = schedule.next_slot(schedule.parse(f.schedule), slot, site.timezone)
        until = f"its next slot ({_local(nxt.isoformat())})" if nxt else "its next slot"
        text = (f"Feed {f.name}: the scheduled run due {_local(slot.isoformat())} was given up after {len(tries)} "
                f"failed attempt(s), so nothing was delivered and nothing more is tried until {until}.\n"
                f"The last attempt failed: {tries[-1].get('error') or 'see logs/folio-exchange.log'}\n"
                f"Fix the problem, then run: folio-exchange run {f.name}")
        log.warning("%s", text.replace("\n", " "))
        alert(site, f.name, "failed", text)


# ------------------------------------------------------------- release
def releasable_run(hist: History, feed: Feed, run_dir: Path | None, force: bool = False) -> dict:
    """The run to release: the newest held, blocked or built run that no later delivery has superseded, or
    the one named. A superseded run (older than the last delivery) needs ``force``: sending it would replace
    the vendor's newer files."""
    last = hist.last_delivered(feed.name)
    if run_dir is not None:
        row = hist.run_by_dir(Path(run_dir).resolve()) or hist.run_by_dir(Path(run_dir))
        if row is None or row.get("feed") != feed.name:
            raise FxError(f"{run_dir} is not a run of feed {feed.name} in this site's history.")
        if last and row["id"] < last["id"] and not force:
            raise FxError(f"{run_dir} is older than the delivery of {_local(last['started'])}; sending it would "
                          "replace the vendor's newer files. Add --force only if that is what you want.")
    else:
        rows = [r for r in hist.runs(feed.name, 200)
                if r.get("status") in RELEASABLE and r.get("run_dir") and (not last or r["id"] > last["id"])]
        if not rows:
            raise FxError(f"Feed {feed.name} has no held, blocked or built run newer than its last delivery. "
                          f"`folio-exchange history {feed.name}` lists its runs.")
        row = rows[0]
        newer_failed = [r for r in hist.runs(feed.name, 200) if r["id"] > row["id"] and r.get("status") == "failed"]
        if newer_failed:
            raise FxError(
                f"The newest run of {feed.name} ({_local(newer_failed[0]['started'])}) failed, and the run waiting "
                f"for release is older ({_local(row['started'])}). Run the feed again rather than send older files; "
                f"to send that older run anyway, name its folder: folio-exchange release {feed.name} {row['run_dir']}")
    if row["status"] not in RELEASABLE:
        raise FxError(
            f"Run {row['run_dir']} has status {row['status']!r}; only held, blocked or built runs can be released"
            + (" (failed runs may hold partial files)." if row["status"] == "failed" else ".")
        )
    return row


def _release_ready(site: Site, hist: History, feed: Feed, run_dir: Path | None, force: bool) -> tuple[dict, dict]:
    """The run to release and the summary shown before sending, after checking it can still be sent: its files
    unchanged since the build, the same destination, and (for a built run) the item count."""
    row = releasable_run(hist, feed, run_dir, force)
    rdir = run_path(site, row["run_dir"])
    files = row.get("files") or []
    if not files or not rdir.is_dir():
        raise FxError(f"{rdir} has no recorded files; it cannot be released. Run the feed again.")
    for f in files:
        path = rdir / f["name"]
        if not path.is_file():
            raise FxError(f"{path} is missing; the run cannot be released. Run the feed again.")
        if file_digest(path)["sha256"] != f["sha256"]:
            raise FxError(f"{path} changed after it was built (was it opened and saved in another program?). "
                          "Run the feed again rather than sending an edited file.")
    dest = delivery.destination_key(feed.delivery)
    if row.get("destination") and row["destination"] != dest:
        raise FxError(f"The feed now delivers to {dest}, but this run was built for {row['destination']}. "
                      "Run the feed again.")
    clash = delivery_clash(site, feed)
    if clash:
        raise FxError(f"Not released: {clash}")
    last = hist.last_delivered(feed.name, dest)
    if row["status"] == "built" and not force:
        checks.item_ratio(feed, int(row.get("items") or 0), last.get("items") if last else None)
    rep = row.get("report") or {}
    would = rep.get("would_hold")
    note = layout_note(last, rep.get("layout"))
    reasons: list[str] = []                  # each said once: a blocked run's error already names would_hold
    for part, core in ((row.get("error"), row.get("error")), (rep.get("held"), rep.get("held")),
                       (f"a delivery would be held for review: {would}", would), (note, note)):
        if core and not any(core in r for r in reasons):
            reasons.append(part)
    summary = {
        "feed": feed.name, "run_dir": str(rdir), "status": row["status"], "built": row.get("started"),
        "recipe": f"{row.get('recipe')}@{row.get('recipe_version')}", "bibs": row.get("bibs"),
        "items": row.get("items"), "last_delivered_items": last.get("items") if last else None,
        "last_delivered": last.get("started") if last else None,
        "reason": reasons[0] if len(reasons) == 1 else " ".join(
            r[:1].upper() + r[1:] + ("" if r.endswith(".") else ".") for r in reasons) or None,
        "files": [(f["name"], f["bytes"]) for f in files], "destination": delivery.describe_destination(
            feed.delivery),
        "newer_runs": [r["run_dir"] for r in hist.runs(feed.name, 20)
                       if r["id"] > row["id"] and r.get("status") in ("success",) and r.get("delivered")],
    }
    return row, summary


def release(site: Site, feed: Feed, run_dir: Path | None, *, force: bool = False, actor: str | None = None,
            confirm=None, expected: dict | None = None) -> RunResult:
    """Deliver a held, blocked or built run after a person has looked at it. ``confirm(summary) -> bool``
    is asked before anything is sent, without the site lock held (a person may leave the question open), so
    the run is checked again under the lock before sending. ``expected`` is the summary an interface showed
    (from a look with ``confirm`` and no ``run_dir``): the run is then looked for as it was then, so a newer
    failed run still refuses it, and nothing is sent unless the summary is unchanged. Built runs still pass the
    checks unless ``force``; releasing a held or blocked run is itself the person's approval. A feed with no
    delivery is refused."""
    if not feed.delivers:
        raise FxError(f"Feed {feed.name} has no delivery set up, so there is nothing to send; its files stay in "
                      "the run folder. Add a delivery with `folio-exchange init`.")
    asked = None
    if confirm is not None:
        with RunLock(site.lock_path), History(site.history_path) as hist:
            row, summary = _release_ready(site, hist, feed, run_dir, force)
        if not confirm(summary):
            return RunResult(feed.name, row["status"], 2, run_path(site, row["run_dir"]), {"cancelled": True, **summary})
        asked = (row["id"], summary)
    with RunLock(site.lock_path), History(site.history_path) as hist:
        row, summary = _release_ready(site, hist, feed, None if expected is not None else run_dir, force)
        if (asked is not None and asked != (row["id"], summary)) or (expected is not None and (
                summary != expected or (run_dir is not None and run_path(site, run_dir) != Path(summary["run_dir"])))):
            raise FxError(f"While you were deciding, feed {feed.name} changed (another run, or a delivery, was "
                          "recorded), so nothing was sent. Run the release again to see what it would send now.")
        rdir = run_path(site, row["run_dir"])
        files = row.get("files") or []
        dest = delivery.destination_key(feed.delivery)
        try:
            sent = delivery.deliver([rdir / f["name"] for f in files], feed.delivery, feed.name)
        except DeliveryError as exc:
            hist.audit(actor, feed.name, "partial delivery", {"run_dir": str(rdir), "sent": exc.sent,
                                                               "destination": dest})
            raise
        report = dict(row.get("report") or {})
        report.update({"status": "success", "delivered": sent, "released_by": actor or current_user(),
                       "released": now_utc().isoformat()})
        report.pop("next", None)
        if report.get("error"):
            report["released_after"] = report.pop("error")
        _write_report(rdir, report)
        hist.mark_delivered(row["id"], "success", sent, files, report)
        if not row.get("destination"):
            hist.db.execute("UPDATE runs SET destination=? WHERE id=?", (dest, row["id"]))
            hist.db.commit()
        hist.audit(actor, feed.name, f"released {row['status']} run",
                   {"run_dir": str(rdir), "items": row.get("items"), "previous_items": summary["last_delivered_items"],
                    "destination": dest, "files": files, "reason": summary["reason"], "force": force})
        return RunResult(feed.name, "success", 0, rdir, report)


# ------------------------------------------------------------- preview
PREVIEW_CACHE = "preview-cache"          # data/preview-cache-<random>.sqlite, one per preview
PREVIEW_CACHE_STALE = timedelta(hours=24)


def _remove_stale_preview_caches(site: Site) -> None:
    """Remove preview caches left by a preview that was ended part way (or the single preview-cache.sqlite of
    older versions), once they are a day old: a preview running now is never that old. One still open (Windows
    refuses to remove it) is left for next time."""
    cutoff = datetime.now().timestamp() - PREVIEW_CACHE_STALE.total_seconds()
    for p in site.cache_path.parent.glob(f"{PREVIEW_CACHE}*.sqlite*"):
        try:
            if p.stat().st_mtime < cutoff:
                p.unlink()
        except OSError:
            pass


def preview(site: Site, feed: Feed, instances: int = 10) -> RunResult:
    """Sample live data into a temporary cache and build PREVIEW_ files under out/<feed>/preview-…"""
    run_dir = _new_run_dir(site.out_dir / feed.name, "preview-")
    _remove_stale_preview_caches(site)
    # A cache of its own, so two previews of one site at once never share (or remove) one file.
    temp = site.cache_path.with_name(f"{PREVIEW_CACHE}-{uuid.uuid4().hex[:12]}.sqlite")
    report: dict = {"version": __version__, "feed": feed.name, "recipe": feed.recipe.id,
                    "recipe_version": feed.recipe.version_str, "trigger": "preview", "run_dir": str(run_dir),
                    "started": now_utc().isoformat()}
    status, error = "preview", None
    cache = Cache(temp)
    try:
        report["sync"] = as_dict(Syncer(client_for(site), cache, site).sample(feed.reads, instances))
        rep = build(cache, feed, run_dir, limit_bibs=instances, name_prefix="PREVIEW_")
        report["build"] = as_dict(rep)
        report["files"] = [file_digest(run_dir / n) for n in rep.files]
        samples = checks.sample_files(feed)
        if samples:
            report["conformance"] = checks.conformance(feed, run_dir, samples, rep.outputs)
        warnings = marc_size_warnings(rep) + legacy_warnings(rep, feed.legacy)
        try:
            checks.required_fields(feed, rep, preview=True)
        except SafetyCheckFailed as exc:
            warnings.append(str(exc))
        if warnings:
            report["warnings"] = warnings
    except FxError as exc:
        status, error = "failed", str(exc)
    except Exception as exc:  # noqa: BLE001 - report every failure the same way
        status, error = "failed", f"{type(exc).__name__}: {exc}"
        log.warning("%s", traceback.format_exc())
    finally:
        cache.close()
        for p in (temp, temp.with_name(temp.name + "-wal"), temp.with_name(temp.name + "-shm")):
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass
    if error:
        report["error"] = error
    report["status"] = status
    report["finished"] = now_utc().isoformat()
    _write_report(run_dir, report)
    with History(site.history_path) as hist:
        rid = hist.start_run(feed.name, feed.recipe.id, feed.recipe.version_str, "preview", run_dir)
        b = report.get("build") or {}
        hist.finish_run(rid, status, items=b.get("items_written"), bibs=b.get("bibs_written"),
                        files=report.get("files"), error=error, report=report)
    return RunResult(feed.name, status, CODES[status], run_dir if run_dir.exists() else None, report)


__all__ = ["RunOptions", "RunResult", "run_feed", "run_many", "due_feeds", "release", "preview", "LockBusy",
           "worst_code", "overdue", "hold_reason", "audit_settings", "client_for", "sync", "alert", "CODES"]
