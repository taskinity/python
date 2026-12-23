# SPDX-License-Identifier: Apache-2.0
"""Two-way synchronization between a local Planfile and the Taskinity API.

Title, status and priority are merged field by field against the values seen at the previous sync. Other fields are
copied only when a ticket is created on the other side. Nothing is ever deleted.
"""

from __future__ import annotations

import json
import os
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from .layout import parse_coordinate
from .planfile_bridge import _open_real_planfile, create_ticket, get_ticket, list_tickets, update_ticket
from .remote import RemoteAPIError, RemoteWriteUnsupported, TaskinityRemoteClient

STATE_SCHEMA = "taskinity.remote-sync/v1"
STATE_FILE = "taskinity-remote.json"
MERGED_FIELDS = ("title", "status", "priority")
CLOSED = frozenset({"done", "canceled", "cancelled", "failed"})
DIRECTIONS = ("pull", "push", "both")
CONFLICT_POLICIES = ("skip", "local", "remote")
# Local agents start tickets that carry these labels, so they are treated like an executor.
AUTONOMY_LABELS = frozenset({"llm-ready", "subactor:autonomy"})


class SyncError(RuntimeError):
    """The synchronization cannot start or its state is not usable."""


@contextmanager
def _lock(path: Path) -> Iterator[None]:
    try:
        import fcntl
    except ImportError:  # Windows: a single process is assumed
        yield
        return
    with open(path, "a", encoding="utf-8") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise SyncError("Another synchronization of this project is running") from None
        yield


def _load_state(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"schema": STATE_SCHEMA, "store_id": uuid.uuid4().hex, "remotes": {}}
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SyncError(f"Cannot read {path}: {exc}") from None
    # Starting again from an empty state would duplicate tickets, so a damaged file stops the run.
    if (
        not isinstance(state, dict)
        or state.get("schema") != STATE_SCHEMA
        or not state.get("store_id")
        or not isinstance(state.get("remotes"), dict)
    ):
        raise SyncError(f"{path} is not a valid {STATE_SCHEMA} file")
    return state


def _save_state(path: Path, state: dict[str, Any]) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def _merged(ticket: dict[str, Any]) -> dict[str, str]:
    return {field: str(ticket.get(field) or "") for field in MERGED_FIELDS}


def _own_labels(labels: list[str]) -> list[str]:
    return [label for label in labels if not label.startswith("dedupe:")]


def _label_target(ticket: dict[str, Any], prefix: str) -> str | None:
    marker = f"dedupe:{prefix}"
    return next((x[len(marker):] for x in ticket["labels"] if x.startswith(marker)), None)


def sync_remote(
    project_dir: str | Path,
    project: str,
    client: TaskinityRemoteClient,
    *,
    direction: str = "both",
    conflict: str = "skip",
    label: str | None = None,
    accept_executor: bool = False,
    dry_run: bool = True,
) -> dict[str, Any]:
    """Synchronize the current sprint of ``project_dir`` with ``project`` on the server.

    Tickets created from the server get ``executor=human``, no URI processes and no autonomy labels unless ``accept_executor`` is set, because
    a local agent may run ``llm`` or ``shell`` tickets without asking. ``label`` limits which new tickets are copied.
    """
    if direction not in DIRECTIONS:
        raise ValueError(f"direction must be one of {', '.join(DIRECTIONS)}")
    if conflict not in CONFLICT_POLICIES:
        raise ValueError(f"conflict must be one of {', '.join(CONFLICT_POLICIES)}")
    root = Path(project_dir).expanduser().resolve()
    if not root.is_dir():
        raise SyncError(f"Project directory does not exist: {root}")
    store_dir = root / ".planfile"
    if (store_dir / "sprints").is_dir() and _open_real_planfile(root) is None:
        raise SyncError("This project uses planfile, which is not available here. Run: pip install 'taskinity[planfile]'")

    canonical = parse_coordinate(project).canonical_path
    if dry_run:
        return _Sync(root, canonical, client, direction, conflict, label, accept_executor, True).run()
    store_dir.mkdir(exist_ok=True)
    with _lock(store_dir / f"{STATE_FILE}.lock"):
        return _Sync(root, canonical, client, direction, conflict, label, accept_executor, False).run()


