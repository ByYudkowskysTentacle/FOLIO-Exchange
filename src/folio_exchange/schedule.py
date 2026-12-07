"""Feed schedules: parsing, slots, and whether a feed is due.

Nothing stays running. The OS scheduler starts ``folio-exchange run --due`` every hour,
and a feed runs when its latest slot has passed and no run has dealt with that slot.
A PC that was off for weeks runs each feed once at the next start, not once per
missed slot.
"""
from __future__ import annotations

import os
import platform
import re
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from .errors import ConfigError
from .wintools import system_tool

DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
DAY_NAMES = ("Mondays", "Tuesdays", "Wednesdays", "Thursdays", "Fridays", "Saturdays", "Sundays")
DEFAULT_TIME = (2, 0)
# A scheduled run with one of these statuses settles its slot: it happened, or it needs a person rather
# than a retry. A run started by hand settles the slot only if it delivered (status success); building,
# previews and failures by hand never stop the scheduled delivery.
SETTLED = {"success", "built", "blocked", "held"}

FORMS = (
    "daily | weekly | monthly | manual, or e.g. 'daily 03:30', 'Sun 02:15', 'Mon,Thu 06:00', 'monthly 15 01:00'"
)


@dataclass(frozen=True)
class Schedule:
    kind: str                 # daily | weekly | monthly | manual
    days: tuple[int, ...]     # weekdays 0=Mon..6=Sun (weekly) or (day of month,) (monthly)
    hour: int
    minute: int
    text: str


def _hhmm(text: str, original: str) -> tuple[int, int]:
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", text)
    if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
        raise ConfigError(f"schedule {original!r}: {text!r} is not a time like 02:15. Use {FORMS}")
    return int(m.group(1)), int(m.group(2))


def _day(token: str, original: str) -> int:
    t = token.strip().lower()
    full = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
    for i, name in enumerate(full):
        if len(t) >= 3 and name.startswith(t):
            return i
    raise ConfigError(f"schedule {original!r}: {token!r} is not a weekday (Mon to Sun). Use {FORMS}")


def parse(text: str) -> Schedule:
    original = str(text or "").strip()
    words = original.split()
    if not words:
        raise ConfigError(f"schedule is empty. Use {FORMS}")
    head = words[0].lower()
    if head == "manual" and len(words) == 1:
        return Schedule("manual", (), 0, 0, original)
    if head == "daily" and len(words) <= 2:
        h, m = _hhmm(words[1], original) if len(words) == 2 else DEFAULT_TIME
        return Schedule("daily", tuple(range(7)), h, m, original)
    if head == "weekly" and len(words) <= 2:
        h, m = _hhmm(words[1], original) if len(words) == 2 else DEFAULT_TIME
        return Schedule("weekly", (6,), h, m, original)
    if head == "monthly" and len(words) in (1, 3):
        if len(words) == 1:
            return Schedule("monthly", (1,), *DEFAULT_TIME, original)
        if not words[1].isdigit() or not 1 <= int(words[1]) <= 28:
            raise ConfigError(f"schedule {original!r}: the day of the month must be 1 to 28. Use {FORMS}")
        return Schedule("monthly", (int(words[1]),), *_hhmm(words[2], original), original)
    if len(words) == 2:
        days = tuple(sorted({_day(t, original) for t in words[0].split(",") if t.strip()}))
        if days:
            return Schedule("weekly", days, *_hhmm(words[1], original), original)
    raise ConfigError(f"schedule {original!r} is not understood. Use {FORMS}")


# ------------------------------------------------------------------ slots
def _aware(d: date, s: Schedule, tz: ZoneInfo | None) -> datetime:
    """The slot's wall-clock time on day ``d`` in ``tz`` (None = this computer's local time), in UTC."""
    naive = datetime.combine(d, time(s.hour, s.minute))
    local = naive.replace(tzinfo=tz) if tz is not None else naive.astimezone()
    return local.astimezone(timezone.utc)


