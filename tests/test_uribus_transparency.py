# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

from taskinity.oqllm_bridge import OQLLMClient
from taskinity.wellman_uri import FORBIDDEN_URIS, SUPPORTED_URIS, invoke_uri


class UriBusTransparencyTests(unittest.TestCase):
    def test_uribus_autonomy_profile_validates_with_wellman(self) -> None:
        repo_root = Path(__file__).resolve().parents[1]
        profile_path = repo_root / "contracts" / "uribus-autonomy.profile.v1.json"
        self.assertTrue(profile_path.is_file())
        data = json.loads(profile_path.read_text(encoding="utf-8"))
        self.assertEqual(data["schema"], "wellmanifest.logs/uribus-autonomy-profile/v1")
        self.assertFalse(data["autonomyBoundaries"]["busGrantsExecutionAuthority"])
        self.assertFalse(data["autonomyBoundaries"]["busGrantsLeaseAuthority"])
        self.assertFalse(data["autonomyBoundaries"]["busGrantsMergeAuthority"])

        wellman_root = Path("/home/tom/github/wellmanifest/wellman")
        wellman_src = wellman_root / "src" if (wellman_root / "src" / "wellman").is_dir() else wellman_root
        if (wellman_src / "wellman").is_dir():
            if str(wellman_src) not in sys.path:
                sys.path.insert(0, str(wellman_src))
            from wellman.uribus_check import validate_uribus_autonomy_profile  # type: ignore

            findings = validate_uribus_autonomy_profile(repo_root)
            self.assertEqual(findings, [], f"Unexpected wellman findings: {findings}")

    def test_plan_to_log_pairing_secret_redaction_and_negative_boundaries(self) -> None:
        self.assertIn("proc://uribus/brief/get", FORBIDDEN_URIS)
        self.assertIn("proc://uribus/system/ping", SUPPORTED_URIS)

        with tempfile.TemporaryDirectory() as td:
            ledger = Path(td) / "uribus-ledger.ndjson"
            with self.assertRaises(PermissionError):
                invoke_uri("proc://uribus/brief/get", {}, workspace_root=td, ledger_path=ledger)
            with self.assertRaises(ValueError):
                invoke_uri("proc://taskinity/unknown/op", {}, workspace_root=td, ledger_path=ledger)

            ping = invoke_uri(
                "proc://uribus/system/ping",
                {"api_key": "SHOULD_BE_REDACTED", "nested": {"token": "ALSO_REDACTED"}},
                workspace_root=td,
                trace_id="ub_test_trace_001",
                ledger_path=ledger,
            )
            self.assertTrue(ping["ok"])
            self.assertEqual(ping["trace_id"], "ub_test_trace_001")
            self.assertTrue(ping["plan_to_log_paired"])
            self.assertFalse(ping["result"]["bus_grants_merge_authority"])

            metrics = invoke_uri("proc://uribus/metrics/plan-to-log", {}, workspace_root=td, ledger_path=ledger)
            self.assertGreaterEqual(metrics["result"]["plan_count"], 1)
            self.assertEqual(metrics["result"]["log_count"], metrics["result"]["plan_count"])
            self.assertEqual(metrics["result"]["ratio"], 1.0)

            raw_ledger = ledger.read_text(encoding="utf-8")
            self.assertNotIn("SHOULD_BE_REDACTED", raw_ledger)
            self.assertNotIn("ALSO_REDACTED", raw_ledger)
            self.assertIn("[REDACTED]", raw_ledger)

    def test_oqllm_client_propagates_uribus_trace_header(self) -> None:
        seen_headers: list[dict[str, str]] = []

        def fake_transport(method: str, url: str, headers: dict[str, str], body: bytes | None) -> tuple[int, bytes]:
            seen_headers.append(dict(headers))
            return 200, json.dumps({"ok": True, "uri": "proc://oqllm/route/nl", "result": {"matched": True}}).encode(
                "utf-8"
            )

        client = OQLLMClient("https://api.oqllm.com", transport=fake_transport, trace_id="ub_oqllm_trace_42")
        res = invoke_uri(
            "proc://taskinity/oqllm/route",
            {"query": "check status", "channel": "nl"},
            oqllm_client=client,
            trace_id="ub_oqllm_trace_42",
        )
        self.assertTrue(res["ok"])
        self.assertEqual(seen_headers[0].get("X-UriBus-Trace-Id"), "ub_oqllm_trace_42")


if __name__ == "__main__":
    unittest.main()
