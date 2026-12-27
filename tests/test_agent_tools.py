# SPDX-License-Identifier: Apache-2.0
"""A cloud agent gets six ticket operations, and the server decides on each of them."""

from __future__ import annotations

import json
import subprocess
import threading

import pytest

import taskinity.planfile_bridge as store
from taskinity.access import AccessPolicy
from taskinity.agent_tools import AGENT_TOOLS, AgentMCPServer, call_agent_tool
from taskinity.personauth import verify_bearer_token
from taskinity.platform_cli import main
from taskinity.remote import RemoteAPIError, TaskinityRemoteClient
from taskinity.rest_api import TaskinityRestServer

from .test_access import ISSUER, MINE, OTHER, TOKEN, Api

THIRD = "github.com/acme/third"


@pytest.fixture(params=["json", "native"])
def api(request, tmp_path, monkeypatch):
    if request.param == "json":
        monkeypatch.setattr(store, "_open_real_planfile", lambda path: None)
    elif not store._has_real_planfile():
        pytest.skip("the planfile package is not installed")
    api = Api(tmp_path)
    for project in (MINE, OTHER, THIRD):
        (api.root / project).mkdir(parents=True, exist_ok=True)
        store.init_store(api.root / project)
    api.write([row(MINE), row(OTHER)])
    with TaskinityRestServer(
        api.root,
        port=0,
        require_auth=True,
        token_verifier=lambda token: verify_bearer_token(token, issuer=ISSUER, transport=api.transport),
        access_policy=AccessPolicy(api.grants_file),
    ) as httpd:
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        api.base = f"http://127.0.0.1:{httpd.server_port}"
        monkeypatch.setenv("TASKINITY_API_URL", api.base)
        monkeypatch.setenv("TASKINITY_API_TOKEN", TOKEN)
        yield api
        httpd.shutdown()


def row(project, *operations):
    operations = operations or ("tickets.read", "tickets.priority", "evidence.submit")
    return {
        "iss": ISSUER,
        "sub": "u1",
        "scope": f"scope://{project}",
        "operations": list(operations),
    }


def add(api, project=MINE):
    return store.create_ticket(api.root / project, title="Task")[0]


def call(name, **arguments):
    return call_agent_tool(TaskinityRemoteClient(), name, arguments)


def refused(name, **arguments):
    with pytest.raises(RemoteAPIError) as error:
        call(name, **arguments)
    assert TOKEN not in str(error.value)
    return error.value.status, error.value.error


def test_two_granted_projects_work_and_a_third_is_refused(api):
    for project in (MINE, OTHER):
        ticket = add(api, project)
        assert [t["id"] for t in call("list_tickets", project=project)["tickets"]] == [ticket["id"]]
        read = call("get_ticket", project=project, ticket_id=ticket["id"])["ticket"]
        assert read["revision"] == ticket["revision"]
    ticket = add(api, THIRD)
    where = {"project": THIRD, "ticket_id": ticket["id"]}
    assert refused("list_tickets", project=THIRD) == (403, "insufficient_scope")
    assert refused("get_ticket", **where) == (403, "insufficient_scope")
    assert refused("read_receipt", **where) == (403, "insufficient_scope")
    assert refused("record_gap", question="Who?", **where) == (
        403,
        "insufficient_scope",
    )
    change = {"priority": "high", "expected_revision": ticket["revision"]}
    assert refused("propose_priority", **change, **where) == (403, "insufficient_scope")
    assert store.get_ticket(api.root / THIRD, ticket["id"]) == ticket


def test_expired_or_revoked_token_is_refused(api):
    api.claims["exp"] = 1
    assert refused("list_tickets", project=MINE)[0] == 401
    api.revoked = True
    assert refused("list_tickets", project=MINE)[0] == 401


