# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

import importlib.util
import sys
import types
import unittest
from pathlib import Path
from unittest import mock


def _schedule_stub() -> dict[str, types.ModuleType]:
    if importlib.util.find_spec("schedule") is not None:
        return {}
    return {
        "schedule": types.SimpleNamespace(  # type: ignore[dict-item]
            every=lambda *_a, **_kw: None,
            clear=lambda *_a, **_kw: None,
            run_pending=lambda *_a, **_kw: None,
        )
    }


class FlowSchedulerSrpSplitTests(unittest.TestCase):
    def test_reexports_roundtrip_and_line_budgets(self) -> None:
        with mock.patch.dict(sys.modules, _schedule_stub()):
            from taskinity import flow_schedule_model, flow_scheduler

            self.assertIs(flow_scheduler.FlowSchedule, flow_schedule_model.FlowSchedule)
            fs = flow_scheduler.FlowSchedule(
                schedule_id="sch-01",
                dsl_path="demo.dsl",
                input_data={"x": 1},
                schedule_type="interval",
                interval_minutes=15,
                enabled=False,
            )
            data = fs.to_dict()
            restored = flow_scheduler.FlowSchedule.from_dict(data)
            self.assertEqual(restored.schedule_id, "sch-01")
            self.assertEqual(restored.interval_minutes, 15)
            self.assertFalse(restored.enabled)

            pkg_dir = Path(flow_scheduler.__file__).resolve().parent
            self.assertLessEqual(len((pkg_dir / "flow_scheduler.py").read_text(encoding="utf-8").splitlines()), 455)
            self.assertLessEqual(len((pkg_dir / "flow_schedule_model.py").read_text(encoding="utf-8").splitlines()), 295)


if __name__ == "__main__":
    unittest.main()
