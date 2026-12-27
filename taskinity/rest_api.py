# SPDX-License-Identifier: Apache-2.0
"""Loopback REST API + OpenAPI 3.1 server for Taskinity ([domain]/[org]/[project], Planfile, OQLLM)."""

from __future__ import annotations

import json
import re
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, urlsplit

from . import __version__
from .access import (
    LOCAL_OPERATOR,
    OQLLM_PLAN,
    OQLLM_ROUTE,
    TICKETS_READ,
    TICKETS_SYNC,
    TICKETS_WRITE,
    WORKSPACE_INIT,
    Access,
    AccessPolicy,
    patch_operations,
    proposal_operations,
)
from .layout import (
    assert_within_root,
    init_project,
    parse_coordinate,
    scan_workspace,
    workspace_path,
)
from .oqllm_bridge import OQLLMClient, OQLLMError, plan_ticket_process
from .personauth import PersonAuthError, verify_bearer_token
from .planfile_bridge import (
    EvidencePageError,
    PlanfileUnavailableError,
    RevisionConflictError,
    TicketLockedError,
    create_ticket,
    get_ticket,
    list_tickets,
    process_queue,
    sync_project,
    ticket_evidence_page,
    ticket_receipts,
    update_ticket,
)
from .platforms import list_platforms

MAX_BODY = 1_048_576
_PROJECT_SUBPATH_RE = re.compile(
    r"^/api/v1/projects/(.+?)/(tickets(?:/([^/]+)(/receipts|/evidence)?)?|sync|processes|oqllm/plan)$"
)


def build_openapi_spec() -> dict[str, Any]:
    return {
        "openapi": "3.1.0",
        "info": {
            "title": "Taskinity Platform REST API",
            "version": __version__,
            "description": "Universal ticketing, [domain]/[org]/[project] workspaces, Planfile (Non-Git & Git) and OQLLM orchestration.",
        },
        "paths": {
            "/api/v1/health": {"get": {"summary": "Service health check"}},
            "/openapi.json": {"get": {"summary": "OpenAPI 3.1 specification"}},
            "/api/v1/platforms": {"get": {"summary": "List 18 supported Git & operational ticketing platforms"}},
            "/api/v1/workspaces": {"get": {"summary": "Scan [domain]/[org]/[project] workspaces"}},
            "/api/v1/workspaces/resolve": {
                "post": {"summary": "Resolve URL or canonical path into [domain]/[org]/[project]"}
            },
            "/api/v1/workspaces/init": {
                "post": {"summary": "Initialize operational (non-Git) or Git project with .planfile/"}
            },
            "/api/v1/projects/{domain}/{org}/{project}/tickets": {
                "get": {"summary": "List Planfile tickets for project"},
                "post": {"summary": "Create Planfile ticket in project"},
            },
            "/api/v1/projects/{domain}/{org}/{project}/tickets/{ticket_id}": {
                "get": {"summary": "Get single Planfile ticket"},
                "patch": {"summary": "Update Planfile ticket"},
            },
            "/api/v1/projects/{domain}/{org}/{project}/tickets/{ticket_id}/receipts": {
                "get": {"summary": "Who changed a ticket, when and which fields"}
            },
            "/api/v1/projects/{domain}/{org}/{project}/tickets/{ticket_id}/evidence": {
                "get": {
                    "summary": "Recorded evidence of a ticket in journal order, resumable with a cursor",
                    "parameters": [
                        {"name": "cursor", "in": "query", "schema": {"type": "string", "maxLength": 512}},
                        {
                            "name": "limit",
                            "in": "query",
                            "schema": {"type": "integer", "minimum": 1, "maximum": 200, "default": 100},
                        },
                    ],
                }
            },
            "/api/v1/projects/{domain}/{org}/{project}/sync": {
                "post": {"summary": "Sync external ticketing platform with Planfile (defaults dry_run=true)"}
            },
            "/api/v1/projects/{domain}/{org}/{project}/processes": {
                "get": {"summary": "List runnable Planfile queue & waves for OQLLM"}
            },
            "/api/v1/projects/{domain}/{org}/{project}/oqllm/plan": {
                "post": {"summary": "Generate OQLLM process proposal for a ticket"}
            },
            "/api/v1/oqllm/route": {
                "post": {"summary": "Route natural language or URI process through OQLLM (suggest mode)"}
            },
        },
    }