def _local_today(now: datetime, tz: ZoneInfo | None) -> date:
    return (now.astimezone(tz) if tz is not None else now.astimezone()).date()


def _on(s: Schedule, d: date) -> bool:
    if s.kind == "monthly":
        return d.day == s.days[0]
    return d.weekday() in s.days


def last_slot(s: Schedule, now: datetime, tz: ZoneInfo | None) -> datetime | None:
    """The latest slot at or before ``now`` (aware, UTC), or None for manual schedules."""
    if s.kind == "manual":
        return None
    d = _local_today(now, tz)
    for _ in range(62):
        if _on(s, d):
            slot = _aware(d, s, tz)
            if slot <= now:
                return slot
        d -= timedelta(days=1)
    return None


def next_slot(s: Schedule, now: datetime, tz: ZoneInfo | None) -> datetime | None:
    """The first slot after ``now`` (aware, UTC), or None for manual schedules."""
    if s.kind == "manual":
        return None
    d = _local_today(now, tz) - timedelta(days=1)
    for _ in range(64):
        if _on(s, d):
            slot = _aware(d, s, tz)
            if slot > now:
                return slot
        d += timedelta(days=1)
    return None


def describe(s: Schedule) -> str:
    at = f"{s.hour:02d}:{s.minute:02d}"
    if s.kind == "manual":
        return "only when started by hand"
    if s.kind == "daily" or (s.kind == "weekly" and len(s.days) == 7):
        return f"every day at {at}"
    if s.kind == "monthly":
        return f"on day {s.days[0]} of each month at {at}"
    names = [DAY_NAMES[d] for d in s.days]
    joined = names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]
    return f"{joined} at {at}"


def _started(run: dict) -> datetime | None:
    try:
        dt = datetime.fromisoformat(str(run.get("started")))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def is_due(
    s: Schedule, now: datetime, tz: ZoneInfo | None, runs: list[dict], max_attempts: int,
    created: datetime | None,
) -> bool:
    """True when the latest slot has passed and no run since has settled it, the slot has attempts left
    (``out_of_attempts``: failed runs are retried) and the wait after the last of them (``next_retry``) is over.

    ``runs`` are the feed's runs started at or after the slot. ``created`` is when the site first saw the
    feed: slots before it are never due (None: no such rule)."""
    slot = last_slot(s, now, tz)
    if slot is None or (created is not None and slot <= created):
        return False
    since = [r for r in runs if _started(r) is not None and _started(r) >= slot]
    scheduled = [r for r in since if r.get("trigger") == "schedule"]
    if out_of_attempts(scheduled, max_attempts, next_slot(s, now, tz)):
        return False
    if any(r.get("status") in SETTLED for r in scheduled) or any(r.get("status") == "success" and
                                                                  r.get("trigger") != "preview" for r in since):
        return False
    return not scheduled or now >= next_retry(scheduled)


# The wait before each retry of a failed scheduled run, in clock hours: after the 1st attempt, the 2nd, the 3rd,
# and every later one. Doubling spreads the attempts a slot allows over most of a day (6 attempts: about 23
# hours), so an outage of a few hours, such as a hosted FOLIO's weekend maintenance, no longer spends them all.
RETRY_GAPS = (1, 2, 4, 8)
# Gaps count from the clock hour in which the last attempt started, less this slack, so a retry one hour on comes
# at the next hourly start (minute 7) however long the attempt's sync took before its run was recorded.
RETRY_SLACK = timedelta(minutes=10)
# How often the scheduled task starts. A retry allowed less than this before the next slot may find no start in
# time, so the slot is given up after the attempt before it: the given-up alert is never lost to the next slot.
PASS_EVERY = timedelta(hours=1)


def retry_gap(attempts: int) -> timedelta:
    """The wait, in whole hours, before the attempt after ``attempts`` scheduled ones."""
    return timedelta(hours=RETRY_GAPS[min(max(attempts, 1), len(RETRY_GAPS)) - 1])


