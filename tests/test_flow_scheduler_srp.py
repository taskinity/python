# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

import importlib.util
import sys
import tempfile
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
            self.assertLessEqual(len((pkg_dir / "flow_scheduler.py").read_text(encoding="utf-8").splitlines()), 460)
            self.assertLessEqual(
                len((pkg_dir / "flow_schedule_model.py").read_text(encoding="utf-8").splitlines()), 295
            )

    def test_flow_schedule_run_resolves_load_dsl_and_save_schedule(self) -> None:
        with mock.patch.dict(sys.modules, _schedule_stub()):
            from taskinity import flow_schedule_model, flow_scheduler

            with tempfile.NamedTemporaryFile("w", suffix=".dsl", delete=False, encoding="utf-8") as tmp:
                tmp.write("flow Demo:\n  start -> end\n")
                dsl_path = tmp.name

            try:
                fs = flow_schedule_model.FlowSchedule(
                    schedule_id="sch-run-01",
                    dsl_path=dsl_path,
                    input_data={"x": 2},
                    schedule_type="interval",
                    interval_minutes=10,
                    enabled=False,
                )
                with (
                    mock.patch.object(flow_schedule_model, "run_flow_from_dsl", return_value={"ok": True}) as mock_run,
                    mock.patch.object(flow_scheduler, "save_schedule") as mock_save,
                ):
                    result = fs.run()

                self.assertEqual(result["status"], "SUCCESS")
                self.assertEqual(result["result"], {"ok": True})
                mock_run.assert_called_once()
                self.assertIn("flow Demo:", mock_run.call_args[0][0])
                mock_save.assert_called_once_with(fs)
            finally:
                Path(dsl_path).unlink(missing_ok=True)


if __name__ == "__main__":
    unittest.main()
