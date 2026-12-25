# SPDX-License-Identifier: Apache-2.0
"""Stdlib JSON-RPC 2.0 MCP server for Taskinity with workspace confinement & mutation guards."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any, TextIO

from .layout import (
    assert_within_root,
    init_project,
    parse_coordinate,
    scan_workspace,
    workspace_path,
)
from .lockerless_bridge import build_lockerless_client, check_providers
from .oqllm_bridge import OQLLMClient, orchestrate_queue, plan_ticket_process
from .planfile_bridge import (
    create_ticket,
    get_ticket,
    list_tickets,
    process_queue,
    sync_project,
    update_ticket,
)
from .platforms import list_platforms

_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
_MUTATING_TOOLS = frozenset(
    {
        "taskinity_init_project",
        "taskinity_create_ticket",
        "taskinity_update_ticket",
        "taskinity_sync_tickets",
        "taskinity_orchestrate_queue",
    }
)

TOOLS: list[dict[str, Any]] = [
    {
        "name": "taskinity_list_platforms",
        "description": "List all 18 Git & operational ticketing platforms supported by Taskinity.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "category": {"type": "string", "enum": ["all", "git", "operational", "service_desk", "generic"]}
            },
        },
    },
    {
        "name": "taskinity_resolve_coordinate",
        "description": "Resolve a platform URL or path into canonical [domain]/[org]/[project].",
        "inputSchema": {
            "type": "object",
            "properties": {"target": {"type": "string"}},
            "required": ["target"],
        },
    },
    {
        "name": "taskinity_scan_workspaces",
        "description": "Scan workspace_root for [domain]/[org]/[project] Git & non-Git operational Planfile projects.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "taskinity_list_tickets",
        "description": "List Planfile tickets in a [domain]/[org]/[project] directory.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project": {"type": "string"},
                "status": {"type": "string"},
                "sprint": {"type": "string", "default": "current"},
            },
            "required": ["project"],
        },
    },
    {
        "name": "taskinity_get_ticket",
        "description": "Get one Planfile ticket by ID inside a [domain]/[org]/[project].",
        "inputSchema": {
            "type": "object",
            "properties": {"project": {"type": "string"}, "ticket_id": {"type": "string"}},
            "required": ["project", "ticket_id"],
        },
    },
    {
        "name": "taskinity_process_queue",
        "description": "Inspect runnable Planfile queue & DAG waves for OQLLM execution.",
        "inputSchema": {
            "type": "object",
            "properties": {"project": {"type": "string"}, "sprint": {"type": "string", "default": "current"}},
            "required": ["project"],
        },
    },
    {
        "name": "taskinity_oqllm_plan_ticket",
        "description": "Ask OQLLM (suggest mode) for a process execution plan for one Planfile ticket.",
        "inputSchema": {
            "type": "object",
            "properties": {"project": {"type": "string"}, "ticket_id": {"type": "string"}},
            "required": ["project", "ticket_id"],
        },
    },
    {
        "name": "taskinity_vault_doctor",
        "description": "Check Lockerless credential readiness (metadata only, no secret values).",
        "inputSchema": {
            "type": "object",
            "properties": {"providers": {"type": "array", "items": {"type": "string"}}},
        },
    },
    {
        "name": "taskinity_init_project",
        "description": "Initialize an operational (non-Git) or Git [domain]/[org]/[project] with .planfile/.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project": {"type": "string"},
                "kind": {"type": "string", "enum": ["operational", "git", "hybrid"], "default": "operational"},
                "provider": {"type": "string"},
            },
            "required": ["project"],
        },
    },
    {
        "name": "taskinity_create_ticket",
        "description": "Create a Planfile ticket inside a [domain]/[org]/[project].",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project": {"type": "string"},
                "title": {"type": "string"},
                "description": {"type": "string", "default": ""},
                "priority": {"type": "string", "default": "normal"},
                "executor_kind": {"type": "string", "default": "llm"},
            },
            "required": ["project", "title"],
        },
    },
    {
        "name": "taskinity_update_ticket",
        "description": "Update status, priority, or notes on a Planfile ticket.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project": {"type": "string"},
                "ticket_id": {"type": "string"},
                "status": {"type": "string"},
                "priority": {"type": "string"},
                "note": {"type": "string"},
            },
            "required": ["project", "ticket_id"],
        },
    },
    {
        "name": "taskinity_sync_tickets",
        "description": "Synchronize an external ticketing platform into Planfile (defaults dry_run=true).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project": {"type": "string"},
                "provider": {"type": "string"},
                "direction": {"type": "string", "default": "from"},
                "project_ref": {"type": "string", "default": ""},
                "dry_run": {"type": "boolean", "default": True},
            },
            "required": ["project", "provider"],
        },
    },
    {
        "name": "taskinity_orchestrate_queue",
        "description": "Plan runnable Planfile tickets through OQLLM (defaults dry_run=true).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project": {"type": "string"},
                "limit": {"type": "integer", "default": 5},
                "dry_run": {"type": "boolean", "default": True},
            },
            "required": ["project"],
        },
    },
]


class TaskinityMCPServer:
    """JSON-RPC 2.0 MCP server with workspace_root confinement and TASKINITY_MCP_ALLOW_MUTATION guard."""

    def __init__(
        self,
        workspace_root: str | Path | None = None,
        *,
        oqllm_client: OQLLMClient | None = None,
        lockerless_client: Any | None = None,
    ) -> None:
        raw_root = workspace_root or os.environ.get("TASKINITY_WORKSPACE_ROOT") or "."
        self.workspace_root = Path(raw_root).expanduser().resolve()
        self.oqllm_client = oqllm_client or OQLLMClient()
        self.lockerless_client = lockerless_client

    @staticmethod
    def mutation_allowed() -> bool:
        return os.environ.get("TASKINITY_MCP_ALLOW_MUTATION", "").strip().lower() in _TRUE_VALUES

    def _resolve_project_dir(self, raw_project: str) -> tuple[str, Path]:
        coord = parse_coordinate(raw_project)
        target = workspace_path(self.workspace_root, coord)
        assert_within_root(self.workspace_root, target)
        return coord.canonical_path, target

    def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        args = dict(arguments or {})
        if name in _MUTATING_TOOLS and not self.mutation_allowed():
            raise PermissionError(f"MCP mutation '{name}' is disabled; set TASKINITY_MCP_ALLOW_MUTATION=1")

        if name == "taskinity_list_platforms":
            items = list_platforms(args.get("category"))
            return {"ok": True, "count": len(items), "platforms": items}

        if name == "taskinity_resolve_coordinate":
            coord = parse_coordinate(str(args.get("target") or ""))
            return {
                "ok": True,
                "canonical_path": coord.canonical_path,
                "local_path": str(workspace_path(self.workspace_root, coord)),
                "provider": coord.detected_provider,
                "default_kind": coord.default_project_kind,
            }

        if name == "taskinity_scan_workspaces":
            items = scan_workspace(self.workspace_root)
            return {"ok": True, "root": str(self.workspace_root), "count": len(items), "workspaces": items}

        if name == "taskinity_vault_doctor":
            client = self.lockerless_client or build_lockerless_client()
            provs = list(args.get("providers") or ["github", "gitlab", "onedev", "jira", "linear"])
            return {"ok": True, "providers": check_providers(client, provs)}

        if name == "taskinity_init_project":
            return init_project(
                self.workspace_root,
                str(args.get("project") or ""),
                kind=args.get("kind"),
                provider=args.get("provider"),
            )

        canonical, pdir = self._resolve_project_dir(str(args.get("project") or ""))
        if not pdir.is_dir():
            raise FileNotFoundError(f"Project not found: {canonical}")

        if name == "taskinity_list_tickets":
            items = list_tickets(pdir, sprint=str(args.get("sprint") or "current"), status=args.get("status"))
            return {"ok": True, "project": canonical, "count": len(items), "tickets": items}

        if name == "taskinity_get_ticket":
            ticket = get_ticket(pdir, str(args.get("ticket_id") or ""))
            if ticket is None:
                raise KeyError(f"Ticket not found: {args.get('ticket_id')}")
            return {"ok": True, "project": canonical, "ticket": ticket}

        if name == "taskinity_process_queue":
            return {
                "ok": True,
                "project": canonical,
                **process_queue(pdir, sprint=str(args.get("sprint") or "current")),
            }

        if name == "taskinity_oqllm_plan_ticket":
            return plan_ticket_process(pdir, str(args.get("ticket_id") or ""), self.oqllm_client)

        if name == "taskinity_create_ticket":
            ticket, created = create_ticket(
                pdir,
                title=str(args.get("title") or ""),
                description=str(args.get("description") or ""),
                priority=str(args.get("priority") or "normal"),
                executor_kind=str(args.get("executor_kind") or "llm"),
            )
            return {"ok": True, "project": canonical, "created": created, "ticket": ticket}

        if name == "taskinity_update_ticket":
            updated = update_ticket(
                pdir,
                str(args.get("ticket_id") or ""),
                status=args.get("status"),
                priority=args.get("priority"),
                note=args.get("note"),
            )
            if updated is None:
                raise KeyError(f"Ticket not found: {args.get('ticket_id')}")
            return {"ok": True, "project": canonical, "ticket": updated}

        if name == "taskinity_sync_tickets":
            return sync_project(
                pdir,
                provider=str(args.get("provider") or ""),
                direction=str(args.get("direction") or "from"),
                project_ref=str(args.get("project_ref") or ""),
                dry_run=bool(args.get("dry_run", True)),
            )

        if name == "taskinity_orchestrate_queue":
            return orchestrate_queue(
                pdir,
                self.oqllm_client,
                dry_run=bool(args.get("dry_run", True)),
                limit=int(args.get("limit", 5)),
            )

        raise KeyError(f"Unknown MCP tool: {name}")

    def handle_request(self, req: dict[str, Any]) -> dict[str, Any] | None:
        method = req.get("method")
        req_id = req.get("id")
        params = req.get("params") or {}

        if method == "notifications/initialized":
            return None

        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {"tools": {}, "resources": {}},
                    "serverInfo": {"name": "taskinity", "version": "0.3.0"},
                },
            }

        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}

        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}

        if method == "resources/list":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "resources": [
                        {"uri": "taskinity://platforms", "name": "Taskinity Platforms", "mimeType": "application/json"},
                        {
                            "uri": "taskinity://workspaces",
                            "name": "Taskinity Workspaces",
                            "mimeType": "application/json",
                        },
                    ]
                },
            }

        if method == "resources/read":
            uri = str(params.get("uri") or "")
            if uri == "taskinity://platforms":
                content = json.dumps(list_platforms(), ensure_ascii=False)
            elif uri == "taskinity://workspaces":
                content = json.dumps(scan_workspace(self.workspace_root), ensure_ascii=False)
            else:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32602, "message": f"Unknown resource: {uri}"},
                }
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"contents": [{"uri": uri, "mimeType": "application/json", "text": content}]},
            }

        if method == "tools/call":
            tool_name = str(params.get("name") or "")
            arguments = params.get("arguments") or {}
            try:
                result = self.call_tool(tool_name, arguments)
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}],
                        "isError": False,
                    },
                }
            except Exception as exc:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [
                            {"type": "text", "text": json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)}
                        ],
                        "isError": True,
                    },
                }

        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}


def serve_stdio(
    workspace_root: str | Path | None = None,
    *,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
) -> int:
    server = TaskinityMCPServer(workspace_root=workspace_root)
    in_stream = stdin or sys.stdin
    out_stream = stdout or sys.stdout
    for line in in_stream:
        raw = line.strip()
        if not raw:
            continue
        try:
            req = json.loads(raw)
        except ValueError as exc:
            out_stream.write(
                json.dumps({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": str(exc)}}) + "\n"
            )
            out_stream.flush()
            continue
        resp = server.handle_request(req)
        if resp is not None:
            out_stream.write(json.dumps(resp, ensure_ascii=False) + "\n")
            out_stream.flush()
    return 0
