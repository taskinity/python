# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

import io
import json
import os
import shutil
import stat
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from taskinity.access import AccessPolicy
from taskinity.connectors import list_remote_tickets
from taskinity.layout import (
    init_project,
    parse_coordinate,
    plan_migrate_legacy,
    scan_workspace,
    workspace_path,
)
from taskinity.lockerless_bridge import (
    LockerlessClient,
    check_providers,
    lease_provider_env,
    planfile_leased_environment,
    resolve_lockerless_token,
)
from taskinity.mcp_server import TaskinityMCPServer
from taskinity.oqllm_bridge import OQLLMClient, orchestrate_queue, plan_ticket_process
from taskinity.personauth import (
    PersonAuthDeviceClient,
    PersonAuthError,
    clear_token,
    load_token,
    save_token,
)
from taskinity.planfile_bridge import (
    create_ticket,
    get_ticket,
    list_tickets,
    process_queue,
    sync_project,
    update_ticket,
)
from taskinity.platforms import PLATFORMS, list_platforms
from taskinity.rest_api import TaskinityRestServer
from taskinity.shell import run_shell
from taskinity.wellman_uri import invoke_uri


class FakePersonAuthTransport:
    def __init__(self) -> None:
        self.poll_step = 0
        self.revoked: list[str] = []

    def __call__(self, method: str, url: str, headers: dict[str, str], body: bytes | None) -> tuple[int, bytes]:
        raw_body = body.decode("utf-8") if body else ""
        if method == "POST" and url.endswith("/oauth/device"):
            return (
                200,
                json.dumps(
                    {
                        "device_code": "pa_dev_t1",
                        "user_code": "TASK-9001",
                        "verification_uri": "https://personauth.com/device",
                        "verification_uri_complete": "https://personauth.com/device?user_code=TASK-9001",
                        "expires_in": 600,
                        "interval": 5,
                    }
                ).encode(),
            )
        if method == "POST" and url.endswith("/oauth/token"):
            self.poll_step += 1
            if self.poll_step == 1:
                return 400, json.dumps({"error": "authorization_pending"}).encode()
            if self.poll_step == 2:
                return 400, json.dumps({"error": "slow_down"}).encode()
            return 200, json.dumps({"access_token": "pa_tok_taskinity_1", "token_type": "Bearer"}).encode()
        if method == "GET" and url.endswith("/oauth/userinfo"):
            if headers.get("Authorization") != "Bearer pa_tok_taskinity_1":
                return 401, json.dumps({"error": "invalid_token"}).encode()
            return 200, json.dumps({"sub": "pa_sub_1", "email": "ops@taskinity.com"}).encode()
        if method == "POST" and url.endswith("/oauth/revoke"):
            self.revoked.append(raw_body)
            return 200, b"{}"
        return 404, json.dumps({"error": "not_found"}).encode()


class FakeLockerlessTransport:
    def __init__(self) -> None:
        self.secrets = {
            "jira": {
                "name": "jira",
                "origins": ["https://your-domain.atlassian.net"],
                "fields": {"username": "ops@taskinity.com", "api_key": "jira_secret_mock"},
            },
            "linear": {
                "name": "linear",
                "origins": ["https://api.linear.app"],
                "fields": {"api_key": "lin_secret_mock"},
            },
            "onedev": {
                "name": "onedev",
                "origins": ["https://onedev.local"],
                "fields": {"username": "onedev-bot", "password": "onedev_secret_password"},
            },
        }

    def __call__(self, method: str, url: str, headers: dict[str, str], body: bytes | None) -> tuple[int, bytes]:
        if headers.get("Authorization") not in {"Bearer lk_svc_test", "Bearer pa_tok_taskinity_1"}:
            return 401, json.dumps({"ok": False, "error": "unauthorized"}).encode()
        if method == "GET" and url.endswith("/api/v1/secrets"):
            return (
                200,
                json.dumps(
                    {
                        "ok": True,
                        "secrets": [
                            {"name": e["name"], "origins": e["origins"], "fields": list(e["fields"].keys())}
                            for e in self.secrets.values()
                        ],
                    }
                ).encode(),
            )
        if method == "POST" and "/api/v1/secrets/" in url and url.endswith("/lease"):
            payload = json.loads(body.decode("utf-8")) if body else {}
            name = url.split("/api/v1/secrets/")[1].split("/lease")[0]
            entry = self.secrets.get(name)
            if not entry:
                return 404, json.dumps({"ok": False, "error": "not_found"}).encode()
            if payload.get("origin") not in entry["origins"]:
                return 403, json.dumps({"ok": False, "error": "vault_origin_mismatch"}).encode()
            field = str(payload.get("field", ""))
            if field not in entry["fields"]:
                return 403, json.dumps({"ok": False, "error": "vault_field_empty"}).encode()
            return (
                200,
                json.dumps(
                    {
                        "ok": True,
                        "lease_id": f"lease_{name}_{field}",
                        "secret": entry["fields"][field],
                        "expires_in_seconds": int(payload.get("ttl", 120)),
                        "vault_entry_id": name,
                    }
                ).encode(),
            )
        return 404, json.dumps({"ok": False, "error": "not_found"}).encode()


