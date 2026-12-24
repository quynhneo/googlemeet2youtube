#!/usr/bin/env python3
"""Install and run the configurable macOS routine scheduler."""
from __future__ import annotations

import argparse
import calendar
import fcntl
import json
import os
import plistlib
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path

from auth import CLIENT_SECRET, TOKEN, UPLOADED_LOG
from settings import CONFIG_FILE, DATA_DIR, load_settings

LABEL = "com.googlemeet2youtube.routine"
PROJECT_DIR = Path(__file__).resolve().parent
STATE_FILE = DATA_DIR / "schedule_state.json"
LOCK_FILE = DATA_DIR / "schedule.lock"
AGENT_FILE = Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"
LOG_DIR = DATA_DIR / "logs"
DEFAULT_SCHEDULES = [{"frequency": "weekly", "weekday": "friday", "time": "02:00"}]
WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")


def local_now():
    return datetime.now().astimezone()


def validate_schedules(schedules):
    if not isinstance(schedules, list) or not schedules:
        raise ValueError("schedules must be a nonempty list.")
    for entry in schedules:
        if not isinstance(entry, dict):
            raise ValueError("Each schedule must be an object.")
        frequency = entry.get("frequency")
        allowed = {"daily": {"frequency", "time"}, "weekly": {"frequency", "time", "weekday"},
                   "monthly": {"frequency", "time", "day"}}
        if not isinstance(frequency, str) or frequency not in allowed or set(entry) != allowed[frequency]:
            raise ValueError("Each schedule needs frequency, time, and the appropriate weekday or day.")
        value = entry["time"]
        if not isinstance(value, str) or len(value) != 5 or value[2] != ":" or \
                not value[:2].isascii() or not value[:2].isdigit() or \
                not value[3:].isascii() or not value[3:].isdigit() or \
                int(value[:2]) > 23 or int(value[3:]) > 59:
            raise ValueError("Schedule time must be in 24-hour HH:MM format.")
        if frequency == "weekly" and entry["weekday"] not in WEEKDAYS:
            raise ValueError("Weekly weekday must be a lowercase English weekday name.")
        if frequency == "monthly" and (type(entry["day"]) is not int or not 1 <= entry["day"] <= 31):
            raise ValueError("Monthly day must be an integer from 1 through 31.")
    return schedules


def configured_schedules():
    settings = load_settings()
    if settings is None:
        raise RuntimeError("Private configuration is required before scheduling.")
    return validate_schedules(settings.get("schedules", DEFAULT_SCHEDULES))


def next_occurrence(schedules, now):
    now = now.replace(tzinfo=None)
    candidates = []
    for entry in validate_schedules(schedules):
        hour, minute = map(int, entry["time"].split(":"))
        today = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if entry["frequency"] == "daily":
            candidate = today if today > now else today + timedelta(days=1)
        elif entry["frequency"] == "weekly":
            days = (WEEKDAYS.index(entry["weekday"]) - today.weekday()) % 7
            candidate = today + timedelta(days=days)
            if candidate <= now:
                candidate += timedelta(days=7)
        else:
            day = min(entry["day"], calendar.monthrange(now.year, now.month)[1])
            candidate = today.replace(day=day)
            if candidate <= now:
                year = now.year + (now.month == 12)
                month = now.month % 12 + 1
                day = min(entry["day"], calendar.monthrange(year, month)[1])
                candidate = today.replace(year=year, month=month, day=day)
        candidates.append(candidate)
    return min(candidates)


def due(next_due, now):
    return now.replace(tzinfo=None) >= next_due


def save_state(state):
    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=DATA_DIR,
                                         prefix=".schedule-", delete=False) as handle:
            temporary_path = Path(handle.name)
            json.dump(state, handle, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        temporary_path.replace(STATE_FILE)
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def read_state():
    state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    if not isinstance(state, dict) or state.get("status") not in {"idle", "running", "failed"}:
        raise ValueError(f"Invalid scheduler state in {STATE_FILE}")
    try:
        value = state["next_due"]
        next_due = datetime.fromisoformat(value)
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"Invalid next due time in {STATE_FILE}") from exc
    if next_due.tzinfo is not None:
        raise ValueError(f"Next due time in {STATE_FILE} must be local wall time.")
    if "schedules" not in state:
        if len(value) != 10 or next_due.weekday() != 4:
            raise ValueError(f"Legacy next due date in {STATE_FILE} must be a Friday.")
        state["schedules"] = [dict(entry) for entry in DEFAULT_SCHEDULES]
        next_due = next_due.replace(hour=2)
        state["next_due"] = next_due.isoformat()
    else:
        validate_schedules(state["schedules"])
        if len(value) == 10:
            raise ValueError(f"Next due time in {STATE_FILE} must include a time.")
    if next_occurrence(state["schedules"], next_due - timedelta(microseconds=1)) != next_due:
        raise ValueError(f"Next due time in {STATE_FILE} does not match the saved schedules.")
    return state