def test_priority_changes_once_per_revision_and_leaves_a_receipt(api, monkeypatch):
    def no_process(*args, **kwargs):
        raise AssertionError("a priority change must not start a process")

    ticket = add(api)
    where = {"project": MINE, "ticket_id": ticket["id"]}
    monkeypatch.setattr(subprocess, "Popen", no_process)
    changed = call(
        "propose_priority",
        priority="high",
        expected_revision=ticket["revision"],
        **where,
    )["ticket"]
    assert (changed["priority"], changed["status"]) == ("high", "open")
    assert changed["execution_state"] == ticket["execution_state"]
    assert refused(
        "propose_priority",
        priority="low",
        expected_revision=ticket["revision"],
        **where,
    ) == (
        409,
        "revision_conflict",
    )
    receipt = call("read_receipt", **where)
    assert receipt["revision"] == changed["revision"]
    assert len(receipt["receipts"]) == 1
    assert receipt["receipts"][0]["actor"] == "personauth:u1"
    assert receipt["receipts"][0]["changes"] == ["priority"]


def test_ticket_in_progress_keeps_its_priority(api):
    ticket = store.update_ticket(api.root / MINE, add(api)["id"], status="in_progress")
    result = refused(
        "propose_priority",
        project=MINE,
        ticket_id=ticket["id"],
        priority="low",
        expected_revision=ticket["revision"],
    )
    assert result == (409, "ticket_locked")


def test_gap_is_a_note_and_changes_nothing_else(api):
    before = add(api)
    where = {"project": MINE, "ticket_id": before["id"]}
    after = call("record_gap", question="Which\n account pays?", **where)["ticket"]
    assert after["notes"] == ["Missing fact: Which account pays?"]
    assert {k: v for k, v in after.items() if k not in {"notes", "revision"}} == {
        k: v for k, v in before.items() if k not in {"notes", "revision"}
    }
    assert call("read_receipt", **where)["receipts"][-1]["actor"] == "personauth:u1"


def test_each_operation_needs_its_own_grant(api):
    api.write([row(MINE, "tickets.read")])
    ticket = add(api)
    where = {"project": MINE, "ticket_id": ticket["id"]}
    assert call("read_receipt", **where)["receipts"] == []
    assert refused("record_gap", question="Who?", **where)[0] == 403
    assert (
        refused(
            "propose_priority",
            priority="high",
            expected_revision=ticket["revision"],
            **where,
        )[0]
        == 403
    )


def test_missing_ticket(api):
    where = {"project": MINE, "ticket_id": "PLF-404"}
    assert refused("get_ticket", **where) == (404, "ticket_not_found")
    assert refused("read_receipt", **where) == (404, "ticket_not_found")


@pytest.mark.parametrize(
    "name, arguments",
    [
        ("propose_priority", {"priority": "high"}),
        ("propose_priority", {"priority": "urgent", "expected_revision": 1}),
        ("propose_priority", {"priority": "high", "expected_revision": True}),
        ("record_gap", {"question": "  "}),
        ("record_gap", {"question": "x" * 4001}),
        ("record_gap", {"question": "Who?", "status": "done"}),
        ("get_ticket", {"executor_kind": "shell"}),
    ],
)
def test_invalid_arguments_never_reach_the_api(name, arguments):
    def transport(*args):
        raise AssertionError("no request expected")

    client = TaskinityRemoteClient("http://127.0.0.1:1", token="t", transport=transport)
    with pytest.raises(ValueError):
        call_agent_tool(client, name, {"project": MINE, "ticket_id": "PLF-1", **arguments})