def next_retry(scheduled: list[dict]) -> datetime:
    """When the next scheduled attempt of a slot may start: ``retry_gap`` counted from the clock hour of the last
    attempt's start, less RETRY_SLACK. A run is recorded when its sync ends, which can be many minutes after
    the hourly start, so counting from that minute would push each retry an hour later than meant."""
    last = max(_started(r) for r in scheduled)
    return last.replace(minute=0, second=0, microsecond=0) + retry_gap(len(scheduled)) - RETRY_SLACK


def out_of_attempts(scheduled: list[dict], max_attempts: int, next_slot_at: datetime | None = None) -> bool:
    """Whether a slot's scheduled runs have used up its attempts: as many as allowed, one ended with a login the
    server refused (``no_retry``: retrying could lock the account), or (given the next slot) no hourly start is
    left for another attempt before it."""
    if len(scheduled) >= max(1, max_attempts) or any((r.get("report") or {}).get("no_retry") for r in scheduled):
        return True
    return bool(scheduled) and next_slot_at is not None and next_retry(scheduled) + PASS_EVERY > next_slot_at


# ------------------------------------------------------------- OS scheduler
def task_name(site_root: Path) -> str:
    root = Path(site_root)
    label = root.name or str(root).rstrip("\\/:") or "site"      # a drive root such as C:\ has no name
    return f"FOLIO-Exchange ({label})".replace('"', "")


def win_quote(arg: str) -> str:
    """One argument in double quotes, escaped by the Windows C runtime rules: a quote becomes \\", and
    backslashes are doubled where they come before a quote (so C:\\ stays C:\\ rather than escaping it)."""
    out, slashes = "", 0
    for c in arg:
        if c == "\\":
            slashes += 1
            continue
        out += "\\" * (slashes * 2 + 1) + c if c == '"' else "\\" * slashes + c
        slashes = 0
    return f'"{out}{chr(92) * slashes * 2}"'


def ps_quote(text: str) -> str:
    """One PowerShell string literal in single quotes: nothing inside is expanded. PowerShell also takes the
    typographic single quotes as quote marks, so each of them is doubled like ' is."""
    return "'" + "".join(c * 2 if c in "'‘’‚‛" else c for c in text) + "'"


def register_command(site_root: Path, executable: str, shell: str = "powershell") -> str:
    """``folio-exchange schedule --register`` for this site, for PowerShell (``& '...'``) or Command Prompt.
    It registers the same task as ``windows_task_xml``; schtasks asks for the Windows password itself."""
    site = str(Path(site_root).resolve())
    exe = (executable or "folio-exchange").replace(chr(34), "")
    if shell == "powershell":
        return f"& {ps_quote(exe)} --site {ps_quote(site)} schedule --register"
    return f"{win_quote(exe)} --site {win_quote(site)} schedule --register"


