# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from taskinity import scheduler, scheduler_cli


class SchedulerSrpSplitTests(unittest.TestCase):
    def test_reexports_and_line_budgets(self) -> None:
        self.assertIs(scheduler.ScheduleManager, scheduler_cli.ScheduleManager)
        self.assertIs(scheduler.main, scheduler_cli.main)
        self.assertIs(scheduler_cli.TaskScheduler, scheduler.TaskScheduler)
        self.assertEqual(scheduler.ScheduleType.INTERVAL.value, "interval")

        pkg_dir = Path(scheduler.__file__).resolve().parent
        core_lines = len((pkg_dir / "scheduler.py").read_text(encoding="utf-8").splitlines())
        cli_lines = len((pkg_dir / "scheduler_cli.py").read_text(encoding="utf-8").splitlines())
        self.assertLessEqual(core_lines, 495)
        self.assertLessEqual(cli_lines, 260)

    def test_task_scheduler_and_manager_delegation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            if not scheduler.SCHEDULE_AVAILABLE:
                with self.assertRaises(ImportError):
                    scheduler.TaskScheduler(storage_dir=tmp)
            with mock.patch.object(scheduler, "SCHEDULE_AVAILABLE", True):
                mgr = scheduler_cli.ScheduleManager(storage_dir=tmp)
                self.assertEqual(mgr.scheduler.list_schedules(), [])


if __name__ == "__main__":
    unittest.main()
