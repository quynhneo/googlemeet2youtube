import plistlib
import subprocess
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import call, patch

import schedule


class ScheduleTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        root = Path(self.directory.name)
        self.state = root / "schedule_state.json"
        self.agent = root / "LaunchAgents" / "job.plist"
        patches = patch.multiple(schedule, DATA_DIR=root, STATE_FILE=self.state,
                                 LOCK_FILE=root / "schedule.lock", AGENT_FILE=self.agent,
                                 LOG_DIR=root / "logs")
        patches.start()
        self.addCleanup(patches.stop)

    def write_state(self, **overrides):
        state = {"next_due": "2024-01-05", "last_successful": None,
                 "status": "idle", "notified_due": None}
        state.update(overrides)
        schedule.save_state(state)

    def test_calendar_boundaries(self):
        self.assertEqual(schedule.next_occurrence(schedule.DEFAULT_SCHEDULES, datetime(2024, 1, 5, 1, 59)),
                         datetime(2024, 1, 5, 2))
        self.assertEqual(schedule.next_occurrence(schedule.DEFAULT_SCHEDULES, datetime(2024, 1, 5, 2)),
                         datetime(2024, 1, 12, 2))
        self.assertFalse(schedule.due(datetime(2024, 1, 5, 2), datetime(2024, 1, 5, 1, 59)))
        self.assertTrue(schedule.due(datetime(2024, 1, 5, 2), datetime(2024, 1, 6, 8)))

    def test_multiple_schedules_and_month_end(self):
        schedules = [{"frequency": "weekly", "weekday": "tuesday", "time": "02:00"},
                     {"frequency": "weekly", "weekday": "friday", "time": "02:00"},
                     {"frequency": "daily", "time": "03:30"}]
        self.assertEqual(schedule.next_occurrence(schedules, datetime(2024, 1, 1, 23)), datetime(2024, 1, 2, 2))
        self.assertEqual(schedule.next_occurrence(schedules, datetime(2024, 1, 2, 2)), datetime(2024, 1, 2, 3, 30))
        monthly = [{"frequency": "monthly", "day": 31, "time": "09:15"}]
        self.assertEqual(schedule.next_occurrence(monthly, datetime(2024, 2, 1)), datetime(2024, 2, 29, 9, 15))
        self.assertEqual(schedule.next_occurrence(monthly, datetime(2025, 2, 1)), datetime(2025, 2, 28, 9, 15))
        self.assertEqual(schedule.next_occurrence(monthly, datetime(2025, 2, 28, 9, 15)), datetime(2025, 3, 31, 9, 15))
        self.assertEqual(schedule.calendar_intervals(monthly), {"Hour": 9, "Minute": 15})

    def test_multiple_missed_occurrences_coalesce(self):
        schedules = [{"frequency": "weekly", "weekday": "tuesday", "time": "02:00"},
                     {"frequency": "weekly", "weekday": "friday", "time": "02:00"},
                     {"frequency": "daily", "time": "02:00"}]
        self.write_state(next_due="2024-01-02T02:00:00", schedules=schedules)
        with patch.object(schedule, "local_now", return_value=datetime(2024, 1, 6, 8)), \
                patch.object(schedule, "run_command", side_effect=[0, 0]) as run:
            self.assertEqual(schedule.run_due(), 0)
            self.assertEqual(schedule.read_state()["next_due"], "2024-01-07T02:00:00")
            self.assertEqual(schedule.run_due(), 0)
        self.assertEqual(run.call_args_list, [call("routine-upload-dry"), call("routine")])

    def test_invalid_schedule_configuration_is_rejected(self):
        for value in ([], [{"frequency": "daily", "time": "24:00"}],
                      [{"frequency": "weekly", "time": "02:00", "weekday": "tue"}],
                      [{"frequency": "monthly", "time": "02:00", "day": True}],
                      [{"frequency": "monthly", "time": "02:00", "day": 32}],
                      [{"frequency": [], "time": "02:00"}]):
            with self.subTest(value=value), self.assertRaises(ValueError):
                schedule.validate_schedules(value)

    def test_missed_run_executes_once_and_advances_schedule(self):
        self.write_state()
        with patch.object(schedule, "local_now", return_value=datetime(2024, 1, 6, 8)), \
             patch.object(schedule, "run_command", side_effect=[0, 0]) as run:
            self.assertEqual(schedule.run_due(), 0)
            self.assertEqual(run.call_args_list, [call("routine-upload-dry"), call("routine")])
            self.assertEqual(schedule.read_state()["next_due"], "2024-01-12T02:00:00")
            self.assertEqual(schedule.run_due(), 0)
            self.assertEqual(run.call_count, 2)

    def test_friday_at_two_runs_once_not_before(self):
        self.write_state()
        with patch.object(schedule, "local_now") as now, \
             patch.object(schedule, "run_command", side_effect=[0, 0]) as run:
            now.return_value = datetime(2024, 1, 5, 1, 59)
            self.assertEqual(schedule.run_due(), 0)
            run.assert_not_called()
            now.return_value = datetime(2024, 1, 5, 2, 0)
            self.assertEqual(schedule.run_due(), 0)
            self.assertEqual(run.call_args_list, [call("routine-upload-dry"), call("routine")])
            self.assertEqual(schedule.read_state()["next_due"], "2024-01-12T02:00:00")
            self.assertEqual(schedule.run_due(), 0)
            self.assertEqual(run.call_count, 2)

    def test_failed_preflight_is_retried_without_running_routine(self):
        self.write_state()
        with patch.object(schedule, "local_now", return_value=datetime(2024, 1, 6, 8)), \
             patch.object(schedule, "run_command", side_effect=[1, 0, 0]) as run, \
             patch.object(schedule, "notify") as notify:
            self.assertEqual(schedule.run_due(), 1)
            self.assertEqual(schedule.read_state()["status"], "idle")
            self.assertEqual(schedule.run_due(), 0)
        self.assertEqual(run.call_args_list, [call("routine-upload-dry"), call("routine-upload-dry"), call("routine")])
        notify.assert_called_once()

    def test_failed_or_interrupted_routine_waits_for_explicit_reset(self):
        self.write_state()
        with patch.object(schedule, "local_now", return_value=datetime(2024, 1, 6, 8)), \
             patch.object(schedule, "run_command", side_effect=[0, 1]) as run, \
             patch.object(schedule, "notify"):
            self.assertEqual(schedule.run_due(), 1)
            self.assertEqual(schedule.read_state()["status"], "failed")
            self.assertEqual(schedule.run_due(), 1)
            self.assertEqual(run.call_count, 2)
            schedule.reset_failed()
            self.assertEqual(schedule.read_state()["status"], "idle")

        self.write_state(status="running")
        with patch.object(schedule, "run_command") as run, patch.object(schedule, "notify"):
            self.assertEqual(schedule.run_due(), 1)
            self.assertEqual(schedule.read_state()["status"], "failed")
            run.assert_not_called()

    def test_install_initializes_future_run_and_launchd_configuration(self):
        root = Path(self.directory.name)
        paths = [root / name for name in ("config.json", "client.json", "token.json", "uploads.json")]
        for path in paths:
            path.write_text("{}")
        with patch.object(schedule.sys, "platform", "darwin"), \
             patch.object(schedule.os, "access", return_value=True), \
             patch.object(schedule, "CONFIG_FILE", paths[0]), patch.object(schedule, "CLIENT_SECRET", paths[1]), \
             patch.object(schedule, "TOKEN", paths[2]), patch.object(schedule, "UPLOADED_LOG", paths[3]), \
             patch.object(schedule, "load_settings", return_value={}), \
             patch.object(schedule, "local_now", return_value=datetime(2024, 1, 6, 8)), \
             patch.object(schedule.subprocess, "run", side_effect=[
                 SimpleNamespace(returncode=1), SimpleNamespace(returncode=0),
                 SimpleNamespace(returncode=0), SimpleNamespace(returncode=0),
             ]):
            schedule.install()
        self.assertEqual(schedule.read_state()["next_due"], "2024-01-12T02:00:00")
        self.assertIsNone(schedule.read_state()["last_successful"])
        agent = plistlib.loads(self.agent.read_bytes())
        self.assertEqual(agent["StartCalendarInterval"], {"Weekday": 5, "Hour": 2, "Minute": 0})
        self.assertEqual(agent["StartInterval"], 900)
        self.assertTrue(agent["RunAtLoad"])
        self.assertEqual(agent["ProgramArguments"][-1], "run-due")
        with patch.object(schedule, "local_now", return_value=datetime(2024, 1, 6, 8)), \
             patch.object(schedule, "run_command") as run:
            self.assertEqual(schedule.run_due(), 0)
            run.assert_not_called()

    def test_invalid_non_friday_state_is_rejected(self):
        self.write_state(next_due="2024-01-06")
        with self.assertRaisesRegex(ValueError, "must be a Friday"):
            schedule.read_state()

    def test_concurrent_scheduler_check_does_not_run_routine(self):
        self.write_state()
        with schedule.scheduler_lock() as acquired, patch.object(schedule, "run_command") as run:
            self.assertTrue(acquired)
            self.assertEqual(schedule.run_due(), 0)
            run.assert_not_called()

    def test_failed_install_cleans_up_only_its_own_files(self):
        root = Path(self.directory.name)
        paths = [root / name for name in ("config.json", "client.json", "token.json", "uploads.json")]
        for path in paths:
            path.write_text("{}")
        error = subprocess.CalledProcessError(1, ["plutil"])
        with patch.object(schedule.sys, "platform", "darwin"), \
             patch.object(schedule.os, "access", return_value=True), \
             patch.object(schedule, "CONFIG_FILE", paths[0]), patch.object(schedule, "CLIENT_SECRET", paths[1]), \
             patch.object(schedule, "TOKEN", paths[2]), patch.object(schedule, "UPLOADED_LOG", paths[3]), \
             patch.object(schedule, "load_settings", return_value={}), \
             patch.object(schedule.subprocess, "run", side_effect=[
                 SimpleNamespace(returncode=1), error, SimpleNamespace(returncode=1),
             ]):
            with self.assertRaises(subprocess.CalledProcessError):
                schedule.install()
        self.assertFalse(self.state.exists())
        self.assertFalse(self.agent.exists())
        self.assertTrue(all(path.exists() for path in paths))

    def prepare_existing_agent(self):
        self.write_state(next_due="2024-01-12")
        self.agent.parent.mkdir(parents=True)
        agent = schedule.agent_configuration()
        agent["ProgramArguments"][2] = "/old/python"
        original = plistlib.dumps(agent)
        self.agent.write_bytes(original)
        return original

    def test_schedule_update_migrates_legacy_state(self):
        self.prepare_existing_agent()
        schedules = [{"frequency": "weekly", "weekday": "tuesday", "time": "02:00"},
                     {"frequency": "weekly", "weekday": "friday", "time": "02:00"}]
        with patch.object(schedule.sys, "platform", "darwin"), \
             patch.object(schedule, "load_settings", return_value={"schedules": schedules}), \
             patch.object(schedule, "local_now", return_value=datetime(2024, 1, 6, 8)), \
             patch.object(schedule.subprocess, "run",
                          return_value=SimpleNamespace(returncode=0, stdout="/old/python")):
            schedule.update_schedule()
        self.assertEqual(schedule.read_state()["next_due"], "2024-01-09T02:00:00")
        self.assertEqual(schedule.read_state()["schedules"], schedules)
        agent = plistlib.loads(self.agent.read_bytes())
        self.assertEqual(agent["StartCalendarInterval"], [
            {"Weekday": 2, "Hour": 2, "Minute": 0}, {"Weekday": 5, "Hour": 2, "Minute": 0}])
        self.assertEqual(agent["ProgramArguments"][2], "/old/python")

    def test_schedule_update_rolls_back_agent_and_state_on_failure(self):
        original_agent = self.prepare_existing_agent()
        original_state = self.state.read_bytes()
        schedules = [{"frequency": "daily", "time": "02:00"}]
        ok = SimpleNamespace(returncode=0, stdout="/old/python")
        error = subprocess.CalledProcessError(1, ["launchctl", "bootstrap"])
        with patch.object(schedule.sys, "platform", "darwin"), \
             patch.object(schedule, "load_settings", return_value={"schedules": schedules}), \
             patch.object(schedule, "local_now", return_value=datetime(2024, 1, 6, 8)), \
             patch.object(schedule.subprocess, "run", side_effect=[
                 ok, ok, ok, error, SimpleNamespace(returncode=1), ok, ok,
             ]):
            with self.assertRaisesRegex(RuntimeError, "previous launch agent and state were restored"):
                schedule.update_schedule()
        self.assertEqual(self.agent.read_bytes(), original_agent)
        self.assertEqual(self.state.read_bytes(), original_state)

    def test_schedule_update_refuses_missed_occurrence(self):
        self.prepare_existing_agent()
        original_state = self.state.read_bytes()
        with patch.object(schedule.sys, "platform", "darwin"), \
             patch.object(schedule, "load_settings", return_value={"schedules": [
                 {"frequency": "daily", "time": "02:00"}]}), \
             patch.object(schedule, "local_now", return_value=datetime(2024, 1, 12, 3)), \
             patch.object(schedule.subprocess, "run") as run:
            with self.assertRaisesRegex(RuntimeError, "routine is due"):
                schedule.update_schedule()
        run.assert_not_called()
        self.assertEqual(self.state.read_bytes(), original_state)

    def test_runtime_update_preserves_schedule_and_state(self):
        original = self.prepare_existing_agent()
        original_state = self.state.read_bytes()
        new_python = str(Path(self.directory.name) / "python")
        with patch.object(schedule.sys, "platform", "darwin"), \
             patch.object(schedule.sys, "executable", new_python), \
             patch.object(schedule.os, "access", return_value=True), \
             patch.object(schedule, "local_now", return_value=datetime(2024, 1, 6, 8)), \
             patch.object(schedule.subprocess, "run",
                          return_value=SimpleNamespace(returncode=0, stdout=new_python)) as run:
            schedule.update_runtime()
        agent = plistlib.loads(self.agent.read_bytes())
        self.assertEqual(agent["ProgramArguments"][2], new_python)
        self.assertEqual(agent["StartCalendarInterval"], {"Weekday": 5, "Hour": 2, "Minute": 0})
        self.assertEqual(self.state.read_bytes(), original_state)
        backups = list(Path(self.directory.name).glob("launchd-runtime-backup-*.plist"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_bytes(), original)
        self.assertTrue(any("bootout" in c.args[0] for c in run.call_args_list))
        self.assertTrue(any("bootstrap" in c.args[0] for c in run.call_args_list))

    def test_runtime_update_detects_unloaded_configuration_change(self):
        self.prepare_existing_agent()
        with patch.object(schedule.sys, "platform", "darwin"), \
             patch.object(schedule.sys, "executable", "/old/python"), \
             patch.object(schedule.os, "access", return_value=True), \
             patch.object(schedule, "local_now", return_value=datetime(2024, 1, 6, 8)), \
             patch.object(schedule.subprocess, "run",
                          return_value=SimpleNamespace(returncode=0, stdout="/different/python")):
            with self.assertRaisesRegex(RuntimeError, "does not match"):
                schedule.update_runtime()

    def test_runtime_update_refuses_when_routine_is_due(self):
        self.prepare_existing_agent()
        original_state = self.state.read_bytes()
        with patch.object(schedule.sys, "platform", "darwin"), \
             patch.object(schedule.os, "access", return_value=True), \
             patch.object(schedule, "local_now", return_value=datetime(2024, 1, 12, 3)), \
             patch.object(schedule.subprocess, "run") as run:
            with self.assertRaisesRegex(RuntimeError, "routine is due"):
                schedule.update_runtime()
        run.assert_not_called()
        self.assertEqual(self.state.read_bytes(), original_state)

    def test_runtime_update_refuses_unexpected_agent_configuration(self):
        original = self.prepare_existing_agent()
        agent = plistlib.loads(original)
        agent["StartCalendarInterval"]["Hour"] = 3
        self.agent.write_bytes(plistlib.dumps(agent))
        with patch.object(schedule.sys, "platform", "darwin"), \
             patch.object(schedule.os, "access", return_value=True), \
             patch.object(schedule, "local_now", return_value=datetime(2024, 1, 6, 8)), \
             patch.object(schedule.subprocess, "run") as run:
            with self.assertRaisesRegex(RuntimeError, "does not match"):
                schedule.update_runtime()
        run.assert_not_called()

    def test_pending_approvals_are_checked_even_when_routine_not_due(self):
        self.write_state()
        uploaded = Path(self.directory.name) / "uploaded.json"
        uploaded.write_text('{"uploads": {}, "pending_approvals": {"req-1": {}}}')
        with patch.object(schedule, "local_now", return_value=datetime(2024, 1, 5, 1, 59)), \
             patch.object(schedule, "run_command", side_effect=[1, 0]) as run:
            self.assertEqual(schedule.run_due(), 0)
            self.assertEqual(schedule.read_state()["status"], "idle")
            self.assertEqual(schedule.run_due(), 0)
        self.assertEqual(run.call_args_list, [call("check-email-approvals"), call("check-email-approvals")])
        uploaded.write_text('{"uploads": {}}')
        with patch.object(schedule, "local_now", return_value=datetime(2024, 1, 5, 1, 59)), \
             patch.object(schedule, "run_command") as run:
            self.assertEqual(schedule.run_due(), 0)
            run.assert_not_called()

    def test_runtime_update_restores_old_agent_after_bootstrap_failure(self):
        original = self.prepare_existing_agent()
        original_state = self.state.read_bytes()
        ok = SimpleNamespace(returncode=0)
        error = subprocess.CalledProcessError(1, ["launchctl", "bootstrap"])
        with patch.object(schedule.sys, "platform", "darwin"), \
             patch.object(schedule.sys, "executable", "/new/python"), \
             patch.object(schedule.os, "access", return_value=True), \
             patch.object(schedule, "local_now", return_value=datetime(2024, 1, 6, 8)), \
             patch.object(schedule.subprocess, "run", side_effect=[
                 ok, ok, ok, error, SimpleNamespace(returncode=1), ok, ok,
             ]):
            with self.assertRaisesRegex(RuntimeError, "previous launch agent was restored"):
                schedule.update_runtime()
        self.assertEqual(self.agent.read_bytes(), original)
        self.assertEqual(self.state.read_bytes(), original_state)


if __name__ == "__main__":
    unittest.main()
