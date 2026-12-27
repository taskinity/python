# SPDX-License-Identifier: Apache-2.0
"""Concurrent changes: the first write wins and a stale one is refused, in both ticket stores."""

from __future__ import annotations

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

import taskinity.planfile_bridge as store
from taskinity.access import OPERATIONS, AccessPolicy
from taskinity.layout import scan_workspace
from taskinity.planfile_bridge import (
    PlanfileUnavailableError,
    RevisionConflictError,
    TicketLockedError,
    create_ticket,
    get_ticket,
    list_tickets,
    update_ticket,
)
from taskinity.rest_api import TaskinityRestServer

PROJECT = "github.com/acme/app"


@pytest.fixture(params=["json", "planfile"])
def project(request, tmp_path, monkeypatch):
    path = tmp_path / "ws" / PROJECT
    path.mkdir(parents=True)
    if request.param == "planfile":
        pytest.importorskip("planfile")
        (path / ".git").mkdir()
        if store._try_open_real_planfile(path) is None:
            pytest.skip("planfile cannot open a project here")
        assert (path / ".planfile").exists() or store.init_store(path)["backend"] == "planfile"
    else:
        monkeypatch.setattr(store, "_try_open_real_planfile", lambda p: None)
    return path


def new(project, **kw):
    return create_ticket(project, title="Task", **kw)[0]


def test_revision_changes_with_every_update(project):
    ticket = new(project)
    seen = [ticket["revision"]]
    for change in ({"priority": "high"}, {"title": "Renamed"}, {"note": "receipt"}):
        ticket = update_ticket(project, ticket["id"], expected_revision=ticket["revision"], **change)
        seen.append(ticket["revision"])
    assert len(set(seen)) == 4
    assert (ticket["priority"], ticket["title"], ticket["notes"]) == ("high", "Renamed", ["receipt"])
    assert get_ticket(project, ticket["id"]) == ticket


@pytest.mark.parametrize(
    "change", [{"priority": "low"}, {"note": "n"}, {"status": "done"}, {"title": "t", "note": "n"}]
)
def test_stale_revision_changes_nothing(project, change):
    ticket = new(project)
    current = update_ticket(project, ticket["id"], priority="high")
    with pytest.raises(RevisionConflictError):
        update_ticket(project, ticket["id"], expected_revision=ticket["revision"], **change)
    assert get_ticket(project, ticket["id"]) == current


def test_revision_of_the_wrong_type_is_refused(project):
    ticket = new(project)
    for bad in (True, "", [], 1.5, {}):
        with pytest.raises(ValueError):
            update_ticket(project, ticket["id"], priority="high", expected_revision=bad)
    assert get_ticket(project, ticket["id"])["priority"] == "normal"


def test_only_waiting_protects_active_and_closed_tickets(project):
    for status in ("in_progress", "done"):
        ticket = new(project)
        update_ticket(project, ticket["id"], status=status)
        before = get_ticket(project, ticket["id"])
        with pytest.raises(TicketLockedError):
            update_ticket(project, ticket["id"], priority="high", only_waiting=True)
        assert get_ticket(project, ticket["id"]) == before
    assert update_ticket(project, new(project)["id"], priority="high", only_waiting=True)["priority"] == "high"


def test_parallel_creation_keeps_every_ticket(project):
    with ThreadPoolExecutor(8) as pool:
        made = list(pool.map(lambda n: create_ticket(project, title=f"T{n}")[0]["id"], range(12)))
    assert len(set(made)) == 12
    assert len(list_tickets(project)) == 12


@pytest.fixture
def api(project, tmp_path):
    grants = tmp_path / "grants.json"
    claims = {"iss": "https://personauth.com", "sub": "u1", "aud": "app", "exp": time.time() + 60}

    def allow(*operations):
        row = {"iss": claims["iss"], "sub": "u1", "scope": f"scope://{PROJECT}", "operations": sorted(operations)}
        grants.write_text(json.dumps({"schema": "taskinity.access-grants/v1", "audiences": ["app"], "grants": [row]}))

    with TaskinityRestServer(
        tmp_path / "ws", port=0, require_auth=True, token_verifier=lambda _: claims, access_policy=AccessPolicy(grants)
    ) as httpd:
        threading.Thread(target=httpd.serve_forever, daemon=True).start()

        def patch(ticket_id, body):
            url = f"http://127.0.0.1:{httpd.server_port}/api/v1/projects/{PROJECT}/tickets/{ticket_id}"
            request = Request(url, json.dumps(body).encode(), {"Authorization": "Bearer t"}, method="PATCH")
            try:
                with urlopen(request, timeout=30) as response:
                    return response.status, json.loads(response.read())
            except HTTPError as error:
                return error.code, json.loads(error.read())

        patch.allow = allow
        yield patch
        httpd.shutdown()


