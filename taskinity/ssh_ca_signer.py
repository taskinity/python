# SPDX-License-Identifier: Apache-2.0
"""Validation, RAM-ephemeral CA key handling, and OpenSSH cert signing for the deploy broker."""

from __future__ import annotations

import base64
import binascii
import io
import os
import re
import secrets
import shutil
import subprocess
import tarfile
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from typing import Any, Iterator

ALLOWED_DOMAINS = (
    "taskinity.com",
    "docs.taskinity.com",
    "api.taskinity.com",
    "multigit.com",
    "docs.multigit.com",
    "api.multigit.com",
)
ALLOWED_ACTIONS = ("deploy", "status")
DEFAULT_SCOPE = "scope://twinerd.com/taskinity/prod"
DEFAULT_SERVICE_REF = "service://twinerd.com/taskinity/prod/deploy-broker"
DEFAULT_DERIVED_REF = "twinerd-ssh-twinerd.com-taskinity-prod-vm01"
DEFAULT_CA_ENTRY = "plesk-ssh-ca"
DEFAULT_CA_ORIGIN = "https://prototypowanie.pl"
DEFAULT_SSH_TARGET = "deploy@prototypowanie.pl"
MAX_ARCHIVE_BYTES = 134_217_728  # 128 MiB

SCOPE_RE = re.compile(r"^scope://[a-z0-9.-]+/[A-Za-z0-9._-]+/[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+){0,2}$")
SERVICE_RE = re.compile(r"^service://[a-z0-9.-]+/[A-Za-z0-9._-]+/[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+){1,3}$")
TICKET_RE = re.compile(r"^ticket-[0-9]{3,}$")
PUBKEY_RE = re.compile(r"^(ssh-ed25519|ecdsa-sha2-nistp256|ssh-rsa) [A-Za-z0-9+/=]{16,}(?: [^\r\n\x00]{1,128})?$")
TTL_RE = re.compile(r"^[1-9][0-9]{0,3}[sm]$")


