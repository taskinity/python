"""Tests for taskinity.deploy_cert canonical CLI."""

from __future__ import annotations

import json
import os
from pathlib import Path

from taskinity.deploy_cert import main


def _make_sample_repo(root: Path) -> Path:
    (root / "scripts").mkdir(parents=True)
    (root / "site").mkdir()
    (root / "site" / "index.html").write_text("<h1>hello</h1>\n", encoding="utf-8")
    (root / "site" / "app.css").write_text("body{}\n", encoding="utf-8")
    # Excluded entries
    (root / "site" / ".git").mkdir()
    (root / "site" / ".git" / "config").write_text("secret\n", encoding="utf-8")
    (root / "site" / ".subactor").mkdir()
    (root / "site" / ".subactor" / "token").write_text("leak\n", encoding="utf-8")
    (root / "site" / "id_ed25519").write_text("priv\n", encoding="utf-8")
    os.symlink(root / "site" / "index.html", root / "site" / "link.html")

    (root / "scripts" / "deploy.jsonl").write_text(
        json.dumps({"domain": "docs.taskinity.com", "source_dir": "site", "exclude": ["*.map"]}) + "\n",
        encoding="utf-8",
    )
    (root / "site" / "bundle.js.map").write_text("map\n", encoding="utf-8")
    return root


def test_dry_run_summary_and_exclusions(tmp_path: Path, capsys) -> None:
    repo = _make_sample_repo(tmp_path / "repo")
    rc = main(["--repo-root", str(repo)])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True
    assert out["mode"] == "cert-dry-run"
    assert out["domain"] == "docs.taskinity.com"
    assert out["files_planned"] == 2
    assert out["files"] == ["app.css", "index.html"]
    assert len(out["payload_sha256"]) == 64


def test_apply_rejects_missing_or_malformed_ticket(tmp_path: Path, capsys) -> None:
    repo = _make_sample_repo(tmp_path / "repo")
    assert main(["--repo-root", str(repo), "--apply"]) == 2
    assert "Refusing cert-apply" in capsys.readouterr().err
    assert main(["--repo-root", str(repo), "--apply", "--ticket", "bad-1"]) == 2
    assert "Refusing cert-apply" in capsys.readouterr().err