class _Sync:
    def __init__(
        self,
        root: Path,
        project: str,
        client: TaskinityRemoteClient,
        direction: str,
        conflict: str,
        label: str | None,
        accept_executor: bool,
        dry_run: bool,
    ) -> None:
        self.root, self.project, self.client = root, project, client
        self.pull, self.push = direction != "push", direction != "pull"
        self.conflict, self.label = conflict, (label or "").lower()
        self.accept_executor, self.dry_run = accept_executor, dry_run
        self.state_path = root / ".planfile" / STATE_FILE
        self.state = _load_state(self.state_path)
        self.links: dict[str, Any] = self.state["remotes"].setdefault(f"{client.api_url}|{project}", {})
        self.items: list[dict[str, Any]] = []

    def run(self) -> dict[str, Any]:
        remote = {t["id"]: t for t in self.client.list_tickets(self.project)}
        local = {t["id"]: t for t in list_tickets(self.root)}
        self._relink(local, remote)
        if not self.dry_run and not self.state_path.exists():
            # The store ID marks tickets created on the server; it must survive a crash right after the first one.
            _save_state(self.state_path, self.state)

        for local_id, link in list(self.links.items()):
            self._guard(local_id, link["remote_id"], self._merge, local_id, link, local, remote)

        linked_remote = {link["remote_id"] for link in self.links.values()}
        if self.push:
            for ticket in local.values():
                if ticket["id"] not in self.links and self._wanted(ticket):
                    self._guard(ticket["id"], None, self._create_remote, ticket)
        if self.pull:
            for ticket in remote.values():
                if ticket["id"] not in linked_remote and self._wanted(ticket):
                    self._guard(None, ticket["id"], self._create_local, ticket)

        counts: dict[str, int] = {}
        for item in self.items:
            counts[item["action"]] = counts.get(item["action"], 0) + 1
        return {
            "ok": not counts.get("error"),
            "dry_run": self.dry_run,
            "project": self.project,
            "api_url": self.client.api_url,
            "linked": len(self.links),
            "counts": counts,
            "items": self.items,
        }

    def _guard(self, local_id: str | None, remote_id: str | None, action: Any, *args: Any) -> None:
        """One bad ticket must not stop the others, but a server that refuses every request must."""
        try:
            action(*args)
        except RemoteWriteUnsupported:
            raise
        except RemoteAPIError as exc:
            if exc.status in {401, 403, 429} or exc.status is None or exc.status >= 500:
                raise
            self._report("error", local_id, remote_id, detail=str(exc))
        except Exception as exc:  # planfile raises its own error types
            self._report("error", local_id, remote_id, detail=f"{type(exc).__name__}: {exc}")

    def _wanted(self, ticket: dict[str, Any]) -> bool:
        return ticket["status"] not in CLOSED and (
            not self.label or self.label in {str(x).lower() for x in ticket["labels"]}
        )

    def _report(self, action: str, local_id: str | None, remote_id: str | None, **extra: Any) -> None:
        self.items.append({"action": action, "local_id": local_id, "remote_id": remote_id, **extra})

    def _link(self, local: dict[str, Any], remote: dict[str, Any]) -> None:
        self.links[local["id"]] = {"remote_id": remote["id"], "local": _merged(local), "remote": _merged(remote)}
        if not self.dry_run:
            _save_state(self.state_path, self.state)

    def _relink(self, local: dict[str, Any], remote: dict[str, Any]) -> None:
        """Recover links when a run stopped after creating a ticket and before saving the state."""
        linked = {link["remote_id"] for link in self.links.values()}
        for ticket in remote.values():
            local_id = _label_target(ticket, f"taskinity:{self.state['store_id']}:")
            if ticket["id"] not in linked and local_id in local and local_id not in self.links:
                self._link(local[local_id], ticket)
                linked.add(ticket["id"])
        for ticket in local.values():
            remote_id = _label_target(ticket, f"taskinity-remote:{self.project}:")
            if ticket["id"] not in self.links and remote_id in remote and remote_id not in linked:
                self._link(ticket, remote[remote_id])
                linked.add(remote_id)

    def _create_remote(self, ticket: dict[str, Any]) -> None:
        if self.dry_run:
            self._report("create_remote", ticket["id"], None, title=ticket["title"])
            return
        created, _ = self.client.create_ticket(
            self.project,
            title=ticket["title"],
            description=ticket["description"],
            priority=ticket["priority"],
            labels=_own_labels(ticket["labels"]),
            executor_kind=ticket["executor_kind"],
            dedupe_key=f"taskinity:{self.state['store_id']}:{ticket['id']}",
        )
        # The link is saved first, so a failed status update is retried as a normal change.
        self._link({**ticket, "status": created["status"]}, created)
        if created["status"] != ticket["status"]:
            created = self.client.update_ticket(self.project, created["id"], status=ticket["status"])
            self._link(ticket, created)
        self._report("create_remote", ticket["id"], created["id"], title=ticket["title"])

    def _create_local(self, ticket: dict[str, Any]) -> None:
        if self.dry_run:
            self._report("create_local", None, ticket["id"], title=ticket["title"])
            return
        created, _ = create_ticket(
            self.root,
            title=ticket["title"],
            description=ticket["description"],
            priority=ticket["priority"],
            labels=[
                x for x in _own_labels(ticket["labels"]) if self.accept_executor or x.lower() not in AUTONOMY_LABELS
            ],
            executor_kind=ticket["executor_kind"] if self.accept_executor else "human",
            uri_processes=ticket["uri_processes"] if self.accept_executor else None,
            dedupe_key=f"taskinity-remote:{self.project}:{ticket['id']}",
        )
        # Work started elsewhere is not marked as running here; the ticket stays open and is reported.
        self._link(created, ticket)
        extra = {"remote_status": ticket["status"]} if ticket["status"] != created["status"] else {}
        self._report("create_local", created["id"], ticket["id"], title=ticket["title"], **extra)

    def _merge(self, local_id: str, link: dict[str, Any], locals_: dict[str, Any], remotes: dict[str, Any]) -> None:
        remote_id = link["remote_id"]
        # Closed tickets leave the current sprint, so a ticket absent from the list is looked up by ID.
        local = locals_.get(local_id) or get_ticket(self.root, local_id)
        if local is None:
            self._report("missing_local", local_id, remote_id)
            return
        remote = remotes.get(remote_id)
        if remote is None:
            if _merged(local) == link["local"] and local["status"] in CLOSED:
                return
            remote = self.client.get_ticket(self.project, remote_id)
        if remote is None:
            self._report("missing_remote", local_id, remote_id)
            return

        to_local: dict[str, str] = {}
        to_remote: dict[str, str] = {}
        conflicts: dict[str, dict[str, str]] = {}
        mine, theirs = _merged(local), _merged(remote)
        for field in MERGED_FIELDS:
            local_changed = mine[field] != link["local"].get(field)
            remote_changed = theirs[field] != link["remote"].get(field)
            if mine[field] == theirs[field]:
                link["local"][field], link["remote"][field] = mine[field], theirs[field]
                continue
            if not local_changed and not remote_changed:
                continue
            winner = "local" if local_changed else "remote"
            if local_changed and remote_changed:
                winner = self.conflict
            # Another process owns a running ticket, so its status is never changed from outside.
            # Planfile refuses to reopen a closed ticket.
            locked = local["status"] == "in_progress" or local["status"] in CLOSED
            if winner == "remote" and field == "status" and locked:
                winner = "skip"
            if winner == "skip":
                conflicts[field] = {"local": mine[field], "remote": theirs[field]}
            elif winner == "local":
                to_remote[field] = mine[field]
            else:
                to_local[field] = theirs[field]

        if conflicts:
            self._report("conflict", local_id, remote_id, fields=conflicts)
        if to_remote and self.push:
            if not self.dry_run:
                # A server that counts revisions refuses the change if the ticket was edited after it was read.
                remote = self.client.update_ticket(
                    self.project, remote_id, **to_remote, expected_revision=remote.get("revision")
                )
                for field in to_remote:
                    link["local"][field], link["remote"][field] = mine[field], _merged(remote)[field]
                _save_state(self.state_path, self.state)
            self._report("update_remote", local_id, remote_id, fields=to_remote)
        if to_local and self.pull:
            if not self.dry_run:
                updated = update_ticket(self.root, local_id, actor="taskinity-remote", **to_local)
                if updated is None:
                    raise SyncError(f"Ticket {local_id} disappeared during the synchronization")
                for field in to_local:
                    link["local"][field], link["remote"][field] = _merged(updated)[field], theirs[field]
            self._report("update_local", local_id, remote_id, fields=to_local)
        if not self.dry_run:
            _save_state(self.state_path, self.state)
