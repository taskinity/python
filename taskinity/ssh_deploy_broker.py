# SPDX-License-Identifier: Apache-2.0
"""Twinerd VM + TellMesh SSH & Deploy Broker backed by Lockerless SSH CA leases."""

from __future__ import annotations

import hmac
import json
import os
import shutil
import subprocess
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, urlsplit

from .lockerless_bridge import build_lockerless_client
from .ssh_ca_signer import (
    ALLOWED_ACTIONS,
    ALLOWED_DOMAINS,
    DEFAULT_CA_ENTRY,
    DEFAULT_CA_ORIGIN,
    DEFAULT_DERIVED_REF,
    DEFAULT_SCOPE,
    DEFAULT_SERVICE_REF,
    DEFAULT_SSH_TARGET,
    MAX_ARCHIVE_BYTES,
    PUBKEY_RE,
    TICKET_RE,
    TTL_RE,
    BrokerError,
    build_service_manifest,
    decode_ca_material,
    ephemeral_ram_ca_key,
    sign_public_key_with_ca,
    validate_action,
    validate_broker_config,
    validate_domain,
    validate_public_key,
    validate_scope_uri,
    validate_service_uri,
    validate_tar_gz_archive,
    validate_ticket,
    validate_ttl,
)


class SshDeployBrokerApp:
    """Thread-safe broker logic delegating CA key leases to Lockerless and delivery to deploy@host."""

    def __init__(
        self,
        *,
        scope: str = DEFAULT_SCOPE,
        service_ref: str = DEFAULT_SERVICE_REF,
        derived_ref: str = DEFAULT_DERIVED_REF,
        ca_entry: str = DEFAULT_CA_ENTRY,
        ca_origin: str = DEFAULT_CA_ORIGIN,
        ssh_target: str = DEFAULT_SSH_TARGET,
        principal: str = "deploy",
        known_hosts_path: str | None = None,
        derived_token: str | None = None,
        lockerless_client: Any | None = None,
        lockerless_url: str | None = None,
        ssh_executor: Callable[..., subprocess.CompletedProcess[bytes]] | None = None,
        base_url: str = "http://127.0.0.1:9443",
    ) -> None:
        cfg = validate_broker_config(scope=scope, service_ref=service_ref, derived_ref=derived_ref, ca_entry=ca_entry)
        self.scope = cfg["scope"]
        self.service_ref = cfg["service_ref"]
        self.derived_ref = cfg["derived_credential_ref"]
        self.ca_entry = cfg["ca_entry"]
        self.ca_origin = str(ca_origin or DEFAULT_CA_ORIGIN).strip()
        self.ssh_target = str(ssh_target or DEFAULT_SSH_TARGET).strip()
        self.principal = str(principal or "deploy").strip()
        self.known_hosts_path = str(known_hosts_path).strip() if known_hosts_path else None
        self.derived_token = (derived_token or os.environ.get("TASKINITY_BROKER_DERIVED_TOKEN") or "").strip()
        self._lockerless_url = lockerless_url
        self._lockerless_client = lockerless_client
        self._ssh_executor = ssh_executor or self._default_ssh_exec
        self.base_url = base_url.rstrip("/")

    def manifest(self) -> dict[str, Any]:
        return build_service_manifest(
            base_url=self.base_url,
            scope=self.scope,
            service_ref=self.service_ref,
            derived_ref=self.derived_ref,
            ca_entry=self.ca_entry,
            ca_origin=self.ca_origin,
        )

    def health(self) -> dict[str, Any]:
        return {
            "ok": True,
            "service": "taskinity-ssh-deploy-broker",
            "scope": self.scope,
            "service_ref": self.service_ref,
            "derived_credential_ref": self.derived_ref,
            "lockerless_ca_entry": self.ca_entry,
            "lockerless_ca_origin": self.ca_origin,
            "ssh_target": self.ssh_target,
            "auth_configured": bool(self.derived_token),
            "known_hosts_pinned": bool(self.known_hosts_path),
            "allowed_domains_count": len(ALLOWED_DOMAINS),
        }

    def authorize(self, authorization_header: str) -> None:
        if not self.derived_token:
            raise BrokerError(
                "broker_auth_not_configured",
                "TASKINITY_BROKER_DERIVED_TOKEN must be configured before accepting requests.",
                status=503,
            )
        parts = str(authorization_header or "").split(None, 1)
        if len(parts) != 2 or parts[0].lower() != "bearer":
            raise BrokerError("unauthorized", "Bearer token required.", status=401)
        if not hmac.compare_digest(parts[1].strip(), self.derived_token):
            raise BrokerError("invalid_token", "Invalid derived service token.", status=401)

    def _get_lockerless_client(self) -> Any:
        if self._lockerless_client is None:
            self._lockerless_client = build_lockerless_client(base_url=self._lockerless_url)
        return self._lockerless_client

    def _lease_ca_key(self, *, domain: str, action: str, ticket: str, ttl: int = 30) -> tuple[str, str]:
        client = self._get_lockerless_client()
        resp = client.call(
            "lease.issue",
            name=self.ca_entry,
            origin=self.ca_origin,
            field="api_key",
            purpose=f"{self.scope}|ssh-ca|{domain}|{action}|{ticket}",
            ttl=max(15, min(60, int(ttl))),
            ticket_id=ticket,
        )
        secret_val = str(resp.get("secret", ""))
        if not secret_val:
            raise BrokerError("lease_empty_secret", "Lockerless returned empty CA lease secret.", status=502)
        lease_id = str(resp.get("lease_id", ""))
        return secret_val, lease_id

    @staticmethod
    def _default_ssh_exec(cmd: list[str], *, input_bytes: bytes | None = None) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(cmd, input=input_bytes, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=90)

    def _run_remote_cert_action(
        self,
        *,
        domain: str,
        action: str,
        ticket: str,
        archive_bytes: bytes | None = None,
    ) -> dict[str, Any]:
        clean_dom = validate_domain(domain)
        clean_act = validate_action(action)
        clean_tkt = validate_ticket(ticket)
        archive_meta: dict[str, Any] | None = None
        if clean_act == "deploy":
            archive_meta = validate_tar_gz_archive(archive_bytes or b"")

        secret_val, lease_id = self._lease_ca_key(domain=clean_dom, action=clean_act, ticket=clean_tkt)
        cert_dir = Path(tempfile.mkdtemp(prefix="ecosys-eph-"))
        os.chmod(cert_dir, 0o700)
        try:
            subprocess.run(
                [
                    "ssh-keygen",
                    "-q",
                    "-t",
                    "ed25519",
                    "-N",
                    "",
                    "-C",
                    f"broker {clean_dom} {clean_tkt}",
                    "-f",
                    str(cert_dir / "id_ed25519"),
                ],
                check=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            pub_text = (cert_dir / "id_ed25519.pub").read_text(encoding="utf-8").strip()
            signed = sign_public_key_with_ca(
                ca_secret_value=secret_val,
                public_key=pub_text,
                domain=clean_dom,
                action=clean_act,
                ticket=clean_tkt,
                principal=self.principal,
                ttl="2m",
            )
            (cert_dir / "id_ed25519-cert.pub").write_text(signed["certificate"] + "\n", encoding="utf-8")

            cmd = [
                "ssh",
                "-i",
                str(cert_dir / "id_ed25519"),
                "-o",
                f"CertificateFile={cert_dir / 'id_ed25519-cert.pub'}",
                "-o",
                "IdentitiesOnly=yes",
                "-o",
                "BatchMode=yes",
            ]
            if self.known_hosts_path:
                cmd.extend(["-o", "StrictHostKeyChecking=yes", "-o", f"UserKnownHostsFile={self.known_hosts_path}"])
            cmd.append(self.ssh_target)

            proc = self._ssh_executor(cmd, input_bytes=archive_bytes if clean_act == "deploy" else None)
            stdout_txt = (proc.stdout or b"").decode("utf-8", errors="replace").strip()
            stderr_txt = (proc.stderr or b"").decode("utf-8", errors="replace").strip()
            if proc.returncode != 0:
                raise BrokerError(
                    "remote_ssh_failed", stderr_txt or f"ssh exited with code {proc.returncode}", status=502
                )

            receipt: Any = stdout_txt
            if clean_act == "deploy":
                try:
                    receipt = json.loads(stdout_txt)
                except json.JSONDecodeError:
                    receipt = {"raw": stdout_txt}

            return {
                "ok": True,
                "scope": self.scope,
                "service_ref": self.service_ref,
                "domain": clean_dom,
                "action": clean_act,
                "ticket": clean_tkt,
                "lease_id": lease_id,
                "cert_serial": signed["serial"],
                **({"archive": archive_meta} if archive_meta else {}),
                "receipt": receipt,
            }
        finally:
            shutil.rmtree(cert_dir, ignore_errors=True)

    def sign_consumer_cert(self, body: dict[str, Any]) -> dict[str, Any]:
        clean_dom = validate_domain(str(body.get("domain", "")))
        clean_act = validate_action(str(body.get("action", "deploy")))
        clean_tkt = validate_ticket(str(body.get("ticket", "")))
        clean_pub = validate_public_key(str(body.get("public_key", "")))
        clean_ttl = validate_ttl(str(body.get("ttl", "5m")))
        secret_val, lease_id = self._lease_ca_key(domain=clean_dom, action=clean_act, ticket=clean_tkt)
        signed = sign_public_key_with_ca(
            ca_secret_value=secret_val,
            public_key=clean_pub,
            domain=clean_dom,
            action=clean_act,
            ticket=clean_tkt,
            principal=self.principal,
            ttl=clean_ttl,
        )
        return {
            "ok": True,
            "scope": self.scope,
            "service_ref": self.service_ref,
            "lease_id": lease_id,
            **signed,
        }


class SshDeployBrokerServer(ThreadingHTTPServer):
    allow_reuse_address = True

    def __init__(self, host: str, port: int, app: SshDeployBrokerApp) -> None:
        self.app = app
        super().__init__((host, port), _BrokerHandler)
        actual_host, actual_port = self.server_address[:2]
        self.app.base_url = f"http://{actual_host}:{actual_port}"


class _BrokerHandler(BaseHTTPRequestHandler):
    server_version = "TaskinityDeployBroker/0.2"

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload, indent=2, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:
        app: SshDeployBrokerApp = self.server.app  # type: ignore[attr-defined]
        parsed = urlsplit(self.path)
        path = parsed.path.rstrip("/") or "/"
        qs = parse_qs(parsed.query)

        if path in ("/health", "/v1/health"):
            self._send_json(200, app.health())
            return
        if path == "/v1/manifest":
            self._send_json(200, app.manifest())
            return
        if path.startswith("/v1/status/"):
            domain = path[len("/v1/status/") :]
            ticket = (qs.get("ticket") or [""])[0]
            try:
                app.authorize(self.headers.get("Authorization", ""))
                res = app._run_remote_cert_action(domain=domain, action="status", ticket=ticket)
                self._send_json(200, res)
            except BrokerError as exc:
                self._send_json(exc.status, {"ok": False, "error": exc.code, "error_description": exc.message})
            return
        self._send_json(404, {"ok": False, "error": "not_found"})

    def do_POST(self) -> None:
        app: SshDeployBrokerApp = self.server.app  # type: ignore[attr-defined]
        parsed = urlsplit(self.path)
        path = parsed.path.rstrip("/") or "/"
        qs = parse_qs(parsed.query)

        try:
            app.authorize(self.headers.get("Authorization", ""))
            length = int(self.headers.get("Content-Length") or "0")
            if length <= 0 or length > MAX_ARCHIVE_BYTES:
                raise BrokerError("invalid_content_length", "Content-Length missing or exceeds 128 MiB.", status=400)
            body = self.rfile.read(length)

            if path == "/v1/ssh-cert":
                try:
                    data = json.loads(body.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    raise BrokerError("invalid_json", "Expected JSON request body.", status=400) from None
                if not isinstance(data, dict):
                    raise BrokerError("invalid_json", "Expected JSON object.", status=400)
                self._send_json(200, app.sign_consumer_cert(data))
                return

            if path.startswith("/v1/deploy/"):
                domain = path[len("/v1/deploy/") :]
                ticket = (qs.get("ticket") or [""])[0]
                res = app._run_remote_cert_action(domain=domain, action="deploy", ticket=ticket, archive_bytes=body)
                self._send_json(200, res)
                return

            self._send_json(404, {"ok": False, "error": "not_found"})
        except BrokerError as exc:
            self._send_json(exc.status, {"ok": False, "error": exc.code, "error_description": exc.message})


def serve_deploy_broker(
    *,
    host: str = "127.0.0.1",
    port: int = 9443,
    scope: str = DEFAULT_SCOPE,
    service_ref: str = DEFAULT_SERVICE_REF,
    derived_ref: str = DEFAULT_DERIVED_REF,
    ca_entry: str = DEFAULT_CA_ENTRY,
    ca_origin: str = DEFAULT_CA_ORIGIN,
    ssh_target: str = DEFAULT_SSH_TARGET,
    known_hosts_path: str | None = None,
    derived_token: str | None = None,
    lockerless_url: str | None = None,
) -> None:
    app = SshDeployBrokerApp(
        scope=scope,
        service_ref=service_ref,
        derived_ref=derived_ref,
        ca_entry=ca_entry,
        ca_origin=ca_origin,
        ssh_target=ssh_target,
        known_hosts_path=known_hosts_path,
        derived_token=derived_token,
        lockerless_url=lockerless_url,
        base_url=f"http://{host}:{port}",
    )
    with SshDeployBrokerServer(host, port, app) as server:
        thread = threading.current_thread()
        _ = thread
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
