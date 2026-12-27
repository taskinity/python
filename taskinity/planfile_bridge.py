# SPDX-License-Identifier: Apache-2.0
"""Bridge between Taskinity [domain]/[org]/[project] workspaces and Planfile (Git & non-Git operational)."""

from __future__ import annotations

import json
import os
import re
import subprocess
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator, Mapping

from .connectors import Transport, create_remote_ticket, list_remote_tickets
from .platforms import PLATFORMS, resolve_platform_specs

ACTIVE_STATUSES = frozenset({"in_progress"})
TERMINAL_STATUSES = frozenset({"done", "failed", "canceled", "cancelled"})
ACTIVE_EXECUTION = frozenset({"claimed", "running"})
# The same values as in the public gateway.
STATUSES = ("open", "in_progress", "review", "done", "blocked", "canceled", "failed")
PRIORITIES = ("critical", "high", "normal", "medium", "low")


class PlanfileUnavailableError(RuntimeError):
    """The project keeps its tickets in planfile, which cannot be opened here."""


class RevisionConflictError(RuntimeError):
    """The ticket changed after the caller read it."""


class EvidencePageError(RuntimeError):
    """Evidence cannot be read page by page. ``error`` is a stable code and ``status`` the HTTP status."""

    def __init__(self, error: str, message: str, *, status: int) -> None:
        super().__init__(message)
        self.error = error
        self.status = status


class TicketLockedError(RuntimeError):
    """The ticket is being worked on or closed, so its priority must stay."""


def _has_real_planfile() -> bool:
    try:
        import planfile  # noqa: F401

        return True
    except ImportError:
        return False


def _utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _foreign_git_ancestor(project_dir: Path) -> bool:
    """True when project_dir has no own .git but an ancestor directory has .git."""
    resolved = project_dir.resolve()
    if (resolved / ".git").exists():
        return False
    for parent in resolved.parents:
        if (parent / ".git").exists():
            return True
    return False


def _open_real_planfile(project_dir: Path) -> Any | None:
    """The project's planfile, or None when it uses the built-in JSON store.

    A project with planfile sprints, or any project under TASKINITY_REQUIRE_PLANFILE=1, must not
    fall back to JSON: its tickets would seem to vanish and changes would go to a second store.
    """
    pf = _try_open_real_planfile(project_dir)
    if pf is None:
        required = os.environ.get("TASKINITY_REQUIRE_PLANFILE", "").strip().lower() in {"1", "true", "yes"}
        if required or (project_dir / ".planfile" / "sprints").is_dir():
            raise PlanfileUnavailableError(
                "This project uses planfile, which cannot be opened here. Run: pip install 'taskinity[planfile]'"
            )
    return pf


def _try_open_real_planfile(project_dir: Path) -> Any | None:
    if not _has_real_planfile():
        return None
    if _foreign_git_ancestor(project_dir):
        return None
    from planfile import Planfile  # type: ignore

    pf = Planfile(str(project_dir))
    if Path(pf.store.primary_project_dir).resolve() != project_dir.resolve():
        return None
    return pf


def _json_store_path(project_dir: Path) -> Path:
    return project_dir / ".planfile" / "taskinity-store.json"


def _load_json_store(project_dir: Path) -> dict[str, Any]:
    path = _json_store_path(project_dir)
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("tickets"), list):
                return data
        except (OSError, ValueError):
            pass
    return {"schema": "taskinity.planfile-store/v1", "next_id": 1, "tickets": []}