class FakeOQLLMTransport:
    def __call__(self, method: str, url: str, headers: dict[str, str], body: bytes | None) -> tuple[int, bytes]:
        if method == "GET" and url.endswith("/health"):
            return 200, json.dumps({"ok": True, "service": "oqllm", "routes": ["oqlos-oqllm/oql-generate"]}).encode()
        if method == "GET" and url.endswith("/v1/models"):
            return 200, json.dumps({"data": [{"id": "oql"}, {"id": "qwen2.5:7b"}]}).encode()
        if method == "POST" and url.endswith("/v1/poa/route"):
            req = json.loads(body.decode("utf-8")) if body else {}
            return (
                200,
                json.dumps(
                    {
                        "ok": True,
                        "executed": False,
                        "autonomy_mode": req.get("autonomy_mode", "suggest"),
                        "uri": "proc://taskinity/processes/queue",
                        "procedure": "oqllm.operational.execute",
                        "summary": f"Planned route for: {req.get('query', '')[:60]}",
                    }
                ).encode(),
            )
        return 404, json.dumps({"error": "not_found"}).encode()


class FakeTicketsTransport:
    def __call__(self, method: str, url: str, headers: dict[str, str], body: bytes | None) -> tuple[int, bytes]:
        if "/rest/api/3/search/jql" in url:
            return (
                200,
                json.dumps(
                    {
                        "issues": [
                            {
                                "key": "HR-42",
                                "fields": {
                                    "summary": "Utwórz konto PersonAuth dla pracownika",
                                    "description": "Onboarding bez Git",
                                    "status": {"name": "Open"},
                                    "priority": {"name": "High"},
                                    "labels": ["hr", "onboarding"],
                                },
                            }
                        ]
                    }
                ).encode(),
            )
        if url.endswith("/graphql"):
            return (
                200,
                json.dumps(
                    {
                        "data": {
                            "issues": {
                                "nodes": [
                                    {
                                        "id": "lin-1",
                                        "identifier": "OPS-19",
                                        "title": "Eskalacja SLA",
                                        "description": "Analiza VIP",
                                        "priorityLabel": "High",
                                        "state": {"name": "Todo"},
                                        "labels": {"nodes": [{"name": "sla"}]},
                                        "url": "https://linear.app/acme/issue/OPS-19",
                                    }
                                ]
                            }
                        }
                    }
                ).encode(),
            )
        if url.endswith("/api/v2/tickets.json"):
            return (
                200,
                json.dumps(
                    {
                        "tickets": [
                            {
                                "id": 884,
                                "subject": "Webhook error",
                                "description": "Retry needed",
                                "status": "open",
                                "priority": "high",
                                "tags": ["tier2"],
                            }
                        ]
                    }
                ).encode(),
            )
        if url.endswith("/tickets") and method == "GET":
            return (
                200,
                json.dumps(
                    {
                        "tickets": [
                            {
                                "id": "ERP-1",
                                "title": "Rozlicz fakturę KSeF",
                                "status": "open",
                                "priority": "high",
                                "labels": ["finance"],
                            }
                        ]
                    }
                ).encode(),
            )
        return 404, json.dumps({"error": "not_found"}).encode()


