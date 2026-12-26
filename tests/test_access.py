# SPDX-License-Identifier: Apache-2.0
"""A PersonAuth subject reaches only the projects and operations granted to it."""

from __future__ import annotations

import json
import threading
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

import taskinity.planfile_bridge as store
from taskinity.access import OPERATIONS, AccessPolicy
from taskinity.personauth import PersonAuthError, verify_bearer_token
from taskinity.rest_api import TaskinityRestServer

ISSUER = "https://personauth.com"
MINE = "github.com/acme/mine"
OTHER = "github.com/acme/other"
TOKEN = "pa_at_very-secret-token"


class Api:
    def __init__(self, tmp_path):
        self.root = tmp_path / "ws"
        self.grants_file = tmp_path / "grants.json"
        self.claims = {
            "iss": ISSUER,
            "sub": "u1",
            "aud": "taskinity",
            "client_id": "taskinity",
            "exp": time.time() + 60,
        }
        self.revoked = False
        self.replies = []
        for project in (MINE, OTHER):
            (self.root / project / ".planfile").mkdir(parents=True)

    def transport(self, method, url, headers, body):
        """PersonAuth userinfo: a revoked or expired token gets the provider's 401."""
        assert url == ISSUER + "/oauth/userinfo"
        if self.revoked:
            return 401, json.dumps({"error": "invalid_token", "error_description": "revoked"}).encode()
        return 200, json.dumps(self.claims).encode()

    def grant(self, *operations, scope=MINE, **extra):
        row = {"iss": ISSUER, "sub": "u1", "scope": f"scope://{scope}", "operations": list(operations), **extra}
        self.write([row])

    def write(self, grants, **extra):
        data = {"schema": "taskinity.access-grants/v1", "audiences": ["taskinity"], "grants": grants, **extra}
        self.grants_file.write_text(json.dumps(data), encoding="utf-8")

    def call(self, method, path, body=None, token=TOKEN):
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        data = None if body is None else json.dumps(body).encode()
        request = Request(self.base + path, data=data, method=method, headers=headers)
        try:
            with urlopen(request, timeout=10) as response:
                status, raw = response.status, response.read()
        except HTTPError as error:
            status, raw = error.code, error.read()
        self.replies.append(raw)
        return status, json.loads(raw)

    def tickets(self, method="GET", body=None, project=MINE, ticket="", **kw):
        return self.call(method, f"/api/v1/projects/{project}/tickets{ticket and '/' + ticket}", body, **kw)


@pytest.fixture
def api(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "_open_real_planfile", lambda path: None)
    api = Api(tmp_path)
    with TaskinityRestServer(
        api.root,
        port=0,
        require_auth=True,
        token_verifier=lambda token: verify_bearer_token(token, issuer=ISSUER, transport=api.transport),
        access_policy=AccessPolicy(api.grants_file),
    ) as httpd:
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        api.base = f"http://127.0.0.1:{httpd.server_port}"
        yield api
        httpd.shutdown()
    assert all(TOKEN.encode() not in raw for raw in api.replies)


def add(api, project=MINE, title="Task"):
    return store.create_ticket(api.root / project, title=title)[0]["id"]


def test_missing_token(api):
    api.grant("tickets.read")
    assert api.tickets(token=None)[0] == 401


def test_revoked_token(api):
    api.grant("tickets.read")
    assert api.tickets()[0] == 200
    api.revoked = True
    assert api.tickets()[0] == 401


@pytest.mark.parametrize(
    "claims",
    [
        {"exp": 1},
        {"exp": None},
        {"exp": True},
        {"aud": "another-app", "client_id": "another-app"},
        {"aud": "taskinity", "client_id": "another-app"},
        {"aud": None},
        {"aud": ["taskinity"]},
        {"iss": "https://evil.example"},
        {"iss": None},
        {"sub": ""},
        {"sub": 7},
    ],
)
def test_token_with_wrong_claims(api, claims):
    api.grant("tickets.read")
    api.claims.update(claims)
    status, body = api.tickets()
    assert (status, body["error"]) == (401, "invalid_token")