def os_command(site_root: Path, executable: str, system: str, user: str | None = None) -> str:
    """The commands that register an hourly ``run --due`` with the OS scheduler by hand. Shown, never run.

    On Windows: PowerShell lines (Windows PowerShell 5.1 and PowerShell 7) that register the same task as
    ``windows_task_xml``, so it also starts on battery power, starts as soon as it can after a missed start and
    stops after TASK_TIME_LIMIT; schtasks /Create /TR would leave Task Scheduler's defaults, which skip a laptop's
    runs on battery. The task runs as ``user`` whether or not anyone is signed in, since secrets in Credential
    Manager belong to the user who stored them: Get-Credential asks for that user's Windows password, which never
    appears in the command or its history. Elsewhere: a crontab line at minute 7."""
    site = str(Path(site_root).resolve())
    exe = executable or "folio-exchange"
    if system.lower().startswith("win"):
        command, arguments = windows_task_action(site, exe)
        lines = [
            f"$action = New-ScheduledTaskAction -Execute {ps_quote(command)} -Argument {ps_quote(arguments)}",
            "$trigger = New-ScheduledTaskTrigger -Once -At '2020-01-01 00:07' -RepetitionInterval "
            "(New-TimeSpan -Hours 1)",
            "$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries "
            "-StartWhenAvailable -DontStopOnIdleEnd -MultipleInstances IgnoreNew "
            f"-ExecutionTimeLimit (New-TimeSpan -Hours {TASK_TIME_LIMIT_HOURS})",
        ]
        register = (f"Register-ScheduledTask -TaskName {ps_quote(task_name(Path(site)))} -Action $action "
                    "-Trigger $trigger -Settings $settings")
        if user:
            lines.append(f"$cred = Get-Credential -UserName {ps_quote(user)} -Message "
                         "'Your Windows password, so the task runs while nobody is signed in'")
            register += " -User $cred.UserName -Password $cred.GetNetworkCredential().Password"
        return "\n".join(lines + [register + " -Force"])
    q = lambda v: "'" + v.replace("'", "'\"'\"'") + "'"
    log = str(Path(site) / "logs" / "cron.log")
    return f"7 * * * * {q(exe)} --site {q(site)} run --due >> {q(log)} 2>&1"


TASK_TIME_LIMIT_HOURS = 12
TASK_TIME_LIMIT = f"PT{TASK_TIME_LIMIT_HOURS}H"   # a pass still going after this is stopped (Task Scheduler's default: 72 hours)


def windows_task_action(site_root: Path, executable: str) -> tuple[str, str]:
    """The program and the arguments the task starts: ``run --due`` for this site."""
    site = str(Path(site_root).resolve())
    return win_quote(executable.replace(chr(34), "")), f"--site {win_quote(site)} run --due"


def windows_task_xml(site_root: Path, executable: str, user: str | None = None) -> str:
    """The task, in Task Scheduler's XML: every hour at minute 7, as ``user`` whether or not anyone is signed in.
    Unlike schtasks' own defaults it starts and keeps running on battery power, starts as soon as it can after a
    missed start (the computer was off or asleep), never starts twice at once, and stops after TASK_TIME_LIMIT."""
    from xml.sax.saxutils import escape

    command, arguments = windows_task_action(site_root, executable)
    who = f"\n      <UserId>{escape(user)}</UserId>" if user else ""
    logon = "Password" if user else "InteractiveToken"
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>FOLIO-Exchange: runs the feeds that are due ({escape(str(Path(site_root).resolve()))})</Description>
  </RegistrationInfo>
  <Triggers>
    <TimeTrigger>
      <StartBoundary>2020-01-01T00:07:00</StartBoundary>
      <Repetition>
        <Interval>PT1H</Interval>
        <StopAtDurationEnd>false</StopAtDurationEnd>
      </Repetition>
      <Enabled>true</Enabled>
    </TimeTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">{who}
      <LogonType>{logon}</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <StartWhenAvailable>true</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>
    <IdleSettings>
      <StopOnIdleEnd>false</StopOnIdleEnd>
      <RestartOnIdle>false</RestartOnIdle>
    </IdleSettings>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
    <Hidden>false</Hidden>
    <RunOnlyIfIdle>false</RunOnlyIfIdle>
    <WakeToRun>false</WakeToRun>
    <ExecutionTimeLimit>{TASK_TIME_LIMIT}</ExecutionTimeLimit>
    <Priority>7</Priority>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>{escape(command)}</Command>
      <Arguments>{escape(arguments)}</Arguments>
    </Exec>
  </Actions>
