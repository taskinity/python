# SPDX-License-Identifier: Apache-2.0
"""Ticket facts as a snapshot for the Wellm ``deployment-readiness`` profile.

This module only counts what the tickets and the confirmations say; Wellm decides what that means. A ticket that is
marked done is a claim. It counts as evidence only together with a confirmation of that exact ticket revision.
"""

from __future__ import annotations

from typing import Any, Iterable, Mapping

from ._vendor.wellmanifest_scope import parse_scope

SNAPSHOT_SCHEMA = "taskinity.readiness-snapshot/v1"
CONFIRMATIONS_SCHEMA = "taskinity.readiness-confirmations/v1"
PROFILE_REF = {
    "repository": "https://github.com/wellmanifest/wellm",
    "commit": "7f823262af68b3e82f7ac555a27549868cbf71da",
    "path": "examples/deployment-readiness/deployment-readiness.profile.json",
    "sha256": "46855f11e312e089d39b8efcf03395632d1a5dc0e02335f00f31d2d511539140",
}
_OPEN = frozenset({"open", "in_progress", "review"})
_STOPPED = frozenset({"blocked", "failed"})
_CANCELED = frozenset({"canceled", "cancelled"})


def _confirmed_revisions(document: Mapping[str, Any] | None, scope: str) -> dict[str, set[str]]:
    if document is None:
        return {}
    rows = document.get("confirmations") if isinstance(document, Mapping) else None
    if not isinstance(rows, list) or document.get("schema") != CONFIRMATIONS_SCHEMA:
        raise ValueError(f"confirmations must have schema {CONFIRMATIONS_SCHEMA} and a list of confirmations")
    if document.get("scope") != scope:
        raise ValueError("confirmations belong to another scope")
    revisions: dict[str, set[str]] = {}
    for row in rows:
        if (
            not isinstance(row, Mapping)
            or set(row) != {"ticket_id", "revision", "verified_by"}
            or not all(isinstance(row[key], str) and row[key].strip() for key in ("ticket_id", "verified_by"))
        ):
            raise ValueError("a confirmation needs ticket_id, revision and verified_by")
        if isinstance(row["revision"], bool) or not isinstance(row["revision"], (int, str)):
            raise ValueError("the confirmed revision must be the revision of the ticket")
        revisions.setdefault(row["ticket_id"], set()).add(repr(row["revision"]))
    return revisions


def readiness_snapshot(
    scope: str, tickets: Iterable[Mapping[str, Any]], confirmations: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    """Describe every ticket of a project. Canceled tickets are left out; everything unclear stays unclear."""
    if parse_scope(scope).workspace is not None:
        raise ValueError("readiness is described for a project scope")
    items = sorted(tickets, key=lambda ticket: str(ticket["id"]))
    status = {str(ticket["id"]): str(ticket.get("status") or "").lower() for ticket in items}
    if len(status) != len(items):
        raise ValueError("two tickets have the same id")
    confirmed = _confirmed_revisions(confirmations, scope)
    if set(confirmed) - set(status):
        raise ValueError("a confirmation names a ticket that is not in this list")

    rows = []
    for ticket in items:
        ticket_id = str(ticket["id"])
        state = status[ticket_id]
        if state in _CANCELED:
            continue
        blockers = [status.get(str(item)) for item in ticket.get("blocked_by") or []]
        known = state in _OPEN or state in _STOPPED or state == "done"
        stale = ticket_id in confirmed and repr(ticket.get("revision")) not in confirmed[ticket_id]
        rows.append(
            {
                "id": ticket_id,
                "status": state or "missing",
                "blocked": state in _STOPPED
                or (state != "done" and any(item not in (None, "done") for item in blockers)),
                "evidence_confirmed": state == "done" and ticket_id in confirmed and not stale,
                # A blocker that is not in the list, an old confirmation and an unfamiliar status prove nothing.
                "uncertain": not known or stale or None in blockers,
            }
        )
    return {"schema": SNAPSHOT_SCHEMA, "scope": scope, "profile": dict(PROFILE_REF), "integration_rows": rows}