class _Handler(BaseHTTPRequestHandler):
    timeout = 15

    def do_GET(self) -> None:
        self._serve()

    def do_POST(self) -> None:
        self._serve()

    def do_PATCH(self) -> None:
        self._serve()

    def log_message(self, format: str, *args: Any) -> None:
        pass

    def _read_json_body(self) -> dict[str, Any]:
        lengths = self.headers.get_all("Content-Length", [])
        if not lengths:
            return {}
        if (
            len(lengths) != 1
            or not lengths[0].isascii()
            or not lengths[0].isdigit()
            or "Transfer-Encoding" in self.headers
        ):
            raise ValueError("Expected one Content-Length header")
        size = int(lengths[0])
        if size > MAX_BODY:
            raise OverflowError("Request body exceeds 1 MiB limit")
        raw = self.rfile.read(size)
        if len(raw) != size:
            raise ValueError("Incomplete request body")
        if not raw.strip():
            return {}
        decoded = json.loads(raw.decode("utf-8"))
        if not isinstance(decoded, dict):
            raise ValueError("JSON body must be an object")
        return decoded

    def _reply(self, status: int, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        try:
            self.wfile.write(raw)
        except (ConnectionError, TimeoutError):
            pass

    def _check_auth(self) -> Access:
        if not self.server.require_auth:
            return LOCAL_OPERATOR
        auth_headers = self.headers.get_all("Authorization", [])
        if len(auth_headers) != 1:
            raise PersonAuthError("Missing Authorization header", status=401, error="unauthorized")
        scheme, _, token = auth_headers[0].partition(" ")
        if scheme.lower() != "bearer" or not token.strip():
            raise PersonAuthError("Expected Bearer token", status=401, error="unauthorized")
        return self.server.access_policy.authorize(self.server.token_verifier(token.strip()))

    def _resolve_project_dir(self, raw_coord: str) -> tuple[str, Path]:
        coord = parse_coordinate(raw_coord)
        target = workspace_path(self.server.workspace_root, coord)
        assert_within_root(self.server.workspace_root, target)
        return coord.canonical_path, target

    @staticmethod
    def _readable(access: Access, item: dict[str, Any]) -> bool:
        # Other layouts take their coordinate from a file inside the project, which cannot prove a scope.
        try:
            return item.get("layout") == "domain-org-project" and access.allows(
                TICKETS_READ, access.scope_of(str(item["canonical_path"]))
            )
        except PersonAuthError:
            return False

    def _needed_operations(self, action: str, body: dict[str, Any]) -> set[str]:
        if self.command == "GET":
            return {TICKETS_READ}
        if self.command == "PATCH":
            return patch_operations(body)
        if action == "tickets":
            return proposal_operations(body)
        return {TICKETS_SYNC if action == "sync" else OQLLM_PLAN}

    def _serve(self) -> None:
        expected_host = f"127.0.0.1:{self.server.server_port}"
        host_headers = self.headers.get_all("Host")
        if (
            host_headers
            and host_headers != [expected_host]
            and host_headers != [f"localhost:{self.server.server_port}"]
        ):
            self._reply(403, {"error": "only loopback Host headers are accepted"})
            return
        if "Origin" in self.headers:
            self._reply(403, {"error": "browser cross-origin requests are not accepted"})
            return

        parsed = urlsplit(self.path)
        path = parsed.path
        query = {k: v[0] for k, v in parse_qs(parsed.query).items() if v}

        try:
            if self.command == "GET" and path == "/api/v1/health":
                self._reply(
                    200,
                    {
                        "ok": True,
                        "service": "taskinity-rest",
                        "workspace_root": str(self.server.workspace_root),
                        "require_auth": self.server.require_auth,
                        "oqllm_endpoint": self.server.oqllm_client.endpoint,
                    },
                )
                return

            if self.command == "GET" and path == "/openapi.json":
                self._reply(200, build_openapi_spec())
                return

            access = self._check_auth()

            if self.command == "GET" and path == "/api/v1/platforms":
                items = list_platforms(query.get("category"))
                self._reply(200, {"ok": True, "count": len(items), "platforms": items})
                return

            if self.command == "GET" and path == "/api/v1/workspaces":
                items = [
                    item
                    for item in scan_workspace(self.server.workspace_root)
                    if access.unrestricted or self._readable(access, item)
                ]
                self._reply(200, {"ok": True, "count": len(items), "workspaces": items})
                return

            if self.command == "POST" and path == "/api/v1/workspaces/resolve":
                body = self._read_json_body()
                coord = parse_coordinate(str(body.get("target") or ""))
                access.require(TICKETS_READ, access.scope_of(coord.canonical_path))
                self._reply(
                    200,
                    {
                        "ok": True,
                        "domain": coord.domain,
                        "org": coord.org,
                        "project": coord.project,
                        "canonical_path": coord.canonical_path,
                        "local_path": str(workspace_path(self.server.workspace_root, coord)),
                        "provider": coord.detected_provider,
                        "default_kind": coord.default_project_kind,
                    },
                )
                return

            if self.command == "POST" and path == "/api/v1/workspaces/init":
                body = self._read_json_body()
                target = str(body.get("coordinate") or body.get("target") or "")
                access.require(WORKSPACE_INIT, access.scope_of(target))
                res = init_project(
                    self.server.workspace_root,
                    target,
                    kind=body.get("kind"),
                    provider=body.get("provider"),
                    remote_ref=body.get("remote_ref"),
                    oqllm_route=body.get("oqllm_route"),
                    description=str(body.get("description") or ""),
                )
                self._reply(201, res)
                return

            if self.command == "POST" and path == "/api/v1/oqllm/route":
                access.require(OQLLM_ROUTE)
                body = self._read_json_body()
                mode = str(body.get("autonomy_mode") or "suggest")
                result = self.server.oqllm_client.route(
                    str(body.get("query") or ""),
                    channel=str(body.get("format") or "nl"),
                    autonomy_mode=mode,
                )
                self._reply(200, {"ok": True, "result": result})
                return

            m = _PROJECT_SUBPATH_RE.fullmatch(path)
            if m:
                coord_str, action, ticket_id = m.group(1), m.group(2), m.group(3)
                canonical, pdir = self._resolve_project_dir(coord_str)
                scope = access.scope_of(canonical)
                body = self._read_json_body() if self.command in {"POST", "PATCH"} else {}
                for operation in self._needed_operations(action, body):
                    access.require(operation, scope)
                if not pdir.is_dir():
                    self._reply(404, {"error": "project_not_found", "project": canonical})
                    return

                if action == "tickets" and self.command == "GET":
                    items = list_tickets(
                        pdir,
                        sprint=query.get("sprint", "current"),
                        status=query.get("status"),
                        label=query.get("label"),
                    )
                    self._reply(200, {"ok": True, "project": canonical, "count": len(items), "tickets": items})
                    return

                if action == "tickets" and self.command == "POST":
                    title = str(body.get("title") or "").strip()
                    if not title:
                        self._reply(400, {"error": "missing_title"})
                        return
                    # A caller who may only propose must not queue work for a model.
                    default_executor = "llm" if access.allows(TICKETS_WRITE, scope) else "human"
                    ticket, created = create_ticket(
                        pdir,
                        title=title,
                        description=str(body.get("description") or ""),
                        priority=str(body.get("priority") or "normal"),
                        sprint=str(body.get("sprint") or "current"),
                        labels=list(body.get("labels") or []),
                        executor_kind=str(body.get("executor_kind") or default_executor),
                        uri_processes=list(body.get("uri_processes") or []),
                        dedupe_key=body.get("dedupe_key"),
                    )
                    self._reply(201 if created else 200, {"ok": True, "created": created, "ticket": ticket})
                    return

                if m.group(4):
                    if self.command != "GET":
                        self._reply(404, {"error": "not_found"})
                        return
                    if m.group(4) == "/evidence":
                        # A blank cursor is an error, not a request to start again.
                        page = parse_qs(parsed.query, keep_blank_values=True)
                        limit = page.get("limit", ["100"])[0]
                        if not re.fullmatch(r"[0-9]{1,3}", limit):
                            raise ValueError("limit must be a number from 1 to 200")
                        receipts = ticket_evidence_page(
                            pdir, ticket_id, cursor=page.get("cursor", [None])[0], limit=int(limit)
                        )
                    else:
                        receipts = ticket_receipts(pdir, ticket_id)
                    if receipts is None:
                        self._reply(404, {"error": "ticket_not_found", "ticket_id": ticket_id})
                        return
                    self._reply(200, {"ok": True, "project": canonical, "ticket_id": ticket_id, **receipts})
                    return

                if ticket_id and self.command == "GET":
                    ticket = get_ticket(pdir, ticket_id)
                    if ticket is None:
                        self._reply(404, {"error": "ticket_not_found", "ticket_id": ticket_id})
                        return
                    self._reply(200, {"ok": True, "project": canonical, "ticket": ticket})
                    return

                if ticket_id and self.command == "PATCH":
                    if "request_id" in body:
                        # Ignoring it would let a repeated request add the same note twice.
                        raise ValueError(
                            "This server cannot recognise a repeated request_id; send expected_revision instead"
                        )
                    fields = ("status", "priority", "title", "execution_state")
                    if not body.get("note") and all(body.get(key) is None for key in fields):
                        raise ValueError("There is nothing to change.")
                    updated = update_ticket(
                        pdir,
                        ticket_id,
                        status=body.get("status"),
                        priority=body.get("priority"),
                        title=body.get("title"),
                        note=body.get("note"),
                        execution_state=body.get("execution_state"),
                        actor=access.actor,
                        expected_revision=body.get("expected_revision"),
                        # Changing the status needs tickets.write; without it, running and closed work stays as it is.
                        only_waiting=body.get("priority") is not None and not access.allows(TICKETS_WRITE, scope),
                    )
                    if updated is None:
                        self._reply(404, {"error": "ticket_not_found", "ticket_id": ticket_id})
                        return
                    self._reply(200, {"ok": True, "project": canonical, "ticket": updated})
                    return

                if action == "sync" and self.command == "POST":
                    dry_run = bool(body.get("dry_run", True))
                    res = sync_project(
                        pdir,
                        provider=str(body.get("provider") or ""),
                        direction=str(body.get("direction") or "from"),
                        project_ref=str(body.get("project_ref") or ""),
                        origin=body.get("origin"),
                        dry_run=dry_run,
                    )
                    self._reply(200, res)
                    return

                if action == "processes" and self.command == "GET":
                    qstate = process_queue(pdir, sprint=query.get("sprint", "current"), queue=query.get("queue"))
                    self._reply(200, {"ok": True, "project": canonical, **qstate})
                    return

                if action == "oqllm/plan" and self.command == "POST":
                    tid = str(body.get("ticket_id") or "").strip()
                    if not tid:
                        self._reply(400, {"error": "missing_ticket_id"})
                        return
                    plan = plan_ticket_process(pdir, tid, self.server.oqllm_client)
                    self._reply(200, plan)
                    return

            self._reply(404, {"error": "not_found"})
        except PersonAuthError as exc:
            self._reply(exc.status or 401, {"error": exc.error or "unauthorized", "error_description": str(exc)})
        except OQLLMError as exc:
            self._reply(exc.status, {"error": "oqllm_error", "error_description": str(exc)})
        except EvidencePageError as exc:
            self._reply(exc.status, {"error": exc.error, "error_description": str(exc)})
        except RevisionConflictError as exc:
            self._reply(409, {"error": "revision_conflict", "error_description": str(exc)})
        except TicketLockedError as exc:
            self._reply(409, {"error": "ticket_locked", "error_description": str(exc)})
        except PlanfileUnavailableError as exc:
            self._reply(503, {"error": "planfile_unavailable", "error_description": str(exc)})
        except KeyError as exc:
            self._reply(404, {"error": "not_found", "error_description": str(exc)})
        except OverflowError as exc:
            self._reply(413, {"error": "payload_too_large", "error_description": str(exc)})
        except (ValueError, TypeError) as exc:
            self._reply(400, {"error": "bad_request", "error_description": str(exc)})


class TaskinityRestServer(ThreadingHTTPServer):
    def __init__(
        self,
        workspace_root: str | Path = ".",
        *,
        port: int = 8765,
        oqllm_client: OQLLMClient | None = None,
        require_auth: bool = False,
        token_verifier: Callable[[str], dict[str, Any]] | None = None,
        access_policy: AccessPolicy | None = None,
    ) -> None:
        if not 0 <= port <= 65535:
            raise ValueError("REST port must be between 0 and 65535")
        self.workspace_root = Path(workspace_root).expanduser().resolve()
        self.workspace_root.mkdir(parents=True, exist_ok=True)
        self.oqllm_client = oqllm_client or OQLLMClient()
        self.require_auth = require_auth
        self.token_verifier = token_verifier or verify_bearer_token
        self.access_policy = access_policy or AccessPolicy()
        super().__init__(("127.0.0.1", port), _Handler)


def serve_rest(
    workspace_root: str | Path = ".",
    *,
    port: int = 8765,
    oqllm_endpoint: str | None = None,
    require_auth: bool = False,
    grants: str | Path | None = None,
) -> None:
    client = OQLLMClient(endpoint=oqllm_endpoint)
    with TaskinityRestServer(
        workspace_root,
        port=port,
        oqllm_client=client,
        require_auth=require_auth,
        access_policy=AccessPolicy(grants),
    ) as server:
        sys.stderr.write(f"Taskinity REST API listening on http://127.0.0.1:{server.server_port}\n")
        sys.stderr.flush()
        server.serve_forever()
