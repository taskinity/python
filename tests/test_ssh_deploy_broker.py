# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

import base64
import io
import json
import subprocess
import tarfile
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from taskinity.ssh_deploy_broker import (
    ALLOWED_DOMAINS,
    BrokerError,
    SshDeployBrokerApp,
    SshDeployBrokerServer,
    build_service_manifest,
    ephemeral_ram_ca_key,
    sign_public_key_with_ca,
    validate_broker_config,
    validate_tar_gz_archive,
)


class _FakeLockerless:
    def __init__(self, secret_b64: str) -> None:
        self.secret_b64 = secret_b64
        self.calls: list[dict[str, Any]] = []

    def call(self, op: str, **kwargs: Any) -> dict[str, Any]:
        self.calls.append({"op": op, **kwargs})
        assert op == "lease.issue"
        return {
            "ok": True,
            "lease_id": "lease_test_ssh_ca_001",
            "secret": self.secret_b64,
            "expires_in_seconds": kwargs.get("ttl", 30),
        }


def _make_tar_gz(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, data in files.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            info.mode = 0o644
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


class SshDeployBrokerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        tmp_path = Path(cls._tmp.name)
        ca_priv = tmp_path / "test_ca_ed25519"
        subprocess.run(
            ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "test-ca", "-f", str(ca_priv)],
            check=True,
        )
        cls.ca_b64 = base64.b64encode(ca_priv.read_bytes()).decode("ascii")

        cons_priv = tmp_path / "consumer_ed25519"
        subprocess.run(
            ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "consumer", "-f", str(cons_priv)],
            check=True,
        )
        cls.consumer_pub = (tmp_path / "consumer_ed25519.pub").read_text(encoding="utf-8").strip()

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp.cleanup()

    def test_scope_and_derived_ref_separation(self) -> None:
        with self.assertRaises(BrokerError) as ctx:
            validate_broker_config(
                scope="scope://bad/only-two",
                service_ref="service://twinerd.com/org/proj/svc",
                derived_ref="derived-ref",
                ca_entry="plesk-ssh-ca",
            )
        self.assertEqual(ctx.exception.code, "vault_lease_scope_invalid")

        with self.assertRaises(BrokerError) as ctx2:
            validate_broker_config(
                scope="scope://twinerd.com/taskinity/prod",
                service_ref="service://twinerd.com/taskinity/prod/deploy-broker",
                derived_ref="plesk-ssh-ca",
                ca_entry="plesk-ssh-ca",
            )
        self.assertEqual(ctx2.exception.code, "scope_derived_violation")

        manifest = build_service_manifest(
            base_url="http://127.0.0.1:9443",
            scope="scope://twinerd.com/taskinity/prod",
            service_ref="service://twinerd.com/taskinity/prod/deploy-broker",
            derived_ref="twinerd-ssh-twinerd.com-taskinity-prod-vm01",
            ca_entry="plesk-ssh-ca",
            ca_origin="https://prototypowanie.pl",
        )
        self.assertEqual(manifest["schema"], "prepanel.service-catalog/v1")
        self.assertEqual(manifest["allowed_domains"], list(ALLOWED_DOMAINS))
        self.assertNotIn("secret", json.dumps(manifest).lower())

    def test_workspace_and_user_tiers_are_accepted(self) -> None:
        for scope in (
            "scope://twinerd.com/taskinity/prod/vm-01",
            "scope://twinerd.com/taskinity/prod/vm-01/tom",
        ):
            config = validate_broker_config(
                scope=scope,
                service_ref=f"{scope.replace('scope://', 'service://')}/deploy-broker",
                derived_ref="derived-vm-01-broker",
                ca_entry="plesk-ssh-ca",
            )
            self.assertEqual(config["scope"], scope)

    def test_ram_ca_key_cleanup_and_signing(self) -> None:
        leaked_path: Path | None = None
        with ephemeral_ram_ca_key(self.ca_b64) as key_path:
            leaked_path = key_path
            self.assertTrue(key_path.is_file())
            self.assertEqual(key_path.stat().st_mode & 0o777, 0o600)
        assert leaked_path is not None
        self.assertFalse(leaked_path.exists())
        self.assertFalse(leaked_path.parent.exists())

        signed = sign_public_key_with_ca(
            ca_secret_value=self.ca_b64,
            public_key=self.consumer_pub,
            domain="docs.taskinity.com",
            action="deploy",
            ticket="ticket-123",
            ttl="5m",
        )
        self.assertTrue(signed["certificate"].startswith("ssh-ed25519-cert-v01@openssh.com "))
        with tempfile.TemporaryDirectory() as td:
            cpath = Path(td) / "signed-cert.pub"
            cpath.write_text(signed["certificate"] + "\n", encoding="utf-8")
            inspected = subprocess.check_output(["ssh-keygen", "-Lf", str(cpath)], text=True)
            self.assertIn(
                "force-command sudo /usr/local/bin/ecosys-deploy-ops deploy docs.taskinity.com ticket-123", inspected
            )

    def test_archive_validation_rejects_traversal_and_symlinks(self) -> None:
        ok_tar = _make_tar_gz({"index.html": b"<h1>ok</h1>"})
        meta = validate_tar_gz_archive(ok_tar)
        self.assertEqual(meta["files"], 1)

        bad_buf = io.BytesIO()
        with tarfile.open(fileobj=bad_buf, mode="w:gz") as tf:
            ti = tarfile.TarInfo("../evil.txt")
            ti.size = 4
            tf.addfile(ti, io.BytesIO(b"nope"))
        with self.assertRaises(BrokerError) as ctx:
            validate_tar_gz_archive(bad_buf.getvalue())
        self.assertEqual(ctx.exception.code, "unsafe_archive_path")

        sym_buf = io.BytesIO()
        with tarfile.open(fileobj=sym_buf, mode="w:gz") as tf:
            ti = tarfile.TarInfo("link.txt")
            ti.type = tarfile.SYMTYPE
            ti.linkname = "/etc/passwd"
            tf.addfile(ti)
        with self.assertRaises(BrokerError) as ctx2:
            validate_tar_gz_archive(sym_buf.getvalue())
        self.assertEqual(ctx2.exception.code, "unsafe_archive_member")

    def test_live_http_broker_endpoints(self) -> None:
        fake_lk = _FakeLockerless(self.ca_b64)
        ssh_calls: list[list[str]] = []

        def fake_ssh(cmd: list[str], *, input_bytes: bytes | None = None) -> subprocess.CompletedProcess[bytes]:
            ssh_calls.append(cmd)
            receipt = json.dumps(
                {
                    "schema": "ecosys.ops-receipt/v1",
                    "action": "deploy",
                    "domain": "docs.taskinity.com",
                    "ticket": "ticket-901",
                    "files": 1,
                }
            ).encode("utf-8")
            return subprocess.CompletedProcess(cmd, 0, stdout=receipt, stderr=b"")

        app = SshDeployBrokerApp(
            derived_token="derived-secret-tok-123",
            lockerless_client=fake_lk,
            ssh_executor=fake_ssh,
            known_hosts_path="/etc/ssh/ssh_known_hosts",
        )
        with SshDeployBrokerServer("127.0.0.1", 0, app) as srv:
            thread = threading.Thread(target=srv.serve_forever, daemon=True)
            thread.start()
            base = app.base_url

            try:
                with urlopen(f"{base}/v1/health", timeout=5) as r:
                    health = json.loads(r.read().decode("utf-8"))
                    self.assertTrue(health["ok"])
                    self.assertTrue(health["auth_configured"])
                    self.assertEqual(r.headers.get("X-Frame-Options"), "DENY")

                with urlopen(f"{base}/v1/manifest", timeout=5) as r:
                    manifest = json.loads(r.read().decode("utf-8"))
                    self.assertEqual(manifest["service_ref"], "service://twinerd.com/taskinity/prod/deploy-broker")

                # Unauthorized deploy rejected
                tar_bytes = _make_tar_gz({"index.html": b"ok"})
                req_anon = Request(
                    f"{base}/v1/deploy/docs.taskinity.com?ticket=ticket-901", data=tar_bytes, method="POST"
                )
                with self.assertRaises(HTTPError) as he:
                    urlopen(req_anon, timeout=5)
                self.assertEqual(he.exception.code, 401)

                # Non-allowlisted domain rejected
                req_bad_dom = Request(
                    f"{base}/v1/deploy/evil.example.com?ticket=ticket-901",
                    data=tar_bytes,
                    method="POST",
                    headers={"Authorization": "Bearer derived-secret-tok-123"},
                )
                with self.assertRaises(HTTPError) as he2:
                    urlopen(req_bad_dom, timeout=5)
                self.assertEqual(he2.exception.code, 403)

                # Authorized deploy succeeds and returns receipt + lease_id
                req_ok = Request(
                    f"{base}/v1/deploy/docs.taskinity.com?ticket=ticket-901",
                    data=tar_bytes,
                    method="POST",
                    headers={"Authorization": "Bearer derived-secret-tok-123", "Content-Type": "application/gzip"},
                )
                with urlopen(req_ok, timeout=5) as r:
                    dep = json.loads(r.read().decode("utf-8"))
                    self.assertTrue(dep["ok"])
                    self.assertEqual(dep["lease_id"], "lease_test_ssh_ca_001")
                    self.assertEqual(dep["receipt"]["domain"], "docs.taskinity.com")
                    self.assertIn("UserKnownHostsFile=/etc/ssh/ssh_known_hosts", ssh_calls[0])

                # Authorized ssh-cert minting returns cert (never private CA)
                cert_body = json.dumps(
                    {
                        "domain": "taskinity.com",
                        "action": "status",
                        "ticket": "ticket-902",
                        "public_key": self.consumer_pub,
                        "ttl": "5m",
                    }
                ).encode("utf-8")
                req_cert = Request(
                    f"{base}/v1/ssh-cert",
                    data=cert_body,
                    method="POST",
                    headers={"Authorization": "Bearer derived-secret-tok-123", "Content-Type": "application/json"},
                )
                with urlopen(req_cert, timeout=5) as r:
                    cres = json.loads(r.read().decode("utf-8"))
                    self.assertTrue(cres["ok"])
                    self.assertTrue(cres["certificate"].startswith("ssh-ed25519-cert-v01@openssh.com "))
                    self.assertEqual(
                        cres["force_command"], "sudo /usr/local/bin/ecosys-deploy-ops status taskinity.com ticket-902"
                    )
            finally:
                srv.shutdown()

    def test_srp_split_reexports_and_line_budgets(self) -> None:
        from taskinity import ssh_ca_signer, ssh_deploy_broker

        self.assertIs(ssh_deploy_broker.sign_public_key_with_ca, ssh_ca_signer.sign_public_key_with_ca)
        self.assertIs(ssh_deploy_broker.BrokerError, ssh_ca_signer.BrokerError)
        self.assertIs(ssh_deploy_broker.ephemeral_ram_ca_key, ssh_ca_signer.ephemeral_ram_ca_key)
        pkg_dir = Path(ssh_deploy_broker.__file__).resolve().parent
        signer_lines = len((pkg_dir / "ssh_ca_signer.py").read_text(encoding="utf-8").splitlines())
        broker_lines = len((pkg_dir / "ssh_deploy_broker.py").read_text(encoding="utf-8").splitlines())
        self.assertLessEqual(signer_lines, 330)
        self.assertLessEqual(broker_lines, 385)


if __name__ == "__main__":
    unittest.main()