def _save_json_store(project_dir: Path, data: dict[str, Any]) -> None:
    path = _json_store_path(project_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.{os.getpid()}.tmp"
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


@contextmanager
def _json_store_lock(project_dir: Path) -> Iterator[None]:
    """One writer at a time. The PHP gateway locks the same file."""
    path = _json_store_path(project_dir).with_name("taskinity-store.lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        import fcntl
    except ImportError:  # Windows: a single process is assumed
        with _THREAD_LOCK:
            yield
        return
    with open(path, "a", encoding="utf-8") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


_THREAD_LOCK = threading.Lock()


def _normalize_ticket(ticket: Any) -> dict[str, Any]:
    if isinstance(ticket, dict):
        return {
            "id": str(ticket.get("id") or ""),
            "title": str(ticket.get("title") or ticket.get("name") or ""),
            "description": str(ticket.get("description") or ""),
            "status": str(ticket.get("status") or "open").lower(),
            "priority": str(ticket.get("priority") or "normal").lower(),
            "sprint": str(ticket.get("sprint") or "current"),
            "labels": list(ticket.get("labels") or []),
            "executor_kind": str((ticket.get("executor") or {}).get("kind") or ticket.get("executor_kind") or "llm"),
            "execution_state": str(
                (ticket.get("execution") or {}).get("state") or ticket.get("execution_state") or "pending"
            ),
            "uri_processes": list(
                ((ticket.get("inputs") or {}).get("uri_processes")) or ticket.get("uri_processes") or []
            ),
            "notes": list(((ticket.get("outputs") or {}).get("notes")) or ticket.get("notes") or []),
            "blocked_by": list(ticket.get("blocked_by") or []),
            "revision": _plain_revision(ticket.get("revision")),
        }

    status_val = ticket.status.value if hasattr(ticket.status, "value") else str(ticket.status)
    prio_val = ticket.priority.value if hasattr(ticket.priority, "value") else str(ticket.priority)
    uri_procs = []
    if getattr(ticket, "inputs", None) and getattr(ticket.inputs, "uri_processes", None):
        for proc in ticket.inputs.uri_processes:
            uri_procs.append(proc.model_dump(mode="json") if hasattr(proc, "model_dump") else dict(proc))
    notes = []
    if getattr(ticket, "outputs", None) and getattr(ticket.outputs, "notes", None):
        notes = list(ticket.outputs.notes)
    return {
        "id": str(ticket.id),
        "title": str(ticket.name),
        "description": str(ticket.description or ""),
        "status": str(status_val).lower(),
        "priority": str(prio_val).lower(),
        "sprint": str(getattr(ticket, "sprint", "current") or "current"),
        "labels": [str(x) for x in (ticket.labels or [])],
        "executor_kind": str(ticket.executor.kind if getattr(ticket, "executor", None) else "human"),
        "execution_state": str(ticket.execution.state if getattr(ticket, "execution", None) else "pending"),
        "uri_processes": uri_procs,
        "notes": notes,
        "blocked_by": [str(x) for x in (getattr(ticket, "blocked_by", None) or [])],
        "revision": _native_revision(ticket),
    }


def _plain_revision(value: Any) -> int | str:
    """The JSON store and the public gateway count revisions; a native Planfile server sends a time stamp."""
    try:
        return int(value or 1)
    except ValueError:
        return str(value)


def _native_revision(ticket: Any) -> str:
    value = getattr(ticket, "updated_at", None)
    return value.isoformat() if isinstance(value, datetime) else str(value or "")


def init_store(project_dir: Path) -> dict[str, Any]:
    project_dir = Path(project_dir)
    project_dir.mkdir(parents=True, exist_ok=True)
    pf = _open_real_planfile(project_dir)
    if pf is not None:
        return {"backend": "planfile", "path": str(project_dir / ".planfile")}
    store = _load_json_store(project_dir)
    _save_json_store(project_dir, store)
    return {"backend": "taskinity-json-planfile", "path": str(_json_store_path(project_dir))}


def list_tickets(
    project_dir: str | Path,
    *,
    sprint: str = "current",
    status: str | None = None,
    label: str | None = None,
) -> list[dict[str, Any]]:
    pdir = Path(project_dir)
    pf = _open_real_planfile(pdir)
    if pf is not None:
        raw_tickets = pf.list_tickets(sprint=sprint)
        items = [_normalize_ticket(t) for t in raw_tickets]
    else:
        store = _load_json_store(pdir)
        items = [_normalize_ticket(t) for t in store.get("tickets", [])]
        if sprint:
            items = [t for t in items if t["sprint"] == sprint]

    if status:
        want = status.strip().lower()
        items = [t for t in items if t["status"] == want]
    if label:
        want_lbl = label.strip().lower()
        items = [t for t in items if any(x.lower() == want_lbl for x in t["labels"])]
    return items


def get_ticket(project_dir: str | Path, ticket_id: str) -> dict[str, Any] | None:
    pdir = Path(project_dir)
    pf = _open_real_planfile(pdir)
    if pf is not None:
        t = pf.get_ticket(ticket_id)
        return _normalize_ticket(t) if t is not None else None
    store = _load_json_store(pdir)
    for row in store.get("tickets", []):
        if str(row.get("id")) == ticket_id:
            return _normalize_ticket(row)
    return None


_EVIDENCE_TICKET_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_EVIDENCE_RECEIPT_FIELDS = ("timestamp", "actor", "collection", "idempotency_key", "reason")
_ISO_INSTANT_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}:\d{2})(?:\.(\d+))?(Z|[+-]\d{2}:?\d{2})$",
    re.IGNORECASE,
)
_EPOCH = datetime(1970, 1, 1)


