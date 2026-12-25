# SPDX-License-Identifier: Apache-2.0
"""The remote client and sync, tested over HTTP against the bundled REST server."""

from __future__ import annotations

import json
import threading
import time

import pytest

from taskinity import planfile_bridge as store
from taskinity import remote_sync
from taskinity.access import OPERATIONS, AccessPolicy
from taskinity.platform_cli import main
from taskinity.remote import (
    RemoteAPIError,
    RemoteWriteUnsupported,
    TaskinityRemoteClient,
    normalize_api_url,
    resolve_api_token,
)
from taskinity.remote_sync import SyncError, sync_remote
from taskinity.rest_api import TaskinityRestServer

PROJECT = "ops.example.com/acme/app"


@pytest.fixture(params=["json", "planfile"])
def local(request, tmp_path, monkeypatch):
    """A local project, once with the built-in JSON store and once with the real planfile package."""
    path = tmp_path / "local"
    path.mkdir()
    if request.param == "planfile":
        pytest.importorskip("planfile")
        (path / ".git").mkdir()
        original = store._open_real_planfile
        monkeypatch.setattr(
            store, "_open_real_planfile", lambda p: original(p) if p.resolve() == path.resolve() else None
        )
        if store._open_real_planfile(path) is None:
            pytest.skip("planfile cannot open a project here")
    else:
        monkeypatch.setattr(store, "_open_real_planfile", lambda p: None)
    return path


