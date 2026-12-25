# SPDX-License-Identifier: Apache-2.0
"""Normalized external ticketing platform connectors (Git-linked + operational/non-Git)."""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

Transport = Callable[[str, str, dict[str, str], bytes | None], tuple[int, bytes]]
_MAX_RESPONSE = 2_097_152


class ConnectorError(RuntimeError):
    pass


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


@dataclass(frozen=True)
class ExternalTicket:
    provider: str
    external_id: str
    title: str
    description: str = ""
    status: str = "open"
    priority: str = "normal"
    labels: list[str] = field(default_factory=list)
    assignee: str | None = None
    url: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "external_id": self.external_id,
            "title": self.title,
            "description": self.description,
            "status": self.status,
            "priority": self.priority,
            "labels": list(self.labels),
            "assignee": self.assignee,
            "url": self.url,
        }


def _http_transport(method: str, url: str, headers: dict[str, str], body: bytes | None) -> tuple[int, bytes]:
    req = Request(url, data=body, method=method, headers=headers)
    try:
        with build_opener(_NoRedirect).open(req, timeout=30) as resp:
            return resp.status, resp.read(_MAX_RESPONSE + 1)[:_MAX_RESPONSE]
    except HTTPError as exc:
        return exc.code, exc.read(_MAX_RESPONSE)
    except URLError as exc:
        raise ConnectorError(f"Cannot reach {urlsplit(url).netloc}: {exc.reason}") from None


def _check_origin(origin: str) -> str:
    cleaned = origin.strip().rstrip("/")
    parts = urlsplit(cleaned)
    loopback = parts.hostname in {"localhost", "127.0.0.1", "::1"}
    if parts.scheme != "https" and not (parts.scheme == "http" and loopback):
        raise ConnectorError("Platform origin must use https (http only for localhost)")
    return cleaned


def _normalize_status(raw: str) -> str:
    val = (raw or "open").strip().lower()
    if val in {"done", "closed", "resolved", "completed", "merged", "solved"}:
        return "done"
    if val in {"in_progress", "in progress", "doing", "started", "active", "working"}:
        return "in_progress"
    if val in {"review", "in review", "qa"}:
        return "review"
    if val in {"blocked", "on hold", "pending_external"}:
        return "blocked"
    return "open"


def _normalize_priority(raw: Any) -> str:
    val = str(raw or "normal").strip().lower()
    if val in {"critical", "urgent", "highest", "p0", "1"}:
        return "critical"
    if val in {"high", "p1", "2"}:
        return "high"
    if val in {"low", "lowest", "p3", "4"}:
        return "low"
    return "normal"


def _request_json(
    method: str,
    url: str,
    headers: dict[str, str],
    payload: dict[str, Any] | None = None,
    transport: Transport | None = None,
) -> Any:
    fn = transport or _http_transport
    body = json.dumps(payload).encode("utf-8") if payload is not None else None
    if payload is not None:
        headers = {**headers, "Content-Type": "application/json"}
    status, raw = fn(method, url, headers, body)
    try:
        decoded = json.loads(raw or b"{}")
    except ValueError:
        raise ConnectorError(f"Non-JSON response from {urlsplit(url).netloc} (HTTP {status})") from None
    if status >= 400:
        msg = (
            decoded.get("message") or decoded.get("error") or f"HTTP {status}"
            if isinstance(decoded, dict)
            else f"HTTP {status}"
        )
        raise ConnectorError(f"Connector HTTP {status}: {msg}")
    return decoded


