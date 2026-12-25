# SPDX-License-Identifier: Apache-2.0
"""Canonical [domain]/[org]/[project] workspace layout for operational (non-Git) & Git projects."""

from __future__ import annotations

import json
import os
import re
import subprocess
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .planfile_bridge import PlanfileUnavailableError, init_store, list_tickets

_SEGMENT_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_DOMAIN_RE = re.compile(r"^[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?$")
_SCP_RE = re.compile(r"^(?:[^@/\s]+@)?([A-Za-z0-9.-]+):(.+)$")
_SKIP_SCAN_DIRS = {".git", "node_modules", ".venv", "venv", ".worktrees", "__pycache__", ".pytest_cache", ".planfile"}

_GIT_PROVIDERS = {"github", "gitlab", "gitea", "bitbucket", "onedev"}


@dataclass(frozen=True)
class ProjectCoordinate:
    domain: str
    org: str
    project: str

    @property
    def canonical_path(self) -> str:
        return f"{self.domain}/{self.org}/{self.project}"

    @property
    def detected_provider(self) -> str:
        d = self.domain.lower()
        if "github" in d:
            return "github"
        if "gitlab" in d:
            return "gitlab"
        if "gitea" in d or "forgejo" in d:
            return "gitea"
        if "bitbucket" in d:
            return "bitbucket"
        if "onedev" in d:
            return "onedev"
        if "atlassian.net" in d or "jira" in d:
            return "jira"
        if "linear.app" in d:
            return "linear"
        if "trello" in d:
            return "trello"
        if "asana" in d:
            return "asana"
        if "clickup" in d:
            return "clickup"
        if "youtrack" in d:
            return "youtrack"
        if "redmine" in d:
            return "redmine"
        if "monday" in d:
            return "monday"
        if "notion" in d:
            return "notion"
        if "zendesk" in d:
            return "zendesk"
        if "freshdesk" in d:
            return "freshdesk"
        if "service-now" in d or "servicenow" in d:
            return "servicenow"
        return "operational"

    @property
    def default_project_kind(self) -> str:
        return "git" if self.detected_provider in _GIT_PROVIDERS else "operational"

    @property
    def lockerless_origin(self) -> str:
        d = self.domain.lower()
        if d == "github.com":
            return "https://api.github.com"
        if d == "linear.app":
            return "https://api.linear.app"
        if d == "trello.com":
            return "https://api.trello.com"
        return f"https://{d}"

    def web_url(self, base: str = "https://taskinity.com") -> str:
        return f"{base.rstrip('/')}/{self.canonical_path}"


def _validate_segment(seg: str, *, label: str) -> str:
    cleaned = seg.strip()
    if not cleaned or cleaned in {".", ".."} or "\\" in cleaned or not _SEGMENT_RE.fullmatch(cleaned):
        raise ValueError(f"Invalid {label} segment: {seg!r}")
    return cleaned


def parse_coordinate(raw: str) -> ProjectCoordinate:
    """Parse HTTPS/SSH/SCP URLs or canonical domain/org/project paths into ProjectCoordinate."""
    text = (raw or "").strip()
    if not text or any(ord(c) < 32 for c in text) or "\\" in text:
        raise ValueError(f"Invalid project coordinate: {raw!r}")

    domain = ""
    raw_path = ""

    if "://" in text:
        parsed = urlsplit(text)
        if not parsed.hostname:
            raise ValueError(f"Missing host in project URL: {raw!r}")
        domain = parsed.hostname.lower()
        raw_path = parsed.path
    else:
        scp = _SCP_RE.fullmatch(text)
        if scp and "/" not in text.split(":", 1)[0]:
            domain = scp.group(1).lower()
            raw_path = scp.group(2)
        else:
            parts = [p for p in text.strip("/").split("/") if p != ""]
            if len(parts) < 3:
                raise ValueError(f"Expected <domain>/<org>/<project>, got: {raw!r}")
            domain = parts[0].split(":", 1)[0].lower()
            raw_path = "/".join(parts[1:])

    if not domain or domain in {".", ".."} or not _DOMAIN_RE.fullmatch(domain):
        raise ValueError(f"Invalid domain in coordinate: {domain!r}")

    path_parts = [p for p in raw_path.strip("/").split("/") if p != ""]
    if len(path_parts) < 2:
        raise ValueError(f"Expected <org>/<project> in {raw!r}")

    validated = [_validate_segment(p, label="path") for p in path_parts]
    project = validated[-1]
    if project.endswith(".git") and len(project) > 4:
        project = project[:-4]
    project = _validate_segment(project, label="project")
    org = "/".join(validated[:-1])
    return ProjectCoordinate(domain=domain, org=org, project=project)