class TaskinityPlatformTests(unittest.TestCase):
    def setUp(self) -> None:
        # Outside any Git repository: next to the checkout would be inside one for a linked worktree.
        self.test_root = Path(tempfile.mkdtemp(prefix="taskinity-test-ws-"))
        self.addCleanup(lambda: shutil.rmtree(self.test_root, ignore_errors=True))

    def test_18_platforms_and_personauth_device_flow(self) -> None:
        self.assertEqual(len(PLATFORMS), 18)
        self.assertEqual(len(list_platforms("operational")), 9)
        self.assertEqual(len(list_platforms("git")), 5)
        self.assertEqual(len(list_platforms("service_desk")), 3)

        auth_transport = FakePersonAuthTransport()
        client = PersonAuthDeviceClient(transport=auth_transport)
        start = client.start_device()
        self.assertEqual(start["user_code"], "TASK-9001")
        tok = client.poll_token(start["device_code"], interval=1, sleep_fn=lambda _s: None)
        info = client.userinfo(tok["access_token"])
        self.assertEqual(info["email"], "ops@taskinity.com")

        auth_file = self.test_root / "cfg" / "auth.json"
        saved = save_token({"access_token": tok["access_token"], "email": info["email"]}, path=auth_file)
        mode = stat.S_IMODE(saved.stat().st_mode)
        self.assertEqual(mode, 0o600)
        self.assertEqual(load_token(path=auth_file)["email"], "ops@taskinity.com")
        client.revoke(tok["access_token"])
        self.assertEqual(len(auth_transport.revoked), 1)
        self.assertTrue(clear_token(path=auth_file))

        with self.assertRaises(PersonAuthError):
            PersonAuthDeviceClient(issuer="http://evil.example.com", transport=auth_transport)

    def test_lockerless_doctor_and_ephemeral_lease(self) -> None:
        vault = FakeLockerlessTransport()
        client = LockerlessClient(base_url="https://lockerless.com", token="lk_svc_test", transport=vault)
        report = check_providers(client, ["jira", "linear", "zendesk"])
        by_id = {r["provider"]: r for r in report}
        self.assertTrue(by_id["jira"]["ready"])
        self.assertTrue(by_id["linear"]["ready"])
        self.assertFalse(by_id["zendesk"]["ready"])

        env_updates, receipts = lease_provider_env(client, ["jira"], purpose="test sync", ttl=60)
        self.assertEqual(env_updates["JIRA_TOKEN"], "jira_secret_mock")
        self.assertTrue(all("jira_secret_mock" not in json.dumps(r) for r in receipts))

        with planfile_leased_environment(client, ["onedev"], purpose="onedev lease") as (proc_env, lease_receipts):
            pw_file = Path(proc_env["ONEDEV_PASSWORD_FILE"])
            self.assertTrue(pw_file.is_file())
            self.assertEqual(stat.S_IMODE(pw_file.stat().st_mode), 0o600)
            self.assertTrue(any(r["field"] == "password_file" for r in lease_receipts))
        self.assertFalse(pw_file.exists())

        auth_file = self.test_root / "auth.json"
        save_token({"access_token": "pa_tok_taskinity_1"}, path=auth_file)
        self.assertEqual(resolve_lockerless_token(None, auth_path=auth_file), "pa_tok_taskinity_1")

    def test_domain_org_project_operational_non_git_and_real_planfile(self) -> None:
        coord_jira = parse_coordinate("https://acme.atlassian.net/hr/onboarding")
        self.assertEqual(coord_jira.canonical_path, "acme.atlassian.net/hr/onboarding")
        self.assertEqual(coord_jira.detected_provider, "jira")
        self.assertEqual(coord_jira.default_project_kind, "operational")

        coord_git = parse_coordinate("git@github.com:taskinity/python.git")
        self.assertEqual(coord_git.canonical_path, "github.com/taskinity/python")
        self.assertEqual(coord_git.default_project_kind, "git")

        with self.assertRaises(ValueError):
            parse_coordinate("../etc/passwd")

        ws = self.test_root / "workspaces"
        init_res = init_project(ws, "ops.taskinity.com/finance/invoicing", kind="operational", provider="generic")
        ops_dir = Path(init_res["path"])
        self.assertTrue(ops_dir.is_dir())
        self.assertFalse((ops_dir / ".git").exists())
        self.assertTrue((ops_dir / ".planfile").is_dir())
        self.assertTrue((ops_dir / "planfile.yaml").is_file())
        self.assertEqual(init_res["store"]["backend"], "planfile")

        # Create, list, update, queue via real Planfile on a non-Git operational directory
        t1, created = create_ticket(
            ops_dir,
            title="Zweryfikuj faktury KSeF",
            priority="high",
            executor_kind="llm",
            uri_processes=[{"id": "step-1", "name": "plan", "uri": "proc://taskinity/oqllm/plan"}],
            dedupe_key="ksef-2026-12",
        )
        self.assertTrue(created)
        t1_dup, created_dup = create_ticket(ops_dir, title="Duplicate", dedupe_key="ksef-2026-12")
        self.assertFalse(created_dup)
        self.assertEqual(t1_dup["id"], t1["id"])

        items = list_tickets(ops_dir, status="open")
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["title"], "Zweryfikuj faktury KSeF")

        queue = process_queue(ops_dir)
        self.assertEqual(queue["selected"], t1["id"])
        self.assertEqual(queue["servable"], [t1["id"]])

        # Sync external operational tickets into Planfile (dry-run then apply)
        tickets_transport = FakeTicketsTransport()
        dry = sync_project(
            ops_dir, provider="jira", origin="https://acme.atlassian.net", dry_run=True, transport=tickets_transport
        )
        self.assertTrue(dry["dry_run"])
        self.assertEqual(dry["imported"][0]["action"], "would_create")

        applied = sync_project(
            ops_dir, provider="jira", origin="https://acme.atlassian.net", dry_run=False, transport=tickets_transport
        )
        self.assertFalse(applied["dry_run"])
        self.assertEqual(applied["imported"][0]["action"], "created")
        self.assertEqual(len(list_tickets(ops_dir, status="open")), 2)

        # Verify multi-platform normalized connectors
        lin = list_remote_tickets(
            "linear", "https://api.linear.app", {"LINEAR_API_KEY": "k"}, transport=tickets_transport
        )
        self.assertEqual(lin[0].external_id, "OPS-19")
        zd = list_remote_tickets(
            "zendesk", "https://acme.zendesk.com", {"ZENDESK_API_TOKEN": "z"}, transport=tickets_transport
        )
        self.assertEqual(zd[0].external_id, "884")

        # Scan workspace finds non-Git operational project + legacy migration plan works
        scanned = scan_workspace(ws)
        self.assertEqual(len(scanned), 1)
        self.assertEqual(scanned[0]["project_kind"], "operational")
        self.assertFalse(scanned[0]["has_git"])
        self.assertTrue(scanned[0]["has_planfile"])
        self.assertEqual(scanned[0]["ticket_count"], 2)

        legacy = self.test_root / "legacy"
        (legacy / "finance" / "billing" / ".planfile").mkdir(parents=True)
        mig = plan_migrate_legacy(legacy, ws)
        self.assertEqual(mig[0]["canonical_path"], "ops.taskinity.com/finance/billing")
        self.assertEqual(mig[0]["status"], "ready")

    def test_oqllm_shell_rest_mcp_and_wellman_uri(self) -> None:
        ws = self.test_root / "ws"
        init_res = init_project(ws, "ops.taskinity.com/finance/invoicing", kind="operational", provider="generic")
        ops_dir = Path(init_res["path"])
        t1, _ = create_ticket(ops_dir, title="Zamknij rozliczenia miesięczne", priority="high", executor_kind="llm")

        oqllm = OQLLMClient(endpoint="http://127.0.0.1:11437", transport=FakeOQLLMTransport())
        self.assertTrue(oqllm.health()["ok"])
        self.assertEqual(len(oqllm.models()["data"]), 2)

        plan = plan_ticket_process(ops_dir, t1["id"], oqllm)
        self.assertFalse(plan["executed"])
        self.assertEqual(plan["proposal"]["uri"], "proc://taskinity/processes/queue")

        run_res = orchestrate_queue(ops_dir, oqllm, dry_run=False, limit=3)
        self.assertEqual(run_res["planned_count"], 1)
        self.assertTrue(run_res["plans"][0]["recorded"])
        reloaded = get_ticket(ops_dir, t1["id"])
        self.assertTrue(any("OQLLM process proposal" in n for n in reloaded["notes"]))

        # Interactive / pipeable CLI shell
        shell_in = io.StringIO(
            "projects\n"
            "use ops.taskinity.com/finance/invoicing\n"
            "tickets\n"
            "queue\n"
            f"plan {t1['id']}\n"
            "/exit\n"
        )
        shell_out = io.StringIO()
        shell_err = io.StringIO()
        rc = run_shell(ws, oqllm_client=oqllm, stdin=shell_in, stdout=shell_out, stderr=shell_err)
        self.assertEqual(rc, 0)
        lines = [json.loads(line) for line in shell_out.getvalue().strip().splitlines()]
        self.assertEqual(lines[0]["count"], 1)
        self.assertEqual(lines[1]["active_project"], "ops.taskinity.com/finance/invoicing")
        self.assertEqual(lines[3]["selected"], t1["id"])
        self.assertEqual(lines[4]["ticket_id"], t1["id"])

        # MCP JSON-RPC 2.0 server (read/mutate separation + path confinement)
        os.environ.pop("TASKINITY_MCP_ALLOW_MUTATION", None)
        mcp = TaskinityMCPServer(workspace_root=ws, oqllm_client=oqllm)
        init_msg = mcp.handle_request({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        self.assertEqual(init_msg["result"]["serverInfo"]["name"], "taskinity")

        blocked = mcp.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "taskinity_create_ticket",
                    "arguments": {"project": "ops.taskinity.com/finance/invoicing", "title": "Nope"},
                },
            }
        )
        self.assertTrue(blocked["result"]["isError"])

        os.environ["TASKINITY_MCP_ALLOW_MUTATION"] = "1"
        try:
            allowed = mcp.handle_request(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "taskinity_create_ticket",
                        "arguments": {"project": "ops.taskinity.com/finance/invoicing", "title": "Created via MCP"},
                    },
                }
            )
            self.assertFalse(allowed["result"]["isError"])
            trav = mcp.handle_request(
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {"name": "taskinity_list_tickets", "arguments": {"project": "../../etc/passwd"}},
                }
            )
            self.assertTrue(trav["result"]["isError"])
        finally:
            os.environ.pop("TASKINITY_MCP_ALLOW_MUTATION", None)

        # Wellman URI process invocation
        uri_res = invoke_uri(
            "proc://taskinity/oqllm/plan",
            {"project": "ops.taskinity.com/finance/invoicing", "ticket_id": t1["id"]},
            workspace_root=ws,
            oqllm_client=oqllm,
        )
        self.assertEqual(uri_res["schema"], "uriprocess.invocation-result/v1")
        self.assertTrue(uri_res["ok"])

        # Live loopback REST API + OpenAPI + PersonAuth bearer check
        def verifier(tok: str) -> dict[str, str]:
            if tok != "pa_valid":
                raise PersonAuthError("bad token", status=401, error="unauthorized")
            return {
                "iss": "https://personauth.com",
                "sub": "u1",
                "aud": "taskinity-test",
                "exp": 4102444800,
                "email": "ops@taskinity.com",
            }

        grants = ws.parent / f"{ws.name}-grants.json"
        self.addCleanup(grants.unlink, missing_ok=True)
        grants.write_text(
            json.dumps(
                {
                    "schema": "taskinity.access-grants/v1",
                    "audiences": ["taskinity-test"],
                    "grants": [
                        {
                            "iss": "https://personauth.com",
                            "sub": "u1",
                            "scope": "scope://ops.taskinity.com/finance/invoicing",
                            "operations": ["tickets.read", "oqllm.plan"],
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        srv = TaskinityRestServer(
            ws,
            port=0,
            oqllm_client=oqllm,
            require_auth=True,
            token_verifier=verifier,
            access_policy=AccessPolicy(grants),
        )
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        try:
            base = f"http://127.0.0.1:{srv.server_port}"
            with urlopen(f"{base}/api/v1/health") as r:
                self.assertEqual(r.status, 200)
                self.assertTrue(json.loads(r.read())["ok"])
            with urlopen(f"{base}/openapi.json") as r:
                spec = json.loads(r.read())
                self.assertEqual(spec["openapi"], "3.1.0")
            with self.assertRaises(HTTPError) as ctx_err:
                urlopen(f"{base}/api/v1/workspaces")
            self.assertEqual(ctx_err.exception.code, 401)

            req = Request(f"{base}/api/v1/workspaces", headers={"Authorization": "Bearer pa_valid"})
            with urlopen(req) as r:
                ws_list = json.loads(r.read())
                self.assertEqual(ws_list["count"], 1)

            req_plan = Request(
                f"{base}/api/v1/projects/ops.taskinity.com/finance/invoicing/oqllm/plan",
                data=json.dumps({"ticket_id": t1["id"]}).encode("utf-8"),
                method="POST",
                headers={"Authorization": "Bearer pa_valid", "Content-Type": "application/json"},
            )
            with urlopen(req_plan) as r:
                plan_resp = json.loads(r.read())
                self.assertEqual(plan_resp["ticket_id"], t1["id"])
        finally:
            srv.shutdown()
            srv.server_close()
            thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
