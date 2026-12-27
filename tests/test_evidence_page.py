# SPDX-License-Identifier: Apache-2.0
"""A reader can continue through ticket evidence with a cursor and never misses or repeats an entry."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

import taskinity.planfile_bridge as store
from taskinity.platform_cli import main
from taskinity.remote import RemoteAPIError, TaskinityRemoteClient

from .test_access import MINE, OTHER
from .test_agent_tools import THIRD, add, api, call, refused, row  # noqa: F401

PAYLOAD = "do-not-expose-payload-value"
# Only a Planfile project has an evidence journal; the JSON store is covered by the refusal test below.
on_planfile = pytest.mark.parametrize("api", ["native"], indirect=True)


@pytest.fixture
def native(api):  # noqa: F811
    assert store._open_real_planfile(api.root / MINE) is not None
    return api


def record(native, ticket, *keys, project=MINE):
    planfile = store._open_real_planfile(native.root / project)
    for key in keys:
        planfile.append_ticket_evidence(
            ticket["id"],
            evidence={"payload": PAYLOAD},
            idempotency_key=key,
            collection="checks",
            actor="agent:ci",
            reason="checked",
        )


def keys(page):
    return [receipt["idempotency_key"] for receipt in page["receipts"]]


def where(ticket, project=MINE):
    return {"project": project, "ticket_id": ticket["id"]}


@on_planfile
def test_pages_cover_every_entry_once_and_resume_after_new_ones(native):
    ticket = add(native)
    record(native, ticket, "a", "b", "c", "d", "e")
    client, seen, cursor, sizes = TaskinityRemoteClient(), [], None, []
    while True:
        page = client.evidence_page(MINE, ticket["id"], cursor=cursor, limit=2)
        assert PAYLOAD not in json.dumps(page)
        seen, cursor, sizes = seen + keys(page), page["cursor"], sizes + [len(page["receipts"])]
        if not page["has_more"]:
            break
    assert (seen, sizes) == (["a", "b", "c", "d", "e"], [2, 2, 1])

    idle = call("read_evidence", cursor=cursor, **where(ticket))
    assert (idle["receipts"], idle["has_more"], idle["cursor"]) == ([], False, cursor)
    record(native, ticket, "a", "f")  # "a" is a replay
    assert keys(call("read_evidence", cursor=cursor, **where(ticket))) == ["f"]


@on_planfile
def test_reading_changes_nothing_and_field_changes_stay_in_receipts(native):
    ticket = add(native)
    record(native, ticket, "a")
    before = store.get_ticket(native.root / MINE, ticket["id"])
    assert keys(call("read_evidence", **where(ticket))) == ["a"]
    assert store.get_ticket(native.root / MINE, ticket["id"]) == before


@on_planfile
def test_cursor_of_another_ticket_or_a_changed_journal_is_refused(native):
    first, second = add(native), store.create_ticket(native.root / MINE, title="Second")[0]
    foreign = add(native, OTHER)
    record(native, first, "a", "b")
    cursor = call("read_evidence", **where(first))["cursor"]
    for ticket, project in ((second, MINE), (foreign, OTHER)):
        assert refused("read_evidence", cursor=cursor, **where(ticket, project)) == (
            409,
            "ticket_evidence_cursor_scope_mismatch",
        )
    for broken in ("", "not-a-cursor"):
        assert refused("read_evidence", cursor=broken, **where(first)) == (422, "ticket_evidence_cursor_invalid")

    journal = native.root / MINE / ".planfile" / "evidence" / f"{first['id']}.jsonl"
    journal.write_text("".join(journal.read_text(encoding="utf-8").splitlines(keepends=True)[1:]), encoding="utf-8")
    assert refused("read_evidence", cursor=cursor, **where(first)) == (409, "ticket_evidence_cursor_expired")


@on_planfile
def test_reading_needs_the_read_grant(native):
    ticket, hidden = add(native), add(native, THIRD)
    assert refused("read_evidence", **where(hidden, THIRD)) == (403, "insufficient_scope")
    native.write([row(MINE, "tickets.priority")])
    assert refused("read_evidence", **where(ticket)) == (403, "insufficient_scope")


@on_planfile
@pytest.mark.parametrize("limit", ["0", "201", "-1", "x", "", "1e2"])
def test_limit_outside_the_range_is_refused(native, limit):
    ticket = add(native)
    with pytest.raises(RemoteAPIError) as error:
        TaskinityRemoteClient().evidence_page(MINE, ticket["id"], limit=limit)
    assert error.value.status in {400, 422}


@on_planfile
def test_unknown_ticket_is_not_an_empty_page(native):
    assert refused("read_evidence", project=MINE, ticket_id="PLF-999") == (404, "ticket_not_found")


@on_planfile
def test_command_line_gives_the_same_answer(native, capsys):
    ticket = add(native)
    record(native, ticket, "a")
    assert main(["agent", "read-evidence", "--project", MINE, "--ticket-id", ticket["id"]]) == 0
    assert json.loads(capsys.readouterr().out) == call("read_evidence", **where(ticket))


@pytest.mark.parametrize("opened", [None, SimpleNamespace(store=object())], ids=["json-store", "older-planfile"])
def test_store_without_the_journal_is_refused(tmp_path, monkeypatch, opened):
    monkeypatch.setattr(store, "_open_real_planfile", lambda path: opened)
    with pytest.raises(store.EvidencePageError) as error:
        store.ticket_evidence_page(tmp_path, "PLF-001")
    assert (error.value.status, error.value.error) == (501, "evidence_pages_unsupported")


@pytest.mark.parametrize(
    "payload",
    [
        {"receipts": []},
        {"receipts": [], "cursor": "", "has_more": False},
        {"receipts": [], "cursor": "x", "has_more": "no"},
        {"receipts": {}, "cursor": "x", "has_more": False},
    ],
)
def test_incomplete_page_from_a_server_is_refused(payload):
    client = TaskinityRemoteClient(
        "https://example.invalid", transport=lambda *request: (200, json.dumps(payload).encode())
    )
    with pytest.raises(RemoteAPIError) as error:
        client.evidence_page(MINE, "PLF-001")
    assert error.value.error == "invalid_response"