class BrokerError(ValueError):
    """Structured error mapped to HTTP status codes without leaking secrets."""

    def __init__(self, code: str, message: str, *, status: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


def validate_scope_uri(scope: str) -> str:
    val = str(scope or "").strip()
    if not SCOPE_RE.fullmatch(val):
        raise BrokerError("vault_lease_scope_invalid", f"Invalid wellmanifest/scope URI: {val!r}", status=400)
    return val


def validate_service_uri(service_ref: str) -> str:
    val = str(service_ref or "").strip()
    if not SERVICE_RE.fullmatch(val):
        raise BrokerError("invalid_service_reference", f"Invalid service:// URI: {val!r}", status=400)
    return val


def validate_broker_config(
    *,
    scope: str,
    service_ref: str,
    derived_ref: str,
    ca_entry: str,
) -> dict[str, str]:
    clean_scope = validate_scope_uri(scope)
    clean_service = validate_service_uri(service_ref)
    clean_derived = str(derived_ref or "").strip()
    clean_ca = str(ca_entry or "").strip()
    if not clean_derived or not clean_ca:
        raise BrokerError("invalid_credential_refs", "Both derived_credential_ref and ca_entry are required.", status=400)
    if clean_derived == clean_ca:
        raise BrokerError(
            "scope_derived_violation",
            "SCOPE-DERIVED-001 violation: derived_credential_ref must be distinct from source ca_entry.",
            status=400,
        )
    return {
        "scope": clean_scope,
        "service_ref": clean_service,
        "derived_credential_ref": clean_derived,
        "ca_entry": clean_ca,
    }


def validate_domain(domain: str, allowed_domains: tuple[str, ...] = ALLOWED_DOMAINS) -> str:
    clean = str(domain or "").strip().lower()
    if clean not in allowed_domains:
        raise BrokerError("domain_not_allowlisted", f"Domain {clean!r} is outside broker allowlist.", status=403)
    return clean


def validate_ticket(ticket: str) -> str:
    clean = str(ticket or "").strip()
    if not TICKET_RE.fullmatch(clean):
        raise BrokerError("ticket_required", "Ticket must match ^ticket-[0-9]{3,}$.", status=400)
    return clean


def validate_action(action: str) -> str:
    clean = str(action or "").strip().lower()
    if clean not in ALLOWED_ACTIONS:
        raise BrokerError("action_not_allowlisted", f"Unsupported action {clean!r}.", status=403)
    return clean


def validate_public_key(public_key: str) -> str:
    clean = str(public_key or "").strip()
    if "\n" in clean or "\r" in clean or not PUBKEY_RE.fullmatch(clean):
        raise BrokerError("invalid_public_key", "Expected a single-line SSH public key (ssh-ed25519, ecdsa, or rsa).", status=400)
    return clean


def validate_ttl(ttl: str) -> str:
    clean = str(ttl or "5m").strip()
    if not TTL_RE.fullmatch(clean):
        raise BrokerError("invalid_ttl", "TTL must match ^[1-9][0-9]{0,3}[sm]$ (e.g. 5m, 120s).", status=400)
    return clean


def decode_ca_material(secret_value: str) -> bytes:
    """Decode raw PEM or single-line base64 PEM CA key material in memory."""
    text = str(secret_value or "").strip()
    if not text:
        raise BrokerError("empty_ca_secret", "Lockerless returned an empty CA key secret.", status=502)
    if text.startswith("-----BEGIN"):
        return (text + "\n").encode("utf-8")
    try:
        decoded = base64.b64decode(text, validate=True)
    except (ValueError, binascii.Error) as exc:
        raise BrokerError("invalid_ca_encoding", f"CA key is neither PEM nor valid base64: {exc}", status=502) from None
    if b"-----BEGIN" not in decoded:
        raise BrokerError("invalid_ca_material", "Decoded CA secret does not contain an SSH private key header.", status=502)
    return decoded


@contextmanager
def ephemeral_ram_ca_key(secret_value: str) -> Iterator[Path]:
    """Write CA key (0600) inside RAM-backed /dev/shm when writable and overwrite with zeros on exit."""
    key_bytes = decode_ca_material(secret_value)
    shm = Path("/dev/shm")
    base_dir = shm if shm.is_dir() and os.access(shm, os.W_OK) else None
    tmp_dir = Path(tempfile.mkdtemp(prefix="ecosys-broker-ca-", dir=str(base_dir) if base_dir else None))
    os.chmod(tmp_dir, 0o700)
    key_path = tmp_dir / "ca_ed25519"
    fd = os.open(str(key_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, key_bytes)
    finally:
        os.close(fd)
    os.chmod(key_path, 0o600)
    try:
        yield key_path
    finally:
        try:
            if key_path.exists():
                size = max(1, key_path.stat().st_size)
                with open(key_path, "r+b") as handle:
                    handle.seek(0)
                    handle.write(b"\x00" * size)
                    handle.flush()
                    os.fsync(handle.fileno())
                key_path.unlink()
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)


def validate_tar_gz_archive(payload: bytes) -> dict[str, Any]:
    """Validate uploaded .tar.gz before streaming to target host."""
    if not payload:
        raise BrokerError("empty_payload", "Uploaded archive is empty.", status=400)
    if len(payload) > MAX_ARCHIVE_BYTES:
        raise BrokerError("payload_too_large", "Archive exceeds 128 MiB limit.", status=413)
    try:
        with tarfile.open(fileobj=io.BytesIO(payload), mode="r:gz") as tf:
            members = tf.getmembers()
    except (tarfile.TarError, EOFError, OSError) as exc:
        raise BrokerError("archive_unreadable", f"Invalid .tar.gz archive: {exc}", status=400) from None

    file_count = 0
    for member in members:
        if member.issym() or member.islnk():
            raise BrokerError("unsafe_archive_member", f"Symlinks/hardlinks are rejected: {member.name}", status=400)
        parts = PurePosixPath(member.name).parts
        if member.name.startswith("/") or ".." in parts:
            raise BrokerError("unsafe_archive_path", f"Unsafe archive path: {member.name}", status=400)
        if ".subactor" in parts or (parts and parts[-1].startswith("id_ed25519")):
            raise BrokerError("forbidden_archive_entry", f"Forbidden key/state path: {member.name}", status=400)
        if member.isfile():
            file_count += 1
    if file_count == 0:
        raise BrokerError("empty_archive", "Archive contains no regular files.", status=400)
    return {"files": file_count, "bytes": len(payload)}


def build_service_manifest(
    *,
    base_url: str,
    scope: str,
    service_ref: str,
    derived_ref: str,
    ca_entry: str,
    ca_origin: str,
    allowed_domains: tuple[str, ...] = ALLOWED_DOMAINS,
) -> dict[str, Any]:
    """Build secret-free TellMesh & prepanel.service-catalog/v1 manifest."""
    cfg = validate_broker_config(scope=scope, service_ref=service_ref, derived_ref=derived_ref, ca_entry=ca_entry)
    clean_base = str(base_url).rstrip("/")
    return {
        "schema": "prepanel.service-catalog/v1",
        "scope": cfg["scope"],
        "service_ref": cfg["service_ref"],
        "derived_credential_ref": cfg["derived_credential_ref"],
        "lockerless_source_entry": cfg["ca_entry"],
        "lockerless_source_origin": ca_origin,
        "allowed_domains": list(allowed_domains),
        "allowed_actions": list(ALLOWED_ACTIONS),
        "services": [
            {
                "reference": cfg["service_ref"],
                "kind": "http",
                "endpoint": clean_base,
                "description": "Twinerd VM SSH & Deploy Broker backed by Lockerless SSH CA leases and ecosys-deploy-ops.",
                "attributes": {
                    "owner": "twinerd",
                    "tier": "tellmesh-private",
                    "scope": cfg["scope"],
                    "derived_credential_ref": cfg["derived_credential_ref"],
                },
            }
        ],
    }


def sign_public_key_with_ca(
    *,
    ca_secret_value: str,
    public_key: str,
    domain: str,
    action: str,
    ticket: str,
    principal: str = "deploy",
    ttl: str = "5m",
) -> dict[str, Any]:
    """Mint an ephemeral SSH certificate forcing sudo /usr/local/bin/ecosys-deploy-ops."""
    clean_dom = validate_domain(domain)
    clean_act = validate_action(action)
    clean_tkt = validate_ticket(ticket)
    clean_pub = validate_public_key(public_key)
    clean_ttl = validate_ttl(ttl)
    if not shutil.which("ssh-keygen"):
        raise BrokerError("ssh_keygen_missing", "ssh-keygen binary is required on the broker host.", status=500)

    serial = (int(time.time()) % 2_000_000_000) + (secrets.randbelow(9000) + 1000)
    force_cmd = f"sudo /usr/local/bin/ecosys-deploy-ops {clean_act} {clean_dom} {clean_tkt}"

    with ephemeral_ram_ca_key(ca_secret_value) as ca_path:
        work_dir = Path(tempfile.mkdtemp(prefix="ecosys-pub-"))
        os.chmod(work_dir, 0o700)
        try:
            pub_file = work_dir / "consumer.pub"
            pub_file.write_text(clean_pub + "\n", encoding="utf-8")
            subprocess.run(
                [
                    "ssh-keygen",
                    "-q",
                    "-s",
                    str(ca_path),
                    "-I",
                    f"{clean_dom}:{clean_tkt}:{clean_act}",
                    "-n",
                    principal,
                    "-V",
                    f"+{clean_ttl}",
                    "-z",
                    str(serial),
                    "-O",
                    "clear",
                    "-O",
                    "no-agent-forwarding",
                    "-O",
                    "no-port-forwarding",
                    "-O",
                    "no-pty",
                    "-O",
                    f"force-command={force_cmd}",
                    str(pub_file),
                ],
                check=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            cert_file = work_dir / "consumer-cert.pub"
            if not cert_file.is_file():
                raise BrokerError("cert_signing_failed", "ssh-keygen did not produce a certificate file.", status=500)
            cert_text = cert_file.read_text(encoding="utf-8").strip()
            return {
                "certificate": cert_text,
                "serial": serial,
                "principal": principal,
                "domain": clean_dom,
                "action": clean_act,
                "ticket": clean_tkt,
                "ttl": clean_ttl,
                "force_command": force_cmd,
            }
        finally:
            shutil.rmtree(work_dir, ignore_errors=True)