def test_mcp_and_command_line_give_the_same_answer(api, capsys):
    ticket = add(api)
    server = AgentMCPServer(TaskinityRemoteClient)

    def mcp(method, **params):
        return server.handle_request({"jsonrpc": "2.0", "id": 1, "method": method, "params": params})

    def tool(name, **arguments):
        result = mcp("tools/call", name=name, arguments=arguments)["result"]
        return result["isError"], json.loads(result["content"][0]["text"])

    names = [item["name"] for item in mcp("tools/list")["result"]["tools"]]
    assert names == [item["name"] for item in AGENT_TOOLS]
    assert names == [
        "list_tickets",
        "get_ticket",
        "propose_priority",
        "record_gap",
        "read_receipt",
        "read_evidence",
    ]
    assert mcp("resources/list")["result"]["resources"] == []
    assert "error" in mcp("resources/read", uri="taskinity://workspaces")
    for name in (
        "taskinity_update_ticket",
        "taskinity_orchestrate_queue",
        "taskinity_vault_doctor",
    ):
        assert tool(name, project=MINE, ticket_id=ticket["id"], status="done")[0] is True

    where = ["--project", MINE, "--ticket-id", ticket["id"]]
    for name in ("get_ticket", "read_receipt"):
        assert main(["agent", name.replace("_", "-"), *where]) == 0
        assert (False, json.loads(capsys.readouterr().out)) == tool(name, project=MINE, ticket_id=ticket["id"])

    revision = str(ticket["revision"])
    change = [
        "agent",
        "propose-priority",
        *where,
        "--priority",
        "high",
        "--expected-revision",
        revision,
    ]
    assert main(change) == 0
    capsys.readouterr()
    assert main(change) == 1
    output = capsys.readouterr()
    assert json.loads(output.err)["error"] == "revision_conflict"
    assert TOKEN not in output.err


def test_remote_preserves_native_revision_and_updated_at():
    from taskinity.agent_tools import call_agent_tool
    from taskinity.remote import TaskinityRemoteClient

    stamp = "2026-12-26T21:16:30.654321Z"
    responses = {
        "/receipts": {
            "revision": 1,
            "native_revision": stamp,
            "updated_at": stamp,
            "receipts": [{"actor": "agent:validator", "reason": "proof_recorded"}],
        },
        "/PLF-SH1": {
            "ticket": {
                "id": "PLF-SH1",
                "title": "Sharded",
                "revision": 1,
                "native_revision": stamp,
                "updated_at": stamp,
            }
        },
        "/legacy/receipts": {"revision": 3, "receipts": []},
        "/legacy": {"ticket": {"id": "PLF-LEG", "title": "Legacy", "revision": 3}},
    }

    def transport(method, url, headers, body):
        assert method == "GET"
        for suffix in ("/legacy/receipts", "/receipts", "/legacy", "/PLF-SH1"):
            if url.endswith(suffix):
                return 200, json.dumps(responses[suffix]).encode("utf-8")
        return 404, b'{"error":"ticket_not_found"}'

    client = TaskinityRemoteClient("https://example.invalid", transport=transport)
    receipt = call_agent_tool(client, "read_receipt", {"project": MINE, "ticket_id": "PLF-SH1"})
    assert receipt["revision"] == 1
    assert receipt["native_revision"] == stamp
    assert receipt["updated_at"] == stamp
    assert len(receipt["receipts"]) == 1

    ticket = client.get_ticket(MINE, "PLF-SH1")
    assert ticket is not None
    assert ticket["revision"] == 1
    assert ticket["native_revision"] == stamp
    assert ticket["updated_at"] == stamp

    legacy_receipt = client.receipts(MINE, "legacy")
    assert legacy_receipt == {"revision": 3, "receipts": []}
    legacy_ticket = client.get_ticket(MINE, "legacy")
    assert legacy_ticket is not None
    assert "native_revision" not in legacy_ticket and "updated_at" not in legacy_ticket


