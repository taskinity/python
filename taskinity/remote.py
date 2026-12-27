# SPDX-License-Identifier: Apache-2.0
"""HTTP client for the remote Taskinity API (https://api.taskinity.com)."""

from __future__ import annotations

import json
import os
import re
from typing import Any, Callable, Mapping
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import Request, build_opener

from .layout import parse_coordinate
from .personauth import _NoRedirect, load_token
from .planfile_bridge import _normalize_ticket

DEFAULT_API_URL = "https://api.taskinity.com"
MAX_RESPONSE = 16 * 1024 * 1024
_LOOPBACK = frozenset({"localhost", "127.0.0.1", "::1"})
_TICKET_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")

Transport = Callable[[str, str, "dict[str, str]", "bytes | None"], "tuple[int, bytes]"]


class RemoteAPIError(RuntimeError):
    """A request to the Taskinity API failed."""

    def __init__(self, message: str, *, status: int | None = None, error: str | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.error = error


class RemoteWriteUnsupported(RemoteAPIError):
    """The server reads tickets but has no route that creates or changes them."""


def _http_transport(method: str, url: str, headers: dict[str, str], body: bytes | None) -> tuple[int, bytes]:
    request = Request(url, data=body, method=method, headers=headers)
    try:
        # Redirects are refused so that the bearer token never reaches another host.
        with build_opener(_NoRedirect).open(request, timeout=30) as response:
            status, raw = response.status, response.read(MAX_RESPONSE + 1)
    except HTTPError as exc:
        status, raw = exc.code, exc.read(MAX_RESPONSE + 1)
    except (URLError, TimeoutError, ConnectionError) as exc:
        reason = getattr(exc, "reason", None) or exc
        raise RemoteAPIError(f"Cannot reach {urlsplit(url).netloc}: {reason}", error="unreachable") from None
    if len(raw) > MAX_RESPONSE:
        raise RemoteAPIError("The API response is larger than 16 MB", status=status, error="response_too_large")
    return status, raw


def normalize_api_url(url: str) -> str:
    """Return the versioned API root: /v1 for the public gateway, /api/v1 for ``taskinity rest``."""
    cleaned = url.strip().rstrip("/")
    parts = urlsplit(cleaned)
    loopback = parts.hostname in _LOOPBACK
    if not parts.hostname or (parts.scheme != "https" and not (parts.scheme == "http" and loopback)):
        raise ValueError("The Taskinity API URL must use https (http only for localhost)")
    if parts.username or parts.password or parts.query or parts.fragment:
        raise ValueError("The Taskinity API URL must not contain credentials, a query or a fragment")
    return cleaned if parts.path else cleaned + ("/api/v1" if loopback else "/v1")


def resolve_api_token(api_url: str, environ: Mapping[str, str] | None = None) -> str | None:
    """TASKINITY_API_TOKEN, or the saved PersonAuth login for taskinity.com and localhost only."""
    explicit = (os.environ if environ is None else environ).get("TASKINITY_API_TOKEN", "").strip()
    if explicit:
        return explicit
    host = urlsplit(api_url).hostname or ""
    if host in _LOOPBACK or host == "taskinity.com" or host.endswith(".taskinity.com"):
        return str((load_token() or {}).get("access_token") or "") or None
    return None


class TaskinityRemoteClient:
    """Read and change Planfile tickets of [domain]/[org]/[project] through the REST API."""

    def __init__(
        self,
        api_url: str | None = None,
        *,
        token: str | None = None,
        transport: Transport | None = None,
    ) -> None:
        self.api_url = normalize_api_url(api_url or os.environ.get("TASKINITY_API_URL") or DEFAULT_API_URL)
        self._token = token if token is not None else resolve_api_token(self.api_url)
        self._transport = transport or _http_transport

    def _request(self, method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        headers = {"Accept": "application/json", "User-Agent": "taskinity-python"}
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        raw_body = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            raw_body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        status, raw = self._transport(method, self.api_url + path, headers, raw_body)
        try:
            payload = json.loads(raw or b"{}")
        except ValueError:
            payload = None
        if not isinstance(payload, dict):
            raise RemoteAPIError(
                f"{method} {path}: the API did not return a JSON object (HTTP {status})", status=status
            )
        if 200 <= status < 300:
            return payload
        error = str(payload.get("error") or f"http_{status}")
        if method in {"POST", "PATCH"} and (status in {405, 501} or (status == 404 and error == "not_found")):
            raise RemoteWriteUnsupported(
                f"{self.api_url} does not support creating or changing tickets yet",
                status=status,
                error="write_unsupported",
            )
        hint = {
            401: "Log in with `taskinity auth login` or set TASKINITY_API_TOKEN.",
            403: "This account has no access to the project.",
        }.get(status, "")
        detail = str(payload.get("error_description") or error)
        raise RemoteAPIError(f"{detail} (HTTP {status}) {hint}".rstrip(), status=status, error=error)

    @staticmethod
    def _tickets_path(project: str, ticket_id: str | None = None) -> str:
        path = "/projects/" + quote(parse_coordinate(project).canonical_path) + "/tickets"
        if ticket_id is None:
            return path
        if not _TICKET_ID_RE.fullmatch(ticket_id):
            raise ValueError(f"Invalid ticket ID: {ticket_id!r}")
        return f"{path}/{ticket_id}"

    @staticmethod
    def _ticket(payload: dict[str, Any]) -> dict[str, Any]:
        ticket = payload.get("ticket")
        if not isinstance(ticket, dict) or not _TICKET_ID_RE.fullmatch(str(ticket.get("id") or "")):
            raise RemoteAPIError("The API returned a ticket without a valid ID", error="invalid_response")
        normalized = _normalize_ticket(ticket)
        for key in ("native_revision", "updated_at"):
            if key in ticket and ticket[key] is not None:
                normalized[key] = ticket[key]
        return normalized

    def health(self) -> dict[str, Any]:
        return self._request("GET", "/health")

    def workspaces(self) -> list[dict[str, Any]]:
        return list(self._request("GET", "/workspaces").get("workspaces") or [])

    def list_tickets(
        self, project: str, *, sprint: str = "current", status: str | None = None, label: str | None = None
    ) -> list[dict[str, Any]]:
        query = urlencode({k: v for k, v in {"sprint": sprint, "status": status, "label": label}.items() if v})
        payload = self._request("GET", self._tickets_path(project) + (f"?{query}" if query else ""))
        rows = payload.get("tickets")
        if not isinstance(rows, list):
            raise RemoteAPIError("The API response has no ticket list", error="invalid_response")
        items = [self._ticket({"ticket": row}) for row in rows]
        # The PHP gateway ignores filters, so they are applied here as well.
        return [
            t
            for t in items
            if (not status or t["status"] == status.lower())
            and (not label or label.lower() in {str(x).lower() for x in t["labels"]})
        ]

    def get_ticket(self, project: str, ticket_id: str) -> dict[str, Any] | None:
        try:
            return self._ticket(self._request("GET", self._tickets_path(project, ticket_id)))
        except RemoteAPIError as exc:
            if exc.status == 404 and exc.error == "ticket_not_found":
                return None
            raise

    def receipts(self, project: str, ticket_id: str) -> dict[str, Any]:
        """Current revision of a ticket and its recorded changes."""
        payload = self._request("GET", self._tickets_path(project, ticket_id) + "/receipts")
        if not isinstance(payload.get("receipts"), list):
            raise RemoteAPIError("The API response has no receipt list", error="invalid_response")
        result: dict[str, Any] = {
            "revision": payload.get("revision"),
            "receipts": payload["receipts"],
        }
        for key in ("native_revision", "updated_at"):
            if key in payload and payload[key] is not None:
                result[key] = payload[key]
        return result

    def evidence_page(
        self, project: str, ticket_id: str, *, cursor: str | None = None, limit: int | None = None
    ) -> dict[str, Any]:
        """Evidence recorded after ``cursor``, in journal order, and the cursor to continue from."""
        query = urlencode({k: v for k, v in {"cursor": cursor, "limit": limit}.items() if v is not None})
        payload = self._request(
            "GET", self._tickets_path(project, ticket_id) + "/evidence" + (f"?{query}" if query else "")
        )
        page = {key: payload.get(key) for key in ("receipts", "cursor", "has_more")}
        if (
            not isinstance(page["receipts"], list)
            or not isinstance(page["has_more"], bool)
            or not (isinstance(page["cursor"], str) and page["cursor"])
        ):
            raise RemoteAPIError("The API response is not an evidence page", error="invalid_response")
        return page

    def create_ticket(self, project: str, *, title: str, **fields: Any) -> tuple[dict[str, Any], bool]:
        body = {"title": title, **{k: v for k, v in fields.items() if v is not None}}
        payload = self._request("POST", self._tickets_path(project), body)
        return self._ticket(payload), bool(payload.get("created", True))

    def update_ticket(self, project: str, ticket_id: str, **fields: Any) -> dict[str, Any]:
        body = {k: v for k, v in fields.items() if v is not None}
        return self._ticket(self._request("PATCH", self._tickets_path(project, ticket_id), body))