def list_remote_tickets(
    provider: str,
    origin: str,
    env: Mapping[str, str],
    *,
    project_ref: str = "",
    transport: Transport | None = None,
) -> list[ExternalTicket]:
    """Fetch and normalize tickets from Git-linked or operational ticketing platforms."""
    prov = provider.strip().lower()
    base = _check_origin(origin)
    headers: dict[str, str] = {"Accept": "application/json", "User-Agent": "taskinity-cli"}

    if prov == "github":
        token = env.get("GITHUB_TOKEN", "")
        headers["Accept"] = "application/vnd.github+json"
        if token:
            headers["Authorization"] = f"Bearer {token}"
        repo = project_ref.strip("/")
        data = _request_json("GET", f"{base}/repos/{repo}/issues?state=open&per_page=50", headers, transport=transport)
        items = data if isinstance(data, list) else []
        return [
            ExternalTicket(
                provider=prov,
                external_id=str(it.get("number") or it.get("id")),
                title=str(it.get("title") or ""),
                description=str(it.get("body") or ""),
                status=_normalize_status(str(it.get("state") or "open")),
                labels=[
                    str(lbl.get("name"))
                    for lbl in (it.get("labels") or [])
                    if isinstance(lbl, dict) and lbl.get("name")
                ],
                url=it.get("html_url"),
            )
            for it in items
            if isinstance(it, dict) and "pull_request" not in it
        ]

    if prov == "gitlab":
        token = env.get("GITLAB_TOKEN", "")
        if token:
            headers["PRIVATE-TOKEN"] = token
        proj = quote(project_ref.strip("/"), safe="")
        data = _request_json(
            "GET", f"{base}/api/v4/projects/{proj}/issues?state=opened&per_page=50", headers, transport=transport
        )
        items = data if isinstance(data, list) else []
        return [
            ExternalTicket(
                provider=prov,
                external_id=str(it.get("iid") or it.get("id")),
                title=str(it.get("title") or ""),
                description=str(it.get("description") or ""),
                status=_normalize_status(str(it.get("state") or "open")),
                labels=[str(lbl) for lbl in (it.get("labels") or [])],
                url=it.get("web_url"),
            )
            for it in items
            if isinstance(it, dict)
        ]

    if prov == "gitea":
        token = env.get("GITEA_TOKEN", "")
        if token:
            headers["Authorization"] = f"token {token}"
        repo = project_ref.strip("/")
        data = _request_json(
            "GET", f"{base}/api/v1/repos/{repo}/issues?state=open&limit=50", headers, transport=transport
        )
        items = data if isinstance(data, list) else []
        return [
            ExternalTicket(
                provider=prov,
                external_id=str(it.get("number") or it.get("id")),
                title=str(it.get("title") or ""),
                description=str(it.get("body") or ""),
                status=_normalize_status(str(it.get("state") or "open")),
                labels=[
                    str(lbl.get("name"))
                    for lbl in (it.get("labels") or [])
                    if isinstance(lbl, dict) and lbl.get("name")
                ],
                url=it.get("html_url"),
            )
            for it in items
            if isinstance(it, dict)
        ]

    if prov == "onedev":
        user = env.get("ONEDEV_USER", "")
        pwd = env.get("ONEDEV_PASSWORD", "")
        if user or pwd:
            creds = base64.b64encode(f"{user}:{pwd}".encode("utf-8")).decode("ascii")
            headers["Authorization"] = f"Basic {creds}"
        q = quote(f'"Project" is "{project_ref}"', safe="") if project_ref else ""
        data = _request_json("GET", f"{base}/~api/issues?query={q}&offset=0&count=50", headers, transport=transport)
        items = data if isinstance(data, list) else []
        return [
            ExternalTicket(
                provider=prov,
                external_id=str(it.get("number") or it.get("id")),
                title=str(it.get("title") or ""),
                description=str(it.get("description") or ""),
                status=_normalize_status(str(it.get("state") or "open")),
            )
            for it in items
            if isinstance(it, dict)
        ]

    if prov == "bitbucket":
        user = env.get("BITBUCKET_USERNAME", "")
        token = env.get("BITBUCKET_TOKEN", "")
        if user and token:
            creds = base64.b64encode(f"{user}:{token}".encode("utf-8")).decode("ascii")
            headers["Authorization"] = f"Basic {creds}"
        elif token:
            headers["Authorization"] = f"Bearer {token}"
        repo = project_ref.strip("/")
        data = _request_json("GET", f"{base}/2.0/repositories/{repo}/issues?pagelen=50", headers, transport=transport)
        items = data.get("values", []) if isinstance(data, dict) else []
        return [
            ExternalTicket(
                provider=prov,
                external_id=str(it.get("id")),
                title=str(it.get("title") or ""),
                description=str(((it.get("content") or {}).get("raw")) if isinstance(it.get("content"), dict) else ""),
                status=_normalize_status(str(it.get("state") or "open")),
                priority=_normalize_priority(it.get("priority")),
            )
            for it in items
            if isinstance(it, dict)
        ]

    if prov == "jira":
        email = env.get("JIRA_EMAIL", "")
        token = env.get("JIRA_TOKEN", "")
        if email and token:
            creds = base64.b64encode(f"{email}:{token}".encode("utf-8")).decode("ascii")
            headers["Authorization"] = f"Basic {creds}"
        elif token:
            headers["Authorization"] = f"Bearer {token}"
        jql = f"project = {project_ref}" if project_ref else "ORDER BY updated DESC"
        data = _request_json(
            "GET", f"{base}/rest/api/3/search/jql?jql={quote(jql, safe='')}&maxResults=50", headers, transport=transport
        )
        items = data.get("issues", []) if isinstance(data, dict) else []
        out: list[ExternalTicket] = []
        for it in items:
            if not isinstance(it, dict):
                continue
            fields = it.get("fields") or {}
            st = (fields.get("status") or {}).get("name", "open") if isinstance(fields.get("status"), dict) else "open"
            pr = (
                (fields.get("priority") or {}).get("name", "normal")
                if isinstance(fields.get("priority"), dict)
                else "normal"
            )
            out.append(
                ExternalTicket(
                    provider=prov,
                    external_id=str(it.get("key") or it.get("id")),
                    title=str(fields.get("summary") or it.get("key") or ""),
                    description=str(fields.get("description") or ""),
                    status=_normalize_status(str(st)),
                    priority=_normalize_priority(pr),
                    labels=[str(x) for x in (fields.get("labels") or [])],
                    url=f"{base}/browse/{it.get('key')}" if it.get("key") else None,
                )
            )
        return out

    if prov == "linear":
        token = env.get("LINEAR_API_KEY", "")
        if token:
            headers["Authorization"] = token
        query = """
        query($first: Int!) {
          issues(first: $first) {
            nodes { id identifier title description priorityLabel state { name } labels { nodes { name } } url }
          }
        }
        """.strip()
        data = _request_json(
            "POST",
            f"{base}/graphql",
            headers,
            payload={"query": query, "variables": {"first": 50}},
            transport=transport,
        )
        nodes = (((data.get("data") or {}).get("issues") or {}).get("nodes") or []) if isinstance(data, dict) else []
        return [
            ExternalTicket(
                provider=prov,
                external_id=str(n.get("identifier") or n.get("id")),
                title=str(n.get("title") or ""),
                description=str(n.get("description") or ""),
                status=_normalize_status(str(((n.get("state") or {}).get("name")) or "open")),
                priority=_normalize_priority(n.get("priorityLabel")),
                labels=[
                    str(lbl.get("name"))
                    for lbl in (((n.get("labels") or {}).get("nodes")) or [])
                    if isinstance(lbl, dict) and lbl.get("name")
                ],
                url=n.get("url"),
            )
            for n in nodes
            if isinstance(n, dict)
        ]

    if prov == "trello":
        key = env.get("TRELLO_API_KEY", "")
        token = env.get("TRELLO_TOKEN", "")
        board = quote(project_ref.strip("/"), safe="")
        data = _request_json(
            "GET", f"{base}/1/boards/{board}/cards?key={quote(key)}&token={quote(token)}", headers, transport=transport
        )
        items = data if isinstance(data, list) else []
        return [
            ExternalTicket(
                provider=prov,
                external_id=str(c.get("idShort") or c.get("id")),
                title=str(c.get("name") or ""),
                description=str(c.get("desc") or ""),
                status="done" if c.get("closed") else "open",
                labels=[
                    str(lbl.get("name")) for lbl in (c.get("labels") or []) if isinstance(lbl, dict) and lbl.get("name")
                ],
                url=c.get("shortUrl"),
            )
            for c in items
            if isinstance(c, dict)
        ]

    if prov == "zendesk":
        email = env.get("ZENDESK_EMAIL", "")
        token = env.get("ZENDESK_API_TOKEN", "")
        if email and token:
            creds = base64.b64encode(f"{email}/token:{token}".encode("utf-8")).decode("ascii")
            headers["Authorization"] = f"Basic {creds}"
        elif token:
            headers["Authorization"] = f"Bearer {token}"
        data = _request_json("GET", f"{base}/api/v2/tickets.json", headers, transport=transport)
        items = data.get("tickets", []) if isinstance(data, dict) else []
        return [
            ExternalTicket(
                provider=prov,
                external_id=str(it.get("id")),
                title=str(it.get("subject") or ""),
                description=str(it.get("description") or ""),
                status=_normalize_status(str(it.get("status") or "open")),
                priority=_normalize_priority(it.get("priority")),
                labels=[str(t) for t in (it.get("tags") or [])],
                url=it.get("url"),
            )
            for it in items
            if isinstance(it, dict)
        ]

    # Generic & remaining REST platforms (asana, clickup, youtrack, redmine, monday, notion, freshdesk, servicenow, generic)
    token = (
        env.get("TASKINITY_GENERIC_TOKEN")
        or env.get("ASANA_TOKEN")
        or env.get("CLICKUP_TOKEN")
        or env.get("YOUTRACK_TOKEN")
        or env.get("REDMINE_API_KEY")
        or env.get("MONDAY_API_TOKEN")
        or env.get("NOTION_TOKEN")
        or env.get("FRESHDESK_API_KEY")
        or env.get("SERVICENOW_PASSWORD")
        or ""
    )
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = _request_json("GET", f"{base}/tickets", headers, transport=transport)
    items = data.get("tickets", data) if isinstance(data, dict) else data
    if not isinstance(items, list):
        items = []
    return [
        ExternalTicket(
            provider=prov,
            external_id=str(it.get("id") or it.get("key")),
            title=str(it.get("title") or it.get("name") or it.get("subject") or ""),
            description=str(it.get("description") or ""),
            status=_normalize_status(str(it.get("status") or "open")),
            priority=_normalize_priority(it.get("priority")),
            labels=[str(x) for x in (it.get("labels") or [])],
            url=it.get("url"),
        )
        for it in items
        if isinstance(it, dict)
    ]