@pytest.fixture
def server(tmp_path):
    root = tmp_path / "server"
    project = root / PROJECT
    project.mkdir(parents=True)
    tokens = []

    def verify(token):
        tokens.append(token)
        return {"iss": "https://personauth.com", "sub": "u1", "aud": "taskinity-test", "exp": time.time() + 60}

    grants = tmp_path / "grants.json"
    grants.write_text(
        json.dumps(
            {
                "schema": "taskinity.access-grants/v1",
                "audiences": ["taskinity-test"],
                "grants": [
                    {
                        "iss": "https://personauth.com",
                        "sub": "u1",
                        "scope": f"scope://{PROJECT}",
                        "operations": sorted(OPERATIONS),
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    policy = AccessPolicy(grants)
    with TaskinityRestServer(root, port=0, require_auth=True, token_verifier=verify, access_policy=policy) as httpd:
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        client = TaskinityRemoteClient(f"http://127.0.0.1:{httpd.server_port}", token="t")
        client.dir, client.tokens = project, tokens
        yield client
        httpd.shutdown()


def apply(local, client, **kw):
    return sync_remote(local, PROJECT, client, dry_run=False, **kw)


def add(path, title, **kw):
    return store.create_ticket(path, title=title, **kw)[0]


def test_dry_run_writes_nothing(local, server):
    add(local, "Local")
    add(server.dir, "Remote")
    report = sync_remote(local, PROJECT, server)
    assert report["dry_run"] and report["counts"] == {"create_remote": 1, "create_local": 1}
    assert len(store.list_tickets(local)) == len(store.list_tickets(server.dir)) == 1
    assert not (local / ".planfile" / remote_sync.STATE_FILE).exists()
    assert server.tokens == ["t"]


def test_both_directions_then_no_changes(local, server):
    mine = add(local, "Local", priority="high", executor_kind="llm", labels=["x"])
    add(server.dir, "Remote")
    assert apply(local, server)["counts"] == {"create_remote": 1, "create_local": 1}
    assert {t["title"] for t in store.list_tickets(local)} == {"Local", "Remote"}
    copy = next(t for t in store.list_tickets(server.dir) if t["title"] == "Local")
    assert (copy["priority"], copy["executor_kind"], "x" in copy["labels"]) == ("high", "llm", True)
    assert apply(local, server)["counts"] == {}

    store.update_ticket(local, mine["id"], status="done")
    assert apply(local, server)["counts"] == {"update_remote": 1}
    assert store.get_ticket(server.dir, copy["id"])["status"] == "done"
    assert apply(local, server)["counts"] == {}


def test_changes_of_different_fields_are_merged(local, server):
    remote = add(server.dir, "Old")
    apply(local, server)
    mine = store.list_tickets(local)[0]
    store.update_ticket(local, mine["id"], priority="high")
    store.update_ticket(server.dir, remote["id"], title="New")
    assert apply(local, server)["counts"] == {"update_remote": 1, "update_local": 1}
    for ticket in (store.get_ticket(local, mine["id"]), store.get_ticket(server.dir, remote["id"])):
        assert (ticket["title"], ticket["priority"]) == ("New", "high")


@pytest.mark.parametrize(("policy", "expected"), [("skip", ("L", "R")), ("local", ("L", "L")), ("remote", ("R", "R"))])
def test_conflict_policy(local, server, policy, expected):
    remote = add(server.dir, "Base")
    apply(local, server)
    mine = store.list_tickets(local)[0]
    store.update_ticket(local, mine["id"], title="L")
    store.update_ticket(server.dir, remote["id"], title="R")
    report = apply(local, server, conflict=policy)
    titles = store.get_ticket(local, mine["id"])["title"], store.get_ticket(server.dir, remote["id"])["title"]
    assert titles == expected
    assert report["counts"].get("conflict", 0) == (policy == "skip")


@pytest.mark.parametrize("status", ["in_progress", "done"])
def test_server_cannot_change_status_of_running_or_closed_ticket(local, server, status):
    remote = add(server.dir, "Task")
    apply(local, server)
    mine = store.list_tickets(local)[0]
    store.update_ticket(local, mine["id"], status=status)
    apply(local, server)
    store.update_ticket(server.dir, remote["id"], status="blocked")
    assert apply(local, server, conflict="remote")["counts"] == {"conflict": 1}
    assert store.get_ticket(local, mine["id"])["status"] == status


def test_downloaded_ticket_cannot_start_an_agent(local, server):
    add(
        server.dir,
        "Run me",
        executor_kind="shell",
        labels=["llm-ready", "docs"],
        uri_processes=[{"id": "p", "name": "p", "uri": "proc://x/y", "actor": "system"}],
    )
    apply(local, server)
    ticket = store.list_tickets(local)[0]
    assert ticket["executor_kind"] == "human" and not ticket["uri_processes"]
    assert "docs" in ticket["labels"] and "llm-ready" not in ticket["labels"]


def test_accept_executor_keeps_it(local, server):
    add(server.dir, "Run me", executor_kind="llm", labels=["llm-ready"])
    apply(local, server, accept_executor=True)
    ticket = store.list_tickets(local)[0]
    assert ticket["executor_kind"] == "llm" and "llm-ready" in ticket["labels"]


def test_direction_label_and_closed_filters(local, server):
    add(local, "Skip")
    add(local, "Take", labels=["share"])
    closed = add(local, "Closed", labels=["share"])
    store.update_ticket(local, closed["id"], status="canceled")
    add(server.dir, "Remote", labels=["share"])
    assert apply(local, server, direction="push", label="share")["counts"] == {"create_remote": 1}
    assert {t["title"] for t in store.list_tickets(server.dir)} == {"Remote", "Take"}


def test_status_of_new_ticket_is_copied_to_server(local, server):
    mine = add(local, "Busy")
    store.update_ticket(local, mine["id"], status="in_progress")
    apply(local, server)
    assert store.list_tickets(server.dir)[0]["status"] == "in_progress"
    assert apply(local, server)["counts"] == {}


def test_lost_links_are_recovered(local, server):
    add(local, "Local")
    add(server.dir, "Remote")
    apply(local, server)
    path = local / ".planfile" / remote_sync.STATE_FILE
    state = json.loads(path.read_text())
    state["remotes"] = {}
    path.write_text(json.dumps(state))
    assert apply(local, server)["counts"] == {}
    assert len(store.list_tickets(local)) == len(store.list_tickets(server.dir)) == 2


def test_create_that_fails_before_the_link_is_saved(local, server, monkeypatch):
    add(local, "Local")
    save = remote_sync._save_state

    def crash_after_create(path, state):
        if any(state["remotes"].values()):
            raise KeyboardInterrupt
        save(path, state)

    monkeypatch.setattr(remote_sync, "_save_state", crash_after_create)
    with pytest.raises(KeyboardInterrupt):
        apply(local, server)
    monkeypatch.setattr(remote_sync, "_save_state", save)
    apply(local, server)
    assert len(store.list_tickets(server.dir)) == 1
    assert len(store.list_tickets(local)) == 1


def test_missing_ticket_is_reported_not_recreated(local, server):
    add(local, "Local")
    apply(local, server)
    (server.dir / ".planfile" / "taskinity-store.json").unlink()
    assert apply(local, server)["counts"] == {"missing_remote": 1}
    assert len(store.list_tickets(local)) == 1


def test_damaged_state_stops_the_run(local, server):
    (local / ".planfile").mkdir(exist_ok=True)
    (local / ".planfile" / remote_sync.STATE_FILE).write_text("{}")
    with pytest.raises(SyncError):
        apply(local, server)


def test_planfile_project_without_planfile_package(tmp_path, monkeypatch):
    (tmp_path / ".planfile" / "sprints").mkdir(parents=True)
    monkeypatch.setattr(store, "_try_open_real_planfile", lambda p: None)
    with pytest.raises(SyncError, match=r"taskinity\[planfile\]"):
        sync_remote(tmp_path, PROJECT, TaskinityRemoteClient(token="t", transport=None))


def fake(status, payload):
    calls = []

    def transport(method, url, headers, body):
        calls.append((method, url, headers, body))
        return status, payload if isinstance(payload, bytes) else json.dumps(payload).encode()

    client = TaskinityRemoteClient(token="t", transport=transport)
    client.calls = calls
    return client


def test_production_paths_and_read_only_gateway():
    client = fake(404, {"error": "not_found"})
    with pytest.raises(RemoteWriteUnsupported):
        client.create_ticket("github.com/acme/app", title="x")
    method, url, headers, _ = client.calls[0]
    assert (method, url) == ("POST", "https://api.taskinity.com/v1/projects/github.com/acme/app/tickets")
    assert headers["Authorization"] == "Bearer t"


@pytest.mark.parametrize(
    ("status", "payload", "text"),
    [
        (401, {"error": "unauthorized"}, "taskinity auth login"),
        (404, {"error": "workspace_not_configured"}, "workspace"),
        (200, b"<html>", "JSON"),
    ],
)
def test_errors_are_readable(status, payload, text):
    with pytest.raises(RemoteAPIError, match=text):
        fake(status, payload).list_tickets("github.com/acme/app")


def test_ticket_id_cannot_change_the_path():
    for bad in ("../../x", "a/b", "", "a?b"):
        with pytest.raises(ValueError):
            fake(200, {}).get_ticket("github.com/acme/app", bad)
    with pytest.raises(RemoteAPIError):
        fake(200, {"tickets": [{"id": "../x"}]}).list_tickets("github.com/acme/app")


def test_api_url_and_token_rules(monkeypatch):
    assert normalize_api_url("https://api.taskinity.com/") == "https://api.taskinity.com/v1"
    assert normalize_api_url("http://127.0.0.1:8765") == "http://127.0.0.1:8765/api/v1"
    for bad in ("http://api.taskinity.com", "ftp://x", "https://u:p@api.taskinity.com", "https://x/?a=1"):
        with pytest.raises(ValueError):
            normalize_api_url(bad)
    monkeypatch.setattr("taskinity.remote.load_token", lambda: {"access_token": "saved"})
    assert resolve_api_token("https://api.taskinity.com/v1", {}) == "saved"
    for other in ("https://eviltaskinity.com/v1", "https://taskinity.com.evil.com/v1"):
        assert resolve_api_token(other, {}) is None
    assert resolve_api_token("https://other.example/v1", {"TASKINITY_API_TOKEN": "own"}) == "own"


def test_revision_is_sent_with_a_change(local):
    row = {"id": "PLF-001", "title": "T", "status": "open", "priority": "normal", "revision": 7}
    sent = []

    def transport(method, url, headers, body):
        if method == "GET":
            return 200, json.dumps({"tickets": [row]}).encode()
        sent.append(json.loads(body))
        return 409, b'{"error": "revision_conflict"}'

    client = TaskinityRemoteClient(token="t", transport=transport)
    apply(local, client)
    store.update_ticket(local, store.list_tickets(local)[0]["id"], title="New")
    report = apply(local, client)
    assert sent == [{"title": "New", "expected_revision": 7}]
    assert not report["ok"] and report["counts"] == {"error": 1}


def test_cli(local, server, monkeypatch, capsys):
    monkeypatch.setenv("TASKINITY_API_TOKEN", "t")
    api = ["--project", PROJECT, "--api-url", server.api_url]
    assert main(["remote", "create", *api, "--title", "From CLI"]) == 0
    ticket_id = json.loads(capsys.readouterr().out)["ticket"]["id"]
    assert main(["remote", "sync", *api, "--path", str(local), "--apply"]) == 0
    assert store.list_tickets(local)[0]["title"] == "From CLI"
    store.update_ticket(local, store.list_tickets(local)[0]["id"], title="L")
    assert main(["remote", "update", ticket_id, *api, "--title", "R"]) == 0
    assert main(["remote", "sync", *api, "--path", str(local)]) == 2
    assert main(["remote", "show", "PLF-999", *api]) == 1