def test_ticket_receipts_includes_sanitized_planfile_evidence_events(tmp_path, monkeypatch):
    from types import SimpleNamespace

    import taskinity.planfile_bridge as bridge

    stamp = "2026-12-27T07:10:00Z"
    ev_dir = tmp_path / ".planfile" / "evidence"
    ev_dir.mkdir(parents=True)
    ev_file = ev_dir / "PLF-100.jsonl"
    secret_marker = "do-not-expose-payload-value"
    ev_file.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "timestamp": stamp,
                        "actor": "agent:validator",
                        "collection": "evidence",
                        "idempotency_key": "k-1",
                        "reason": "proof_recorded",
                        "evidence": {"payload": secret_marker},
                        "notes": [secret_marker],
                    }
                ),
                json.dumps(
                    {
                        "timestamp": "2026-12-27T07:11:00Z",
                        "actor": "agent:runner",
                        "collection": "execution_events",
                        "reason": "ignored",
                    }
                ),
                "{bad-json",
                "[]",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    fake_ticket = SimpleNamespace(
        updated_at=stamp,
        history=[
            {
                "timestamp": "2026-12-27T07:00:00Z",
                "actor": "personauth:u1",
                "action": "update",
                "changes": ["priority"],
                "value": secret_marker,
            }
        ],
    )

    class FakePlanfile:
        def get_ticket(self, ticket_id):
            return fake_ticket if ticket_id in {"PLF-100", "../bad"} else None

    monkeypatch.setattr(bridge, "_open_real_planfile", lambda _pdir: FakePlanfile())

    res = bridge.ticket_receipts(tmp_path, "PLF-100")
    assert res == {
        "revision": stamp,
        "updated_at": stamp,
        "native_revision": stamp,
        "receipts": [
            {
                "timestamp": "2026-12-27T07:00:00Z",
                "actor": "personauth:u1",
                "action": "update",
                "changes": ["priority"],
            },
            {
                "timestamp": stamp,
                "actor": "agent:validator",
                "collection": "evidence",
                "idempotency_key": "k-1",
                "reason": "proof_recorded",
            },
        ],
    }
    assert secret_marker not in json.dumps(res)

    assert bridge.ticket_receipts(tmp_path, "../bad")["receipts"] == [
        {
            "timestamp": "2026-12-27T07:00:00Z",
            "actor": "personauth:u1",
            "action": "update",
            "changes": ["priority"],
        }
    ]

    link_file = ev_dir / "PLF-LINK.jsonl"
    link_file.symlink_to(ev_file)
    assert bridge._read_evidence_events(tmp_path, "PLF-LINK") == []


def test_ticket_receipts_sorted_globally_by_utc_instant(tmp_path, monkeypatch):
    from types import SimpleNamespace

    import taskinity.planfile_bridge as bridge

    ev_dir = tmp_path / ".planfile" / "evidence"
    ev_dir.mkdir(parents=True)
    (ev_dir / "PLF-200.jsonl").write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "timestamp": "2026-12-27T07:44:51.704448+00:00",
                        "actor": "fixture",
                        "collection": "evidence",
                        "idempotency_key": "ev-mid",
                        "reason": "middle proof",
                    }
                ),
                json.dumps(
                    {
                        "timestamp": "2026-12-27T08:44:51Z",
                        "actor": "fixture",
                        "collection": "evidence",
                        "idempotency_key": "ev-late-z",
                        "reason": "late z proof",
                    }
                ),
                json.dumps(
                    {
                        "actor": "fixture",
                        "collection": "evidence",
                        "idempotency_key": "ev-undated",
                        "reason": "undated",
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    fake_ticket = SimpleNamespace(
        updated_at="2026-12-27T08:44:51Z",
        history=[
            {
                "timestamp": "2026-12-27T08:44:51.684624+01:00",
                "actor": "fixture",
                "action": "update",
                "changes": ["priority"],
                "reason": "first change",
            },
            {
                "timestamp": "2026-12-27T07:44:51.717645+00:00",
                "actor": "fixture",
                "action": "update",
                "changes": ["priority"],
                "reason": "second change",
            },
        ],
    )

    class FakePlanfile:
        def get_ticket(self, _ticket_id):
            return fake_ticket

    monkeypatch.setattr(bridge, "_open_real_planfile", lambda _pdir: FakePlanfile())
    res = bridge.ticket_receipts(tmp_path, "PLF-200")
    assert [r["reason"] for r in res["receipts"]] == [
        "first change",
        "middle proof",
        "second change",
        "late z proof",
        "undated",
    ]