def workspace_path(root: str | Path, coord: ProjectCoordinate | str) -> Path:
    resolved = coord if isinstance(coord, ProjectCoordinate) else parse_coordinate(coord)
    base = Path(root).expanduser()
    return base / resolved.domain / Path(*resolved.org.split("/")) / resolved.project


def assert_within_root(root: str | Path, target: str | Path) -> Path:
    base = Path(root).expanduser().resolve()
    resolved = Path(target).expanduser().resolve(strict=False)
    if resolved != base:
        resolved.relative_to(base)
    return resolved


def _git_query(repo: Path, *args: str) -> str:
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        return proc.stdout.strip() if proc.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def init_project(
    root: str | Path,
    coord: ProjectCoordinate | str,
    *,
    kind: str | None = None,
    provider: str | None = None,
    remote_ref: str | None = None,
    oqllm_route: str | None = None,
    description: str = "",
) -> dict[str, Any]:
    """Create <root>/<domain>/<org>/<project> with .planfile/ (works with or without .git)."""
    resolved = coord if isinstance(coord, ProjectCoordinate) else parse_coordinate(coord)
    project_dir = workspace_path(root, resolved)
    assert_within_root(root, project_dir)
    project_dir.mkdir(parents=True, exist_ok=True)

    effective_kind = (kind or resolved.default_project_kind).strip().lower()
    if effective_kind not in {"operational", "git", "hybrid"}:
        raise ValueError(f"Invalid project kind {kind!r}; expected operational, git, or hybrid")
    effective_provider = (provider or resolved.detected_provider).strip().lower()
    effective_route = oqllm_route or f"taskinity/{resolved.org}/{resolved.project}"

    store_info = init_store(project_dir)

    meta = {
        "schema": "taskinity.project/v1",
        "coordinate": resolved.canonical_path,
        "domain": resolved.domain,
        "org": resolved.org,
        "project": resolved.project,
        "kind": effective_kind,
        "provider": effective_provider,
        "remote_ref": remote_ref or f"{resolved.org}/{resolved.project}",
        "lockerless_origin": resolved.lockerless_origin,
        "oqllm_route": effective_route,
        "description": description,
        "web_url": resolved.web_url(),
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    (project_dir / "taskinity.project.json").write_text(
        json.dumps(meta, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )

    planfile_yaml = project_dir / "planfile.yaml"
    if not planfile_yaml.exists():
        planfile_yaml.write_text(
            "\n".join(
                [
                    f'project: "{resolved.canonical_path}"',
                    f'kind: "{effective_kind}"',
                    f'provider: "{effective_provider}"',
                    "integrations:",
                    f"  {effective_provider}:",
                    f'    origin: "{resolved.lockerless_origin}"',
                    f'    project_ref: "{meta["remote_ref"]}"',
                    "oqllm:",
                    f'  route: "{effective_route}"',
                    '  autonomy_mode: "suggest"',
                    "",
                ]
            ),
            encoding="utf-8",
        )

    return {
        "ok": True,
        "coordinate": resolved.canonical_path,
        "path": str(project_dir),
        "kind": effective_kind,
        "provider": effective_provider,
        "has_git": (project_dir / ".git").exists(),
        "has_planfile": (project_dir / ".planfile").exists(),
        "store": store_info,
        "meta": meta,
    }


def scan_workspace(root: str | Path) -> list[dict[str, Any]]:
    """Scan <root> without following symlinks for both Git repos and non-Git Planfile operational projects."""
    base = Path(root).expanduser().resolve()
    if not base.is_dir():
        raise FileNotFoundError(f"Workspace root does not exist: {base}")

    discovered: list[dict[str, Any]] = []
    for current, dirs, _files in os.walk(base, followlinks=False):
        cur_path = Path(current)
        has_git = (cur_path / ".git").is_dir() or (cur_path / ".git").is_file()
        has_planfile = (
            (cur_path / ".planfile").is_dir()
            or (cur_path / "planfile.yaml").is_file()
            or (cur_path / "taskinity.project.json").is_file()
        )
        if cur_path != base and (has_git or has_planfile):
            dirs[:] = []
            rel_parts = cur_path.relative_to(base).parts
            origin = _git_query(cur_path, "remote", "get-url", "origin") if has_git else ""
            branch = _git_query(cur_path, "rev-parse", "--abbrev-ref", "HEAD") if has_git else ""

            if len(rel_parts) >= 3 and ("." in rel_parts[0] or rel_parts[0] == "localhost"):
                layout = "domain-org-project"
                domain = rel_parts[0]
                org = "/".join(rel_parts[1:-1])
                project = rel_parts[-1]
            elif len(rel_parts) == 2:
                layout = "legacy-org-project"
                domain = ""
                org, project = rel_parts
            else:
                layout = "other"
                domain = ""
                org = ""
                project = rel_parts[-1] if rel_parts else cur_path.name

            meta: dict[str, Any] = {}
            meta_file = cur_path / "taskinity.project.json"
            if meta_file.is_file():
                try:
                    loaded = json.loads(meta_file.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        meta = loaded
                except (OSError, ValueError):
                    pass

            kind = "hybrid" if (has_git and has_planfile) else ("git" if has_git else "operational")
            if meta.get("kind") and not has_git:
                kind = str(meta["kind"])

            store_error = ""
            try:
                tickets = list_tickets(cur_path) if has_planfile else []
            except PlanfileUnavailableError:
                tickets, store_error = [], "planfile_unavailable"
            discovered.append(
                {
                    "path": str(cur_path),
                    "relative_path": "/".join(rel_parts),
                    "canonical_path": (
                        "/".join(rel_parts)
                        if layout == "domain-org-project"
                        else str(meta.get("coordinate") or "/".join(rel_parts))
                    ),
                    "layout": layout,
                    "domain": domain,
                    "org": org,
                    "project": project,
                    "project_kind": kind,
                    "has_git": has_git,
                    "has_planfile": has_planfile,
                    "provider": str(
                        meta.get("provider")
                        or (
                            parse_coordinate("/".join(rel_parts)).detected_provider
                            if layout == "domain-org-project"
                            else ("git" if has_git else "operational")
                        )
                    ),
                    "origin": origin,
                    "branch": branch,
                    "ticket_count": len(tickets),
                    "open_ticket_count": sum(1 for t in tickets if t.get("status") == "open"),
                    "oqllm_route": str(meta.get("oqllm_route") or ""),
                    **({"store_error": store_error} if store_error else {}),
                }
            )
            continue

        dirs[:] = sorted(
            d for d in dirs if d not in _SKIP_SCAN_DIRS and not d.startswith(".") and not (cur_path / d).is_symlink()
        )

    return sorted(discovered, key=lambda item: item["relative_path"])


def plan_migrate_legacy(
    source_root: str | Path,
    target_root: str | Path,
    *,
    default_domain: str = "ops.taskinity.com",
) -> list[dict[str, Any]]:
    """Read-only migration plan from <source_root>/<org>/<project> to <target_root>/<domain>/<org>/<project>."""
    items = scan_workspace(source_root)
    plan: list[dict[str, Any]] = []
    for item in items:
        if item["layout"] != "legacy-org-project":
            continue
        origin = item.get("origin", "")
        if origin:
            try:
                coord = parse_coordinate(origin)
            except ValueError:
                coord = parse_coordinate(f"{default_domain}/{item['org']}/{item['project']}")
        else:
            coord = parse_coordinate(f"{default_domain}/{item['org']}/{item['project']}")

        dest = workspace_path(target_root, coord)
        conflict = dest.exists()
        plan.append(
            {
                "source_path": item["path"],
                "project_kind": item["project_kind"],
                "origin": origin,
                "target_path": str(dest),
                "canonical_path": coord.canonical_path,
                "status": "conflict" if conflict else "ready",
                "conflict": conflict,
            }
        )
    return plan