def test_read_grant_does_not_allow_any_mutation(api):
    api.grant("tickets.read")
    ticket = add(api)
    before = store.get_ticket(api.root / MINE, ticket)
    assert api.tickets()[1]["count"] == 1
    assert api.tickets(ticket=ticket)[0] == 200
    for body in (
        {"priority": "high"},
        {"note": "n"},
        {"status": "done"},
        {"title": "x"},
        {"execution_state": "ready"},
        {},
    ):
        assert api.tickets("PATCH", body, ticket=ticket)[0] == 403, body
    assert api.tickets("POST", {"title": "New"})[0] == 403
    base = f"/api/v1/projects/{MINE}"
    assert api.call("POST", f"{base}/sync", {"provider": "github"})[0] == 403
    assert api.call("POST", f"{base}/oqllm/plan", {"ticket_id": ticket})[0] == 403
    assert api.call("POST", "/api/v1/oqllm/route", {"query": "x"})[0] == 403
    assert api.call("POST", "/api/v1/workspaces/init", {"coordinate": "github.com/acme/new"})[0] == 403
    assert not (api.root / "github.com/acme/new").exists()
    assert store.list_tickets(api.root / MINE) == [before]


def test_another_project_is_refused_and_not_listed(api):
    api.grant(*OPERATIONS)
    ticket = add(api, OTHER)
    assert api.tickets(project=OTHER)[0] == 403
    assert api.tickets("PATCH", {"priority": "high"}, project=OTHER, ticket=ticket)[0] == 403
    assert store.get_ticket(api.root / OTHER, ticket)["priority"] == "normal"
    assert api.call("POST", "/api/v1/workspaces/resolve", {"target": OTHER})[0] == 403
    # The same answer for a project that does not exist, so names cannot be probed.
    assert api.tickets(project="github.com/acme/absent") == (
        403,
        {
            "error": "insufficient_scope",
            "error_description": "No active grant for tickets.read on scope://github.com/acme/absent",
        },
    )
    listed = api.call("GET", "/api/v1/workspaces")[1]
    assert [item["canonical_path"] for item in listed["workspaces"]] == [MINE]


def test_project_metadata_cannot_claim_a_granted_scope(api):
    api.grant("tickets.read")
    legacy = api.root / "acme" / "legacy"
    legacy.mkdir(parents=True)
    (legacy / "taskinity.project.json").write_text(json.dumps({"coordinate": MINE}), encoding="utf-8")
    assert api.call("GET", "/api/v1/workspaces")[1]["count"] == 1


@pytest.mark.parametrize(
    ("operation", "body"),
    [
        ("tickets.priority", {"priority": "high"}),
        ("evidence.submit", {"note": "receipt"}),
        ("tickets.write", {"status": "in_progress", "title": "Renamed"}),
    ],
)
def test_each_change_needs_its_own_operation(api, operation, body):
    ticket = add(api)
    api.grant(*(OPERATIONS - {operation}))
    assert api.tickets("PATCH", body, ticket=ticket)[0] == 403
    api.grant(operation)
    assert api.tickets("PATCH", body, ticket=ticket)[0] == 200
    assert api.tickets("PATCH", {"priority": "low", "note": "n", "title": "t"}, ticket=ticket)[0] == 403


def test_proposal_cannot_choose_how_it_runs(api):
    api.grant("tickets.propose")
    for extra in (
        {"executor_kind": "llm"},
        {"uri_processes": ["proc://x"]},
        {"labels": ["autonomy"]},
        {"priority": "critical"},
    ):
        assert api.tickets("POST", {"title": "New", **extra})[0] == 403, extra
    status, body = api.tickets("POST", {"title": "New"})
    assert (status, body["ticket"]["executor_kind"]) == (201, "human")