</Task>
"""


def windows_task_args(site_root: Path, xml_file: Path | str, user: str | None = None) -> list[str]:
    """The schtasks command that registers the task from ``windows_task_xml`` saved in ``xml_file`` (UTF-16), as
    arguments for running it directly (no shell). With a user, schtasks itself asks for that user's Windows
    password, once."""
    args = [system_tool("schtasks"), "/Create", "/TN", task_name(Path(site_root).resolve()), "/XML", str(xml_file)]
    return args + (["/RU", user, "/RP", "*"] if user else []) + ["/F"]


_SITE_ARG = re.compile(r'--site\s+(?:"([^"]*)"|(\S+))')


def task_site(definition: str) -> Path | None:
    """The site folder a task runs, from its definition (``schtasks /Query /XML``), or None when it names none."""
    from xml.sax.saxutils import unescape

    m = re.search(r"<Arguments>(.*?)</Arguments>", definition, re.S)
    found = _SITE_ARG.search(unescape(m.group(1), {"&quot;": '"', "&apos;": "'"}) if m else "")
    if not found:
        return None
    text = found.group(1) if found.group(1) is not None else found.group(2)
    # win_quote doubles the backslashes before the closing quote (C:\ is written "C:\\"); a path holds no quote
    text = re.sub(r"(\\+)$", lambda b: b.group(1)[:max(1, len(b.group(1)) // 2)], text)
    return Path(text) if text else None


def _decoded(out: bytes | str | None) -> str:
    if isinstance(out, str) or out is None:
        return out or ""
    if out[:2] in (b"\xff\xfe", b"\xfe\xff") or b"\x00" in out[:200]:
        return out.decode("utf-16", errors="replace")
    for encoding in ("utf-8", "oem", "mbcs"):
        try:
            return out.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            continue
    return out.decode("latin-1")


def same_folder(a: Path, b: Path) -> bool:
    def norm(p: Path) -> str:
        try:
            p = Path(p).resolve()
        except OSError:
            pass
        return os.path.normcase(os.path.normpath(str(p)))
    return norm(a) == norm(b)


def registered_site(site_root: Path, run: Callable[..., Any] | None = None) -> tuple[bool, Path | None]:
    """Whether a task with this site's name is registered, and the site folder it runs (None when its definition
    names none). Asks ``schtasks /Query`` through ``run``, with no console window; (False, None) off Windows or
    when schtasks can't be asked."""
    if platform.system() != "Windows":
        return False, None
    try:
        done = (run or subprocess.run)([system_tool("schtasks"), "/Query", "/TN", task_name(Path(site_root).resolve()),
                                        "/XML"], capture_output=True, timeout=30,
                                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError):
        return False, None
    if done.returncode != 0:
        return False, None                               # no task of that name
    return True, task_site(_decoded(getattr(done, "stdout", None)))


def task_clash(site_root: Path, run: Callable[..., Any] | None = None) -> str | None:
    """Why registering this site's task would replace another site's, or None. The task is named after the
    folder alone, so two sites in folders of the same name share a name: registering one would silently replace
    the other's task and stop its feeds and alerts. A task that runs this same folder may be replaced. None off
    Windows, where nothing is registered."""
    root = Path(site_root).resolve()
    name = task_name(root)
    exists, other = registered_site(root, run)
    if not exists or (other is not None and same_folder(other, root)):
        return None
    if other is None:
        return (f"A scheduled task named \"{name}\" already exists, and it doesn't say which site folder it runs. "
                "Registering would replace it, so nothing was changed. If it isn't another site's task, remove it "
                f"with schtasks /Delete /TN \"{name}\" /F and register again.")
    return (f"The scheduled task \"{name}\" already runs the site in {other}, whose folder has the same name as "
            "this one. Registering would replace it and stop that site's feeds and alerts, so nothing was "
            "changed. Rename this site's folder with folio-exchange rename-site, which registers its task "
            "under the new name.")


def os_helpers(site_root: Path, system: str) -> dict[str, str]:
    """Commands to run the task now, see its last result, and remove it (Windows); empty elsewhere."""
    if not system.lower().startswith("win"):
        return {"list": "crontab -l", "edit": "crontab -e"}
    name = task_name(site_root)
    return {"run now": f'schtasks /Run /TN "{name}"', "last result": f'schtasks /Query /TN "{name}" /V /FO LIST',
            "remove": f'schtasks /Delete /TN "{name}" /F'}