def create_remote_ticket(
    provider: str,
    origin: str,
    env: Mapping[str, str],
    *,
    project_ref: str = "",
    title: str,
    description: str = "",
    labels: list[str] | None = None,
    priority: str = "normal",
    transport: Transport | None = None,
) -> dict[str, Any]:
    """Create a ticket on an external platform and return normalized reference."""
    prov = provider.strip().lower()
    base = _check_origin(origin)
    headers: dict[str, str] = {"Accept": "application/json", "User-Agent": "taskinity-cli"}

    if prov == "github":
        token = env.get("GITHUB_TOKEN", "")
        headers["Accept"] = "application/vnd.github+json"
        if token:
            headers["Authorization"] = f"Bearer {token}"
        repo = project_ref.strip("/")
        res = _request_json(
            "POST",
            f"{base}/repos/{repo}/issues",
            headers,
            payload={"title": title, "body": description, "labels": labels or []},
            transport=transport,
        )
        return {"provider": prov, "external_id": str(res.get("number") or res.get("id")), "url": res.get("html_url")}

    if prov == "jira":
        email = env.get("JIRA_EMAIL", "")
        token = env.get("JIRA_TOKEN", "")
        if email and token:
            creds = base64.b64encode(f"{email}:{token}".encode("utf-8")).decode("ascii")
            headers["Authorization"] = f"Basic {creds}"
        res = _request_json(
            "POST",
            f"{base}/rest/api/3/issue",
            headers,
            payload={
                "fields": {
                    "project": {"key": project_ref},
                    "summary": title,
                    "description": description,
                    "labels": labels or [],
                }
            },
            transport=transport,
        )
        return {
            "provider": prov,
            "external_id": str(res.get("key") or res.get("id")),
            "url": f"{base}/browse/{res.get('key')}",
        }

    token = env.get("TASKINITY_GENERIC_TOKEN") or ""
    if token:
        headers["Authorization"] = f"Bearer {token}"
    res = _request_json(
        "POST",
        f"{base}/tickets",
        headers,
        payload={"title": title, "description": description, "labels": labels or [], "priority": priority},
        transport=transport,
    )
    return {"provider": prov, "external_id": str(res.get("id") or res.get("key") or ""), "url": res.get("url")}
