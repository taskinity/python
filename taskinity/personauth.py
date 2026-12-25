# SPDX-License-Identifier: Apache-2.0
"""PersonAuth RFC 8628 Device Authorization Grant & OIDC token client for Taskinity."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

DEFAULT_ISSUER = "https://personauth.com"
DEFAULT_CLIENT_ID = "lockerless-cli"
DEVICE_GRANT_TYPE = "urn:ietf:params:oauth:grant-type:device_code"
_MAX_RESPONSE = 1_048_576

Transport = Callable[[str, str, dict[str, str], bytes | None], tuple[int, bytes]]


class PersonAuthError(RuntimeError):
    def __init__(self, message: str, *, status: int | None = None, error: str | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.error = error


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def _check_base_url(url: str) -> str:
    cleaned = url.strip().rstrip("/")
    parts = urlsplit(cleaned)
    loopback = parts.hostname in {"localhost", "127.0.0.1", "::1"}
    if parts.scheme != "https" and not (parts.scheme == "http" and loopback):
        raise PersonAuthError("PersonAuth issuer URL must use https (http only for localhost)")
    return cleaned


def http_transport(method: str, url: str, headers: dict[str, str], body: bytes | None) -> tuple[int, bytes]:
    req = Request(url, data=body, method=method, headers=headers)
    try:
        with build_opener(_NoRedirect).open(req, timeout=30) as resp:
            return resp.status, resp.read(_MAX_RESPONSE + 1)[:_MAX_RESPONSE]
    except HTTPError as exc:
        return exc.code, exc.read(_MAX_RESPONSE)
    except URLError as exc:
        raise PersonAuthError(f"Cannot reach {urlsplit(url).netloc}: {exc.reason}") from None


def token_store_path() -> Path:
    explicit = os.environ.get("TASKINITY_AUTH_PATH", "").strip()
    if explicit:
        return Path(explicit).expanduser()
    base = os.environ.get("XDG_CONFIG_HOME")
    config_root = Path(base).expanduser() if base else (Path.home() / ".config")
    return config_root / "taskinity" / "auth.json"


def save_token(data: dict[str, Any], path: Path | None = None) -> Path:
    target = path or token_store_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(target.parent, 0o700)
    except OSError:
        pass
    tmp = target.parent / f".{target.name}.{os.getpid()}.tmp"
    payload = json.dumps(data, indent=2, ensure_ascii=False)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    os.replace(tmp, target)
    return target


def load_token(path: Path | None = None) -> dict[str, Any] | None:
    target = path or token_store_path()
    if not target.is_file():
        return None
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and data.get("access_token") else None


def clear_token(path: Path | None = None) -> bool:
    target = path or token_store_path()
    if target.is_file():
        target.unlink()
        return True
    return False


class PersonAuthDeviceClient:
    """RFC 8628 Device Grant + OIDC userinfo + revocation client for personauth.com."""

    def __init__(
        self,
        issuer: str | None = None,
        client_id: str | None = None,
        *,
        transport: Transport | None = None,
    ) -> None:
        self.issuer = _check_base_url(issuer or os.environ.get("PERSONAUTH_ISSUER") or DEFAULT_ISSUER)
        self.client_id = (client_id or os.environ.get("PERSONAUTH_CLIENT_ID") or DEFAULT_CLIENT_ID).strip()
        self.transport = transport or http_transport

    def _post_form(self, path: str, form: dict[str, str], *, allow_error: bool = False) -> tuple[int, dict[str, Any]]:
        body = urlencode(form).encode("utf-8")
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/x-www-form-urlencoded",
            "User-Agent": "taskinity-cli",
        }
        status, raw = self.transport("POST", self.issuer + path, headers, body)
        try:
            payload = json.loads(raw or b"{}")
        except ValueError:
            raise PersonAuthError(f"POST {path}: non-JSON response (HTTP {status})", status=status) from None
        if not isinstance(payload, dict):
            raise PersonAuthError(f"POST {path}: unexpected payload", status=status)
        if not allow_error and (status >= 400 or payload.get("error")):
            err = str(payload.get("error") or "server_error")
            desc = str(payload.get("error_description") or f"HTTP {status}")
            raise PersonAuthError(desc, status=status, error=err)
        return status, payload

    def start_device(self, scope: str = "openid email") -> dict[str, Any]:
        _, payload = self._post_form(
            "/oauth/device",
            {"client_id": self.client_id, "scope": scope},
        )
        return payload

    def poll_token(
        self,
        device_code: str,
        *,
        interval: int = 5,
        expires_in: int = 600,
        sleep_fn: Callable[[float], None] = time.sleep,
        monotonic_fn: Callable[[], float] = time.monotonic,
    ) -> dict[str, Any]:
        wait_sec = max(1, int(interval))
        deadline = monotonic_fn() + max(1, int(expires_in))
        while True:
            if monotonic_fn() > deadline:
                raise PersonAuthError("Device authorization timed out", error="expired_token")
            sleep_fn(wait_sec)
            status, payload = self._post_form(
                "/oauth/token",
                {
                    "grant_type": DEVICE_GRANT_TYPE,
                    "device_code": device_code,
                    "client_id": self.client_id,
                },
                allow_error=True,
            )
            if status < 400 and payload.get("access_token"):
                return payload
            err = str(payload.get("error") or "server_error")
            if err == "authorization_pending":
                continue
            if err == "slow_down":
                wait_sec += 5
                continue
            desc = str(payload.get("error_description") or f"HTTP {status}")
            raise PersonAuthError(desc, status=status, error=err)

    def userinfo(self, access_token: str) -> dict[str, Any]:
        headers = {
            "Accept": "application/json",
            "Authorization": f"Bearer {access_token}",
            "User-Agent": "taskinity-cli",
        }
        status, raw = self.transport("GET", self.issuer + "/oauth/userinfo", headers, None)
        try:
            payload = json.loads(raw or b"{}")
        except ValueError:
            raise PersonAuthError(f"GET /oauth/userinfo: non-JSON response (HTTP {status})", status=status) from None
        if status >= 400 or (isinstance(payload, dict) and payload.get("error")):
            err = str(payload.get("error") or "invalid_token") if isinstance(payload, dict) else "server_error"
            desc = (
                str(payload.get("error_description") or f"HTTP {status}")
                if isinstance(payload, dict)
                else f"HTTP {status}"
            )
            raise PersonAuthError(desc, status=status, error=err)
        return payload

    def revoke(self, access_token: str) -> None:
        self._post_form(
            "/oauth/revoke",
            {"token": access_token, "client_id": self.client_id},
            allow_error=True,
        )


def verify_bearer_token(
    token: str,
    *,
    issuer: str | None = None,
    transport: Transport | None = None,
) -> dict[str, Any]:
    """Validate an incoming Bearer token against PersonAuth /oauth/userinfo."""
    cleaned = token.strip()
    if not cleaned:
        raise PersonAuthError("Missing bearer token", status=401, error="unauthorized")
    client = PersonAuthDeviceClient(issuer=issuer, transport=transport)
    return client.userinfo(cleaned)