def test_removed_or_expired_grant_stops_access_at_once(api):
    api.grant("tickets.read")
    assert api.tickets()[0] == 200
    api.write([])
    assert api.tickets()[0] == 403
    api.grant("tickets.read", expires_at="2000-01-01T00:00:00Z")
    assert api.tickets()[0] == 403
    api.grant("tickets.read", expires_at="2999-01-01T00:00:00Z")
    assert api.tickets()[0] == 200


@pytest.mark.parametrize(
    "row",
    [
        {"operations": ["tickets.everything"]},
        {"operations": []},
        {"operations": "tickets.read"},
        {"scope": MINE},
        {"scope": f"scope://{MINE}/"},
        {"expires_at": "2999-01-01T00:00:00"},
        {"sub": ""},
        {"note": "typo"},
    ],
)
def test_one_malformed_grant_disables_the_file(api, row):
    good = {"iss": ISSUER, "sub": "u1", "scope": f"scope://{MINE}", "operations": ["tickets.read"]}
    api.write([good, {**good, **row}])
    status, body = api.tickets()
    assert status == 403
    assert "missing or invalid" in body["error_description"]


def test_missing_or_broken_file_denies(api):
    assert api.tickets()[0] == 403
    api.grants_file.write_text("{", encoding="utf-8")
    assert api.tickets()[0] == 403
    api.write([], schema="other/v1")
    assert api.tickets()[0] == 403


def test_policy_rejects_non_mapping_identity(tmp_path):
    path = tmp_path / "grants.json"
    path.write_text(json.dumps({"schema": "taskinity.access-grants/v1", "audiences": ["a"], "grants": []}))
    with pytest.raises(PersonAuthError):
        AccessPolicy(path).authorize(None)


def test_without_required_auth_the_local_operator_keeps_full_access(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "_open_real_planfile", lambda path: None)
    (tmp_path / MINE / ".planfile").mkdir(parents=True)
    with TaskinityRestServer(tmp_path, port=0, access_policy=AccessPolicy(tmp_path / "absent.json")) as httpd:
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{httpd.server_port}/api/v1/projects/{MINE}/tickets"
        with urlopen(Request(url, data=b'{"title": "New", "priority": "high"}', method="POST"), timeout=10) as response:
            assert json.loads(response.read())["ticket"]["executor_kind"] == "llm"
        httpd.shutdown()


def _dual_grant(api, **extra):
    api.write(
        [
            {"iss": ISSUER, "sub": "u1", "scope": f"scope://{MINE}", "operations": sorted(OPERATIONS), **extra},
            {"iss": ISSUER, "sub": "u1", "scope": f"scope://{OTHER}", "operations": sorted(OPERATIONS), **extra},
        ]
    )


@pytest.mark.parametrize(
    "resource",
    [
        f"https://api.taskinity.com/v1/projects/{MINE}",
        f"https://api.taskinity.com/v1/projects/{MINE}/tickets",
        f"https://api.taskinity.com/api/v1/projects/{MINE}",
        f"https://api.taskinity.com/api/v1/projects/{MINE}/processes",
    ],
)
def test_resource_claim_isolates_dual_membership(api, resource):
    _dual_grant(api)
    api.claims["resource"] = resource
    assert api.tickets(project=MINE)[0] == 200
    assert api.tickets(project=OTHER)[0] == 403
    listed = api.call("GET", "/api/v1/workspaces")[1]
    assert [item["canonical_path"] for item in listed["workspaces"]] == [MINE]


@pytest.mark.parametrize(
    "resource",
    [
        "https://api.taskinity.com",
        "https://api.taskinity.com/v1",
        "https://api.taskinity.com/api/v1",
        None,
    ],
)
def test_api_root_or_null_resource_keeps_multi_project_grants(api, resource):
    _dual_grant(api)
    api.claims["resource"] = resource
    assert api.tickets(project=MINE)[0] == 200
    assert api.tickets(project=OTHER)[0] == 200


@pytest.mark.parametrize(
    "resource",
    [
        "",
        "   ",
        123,
        [f"https://api.taskinity.com/v1/projects/{MINE}"],
        f"ftp://api.taskinity.com/v1/projects/{MINE}",
        f"https://user:pass@api.taskinity.com/v1/projects/{MINE}",
        f"https://api.taskinity.com/v1/projects/{MINE}?x=1",
        f"https://api.taskinity.com/v1/projects/{MINE}#frag",
        "https://api.taskinity.com/v1/projects/github.com/acme/../mine",
        "https://api.taskinity.com/v1/other/path",
    ],
)
def test_invalid_resource_claim_fails_closed(api, resource):
    _dual_grant(api)
    api.claims["resource"] = resource
    assert api.tickets(project=MINE)[0] == 403
    assert api.tickets(project=OTHER)[0] == 403


def test_resource_origin_check_when_base_url_configured(tmp_path):
    grants = tmp_path / "grants.json"
    grants.write_text(
        json.dumps(
            {
                "schema": "taskinity.access-grants/v1",
                "audiences": ["taskinity"],
                "grants": [{"iss": ISSUER, "sub": "u1", "scope": f"scope://{MINE}", "operations": ["tickets.read"]}],
            }
        ),
        encoding="utf-8",
    )
    policy = AccessPolicy(grants, base_url="https://api.taskinity.com")
    claims = {
        "iss": ISSUER,
        "sub": "u1",
        "aud": "taskinity",
        "client_id": "taskinity",
        "exp": time.time() + 60,
        "resource": f"https://api.taskinity.com/v1/projects/{MINE}",
    }
    assert policy.authorize(claims).allows("tickets.read", f"scope://{MINE}")
    with pytest.raises(PersonAuthError) as exc_info:
        policy.authorize({**claims, "resource": f"https://evil.example/v1/projects/{MINE}"})
    assert exc_info.value.status == 403


def test_authorization_details_restricts_project_and_actions_without_widening(api):
    _dual_grant(api)
    api.claims["authorization_details"] = [
        {
            "type": "taskinity_project",
            "locations": [f"https://api.taskinity.com/v1/projects/{MINE}"],
            "actions": ["read"],
        }
    ]
    assert api.tickets(project=MINE)[0] == 200
    assert api.tickets("POST", {"title": "Blocked"}, project=MINE)[0] == 403
    assert api.tickets(project=OTHER)[0] == 403

    # Full operation names work, and project field works.
    api.claims["authorization_details"] = [{"project": MINE, "actions": ["tickets.read"]}]
    assert api.tickets(project=MINE)[0] == 200
    assert api.tickets("POST", {"title": "Blocked"}, project=MINE)[0] == 403

    # RAR can never widen a read-only grant into write access.
    api.grant("tickets.read", scope=MINE)
    api.claims["authorization_details"] = [{"project": MINE, "actions": ["write"]}]
    assert api.tickets(project=MINE)[0] == 200
    assert api.tickets("POST", {"title": "Blocked"}, project=MINE)[0] == 403

    # Empty or non-list authorization_details fails closed.
    for bad in ([], {}, "read"):
        api.claims["authorization_details"] = bad
        assert api.tickets(project=MINE)[0] == 403


def test_grant_tenant_binding(api):
    _dual_grant(api, tenant="acme")
    assert api.tickets(project=MINE)[0] == 403
    api.claims["tenant"] = "other-org"
    assert api.tickets(project=MINE)[0] == 403
    api.claims["tenant"] = "acme"
    api.claims["resource"] = f"https://api.taskinity.com/v1/projects/{MINE}"
    api.claims["authorization_details"] = [
        {"locations": [f"https://api.taskinity.com/v1/projects/{MINE}"], "actions": ["read"]}
    ]
    assert api.tickets(project=MINE)[0] == 200
    assert api.tickets(project=OTHER)[0] == 403
