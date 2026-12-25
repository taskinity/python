#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Canonical rootless SSH-CA certificate deployment CLI reading scripts/deploy.jsonl.

Uses pure Python stdlib plus `ecosys-ssh-cert` and `ssh` (`deploy@prototypowanie.pl`)
to deploy static docs, portals, or PHP API adapters without root access.
"""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import io
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tarfile
from typing import Any

ALWAYS_EXCLUDED = (
    ".git",
    ".git/*",
    ".subactor",
    ".subactor/*",
    ".DS_Store",
    "id_ed25519",
    "id_ed25519*",
)
TICKET_RE = re.compile(r"^ticket-[0-9]{3,}$")


def _load_record(root: pathlib.Path, jsonl_path: pathlib.Path) -> dict[str, Any]:
    for raw in jsonl_path.read_text(encoding="utf-8").splitlines():
        if raw.strip():
            rec = json.loads(raw)
            rel_src = str(rec.get("source_dir", "."))
            rec["source_dir"] = str((root / rel_src).resolve())
            return rec
    raise RuntimeError(f"Empty deploy config: {jsonl_path}")


def _matches_exclude(rel_posix: str, name: str, patterns: list[str]) -> bool:
    parts = rel_posix.split("/")
    prefixes = ["/".join(parts[:i]) for i in range(1, len(parts) + 1)]
    for pat in patterns:
        if any(fnmatch.fnmatchcase(pref, pat) for pref in prefixes):
            return True
        if "/" not in pat and fnmatch.fnmatchcase(name, pat):
            return True
    return False


def _collect_files(source_dir: pathlib.Path, patterns: list[str]) -> list[tuple[pathlib.Path, str]]:
    collected: list[tuple[pathlib.Path, str]] = []
    for cur_root, dirnames, filenames in os.walk(source_dir, followlinks=False):
        cur_path = pathlib.Path(cur_root)
        rel_dir = "" if cur_path == source_dir else cur_path.relative_to(source_dir).as_posix()

        kept_dirs: list[str] = []
        for d in sorted(dirnames):
            d_path = cur_path / d
            if d_path.is_symlink():
                continue
            d_rel = f"{rel_dir}/{d}" if rel_dir else d
            if _matches_exclude(d_rel, d, patterns):
                continue
            kept_dirs.append(d)
        dirnames[:] = kept_dirs

        for fn in sorted(filenames):
            f_path = cur_path / fn
            if f_path.is_symlink():
                continue
            f_rel = f"{rel_dir}/{fn}" if rel_dir else fn
            if _matches_exclude(f_rel, fn, patterns):
                continue
            collected.append((f_path, f_rel))
    collected.sort(key=lambda item: item[1])
    return collected


def _build_archive(files: list[tuple[pathlib.Path, str]]) -> tuple[bytes, int]:
    buf = io.BytesIO()
    total_bytes = 0
    with tarfile.open(fileobj=buf, mode="w:gz", format=tarfile.PAX_FORMAT, compresslevel=6) as tf:
        for src, rel_posix in files:
            data = src.read_bytes()
            total_bytes += len(data)
            info = tarfile.TarInfo(name=rel_posix)
            info.size = len(data)
            info.mode = 0o644
            info.uid = 0
            info.gid = 0
            info.uname = "root"
            info.gname = "root"
            info.mtime = 0
            tf.addfile(info, io.BytesIO(data))
    payload = buf.getvalue()

    # Safety assertions before returning archive bytes
    verify_buf = io.BytesIO(payload)
    with tarfile.open(fileobj=verify_buf, mode="r:gz") as check_tf:
        for member in check_tf.getmembers():
            if member.issym() or member.islnk():
                raise RuntimeError(f"Unsafe link in archive: {member.name}")
            if member.name.startswith("/") or ".." in pathlib.PurePosixPath(member.name).parts:
                raise RuntimeError(f"Unsafe path in archive: {member.name}")
            if ".subactor" in pathlib.PurePosixPath(member.name).parts or member.name.startswith("id_ed25519"):
                raise RuntimeError(f"Forbidden secret/state path in archive: {member.name}")

    return payload, total_bytes


def _find_cert_tool() -> str:
    found = shutil.which("ecosys-ssh-cert")
    if found:
        return found
    candidate = pathlib.Path.home() / ".local" / "bin" / "ecosys-ssh-cert"
    if candidate.is_file() and os.access(candidate, os.X_OK):
        return str(candidate)
    raise RuntimeError("ecosys-ssh-cert not found in PATH or ~/.local/bin/ecosys-ssh-cert")


def _cleanup_empty_subactor(repo_root: pathlib.Path) -> None:
    for sub in (repo_root / ".subactor" / "recovery", repo_root / ".subactor"):
        try:
            if sub.is_dir() and not any(sub.iterdir()):
                sub.rmdir()
        except OSError:
            pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--repo-root",
        type=pathlib.Path,
        default=None,
        help="Repository root containing scripts/deploy.jsonl (default: CWD)",
    )
    parser.add_argument("--apply", action="store_true", help="Stream archive via rootless SSH CA deploy")
    parser.add_argument("--ticket", default=os.environ.get("TICKET", ""), help="Ticket ID (ticket-NNN)")
    parser.add_argument("--ttl", default="10m", help="Ephemeral certificate TTL (default: 10m)")
    args = parser.parse_args(argv)

    repo_root = (args.repo_root or pathlib.Path.cwd()).resolve()
    jsonl_path = repo_root / "scripts" / "deploy.jsonl"
    rec = _load_record(repo_root, jsonl_path)

    domain = str(rec.get("domain", "")).strip()
    source_dir = pathlib.Path(rec["source_dir"])
    patterns = list(ALWAYS_EXCLUDED) + [str(p) for p in (rec.get("exclude") or [])]

    files = _collect_files(source_dir, patterns)
    payload, bytes_total = _build_archive(files)
    payload_sha256 = hashlib.sha256(payload).hexdigest()
    rel_list = [rel for _, rel in files]

    if not args.apply:
        print(
            json.dumps(
                {
                    "ok": True,
                    "mode": "cert-dry-run",
                    "domain": domain,
                    "source_dir": str(source_dir),
                    "files_planned": len(rel_list),
                    "bytes_total": bytes_total,
                    "archive_bytes": len(payload),
                    "payload_sha256": payload_sha256,
                    "files": rel_list,
                },
                indent=2,
                ensure_ascii=False,
            )
        )
        return 0

    ticket = str(args.ticket or "").strip()
    if not TICKET_RE.fullmatch(ticket):
        print("Refusing cert-apply: provide --ticket ticket-NNN (e.g. --ticket ticket-002).", file=sys.stderr)
        return 2

    cert_tool = _find_cert_tool()
    target = os.environ.get("ECOSYS_SSH_TARGET", "deploy@prototypowanie.pl")
    cert_dir = repo_root / ".subactor" / "recovery" / f"ssh-cert-{os.getpid()}"

    try:
        subprocess.run(
            [
                cert_tool,
                "issue",
                "--domain",
                domain,
                "--action",
                "deploy",
                "--ticket",
                ticket,
                "--ttl",
                args.ttl,
                "--out",
                str(cert_dir),
            ],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        proc = subprocess.run(
            [
                "ssh",
                "-i",
                str(cert_dir / "id_ed25519"),
                "-o",
                f"CertificateFile={cert_dir / 'id_ed25519-cert.pub'}",
                "-o",
                "IdentitiesOnly=yes",
                "-o",
                "BatchMode=yes",
                target,
            ],
            input=payload,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        if proc.stdout:
            sys.stdout.buffer.write(proc.stdout)
        if proc.stderr:
            sys.stderr.buffer.write(proc.stderr)
        return proc.returncode
    finally:
        shutil.rmtree(cert_dir, ignore_errors=True)
        _cleanup_empty_subactor(repo_root)


if __name__ == "__main__":
    raise SystemExit(main())
