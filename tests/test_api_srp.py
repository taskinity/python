# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from taskinity import api, api_config


class ApiSrpSplitTests(unittest.TestCase):
    def test_reexports_and_line_budgets(self) -> None:
        self.assertIs(api.load_api_config, api_config.load_api_config)
        self.assertIs(api.save_api_config, api_config.save_api_config)
        self.assertIs(api.expose_flow, api_config.expose_flow)
        self.assertIs(api.unexpose_flow, api_config.unexpose_flow)
        self.assertIs(api.list_exposed_flows, api_config.list_exposed_flows)
        self.assertIs(api.execute_flow_api, api_config.execute_flow_api)
        self.assertIs(api.get_flow_definition, api_config.get_flow_definition)
        self.assertIs(api.DEFAULT_API_CONFIG, api_config.DEFAULT_API_CONFIG)

        pkg_dir = Path(api.__file__).resolve().parent
        self.assertLessEqual(len((pkg_dir / "api.py").read_text(encoding="utf-8").splitlines()), 365)
        self.assertLessEqual(len((pkg_dir / "api_config.py").read_text(encoding="utf-8").splitlines()), 270)

    def test_config_and_expose_flow_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            cfg_file = tmp / "api_config.json"
            dsl_dir = tmp / "dsl"
            dsl_dir.mkdir()
            (dsl_dir / "demo_flow.taskinity").write_text("flow Demo:\n  a -> b\n", encoding="utf-8")

            with (
                mock.patch.object(api_config, "API_CONFIG_FILE", cfg_file),
                mock.patch.object(api_config, "DSL_DIR", dsl_dir),
            ):
                loaded = api.load_api_config()
                self.assertEqual(loaded["exposed_flows"], [])
                self.assertTrue(api.expose_flow("demo_flow"))
                self.assertEqual(api.list_exposed_flows(), ["demo_flow"])
                self.assertTrue(api.unexpose_flow("demo_flow"))
                self.assertEqual(api.list_exposed_flows(), [])


if __name__ == "__main__":
    unittest.main()
