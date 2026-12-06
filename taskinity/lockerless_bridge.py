# SPDX-License-Identifier: Apache-2.0
"""Bridge to lockerless.Client for secret metadata checks and short-lived Planfile credential leases."""

from __future__ import annotations

import json
import os
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .personauth import load_token
from .platforms import resolve_platform_specs

DEFAULT_LOCKERLESS_URL = "https://lockerless.com"


def _import_lockerless() -> tuple[Any, type[Exception]]:
    try:
        from lockerless.client import Client, LockerlessError  # type: ignore

        return Client, LockerlessError
    except ImportError:
        pass

    candidates = [
        Path.home() / "github" / "lockerless" / "lockerless-py" / "src",
    ]
    for path in candidates:
        if (path / "lockerless" / "client.py").is_file():
            sys.path.insert(0, str(path))
            try:
                from lockerless.client import Client, LockerlessError  # type: ignore

                return Client, LockerlessError
            except ImportError:
                sys.path.pop(0)

    class _FallbackError(RuntimeError):
        def __init__(self, message: str, *, status: int | None = None, error: str | None = None) -> None:
            super().__init__(message)
            self.status = status
            self.error = error

    class _NoRedirect(HTTPRedirectHandler):
        def redirect_request(self, *args: Any, **kwargs: Any) -> None:
            return None

    def _http_transport(method: str, url: str, headers: dict[str, str], body: bytes | None) -> tuple[int, bytes]:
        req = Request(url, data=body, method=method, headers=headers)
        try:
            with build_opener(_NoRedirect).open(req, timeout=30) as resp:
                return resp.status, resp.read(1_048_577)[:1_048_576]
        except HTTPError as exc:
            return exc.code, exc.read(1_048_576)
        except URLError as exc:
            raise _FallbackError(f"cannot reach {urlsplit(url).netloc}: {exc.reason}") from None

    class _FallbackClient:
        """Minimal contract-compatible fallback when lockerless-py is not installed."""

        def __init__(
            self,
            base_url: str | None = None,
            token: str | None = None,
            *,
            transport: Callable[[str, str, dict[str, str], bytes | None], tuple[int, bytes]] | None = None,
        ) -> None:
            raw_url = (
                base_url
                or os.environ.get("LOCKERLESS_BASE_URL")
                or os.environ.get("LOCKERLESS_URL")
                or DEFAULT_LOCKERLESS_URL
            ).rstrip("/")
            parts = urlsplit(raw_url)
            loopback = parts.hostname in {"localhost", "127.0.0.1", "::1"}
            if parts.scheme != "https" and not (parts.scheme == "http" and loopback):
                raise _FallbackError("lockerless base URL must be https (http only for localhost)")
            self.base_url = raw_url
            self.token = token or os.environ.get("LOCKERLESS_TOKEN") or None
            self.transport = transport or _http_transport

        def request(self, method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
            headers = {"Accept": "application/json", "User-Agent": "taskinity-cli"}
            if self.token:
                headers["Authorization"] = f"Bearer {self.token}"
            data = None
            if body is not None and method != "GET":
                headers["Content-Type"] = "application/json"
                data = json.dumps(body).encode("utf-8")
            status, raw = self.transport(method, self.base_url + path, headers, data)
            try:
                payload = json.loads(raw or b"{}")
            except ValueError:
                raise _FallbackError(f"{method} {path}: non-JSON answer (HTTP {status})", status=status) from None
            if status >= 400 or payload.get("ok") is False:
                raise _FallbackError(
                    str(payload.get("message") or payload.get("error") or f"HTTP {status}"),
                    status=status,
                    error=payload.get("error"),
                )
            return payload

        def call(self, op_id: str, **args: Any) -> dict[str, Any]:
            rest = {k: v for k, v in args.items() if v is not None}
            if op_id == "secret.list":
                q = "?" + urlencode(rest) if rest else ""
                return self.request("GET", "/api/v1/secrets" + q)
            if op_id == "lease.issue":
                name = quote(str(rest.pop("name")), safe="")
                return self.request("POST", f"/api/v1/secrets/{name}/lease", rest)
            raise _FallbackError(f"unsupported operation {op_id}", error="unknown_operation")

    return _FallbackClient, _FallbackError


LockerlessClient, LockerlessError = _import_lockerless()


def resolve_lockerless_token(explicit_token: str | None = None, auth_path: Path | None = None) -> str | None:
    """Order: explicit token -> LOCKERLESS_TOKEN env -> saved PersonAuth CLI token."""
    if explicit_token and explicit_token.strip():
        return explicit_token.strip()
    env_tok = os.environ.get("LOCKERLESS_TOKEN", "").strip()
    if env_tok:
        return env_tok
    stored = load_token(auth_path)
    if stored and stored.get("access_token"):
        return str(stored["access_token"]).strip()
    return None


def build_lockerless_client(
    base_url: str | None = None,
    token: str | None = None,
    *,
    transport: Any | None = None,
    auth_path: Path | None = None,
) -> Any:
    resolved_token = resolve_lockerless_token(token, auth_path=auth_path)
    return LockerlessClient(base_url=base_url, token=resolved_token, transport=transport)


def check_providers(
    client: Any,
    provider_names: list[str] | tuple[str, ...],
    overrides: Mapping[str, Mapping[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Inspect secret metadata in Lockerless without revealing any secret values."""
    resp = client.call("secret.list")
    entries = resp.get("secrets") or resp.get("entries") or []
    by_name = {str(e.get("name", "")).lower(): e for e in entries if isinstance(e, dict)}

    report: list[dict[str, Any]] = []
    for spec, entry_name, origin in resolve_platform_specs(provider_names, overrides):
        entry = by_name.get(entry_name.lower())
        available_fields = set(str(f) for f in (entry.get("fields") or [])) if entry else set()
        available_origins = [str(o) for o in (entry.get("origins") or [])] if entry else []
        missing_required = [b.field for b in spec.fields if b.required and b.field not in available_fields]
        origin_ok = origin.lower() in {o.lower() for o in available_origins} if entry else False
        report.append(
            {
                "provider": spec.id,
                "name": spec.name,
                "category": spec.category,
                "entry": entry_name,
                "origin": origin,
                "present": entry is not None,
                "origin_matched": origin_ok,
                "missing_fields": missing_required,
                "ready": bool(entry is not None and origin_ok and not missing_required),
                "env_vars": [b.env_var for b in spec.fields],
            }
        )
    return report


def _is_missing_field_error(exc: Exception) -> bool:
    err = str(getattr(exc, "error", "") or "").lower()
    msg = str(exc).lower()
    return err in {"vault_field_empty", "not_found", "vault_field_not_leasable"} or "vault_field_empty" in msg


def lease_provider_env(
    client: Any,
    provider_names: list[str] | tuple[str, ...],
    *,
    purpose: str,
    ttl: int = 120,
    ticket_id: str | None = None,
    trace_id: str | None = None,
    overrides: Mapping[str, Mapping[str, Any]] | None = None,
) -> tuple[dict[str, str], list[dict[str, Any]]]:
    """Lease short-lived secrets for requested platforms and return (env_updates, secret-free receipts)."""
    env_updates: dict[str, str] = {}
    receipts: list[dict[str, Any]] = []

    for spec, entry_name, origin in resolve_platform_specs(provider_names, overrides):
        if spec.url_env_var and spec.url_env_var not in env_updates:
            env_updates[spec.url_env_var] = origin
        for binding in spec.fields:
            kwargs: dict[str, Any] = {
                "name": entry_name,
                "origin": origin,
                "field": binding.field,
                "purpose": purpose,
                "ttl": max(15, min(300, int(ttl))),
            }
            if ticket_id:
                kwargs["ticket_id"] = ticket_id
            if trace_id:
                kwargs["trace_id"] = trace_id
            try:
                resp = client.call("lease.issue", **kwargs)
            except Exception as exc:
                if not binding.required and _is_missing_field_error(exc):
                    continue
                raise

            secret_val = str(resp.get("secret", ""))
            if not secret_val:
                if not binding.required:
                    continue
                raise LockerlessError(f"Empty secret returned for {entry_name}.{binding.field}")

            env_updates[binding.env_var] = secret_val
            receipts.append(
                {
                    "provider": spec.id,
                    "entry": str(resp.get("vault_entry_id") or entry_name),
                    "origin": origin,
                    "field": binding.field,
                    "env_var": binding.env_var,
                    "lease_id": str(resp.get("lease_id", "")),
                    "expires_in_seconds": int(resp.get("expires_in_seconds", ttl)),
                }
            )
    return env_updates, receipts


@contextmanager
def planfile_leased_environment(
    client: Any,
    provider_names: list[str] | tuple[str, ...],
    *,
    purpose: str = "taskinity planfile sync",
    ttl: int = 120,
    ticket_id: str | None = None,
    trace_id: str | None = None,
    overrides: Mapping[str, Mapping[str, Any]] | None = None,
    base_env: Mapping[str, str] | None = None,
) -> Iterator[tuple[dict[str, str], list[dict[str, Any]]]]:
    """Context manager yielding (process_env, receipts) and cleaning up mode-0600 temp files on exit."""
    env_updates, receipts = lease_provider_env(
        client,
        provider_names,
        purpose=purpose,
        ttl=ttl,
        ticket_id=ticket_id,
        trace_id=trace_id,
        overrides=overrides,
    )

    merged_env = dict(os.environ if base_env is None else base_env)
    merged_env.update(env_updates)

    temp_files: list[Path] = []
    try:
        for spec, _, _ in resolve_platform_specs(provider_names, overrides):
            if spec.password_file_env and "ONEDEV_PASSWORD" in env_updates:
                fd, raw_path = tempfile.mkstemp(prefix="taskinity-onedev-", suffix=".secret")
                temp_path = Path(raw_path)
                temp_files.append(temp_path)
                try:
                    os.fchmod(fd, 0o600)
                    with os.fdopen(fd, "w", encoding="utf-8") as handle:
                        handle.write(env_updates["ONEDEV_PASSWORD"])
                except Exception:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                    raise
                merged_env[spec.password_file_env] = str(temp_path)
                receipts.append(
                    {
                        "provider": spec.id,
                        "entry": spec.default_entry,
                        "origin": spec.default_origin,
                        "field": "password_file",
                        "env_var": spec.password_file_env,
                        "lease_id": "ephemeral-temp-0600",
                        "expires_in_seconds": ttl,
                    }
                )
        yield merged_env, receipts
    finally:
        for temp_path in temp_files:
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass
