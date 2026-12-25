# SPDX-License-Identifier: Apache-2.0
"""``taskinity remote``: tickets on api.taskinity.com and their synchronization with a local Planfile."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from .remote import DEFAULT_API_URL, RemoteAPIError, TaskinityRemoteClient
from .remote_sync import CONFLICT_POLICIES, DIRECTIONS, SyncError, sync_remote


def add_remote_parser(sub: Any) -> None:
    parser = sub.add_parser("remote", help="Use tickets on api.taskinity.com and sync them with a local Planfile.")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--api-url", default=None, help=f"API address (default: TASKINITY_API_URL or {DEFAULT_API_URL})."
    )
    project = argparse.ArgumentParser(add_help=False, parents=[common])
    project.add_argument("--project", required=True, help="[domain]/[org]/[project]")
    cmds = parser.add_subparsers(dest="remote_cmd", required=True)

    cmds.add_parser("status", parents=[common], help="Show the API status.")
    cmds.add_parser("workspaces", parents=[common], help="List projects on the server.")

    list_p = cmds.add_parser("list", parents=[project], help="List tickets.")
    list_p.add_argument("--status", default=None)
    list_p.add_argument("--label", default=None)

    show_p = cmds.add_parser("show", parents=[project], help="Show one ticket.")
    show_p.add_argument("ticket_id")

    create_p = cmds.add_parser("create", parents=[project], help="Create a ticket.")
    create_p.add_argument("--title", required=True)
    create_p.add_argument("--description", default="")
    create_p.add_argument("--priority", default="normal")
    create_p.add_argument("--executor", default="human")
    create_p.add_argument("--labels", default="")
    create_p.add_argument("--dedupe-key", default=None)

    update_p = cmds.add_parser("update", parents=[project], help="Change a ticket.")
    update_p.add_argument("ticket_id")
    for field in ("--status", "--priority", "--title", "--note"):
        update_p.add_argument(field, default=None)

    sync_p = cmds.add_parser("sync", parents=[project], help="Sync with a local Planfile (preview unless --apply).")
    sync_p.add_argument("--path", default=".", help="Local project directory that holds .planfile.")
    sync_p.add_argument("--direction", choices=DIRECTIONS, default="both")
    sync_p.add_argument("--conflict", choices=CONFLICT_POLICIES, default="skip")
    sync_p.add_argument("--label", default=None, help="Copy only new tickets with this label.")
    sync_p.add_argument(
        "--accept-executor",
        action="store_true",
        help="Keep the executor, URI processes and autonomy labels of downloaded tickets; local agents may run them.",
    )
    sync_p.add_argument("--apply", action="store_true", help="Write the changes.")


def _execute(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    client = TaskinityRemoteClient(args.api_url)
    if args.remote_cmd == "status":
        return 0, client.health()
    if args.remote_cmd == "workspaces":
        return 0, {"ok": True, "workspaces": client.workspaces()}
    if args.remote_cmd == "list":
        items = client.list_tickets(args.project, status=args.status, label=args.label)
        return 0, {"ok": True, "count": len(items), "tickets": items}
    if args.remote_cmd == "show":
        ticket = client.get_ticket(args.project, args.ticket_id)
        if ticket is None:
            return 1, {"ok": False, "error": "ticket_not_found", "ticket_id": args.ticket_id}
        return 0, {"ok": True, "ticket": ticket}
    if args.remote_cmd == "create":
        ticket, created = client.create_ticket(
            args.project,
            title=args.title,
            description=args.description,
            priority=args.priority,
            executor_kind=args.executor,
            labels=[x.strip() for x in args.labels.split(",") if x.strip()],
            dedupe_key=args.dedupe_key,
        )
        return 0, {"ok": True, "created": created, "ticket": ticket}
    if args.remote_cmd == "update":
        fields = {k: getattr(args, k) for k in ("status", "priority", "title", "note")}
        return 0, {"ok": True, "ticket": client.update_ticket(args.project, args.ticket_id, **fields)}
    report = sync_remote(
        args.path,
        args.project,
        client,
        direction=args.direction,
        conflict=args.conflict,
        label=args.label,
        accept_executor=args.accept_executor,
        dry_run=not args.apply,
    )
    return (1 if not report["ok"] else 2 if report["counts"].get("conflict") else 0), report


def run_remote(args: argparse.Namespace) -> int:
    try:
        code, payload = _execute(args)
    except RemoteAPIError as exc:
        code, payload = 1, {"ok": False, "error": exc.error or "api_error", "detail": str(exc)}
    except (SyncError, ValueError) as exc:
        code, payload = 1, {"ok": False, "error": "invalid_request", "detail": str(exc)}
    print(json.dumps(payload, indent=2, ensure_ascii=False), file=sys.stdout if code != 1 else sys.stderr)
    return code