def _parse_receipt_instant(value: Any) -> tuple[int, int] | None:
    """Parse a timezone-aware ISO-8601 instant into exact (epoch_seconds, microseconds)."""
    if not isinstance(value, str):
        return None
    match = _ISO_INSTANT_RE.fullmatch(value.strip())
    if match is None:
        return None
    date_part, time_part, frac, tz = match.groups()
    micros = int((frac or "").ljust(6, "0")[:6])
    tz_norm = "+00:00" if tz.upper() == "Z" else (f"{tz[:3]}:{tz[3:]}" if ":" not in tz else tz)
    try:
        dt = datetime.fromisoformat(f"{date_part}T{time_part}{tz_norm}").astimezone(timezone.utc)
    except ValueError:
        return None
    return ((dt.replace(tzinfo=None) - _EPOCH) // timedelta(seconds=1), micros)


def _sort_receipts_chronologically(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Sort receipts stably by UTC event instant, placing undated entries last in source order."""
    indexed = list(enumerate(entries))

    def _key(pair: tuple[int, dict[str, Any]]) -> tuple[int, int, int, int]:
        idx, item = pair
        instant = _parse_receipt_instant(item.get("timestamp") or item.get("at"))
        if instant is None:
            return (1, 0, 0, idx)
        return (0, instant[0], instant[1], idx)

    indexed.sort(key=_key)
    return [item for _, item in indexed]


def _read_evidence_events(project_dir: Path, ticket_id: str) -> list[dict[str, Any]]:
    """Read valid JSONL evidence events from `.planfile/evidence/<ticket_id>.jsonl`."""
    if _EVIDENCE_TICKET_ID_RE.fullmatch(ticket_id) is None:
        return []
    path = project_dir / ".planfile" / "evidence" / f"{ticket_id}.jsonl"
    if path.is_symlink() or not path.is_file():
        return []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    events: list[dict[str, Any]] = []
    for line in lines:
        if not line.strip():
            continue
        try:
            decoded = json.loads(line)
        except ValueError:
            continue
        if isinstance(decoded, dict):
            events.append(decoded)
    return events


def _sanitize_evidence_receipts(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep secret-free metadata for non-execution evidence journal events."""
    receipts: list[dict[str, Any]] = []
    for entry in events:
        collection = entry.get("collection")
        if not isinstance(collection, str) or collection == "" or collection == "execution_events":
            continue
        clean = {key: entry[key] for key in _EVIDENCE_RECEIPT_FIELDS if key in entry}
        if clean:
            receipts.append(clean)
    return receipts


def ticket_receipts(project_dir: str | Path, ticket_id: str) -> dict[str, Any] | None:
    """Recorded changes of a ticket: who, when and which fields, without the values."""
    pdir = Path(project_dir)
    fields = ("timestamp", "actor", "action", "changes", "reason")
    pf = _open_real_planfile(pdir)
    if pf is not None:
        ticket = pf.get_ticket(ticket_id)
        if ticket is None:
            return None
        revision, history = _native_revision(ticket), list(ticket.history or [])
        history_receipts = [{key: entry[key] for key in fields if key in entry} for entry in history]
        evidence_receipts = _sanitize_evidence_receipts(_read_evidence_events(pdir, ticket_id))
        return {
            "revision": revision,
            "updated_at": revision,
            "native_revision": revision or None,
            "receipts": _sort_receipts_chronologically([*history_receipts, *evidence_receipts]),
        }
    row = next(
        (row for row in _load_json_store(pdir).get("tickets", []) if str(row.get("id")) == ticket_id),
        None,
    )
    if row is None:
        return None
    revision, history = _plain_revision(row.get("revision")), list(row.get("history") or [])
    return {
        "revision": revision,
        "receipts": [{key: entry[key] for key in fields if key in entry} for entry in history],
    }


def ticket_evidence_page(
    project_dir: str | Path, ticket_id: str, *, cursor: str | None = None, limit: int = 100
) -> dict[str, Any] | None:
    """Evidence of a ticket in the order it was recorded, starting after ``cursor``.

    Planfile makes and checks the cursor. A store without that journal is refused, never read as "no evidence".
    """
    pf = _open_real_planfile(Path(project_dir))
    read = getattr(getattr(pf, "store", None), "read_ticket_evidence_page", None)
    if read is None:
        raise EvidencePageError(
            "evidence_pages_unsupported",
            "Reading evidence page by page needs a planfile project and planfile 0.1.132 or newer",
            status=501,
        )
    from planfile.core.evidence_cursor import EvidenceCursorError

    try:
        page = read(ticket_id, cursor=cursor, limit=limit)
    except EvidenceCursorError as exc:
        raise EvidencePageError(str(exc), str(exc), status=exc.status) from exc
    if page is None:
        return None
    return {"receipts": list(page.receipts), "cursor": page.cursor, "has_more": page.has_more}


def create_ticket(
    project_dir: str | Path,
    *,
    title: str,
    description: str = "",
    priority: str = "normal",
    sprint: str = "current",
    labels: list[str] | None = None,
    executor_kind: str = "llm",
    uri_processes: list[dict[str, Any]] | None = None,
    dedupe_key: str | None = None,
) -> tuple[dict[str, Any], bool]:
    pdir = Path(project_dir)
    priority = _choice("priority", priority, PRIORITIES) or "normal"
    clean_labels = list(labels or [])
    if dedupe_key:
        dedupe_lbl = f"dedupe:{dedupe_key}"
        if dedupe_lbl not in clean_labels:
            clean_labels.append(dedupe_lbl)

    pf = _open_real_planfile(pdir)
    if pf is not None:
        from planfile import TicketExecutor, TicketInputs, TicketUriProcess  # type: ignore

        uri_objs = []
        for idx, proc in enumerate(uri_processes or [], start=1):
            uri_objs.append(
                TicketUriProcess(
                    id=str(proc.get("id") or f"proc-{idx}"),
                    name=str(proc.get("name") or "step"),
                    uri=str(proc.get("uri") or "proc://taskinity/oqllm/plan"),
                    actor=str(proc.get("actor") or "system"),
                    payload=dict(proc.get("payload") or {}),
                )
            )
        kwargs: dict[str, Any] = {
            "description": description,
            "priority": priority,
            "sprint": sprint,
            "labels": clean_labels,
            "executor": TicketExecutor(
                kind=executor_kind,
                mode="automatic" if executor_kind in {"llm", "api", "mcp", "shell"} else "interactive",
            ),
            "inputs": TicketInputs(uri_processes=uri_objs),
        }
        if dedupe_key:
            kwargs["dedupe_key"] = dedupe_key
        ticket, created = pf.create_ticket_deduplicated(title, **kwargs)
        return _normalize_ticket(ticket), bool(created)

    with _json_store_lock(pdir):
        store = _load_json_store(pdir)
        if dedupe_key:
            dedupe_lbl = f"dedupe:{dedupe_key}"
            for existing in store["tickets"]:
                if dedupe_lbl in (existing.get("labels") or []):
                    return _normalize_ticket(existing), False
        num = int(store.get("next_id", 1))
        store["next_id"] = num + 1
        tid = f"PLF-{num:03d}"
        row = {
            "id": tid,
            "title": title,
            "description": description,
            "status": "open",
            "priority": priority,
            "sprint": sprint,
            "labels": clean_labels,
            "executor_kind": executor_kind,
            "execution_state": "pending",
            "uri_processes": list(uri_processes or []),
            "notes": [],
            "blocked_by": [],
            "created_at": _utc_iso(),
            "revision": 1,
        }
        store["tickets"].append(row)
        _save_json_store(pdir, store)
        return _normalize_ticket(row), True


def _choice(name: str, value: str | None, allowed: tuple[str, ...]) -> str | None:
    """The value in lower case; a value that no reader understands is refused before anything is written."""
    if value is None:
        return None
    if not isinstance(value, str) or value.strip().lower() not in allowed:
        raise ValueError(f"{name} must be one of: {', '.join(allowed)}")
    return value.strip().lower()


def _check_reprioritizable(ticket: Mapping[str, Any]) -> None:
    if ticket["status"] in ACTIVE_STATUSES | TERMINAL_STATUSES or ticket["execution_state"] in ACTIVE_EXECUTION:
        raise TicketLockedError(
            f"Ticket {ticket['id']} is {ticket['status']}/{ticket['execution_state']}; its priority is locked"
        )


def update_ticket(
    project_dir: str | Path,
    ticket_id: str,
    *,
    status: str | None = None,
    priority: str | None = None,
    title: str | None = None,
    note: str | None = None,
    execution_state: str | None = None,
    actor: str = "taskinity",
    expected_revision: str | int | None = None,
    only_waiting: bool = False,
) -> dict[str, Any] | None:
    """Change a ticket.

    ``expected_revision`` is the ``revision`` the caller read; if the ticket has changed since, nothing is written.
    ``only_waiting`` refuses a ticket that is being worked on or is closed.
    """
    pdir = Path(project_dir)
    status = _choice("status", status, STATUSES)
    priority = _choice("priority", priority, PRIORITIES)
    pf = _open_real_planfile(pdir)
    if pf is not None:
        return _update_native(
            pf, ticket_id, status, priority, title, note, execution_state, actor, expected_revision, only_waiting
        )
    if expected_revision is not None and (
        isinstance(expected_revision, bool) or not isinstance(expected_revision, int)
    ):
        raise ValueError("expected_revision must be the integer revision of this ticket")

    with _json_store_lock(pdir):
        store = _load_json_store(pdir)
        for row in store.get("tickets", []):
            if str(row.get("id")) != ticket_id:
                continue
            revision = int(row.get("revision") or 1)
            if expected_revision not in (None, revision):
                raise RevisionConflictError("The ticket has changed since it was read.")
            if only_waiting:
                _check_reprioritizable(_normalize_ticket(row))
            if status is not None:
                row["status"] = status.lower()
                if status.lower() == "done":
                    row["execution_state"] = "done"
            if priority is not None:
                row["priority"] = priority.lower()
            if title is not None:
                row["title"] = title
            if execution_state is not None:
                row["execution_state"] = execution_state
            if note:
                row.setdefault("notes", []).append(note)
            row["revision"] = revision + 1
            row["updated_at"] = _utc_iso()
            row["updated_by"] = actor
            changed = {
                "status": status,
                "priority": priority,
                "title": title,
                "execution_state": execution_state,
                "notes": note,
            }
            row.setdefault("history", []).append(
                {
                    "timestamp": row["updated_at"],
                    "actor": actor,
                    "action": "update",
                    "changes": sorted(key for key, value in changed.items() if value),
                }
            )
            _save_json_store(pdir, store)
            return _normalize_ticket(row)
    return None


def _update_native(
    pf: Any,
    ticket_id: str,
    status: str | None,
    priority: str | None,
    title: str | None,
    note: str | None,
    execution_state: str | None,
    actor: str,
    expected_revision: str | int | None,
    only_waiting: bool,
) -> dict[str, Any] | None:
    from planfile.core.store import TicketUpdatedAtConflictError  # type: ignore

    if expected_revision is not None and (not isinstance(expected_revision, str) or not expected_revision):
        raise ValueError("expected_revision must be the text revision of this ticket")
    ticket = pf.get_ticket(ticket_id)
    if ticket is None:
        return None
    expected = expected_revision
    if only_waiting:
        _check_reprioritizable(_normalize_ticket(ticket))
        # Bind the write to the state just checked, or a worker could claim the ticket in between.
        expected = expected or _native_revision(ticket)
    if expected is not None and execution_state is not None:
        raise ValueError("expected_revision cannot be combined with execution_state")
    try:
        if status == "done":
            ticket = pf.complete_ticket(
                ticket_id, note=note, reason="Completed via taskinity", actor=actor, expected_updated_at=expected
            )
            return _normalize_ticket(ticket) if ticket else None
        updates: dict[str, Any] = {}
        if status is not None:
            updates["status"] = status
        if priority is not None:
            updates["priority"] = priority
        if title is not None:
            updates["name"] = title
        if note and expected is not None:
            # One write for all fields, so a conflict cannot leave half of the change behind.
            outputs = ticket.outputs.model_dump(mode="json") if ticket.outputs else {}
            updates["outputs"] = {**outputs, "notes": [*(outputs.get("notes") or []), note]}
        if updates:
            ticket = pf.update_ticket(
                ticket_id, actor=actor, reason="Updated via taskinity", expected_updated_at=expected, **updates
            )
    except TicketUpdatedAtConflictError:
        raise RevisionConflictError("The ticket has changed since it was read.") from None
    if note and expected is None:
        ticket = pf.add_ticket_note(ticket_id, note, actor=actor)
    if execution_state == "ready":
        ticket = pf.ready_ticket(ticket_id, actor=actor)
    return _normalize_ticket(ticket) if ticket else None


def process_queue(
    project_dir: str | Path,
    *,
    sprint: str = "current",
    queue: str | None = None,
) -> dict[str, Any]:
    pdir = Path(project_dir)
    pf = _open_real_planfile(pdir)
    if pf is not None:
        report = pf.runnable_report(sprint=sprint, queue=queue)
        waves = pf.execution_waves(sprint=sprint)
        servable_ids = list(report.get("servable") or [])
        runnable_tickets = []
        for tid in servable_ids:
            t = pf.get_ticket(tid)
            if t is not None:
                runnable_tickets.append(_normalize_ticket(t))
        return {
            "selected": report.get("selected"),
            "servable": servable_ids,
            "skipped": list(report.get("skipped") or []),
            "waves": waves,
            "runnable_tickets": runnable_tickets,
        }

    tickets = list_tickets(pdir, sprint=sprint, status="open")
    prio_rank = {"critical": 0, "high": 1, "normal": 2, "medium": 2, "low": 3}
    servable = [t for t in tickets if t.get("execution_state") in {"pending", "ready", ""}]
    servable.sort(key=lambda t: (prio_rank.get(t["priority"], 99), t["id"]))
    skipped = [
        {"id": t["id"], "reason": f"exec_state:{t['execution_state']}"}
        for t in tickets
        if t.get("execution_state") not in {"pending", "ready", ""}
    ]
    return {
        "selected": servable[0]["id"] if servable else None,
        "servable": [t["id"] for t in servable],
        "skipped": skipped,
        "waves": [[t["id"] for t in servable]] if servable else [],
        "runnable_tickets": servable,
    }


def sync_project(
    project_dir: str | Path,
    *,
    provider: str,
    direction: str = "from",
    project_ref: str = "",
    origin: str | None = None,
    env: Mapping[str, str] | None = None,
    dry_run: bool = True,
    use_planfile_cli: bool = False,
    transport: Transport | None = None,
) -> dict[str, Any]:
    pdir = Path(project_dir)
    prov = provider.strip().lower()
    if prov not in PLATFORMS:
        raise ValueError(f"Unsupported platform {provider!r}")

    if use_planfile_cli and PLATFORMS[prov].planfile_native_sync:
        cmd = ["planfile", "sync", prov, "--direction", direction]
        if dry_run:
            cmd.append("--dry-run")
        proc = subprocess.run(
            cmd, cwd=str(pdir), env=dict(env or os.environ), capture_output=True, text=True, check=False
        )
        return {
            "ok": proc.returncode == 0,
            "mode": "planfile-cli",
            "provider": prov,
            "direction": direction,
            "dry_run": dry_run,
            "returncode": proc.returncode,
            "stdout": proc.stdout,
            "stderr": proc.stderr,
        }

    specs = resolve_platform_specs([prov])
    _, _, default_origin = specs[0]
    resolved_origin = origin or default_origin
    runtime_env = env or os.environ

    imported: list[dict[str, Any]] = []
    exported: list[dict[str, Any]] = []

    if direction in {"from", "both"}:
        remote = list_remote_tickets(prov, resolved_origin, runtime_env, project_ref=project_ref, transport=transport)
        existing = list_tickets(pdir)
        existing_dedupes = {lbl for t in existing for lbl in t.get("labels", []) if lbl.startswith("dedupe:")}
        for item in remote:
            dkey = f"{prov}:{item.external_id}"
            dlbl = f"dedupe:{dkey}"
            if dry_run:
                imported.append(
                    {
                        "external_id": item.external_id,
                        "title": item.title,
                        "action": "skip_existing" if dlbl in existing_dedupes else "would_create",
                    }
                )
            else:
                ticket, created = create_ticket(
                    pdir,
                    title=item.title,
                    description=item.description,
                    priority=item.priority,
                    labels=[prov, f"external:{dkey}", *item.labels],
                    executor_kind="llm",
                    dedupe_key=dkey,
                )
                imported.append(
                    {
                        "external_id": item.external_id,
                        "ticket_id": ticket["id"],
                        "action": "created" if created else "reused",
                    }
                )

    if direction in {"to", "both"}:
        local = list_tickets(pdir, status="open")
        for t in local:
            has_ext = any(
                lbl.startswith(f"external:{prov}:") or lbl.startswith(f"dedupe:{prov}:") for lbl in t.get("labels", [])
            )
            if has_ext:
                continue
            if dry_run:
                exported.append({"ticket_id": t["id"], "title": t["title"], "action": "would_export"})
            else:
                created_ref = create_remote_ticket(
                    prov,
                    resolved_origin,
                    runtime_env,
                    project_ref=project_ref,
                    title=t["title"],
                    description=t["description"],
                    labels=t["labels"],
                    priority=t["priority"],
                    transport=transport,
                )
                update_ticket(
                    pdir,
                    t["id"],
                    note=f"Exported to {prov}:{created_ref.get('external_id')}",
                    actor="taskinity-sync",
                )
                exported.append({"ticket_id": t["id"], "external": created_ref, "action": "exported"})

    return {
        "ok": True,
        "mode": "taskinity-connector",
        "provider": prov,
        "origin": resolved_origin,
        "direction": direction,
        "dry_run": dry_run,
        "imported": imported,
        "exported": exported,
    }


def ask_natural_language(project_dir: str | Path, query: str) -> dict[str, Any]:
    """PL/EN natural-language fast-path over Planfile tickets and process queue."""
    q = (query or "").strip().lower()
    if any(tok in q for tok in ("queue", "kolejk", "nastep", "następ", "runnable", "next")):
        return {"query": query, "intent": "process_queue", "result": process_queue(project_dir)}
    if any(tok in q for tok in ("done", "zamkn", "ukończ", "ukoncz", "completed")):
        return {"query": query, "intent": "list_done", "tickets": list_tickets(project_dir, status="done")}
    if any(tok in q for tok in ("open", "otwart", "zadani", "ticket", "pokaż", "pokaz", "list", "show")):
        return {"query": query, "intent": "list_open", "tickets": list_tickets(project_dir, status="open")}
    return {
        "query": query,
        "intent": "summary",
        "tickets": list_tickets(project_dir),
        "queue": process_queue(project_dir),
    }
