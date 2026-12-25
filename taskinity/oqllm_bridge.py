# SPDX-License-Identifier: Apache-2.0
"""OQLLM gateway client and Planfile ticket process orchestration bridge."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .planfile_bridge import get_ticket, process_queue, update_ticket

DEFAULT_OQLLM_ENDPOINT = "http://127.0.0.1:11437"
_MAX_RESPONSE = 1_048_576

Transport = Callable[[str, str, dict[str, str], bytes | None], tuple[int, bytes]]


class OQLLMError(RuntimeError):
    def __init__(self, message: str, *, status: int = 502) -> None:
        super().__init__(message)
        self.status = status


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def _http_transport(method: str, url: str, headers: dict[str, str], body: bytes | None) -> tuple[int, bytes]:
    req = Request(url, data=body, method=method, headers=headers)
    try:
        with build_opener(_NoRedirect).open(req, timeout=30) as resp:
            return resp.status, resp.read(_MAX_RESPONSE + 1)[:_MAX_RESPONSE]
    except HTTPError as exc:
        return exc.code, exc.read(_MAX_RESPONSE)
    except URLError as exc:
        raise OQLLMError(f"Cannot reach OQLLM at {urlsplit(url).netloc}: {exc.reason}", status=503) from None


def _check_endpoint(endpoint: str) -> str:
    cleaned = endpoint.strip().rstrip("/")
    parts = urlsplit(cleaned)
    loopback = parts.hostname in {"localhost", "127.0.0.1", "::1"}
    if parts.scheme != "https" and not (parts.scheme == "http" and loopback):
        raise ValueError("OQLLM endpoint must use https (http only for loopback)")
    if not parts.netloc:
        raise ValueError("OQLLM endpoint must include host")
    return cleaned


class OQLLMClient:
    """Client for OQLLM gateway (/health, /v1/models, /v1/poa/route, /v1/oql/generate)."""

    def __init__(
        self,
        endpoint: str | None = None,
        api_key: str | None = None,
        *,
        timeout: float = 15.0,
        transport: Transport | None = None,
        trace_id: str | None = None,
    ) -> None:
        raw_ep = endpoint or os.environ.get("OQLLM_ENDPOINT") or DEFAULT_OQLLM_ENDPOINT
        self.endpoint = _check_endpoint(raw_ep)
        self.api_key = (api_key or os.environ.get("OQLLM_API_KEY") or "").strip()
        self.timeout = float(timeout)
        self.transport = transport or _http_transport
        self.trace_id = (trace_id or os.environ.get("TASKINITY_URIBUS_TRACE_ID") or "").strip() or None

    def _call(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        *,
        trace_id: str | None = None,
    ) -> dict[str, Any]:
        headers = {"Accept": "application/json", "User-Agent": "taskinity-oqllm"}
        effective_trace = (trace_id or self.trace_id or "").strip()
        if effective_trace:
            headers["X-UriBus-Trace-Id"] = effective_trace
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        body = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(payload).encode("utf-8")
        status, raw = self.transport(method, self.endpoint + path, headers, body)
        try:
            decoded = json.loads(raw or b"{}")
        except ValueError:
            raise OQLLMError(f"{method} {path}: non-JSON response (HTTP {status})", status=status) from None
        if status >= 400:
            msg = (
                decoded.get("error") or decoded.get("message") or f"HTTP {status}"
                if isinstance(decoded, dict)
                else f"HTTP {status}"
            )
            raise OQLLMError(str(msg), status=status)
        if not isinstance(decoded, dict):
            raise OQLLMError(f"{method} {path}: unexpected JSON payload", status=502)
        return decoded

    def health(self) -> dict[str, Any]:
        return self._call("GET", "/health")

    def models(self) -> dict[str, Any]:
        return self._call("GET", "/v1/models")

    def route(
        self,
        query: str,
        *,
        channel: str = "nl",
        autonomy_mode: str = "suggest",
        trace_id: str | None = None,
    ) -> dict[str, Any]:
        if autonomy_mode != "suggest":
            raise ValueError("Only suggest autonomy_mode is supported by OQLLM route proposals")
        return self._call(
            "POST",
            "/v1/poa/route",
            {"query": query, "format": channel, "autonomy_mode": autonomy_mode},
            trace_id=trace_id,
        )

    def generate_oql(self, intent: str, *, devices: list[str] | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {"intent": intent}
        if devices:
            payload["devices"] = devices
        return self._call("POST", "/v1/oql/generate", payload)


def _load_project_meta(project_dir: Path) -> dict[str, Any]:
    meta_file = project_dir / "taskinity.project.json"
    if meta_file.is_file():
        try:
            data = json.loads(meta_file.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except (OSError, ValueError):
            pass
    return {"coordinate": project_dir.name, "kind": "git" if (project_dir / ".git").exists() else "operational"}


def build_ticket_prompt(ticket: dict[str, Any], project_meta: dict[str, Any]) -> str:
    coord = project_meta.get("coordinate") or "unknown/org/project"
    kind = project_meta.get("kind") or "operational"
    labels = ", ".join(ticket.get("labels") or [])
    desc = (ticket.get("description") or "").strip()
    return (
        f"Project [{coord}] (kind={kind}) | Ticket {ticket.get('id')}: {ticket.get('title')}. "
        f"Priority={ticket.get('priority', 'normal')}. "
        + (f"Labels=[{labels}]. " if labels else "")
        + (f"Details: {desc[:300]}" if desc else "")
    ).strip()


def plan_ticket_process(
    project_dir: str | Path,
    ticket_id: str,
    client: OQLLMClient,
) -> dict[str, Any]:
    pdir = Path(project_dir)
    ticket = get_ticket(pdir, ticket_id)
    if ticket is None:
        raise KeyError(f"Ticket not found: {ticket_id}")
    meta = _load_project_meta(pdir)
    prompt = build_ticket_prompt(ticket, meta)
    proposal = client.route(prompt, channel="nl", autonomy_mode="suggest")
    return {
        "ok": True,
        "executed": False,
        "ticket_id": ticket["id"],
        "project": meta.get("coordinate", pdir.name),
        "project_kind": meta.get("kind", "operational"),
        "prompt": prompt,
        "existing_uri_processes": ticket.get("uri_processes", []),
        "proposal": proposal,
    }


def orchestrate_queue(
    project_dir: str | Path,
    client: OQLLMClient,
    *,
    dry_run: bool = True,
    limit: int = 5,
    actor: str = "taskinity-oqllm",
) -> dict[str, Any]:
    pdir = Path(project_dir)
    meta = _load_project_meta(pdir)
    queue_state = process_queue(pdir)
    candidates = queue_state.get("runnable_tickets", [])[: max(1, int(limit))]
    plans: list[dict[str, Any]] = []

    for ticket in candidates:
        plan = plan_ticket_process(pdir, ticket["id"], client)
        recorded = False
        if not dry_run:
            suggested = (
                plan["proposal"].get("uri")
                or plan["proposal"].get("procedure")
                or json.dumps(plan["proposal"], ensure_ascii=False)
            )
            update_ticket(
                pdir,
                ticket["id"],
                note=f"OQLLM process proposal ({actor}): {suggested}",
                execution_state="ready",
                actor=actor,
            )
            recorded = True
        plans.append({**plan, "recorded": recorded})

    return {
        "ok": True,
        "project": meta.get("coordinate", pdir.name),
        "dry_run": dry_run,
        "selected": queue_state.get("selected"),
        "planned_count": len(plans),
        "plans": plans,
    }
