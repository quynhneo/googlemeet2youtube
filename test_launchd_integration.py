"""Opt-in launchd integration tests with simulated time and fake routine calls."""
import json
import os
import plistlib
import re
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path


def run_child():
    root = Path(os.environ["GOOGLEMEET2YOUTUBE_HOME"]).resolve()
    temporary_root = Path(tempfile.gettempdir()).resolve()
    if root.parent.parent != temporary_root or not root.parent.name.startswith("googlemeet2youtube-test-"):
        raise SystemExit("Unsafe test data directory.")

    import schedule

    schedule.local_now = lambda: datetime.fromisoformat(os.environ["SIMULATED_NOW"])

    def fake_command(command):
        with (root / "commands.txt").open("a", encoding="utf-8") as handle:
            handle.write(command + "\n")
        return 0

    schedule.run_command = fake_command
    raise SystemExit(schedule.run_due())


@unittest.skipUnless(sys.platform == "darwin" and os.environ.get("RUN_LAUNCHD_TESTS") == "1",
                     "Set RUN_LAUNCHD_TESTS=1 on macOS to exercise launchd.")
class LaunchdIntegrationTest(unittest.TestCase):
    def wait_for_check(self, service, state_path, commands_path, expected_date, minimum_runs):
        for _ in range(40):
            result = subprocess.run(["/bin/launchctl", "print", service],
                                    capture_output=True, text=True, check=True)
            state = json.loads(state_path.read_text())
            commands = commands_path.read_text().splitlines() if commands_path.exists() else []
            runs = re.search(r"\bruns = (\d+)", result.stdout)
            if (state["status"] == "idle" and state["next_due"] == expected_date
                    and runs and int(runs.group(1)) >= minimum_runs
                    and "state = not running" in result.stdout and "last exit code = 0" in result.stdout):
                return commands
            time.sleep(0.5)
        self.fail(f"Temporary launchd test did not finish: {service}")

    def check_scenario(self, base, label_suffix, simulated_now, expected_next, should_run=True):
        root = base / label_suffix
        root.mkdir(mode=0o700)
        state_path = root / "schedule_state.json"
        commands_path = root / "commands.txt"
        state_path.write_text(json.dumps({
            "next_due": "2024-01-02T02:00:00", "last_successful": None,
            "status": "idle", "notified_due": None,
            "schedules": [{"frequency": "weekly", "weekday": "tuesday", "time": "02:00"},
                          {"frequency": "weekly", "weekday": "friday", "time": "02:00"}],
        }))
        label = f"com.googlemeet2youtube.test-{os.getpid()}-{label_suffix}"
        domain = f"gui/{os.getuid()}"
        service = f"{domain}/{label}"
        plist = root / "test.plist"
        plist.write_bytes(plistlib.dumps({
            "Label": label,
            "ProgramArguments": ["/usr/bin/caffeinate", "-i", sys.executable,
                                 str(Path(__file__).resolve()), "--child"],
            "WorkingDirectory": str(Path(__file__).resolve().parent),
            "EnvironmentVariables": {
                "GOOGLEMEET2YOUTUBE_HOME": str(root),
                "SIMULATED_NOW": simulated_now,
            },
            "StartCalendarInterval": [{"Weekday": 2, "Hour": 2, "Minute": 0},
                                      {"Weekday": 5, "Hour": 2, "Minute": 0}],
            "StartInterval": 900,
            "RunAtLoad": True,
            "Umask": 0o077,
            "StandardOutPath": str(root / "stdout.log"),
            "StandardErrorPath": str(root / "stderr.log"),
        }))
        loaded = False
        try:
            subprocess.run(["/bin/launchctl", "bootstrap", domain, str(plist)], check=True)
            loaded = True
            expected_commands = ["routine-upload-dry", "routine"] if should_run else []
            self.assertEqual(self.wait_for_check(service, state_path, commands_path, expected_next, 1),
                             expected_commands)
            subprocess.run(["/bin/launchctl", "kickstart", service], check=True)
            self.assertEqual(self.wait_for_check(service, state_path, commands_path, expected_next, 2),
                             expected_commands)
        finally:
            if loaded:
                subprocess.run(["/bin/launchctl", "bootout", service], check=True)

    def test_on_time_and_missed_runs_execute_once(self):
        with tempfile.TemporaryDirectory(prefix="googlemeet2youtube-test-") as directory:
            root = Path(directory)
            self.check_scenario(root, "before-tuesday", "2024-01-02T01:59:00", "2024-01-02T02:00:00", False)
            self.check_scenario(root, "tuesday-at-2am", "2024-01-02T02:00:00", "2024-01-05T02:00:00")
            self.check_scenario(root, "friday-at-2am", "2024-01-05T02:00:00", "2024-01-09T02:00:00")
            self.check_scenario(root, "next-login", "2024-01-06T08:00:00", "2024-01-09T02:00:00")
            self.check_scenario(root, "multiple-weeks-off", "2024-01-26T08:00:00", "2024-01-30T02:00:00")


if __name__ == "__main__" and sys.argv[1:] == ["--child"]:
    run_child()