@contextmanager
def scheduler_lock():
    descriptor = os.open(LOCK_FILE, os.O_CREAT | os.O_RDWR, 0o600)
    with os.fdopen(descriptor, "r+") as handle:
        os.fchmod(handle.fileno(), 0o600)
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def notify(message):
    if sys.platform != "darwin":
        return
    try:
        result = subprocess.run(
            ["/usr/bin/osascript", "-e",
             f'display notification "{message}" with title "Google Meet to YouTube"'],
            check=False, timeout=10,
        )
        if result.returncode:
            print("Could not display the scheduler notification.", file=sys.stderr)
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"Could not display the scheduler notification: {exc}", file=sys.stderr)


def run_command(command):
    return subprocess.run([sys.executable, str(PROJECT_DIR / "ytmanage.py"), command],
                          cwd=PROJECT_DIR, check=False).returncode


def has_pending_approvals():
    uploaded_path = DATA_DIR / "uploaded.json"
    if not uploaded_path.is_file():
        return False
    try:
        data = json.loads(uploaded_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(data, dict) and bool(data.get("pending_approvals"))


def run_due():
    print(f"Scheduler Python: {sys.version.split()[0]}.", flush=True)
    with scheduler_lock() as acquired:
        if not acquired:
            print("A scheduler run is already in progress.")
            return 0
        state = read_state()
        if state["status"] in {"running", "failed"}:
            if state["status"] == "running":
                state["status"] = "failed"
                save_state(state)
                notify("A previous routine was interrupted. Check the log before retrying.")
            print("A previous routine failed or was interrupted; inspect YouTube and the logs before resetting.", file=sys.stderr)
            return 1
        if has_pending_approvals():
            print("Checking pending email approvals.", flush=True)
            if run_command("check-email-approvals"):
                print("Email approval check failed; it will be retried.", file=sys.stderr)
        now = local_now()
        next_time = datetime.fromisoformat(state["next_due"])
        if not due(next_time, now):
            print(f"Routine not due; next scheduled time: {next_time}.")
            return 0
        print(f"Checking readiness for the routine due {next_time}.", flush=True)
        if run_command("routine-upload-dry"):
            print("Read-only readiness check failed; it will be retried.", file=sys.stderr)
            if state.get("notified_due") != state["next_due"]:
                state["notified_due"] = state["next_due"]
                save_state(state)
                notify("Routine readiness check failed. See the private log.")
            return 1
        state["status"] = "running"
        state["notified_due"] = None
        save_state(state)
        print("Starting the routine.", flush=True)
        result = run_command("routine")
        if result:
            state["status"] = "failed"
            save_state(state)
            print(f"Routine failed with exit status {result}; automatic retry is paused.", file=sys.stderr)
            notify("Routine failed. Check YouTube and the private log before retrying.")
            return result
        completed = local_now()
        state["status"] = "idle"
        state["last_successful"] = completed.isoformat()
        state["next_due"] = next_occurrence(state["schedules"], completed).isoformat()
        save_state(state)
        print(f"Routine completed; next scheduled time: {state['next_due']}.", flush=True)
        return 0


def reset_failed():
    with scheduler_lock() as acquired:
        if not acquired:
            raise RuntimeError("The scheduled routine is still running.")
        state = read_state()
        if state["status"] not in {"running", "failed"}:
            raise ValueError("There is no failed or interrupted run to reset.")
        state["status"] = "idle"
        state["notified_due"] = None
        save_state(state)
        print("Failure reset. The next scheduled check will retry if the routine is due.")


def calendar_intervals(schedules):
    intervals = []
    for entry in validate_schedules(schedules):
        hour, minute = map(int, entry["time"].split(":"))
        interval = {"Hour": hour, "Minute": minute}
        if entry["frequency"] == "weekly":
            interval["Weekday"] = (WEEKDAYS.index(entry["weekday"]) + 1) % 7
        if interval not in intervals:
            intervals.append(interval)
    return intervals[0] if len(intervals) == 1 else intervals


def agent_configuration(schedules=None):
    schedules = validate_schedules(schedules if schedules is not None else DEFAULT_SCHEDULES)
    return {
        "Label": LABEL,
        "ProgramArguments": ["/usr/bin/caffeinate", "-i", sys.executable, str(Path(__file__).resolve()), "run-due"],
        "WorkingDirectory": str(PROJECT_DIR),
        "EnvironmentVariables": {
            "GOOGLEMEET2YOUTUBE_HOME": str(DATA_DIR.resolve()),
            "MPLBACKEND": "Agg",
            "PYTHONUNBUFFERED": "1",
        },
        "StartCalendarInterval": calendar_intervals(schedules),
        "StartInterval": 900,
        "RunAtLoad": True,
        "Umask": 0o077,
        "StandardOutPath": str(LOG_DIR / "routine.out.log"),
        "StandardErrorPath": str(LOG_DIR / "routine.err.log"),
    }


def write_file_bytes(path, data):
    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(mode="wb", dir=path.parent,
                                         prefix=".scheduler-runtime-", delete=False) as handle:
            temporary_path = Path(handle.name)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        temporary_path.replace(path)
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def update_runtime():
    """Replace only the agent interpreter, preserving the existing schedule state."""
    if sys.platform != "darwin":
        raise RuntimeError("The launchd scheduler can only be updated on macOS.")
    if not os.path.isabs(sys.executable) or not os.access(sys.executable, os.X_OK):
        raise RuntimeError("The selected Python interpreter is not executable.")
    with scheduler_lock() as acquired:
        if not acquired:
            raise RuntimeError("The scheduled routine is still running.")
        state = read_state()
        if state["status"] != "idle":
            raise RuntimeError("Resolve the previous scheduler failure before changing its runtime.")
        if due(datetime.fromisoformat(state["next_due"]), local_now()):
            raise RuntimeError("The scheduled routine is due; let it complete before changing its runtime.")
        original_state = STATE_FILE.read_bytes()
        original = AGENT_FILE.read_bytes()
        agent = plistlib.loads(original)
        if not isinstance(agent, dict):
            raise RuntimeError("The existing launch agent is not a property list dictionary.")
        args = agent.get("ProgramArguments")
        environment = agent.get("EnvironmentVariables")
        if (agent.get("Label") != LABEL or not isinstance(args, list) or len(args) != 5
                or args[:2] != ["/usr/bin/caffeinate", "-i"]
                or not isinstance(args[2], str)
                or args[3:] != [str(Path(__file__).resolve()), "run-due"]
                or not isinstance(environment, dict)
                or environment.get("GOOGLEMEET2YOUTUBE_HOME") != str(DATA_DIR.resolve())
                or agent.get("StartCalendarInterval") != calendar_intervals(state["schedules"])
                or agent.get("RunAtLoad") is not True or agent.get("StartInterval") != 900):
            raise RuntimeError("The existing launch agent does not match this project; it was not changed.")
        domain = f"gui/{os.getuid()}"
        service = f"{domain}/{LABEL}"
        active = subprocess.run(["/bin/launchctl", "print", service], check=True,
                                capture_output=True, text=True)
        if args[2] == sys.executable:
            if sys.executable not in active.stdout:
                raise RuntimeError("The loaded launch agent does not match its saved configuration.")
            print("The launch agent already uses this Python interpreter.")
            return
        args[2] = sys.executable
        candidate = None
        backup = None
        stopped = False
        try:
            with tempfile.NamedTemporaryFile(mode="wb", dir=DATA_DIR, prefix="launchd-runtime-backup-",
                                             suffix=".plist", delete=False) as handle:
                backup = Path(handle.name)
                handle.write(original)
                handle.flush()
                os.fsync(handle.fileno())
            with tempfile.NamedTemporaryFile(mode="wb", dir=AGENT_FILE.parent,
                                             prefix=".scheduler-runtime-", delete=False) as handle:
                candidate = Path(handle.name)
                plistlib.dump(agent, handle)
                handle.flush()
                os.fsync(handle.fileno())
            subprocess.run(["/usr/bin/plutil", "-lint", str(candidate)], check=True)
            if AGENT_FILE.read_bytes() != original:
                raise RuntimeError("The launch agent changed during validation; it was not replaced.")
            subprocess.run(["/bin/launchctl", "bootout", service], check=True)
            stopped = True
            candidate.replace(AGENT_FILE)
            candidate = None
            subprocess.run(["/bin/launchctl", "bootstrap", domain, str(AGENT_FILE)], check=True)
            active = subprocess.run(["/bin/launchctl", "print", service], check=True,
                                    capture_output=True, text=True)
            if sys.executable not in active.stdout:
                raise RuntimeError("The reloaded launch agent is not using the selected Python.")
            if STATE_FILE.read_bytes() != original_state:
                raise RuntimeError("Scheduler state changed during the runtime update.")
        except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as exc:
            if stopped:
                try:
                    loaded = subprocess.run(["/bin/launchctl", "print", service],
                                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                            check=False).returncode == 0
                    if loaded:
                        subprocess.run(["/bin/launchctl", "bootout", service], check=True)
                    write_file_bytes(AGENT_FILE, original)
                    subprocess.run(["/bin/launchctl", "bootstrap", domain, str(AGENT_FILE)], check=True)
                    subprocess.run(["/bin/launchctl", "print", service], check=True, stdout=subprocess.DEVNULL)
                except (OSError, subprocess.CalledProcessError) as rollback_error:
                    raise RuntimeError(f"Runtime update and rollback failed; restore the private backup at {backup}.") from rollback_error
                raise RuntimeError("Runtime update failed; the previous launch agent was restored.") from exc
            raise
        finally:
            if candidate is not None:
                candidate.unlink(missing_ok=True)
        print(f"Launch agent updated to {sys.executable}; previous configuration backed up at {backup}.")


def update_schedule():
    if sys.platform != "darwin":
        raise RuntimeError("The launchd scheduler can only be updated on macOS.")
    schedules = configured_schedules()
    with scheduler_lock() as acquired:
        if not acquired:
            raise RuntimeError("The scheduled routine is still running.")
        state = read_state()
        if state["status"] != "idle":
            raise RuntimeError("Resolve the previous scheduler failure before changing its schedule.")
        now = local_now()
        if due(datetime.fromisoformat(state["next_due"]), now):
            raise RuntimeError("The scheduled routine is due; let it complete before changing its schedule.")
        original_state = STATE_FILE.read_bytes()
        original_agent = AGENT_FILE.read_bytes()
        agent = plistlib.loads(original_agent)
        args = agent.get("ProgramArguments") if isinstance(agent, dict) else None
        environment = agent.get("EnvironmentVariables") if isinstance(agent, dict) else None
        if (not isinstance(agent, dict) or agent.get("Label") != LABEL or
                not isinstance(args, list) or len(args) != 5 or args[:2] != ["/usr/bin/caffeinate", "-i"] or
                not isinstance(args[2], str) or args[3:] != [str(Path(__file__).resolve()), "run-due"] or
                not isinstance(environment, dict) or environment.get("GOOGLEMEET2YOUTUBE_HOME") != str(DATA_DIR.resolve()) or
                agent.get("StartCalendarInterval") != calendar_intervals(state["schedules"]) or
                agent.get("RunAtLoad") is not True or agent.get("StartInterval") != 900):
            raise RuntimeError("The existing launch agent does not match this project; it was not changed.")
        domain = f"gui/{os.getuid()}"
        service = f"{domain}/{LABEL}"
        active = subprocess.run(["/bin/launchctl", "print", service], check=True, capture_output=True, text=True)
        if args[2] not in active.stdout:
            raise RuntimeError("The loaded launch agent does not match its saved configuration.")
        if schedules == state["schedules"]:
            print("The configured schedule is already active.")
            return
        agent["StartCalendarInterval"] = calendar_intervals(schedules)
        state["schedules"] = schedules
        state["next_due"] = next_occurrence(schedules, now).isoformat()
        state["notified_due"] = None
        candidate = None
        backups = []
        stopped = False
        try:
            for kind, content in (("agent", original_agent), ("state", original_state)):
                with tempfile.NamedTemporaryFile(mode="wb", dir=DATA_DIR, prefix=f"schedule-{kind}-backup-",
                                                 delete=False) as handle:
                    backups.append(Path(handle.name))
                    handle.write(content)
                    handle.flush()
                    os.fsync(handle.fileno())
            with tempfile.NamedTemporaryFile(mode="wb", dir=AGENT_FILE.parent,
                                             prefix=".scheduler-update-", delete=False) as handle:
                candidate = Path(handle.name)
                plistlib.dump(agent, handle)
                handle.flush()
                os.fsync(handle.fileno())
            subprocess.run(["/usr/bin/plutil", "-lint", str(candidate)], check=True)
            if AGENT_FILE.read_bytes() != original_agent or STATE_FILE.read_bytes() != original_state:
                raise RuntimeError("The scheduler changed during validation; it was not replaced.")
            subprocess.run(["/bin/launchctl", "bootout", service], check=True)
            stopped = True
            candidate.replace(AGENT_FILE)
            candidate = None
            save_state(state)
            subprocess.run(["/bin/launchctl", "bootstrap", domain, str(AGENT_FILE)], check=True)
            active = subprocess.run(["/bin/launchctl", "print", service], check=True, capture_output=True, text=True)
            if args[2] not in active.stdout:
                raise RuntimeError("The reloaded launch agent is not using the expected Python.")
        except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as exc:
            if stopped:
                try:
                    loaded = subprocess.run(["/bin/launchctl", "print", service],
                                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                            check=False).returncode == 0
                    if loaded:
                        subprocess.run(["/bin/launchctl", "bootout", service], check=True)
                    write_file_bytes(AGENT_FILE, original_agent)
                    write_file_bytes(STATE_FILE, original_state)
                    subprocess.run(["/bin/launchctl", "bootstrap", domain, str(AGENT_FILE)], check=True)
                    subprocess.run(["/bin/launchctl", "print", service], check=True, stdout=subprocess.DEVNULL)
                except (OSError, subprocess.CalledProcessError) as rollback_error:
                    raise RuntimeError(f"Schedule update and rollback failed; restore private backups: {backups}.") from rollback_error
                raise RuntimeError("Schedule update failed; the previous launch agent and state were restored.") from exc
            raise
        finally:
            if candidate is not None:
                candidate.unlink(missing_ok=True)
        print(f"Schedule updated. Next run: {state['next_due']} local time; private backups: {backups}.")


def install():
    if sys.platform != "darwin":
        raise RuntimeError("The launchd scheduler can only be installed on macOS.")
    if load_settings() is None or any(not path.is_file() for path in (CONFIG_FILE, CLIENT_SECRET, TOKEN, UPLOADED_LOG)):
        raise RuntimeError("Private configuration, OAuth credentials, and upload history are required before scheduling.")
    if STATE_FILE.exists() or AGENT_FILE.exists():
        raise RuntimeError("Scheduler state or launch agent already exists; neither will be overwritten.")
    if not os.access("/usr/bin/caffeinate", os.X_OK):
        raise RuntimeError("The macOS caffeinate executable is unavailable.")
    domain = f"gui/{os.getuid()}"
    if subprocess.run(["/bin/launchctl", "print", f"{domain}/{LABEL}"],
                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False).returncode == 0:
        raise RuntimeError("The launchd job is already loaded.")
    LOG_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    LOG_DIR.chmod(0o700)
    AGENT_FILE.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    schedules = configured_schedules()
    state = {"next_due": next_occurrence(schedules, local_now()).isoformat(), "schedules": schedules,
             "last_successful": None,
             "status": "idle", "notified_due": None}
    descriptor = os.open(STATE_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        json.dump(state, handle, indent=2)
    agent_created = False
    try:
        descriptor = os.open(AGENT_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        agent_created = True
        with os.fdopen(descriptor, "wb") as handle:
            plistlib.dump(agent_configuration(schedules), handle)
        subprocess.run(["/usr/bin/plutil", "-lint", str(AGENT_FILE)], check=True)
        subprocess.run(["/bin/launchctl", "bootstrap", domain, str(AGENT_FILE)], check=True)
    except (OSError, subprocess.CalledProcessError):
        loaded = subprocess.run(["/bin/launchctl", "print", f"{domain}/{LABEL}"],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False).returncode == 0
        if not loaded:
            if agent_created:
                AGENT_FILE.unlink(missing_ok=True)
            STATE_FILE.unlink(missing_ok=True)
        raise
    subprocess.run(["/bin/launchctl", "print", f"{domain}/{LABEL}"], check=True,
                   stdout=subprocess.DEVNULL)
    print(f"Installed. First scheduled run: {state['next_due']} local time.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["install", "update-runtime", "update-schedule", "run-due", "reset-failed"])
    args = parser.parse_args()
    try:
        if args.command == "install":
            install()
        elif args.command == "update-runtime":
            update_runtime()
        elif args.command == "update-schedule":
            update_schedule()
        elif args.command == "run-due":
            raise SystemExit(run_due())
        else:
            reset_failed()
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as exc:
        raise SystemExit(f"Scheduler error: {exc}") from exc


if __name__ == "__main__":
    main()