def test_of_two_parallel_patches_one_wins(project, api):
    api.allow("tickets.priority")
    ticket = new(project)
    barrier = threading.Barrier(2)

    def change(priority):
        barrier.wait()
        return api(ticket["id"], {"priority": priority, "expected_revision": ticket["revision"]})

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(change, ("high", "low")))
    assert sorted(status for status, _ in results) == [200, 409]
    won = next(body for status, body in results if status == 200)
    lost = next(body for status, body in results if status == 409)
    assert lost["error"] == "revision_conflict"
    assert get_ticket(project, ticket["id"]) == won["ticket"]


def test_priority_grant_cannot_touch_running_or_closed_work(project, api):
    ticket = new(project)
    before = update_ticket(project, ticket["id"], status="in_progress")
    api.allow("tickets.priority")
    status, body = api(ticket["id"], {"priority": "high"})
    assert (status, body["error"]) == (409, "ticket_locked")
    assert get_ticket(project, ticket["id"]) == before
    api.allow(*OPERATIONS)
    assert api(ticket["id"], {"priority": "high"})[0] == 200


def test_history_names_the_authenticated_subject(project, api):
    api.allow("tickets.priority")
    ticket = new(project)
    assert api(ticket["id"], {"priority": "high"})[0] == 200
    text = "".join(
        p.read_text(encoding="utf-8") for p in (project / ".planfile").rglob("*") if p.suffix in {".json", ".yaml"}
    )
    assert "personauth:u1" in text


def test_project_with_planfile_sprints_never_falls_back_to_json(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "_try_open_real_planfile", lambda p: None)
    path = tmp_path / PROJECT
    (path / ".planfile" / "sprints").mkdir(parents=True)
    for call in (
        lambda: list_tickets(path),
        lambda: create_ticket(path, title="x"),
        lambda: update_ticket(path, "PLF-001", priority="high"),
        lambda: store.process_queue(path),
        lambda: store.init_store(path),
    ):
        with pytest.raises(PlanfileUnavailableError):
            call()
    assert not (path / ".planfile" / "taskinity-store.json").exists()
    assert scan_workspace(tmp_path)[0]["store_error"] == "planfile_unavailable"

    with TaskinityRestServer(tmp_path, port=0) as httpd:
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        with pytest.raises(HTTPError) as error:
            urlopen(f"http://127.0.0.1:{httpd.server_port}/api/v1/projects/{PROJECT}/tickets", timeout=10)
        assert error.value.code == 503
        assert json.loads(error.value.read())["error"] == "planfile_unavailable"
        httpd.shutdown()


def test_planfile_can_be_required_for_every_project(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "_try_open_real_planfile", lambda p: None)
    assert list_tickets(tmp_path) == []
    monkeypatch.setenv("TASKINITY_REQUIRE_PLANFILE", "1")
    with pytest.raises(PlanfileUnavailableError):
        create_ticket(tmp_path, title="x")


def test_receipts_and_remote_client_preserve_native_revision(project):
    ticket = new(project)
    receipt = store.ticket_receipts(project, ticket["id"])
    assert receipt is not None
    assert "native_revision" in receipt and "updated_at" in receipt
    assert receipt["revision"] == ticket["revision"]
    if isinstance(ticket["revision"], str):
        assert receipt["native_revision"] == ticket["revision"]
        assert receipt["updated_at"] == ticket["revision"]

    from taskinity.remote import TaskinityRemoteClient

    ts = "2026-12-27T06:00:00Z"
    client = TaskinityRemoteClient("https://api.taskinity.com/v1", token="tok")
    client._request = lambda method, path, body=None: (  # type: ignore[method-assign]
        {
            "revision": 1,
            "native_revision": ts,
            "updated_at": ts,
            "receipts": [{"timestamp": ts, "actor": "u1"}],
        }
        if path.endswith("/receipts")
        else {"revision": 1, "receipts": []}
    )
    assert client.receipts(PROJECT, "PLF-1") == {
        "revision": 1,
        "native_revision": ts,
        "updated_at": ts,
        "receipts": [{"timestamp": ts, "actor": "u1"}],
    }
    client._request = lambda method, path, body=None: {  # type: ignore[method-assign]
        "revision": 2,
        "receipts": [],
    }
    assert client.receipts(PROJECT, "PLF-1") == {"revision": 2, "receipts": []}
