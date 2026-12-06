# SPDX-License-Identifier: Apache-2.0
"""Universal registry of 18 Git & operational ticketing platforms mapped to Lockerless and Planfile."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import urlsplit


@dataclass(frozen=True)
class FieldBinding:
    field: str
    env_var: str
    required: bool = True


@dataclass(frozen=True)
class PlatformSpec:
    id: str
    name: str
    category: str  # git | operational | service_desk | generic
    default_entry: str
    default_origin: str
    origin_env_var: str | None
    fields: tuple[FieldBinding, ...]
    password_file_env: str | None = None
    url_env_var: str | None = None
    planfile_native_sync: bool = False
    supports_non_git: bool = True

    def normalized_origin(self, raw_origin: str | None = None) -> str:
        candidate = (raw_origin or os.environ.get(self.origin_env_var or "", "") or self.default_origin).strip()
        parts = urlsplit(candidate)
        loopback = parts.hostname in {"localhost", "127.0.0.1", "::1"}
        if (parts.scheme != "https" and not (parts.scheme == "http" and loopback)) or not parts.netloc:
            raise ValueError(f"Platform {self.id} requires an https:// origin (http only for loopback), got {candidate!r}")
        return f"{parts.scheme}://{parts.netloc.lower()}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "category": self.category,
            "default_entry": self.default_entry,
            "default_origin": self.default_origin,
            "env_vars": [b.env_var for b in self.fields] + ([self.password_file_env] if self.password_file_env else []),
            "planfile_native_sync": self.planfile_native_sync,
            "supports_non_git": self.supports_non_git,
        }


PLATFORMS: dict[str, PlatformSpec] = {
    # Git-linked platforms
    "github": PlatformSpec(
        id="github",
        name="GitHub",
        category="git",
        default_entry="github",
        default_origin="https://api.github.com",
        origin_env_var="GITHUB_API_URL",
        fields=(FieldBinding("api_key", "GITHUB_TOKEN"),),
        planfile_native_sync=True,
    ),
    "gitlab": PlatformSpec(
        id="gitlab",
        name="GitLab",
        category="git",
        default_entry="gitlab",
        default_origin="https://gitlab.com",
        origin_env_var="GITLAB_URL",
        url_env_var="GITLAB_URL",
        fields=(FieldBinding("api_key", "GITLAB_TOKEN"),),
        planfile_native_sync=True,
    ),
    "onedev": PlatformSpec(
        id="onedev",
        name="OneDev",
        category="git",
        default_entry="onedev",
        default_origin="https://onedev.local",
        origin_env_var="ONEDEV_ORIGIN",
        url_env_var="ONEDEV_URL",
        fields=(
            FieldBinding("username", "ONEDEV_USER", required=False),
            FieldBinding("password", "ONEDEV_PASSWORD"),
        ),
        password_file_env="ONEDEV_PASSWORD_FILE",
        planfile_native_sync=True,
    ),
    "gitea": PlatformSpec(
        id="gitea",
        name="Gitea / Forgejo",
        category="git",
        default_entry="gitea",
        default_origin="https://gitea.local",
        origin_env_var="GITEA_URL",
        url_env_var="GITEA_URL",
        fields=(FieldBinding("api_key", "GITEA_TOKEN"),),
    ),
    "bitbucket": PlatformSpec(
        id="bitbucket",
        name="Bitbucket",
        category="git",
        default_entry="bitbucket",
        default_origin="https://api.bitbucket.org",
        origin_env_var="BITBUCKET_URL",
        fields=(
            FieldBinding("username", "BITBUCKET_USERNAME", required=False),
            FieldBinding("api_key", "BITBUCKET_TOKEN"),
        ),
    ),
    # Operational / PM platforms
    "jira": PlatformSpec(
        id="jira",
        name="Jira",
        category="operational",
        default_entry="jira",
        default_origin="https://your-domain.atlassian.net",
        origin_env_var="JIRA_URL",
        url_env_var="JIRA_URL",
        fields=(
            FieldBinding("username", "JIRA_EMAIL", required=False),
            FieldBinding("api_key", "JIRA_TOKEN"),
        ),
        planfile_native_sync=True,
    ),
    "linear": PlatformSpec(
        id="linear",
        name="Linear",
        category="operational",
        default_entry="linear",
        default_origin="https://api.linear.app",
        origin_env_var="LINEAR_API_URL",
        fields=(FieldBinding("api_key", "LINEAR_API_KEY"),),
    ),
    "trello": PlatformSpec(
        id="trello",
        name="Trello",
        category="operational",
        default_entry="trello",
        default_origin="https://api.trello.com",
        origin_env_var="TRELLO_URL",
        fields=(
            FieldBinding("username", "TRELLO_API_KEY", required=False),
            FieldBinding("api_key", "TRELLO_TOKEN"),
        ),
    ),
    "asana": PlatformSpec(
        id="asana",
        name="Asana",
        category="operational",
        default_entry="asana",
        default_origin="https://app.asana.com",
        origin_env_var="ASANA_URL",
        fields=(FieldBinding("api_key", "ASANA_TOKEN"),),
    ),
    "clickup": PlatformSpec(
        id="clickup",
        name="ClickUp",
        category="operational",
        default_entry="clickup",
        default_origin="https://api.clickup.com",
        origin_env_var="CLICKUP_URL",
        fields=(FieldBinding("api_key", "CLICKUP_TOKEN"),),
    ),
    "youtrack": PlatformSpec(
        id="youtrack",
        name="YouTrack",
        category="operational",
        default_entry="youtrack",
        default_origin="https://youtrack.local",
        origin_env_var="YOUTRACK_URL",
        url_env_var="YOUTRACK_URL",
        fields=(FieldBinding("api_key", "YOUTRACK_TOKEN"),),
    ),
    "redmine": PlatformSpec(
        id="redmine",
        name="Redmine",
        category="operational",
        default_entry="redmine",
        default_origin="https://redmine.local",
        origin_env_var="REDMINE_URL",
        url_env_var="REDMINE_URL",
        fields=(FieldBinding("api_key", "REDMINE_API_KEY"),),
    ),
    "monday": PlatformSpec(
        id="monday",
        name="monday.com",
        category="operational",
        default_entry="monday",
        default_origin="https://api.monday.com",
        origin_env_var="MONDAY_URL",
        fields=(FieldBinding("api_key", "MONDAY_API_TOKEN"),),
    ),
    "notion": PlatformSpec(
        id="notion",
        name="Notion Tasks",
        category="operational",
        default_entry="notion",
        default_origin="https://api.notion.com",
        origin_env_var="NOTION_URL",
        fields=(FieldBinding("api_key", "NOTION_TOKEN"),),
    ),
    # Service Desk / Enterprise
    "zendesk": PlatformSpec(
        id="zendesk",
        name="Zendesk",
        category="service_desk",
        default_entry="zendesk",
        default_origin="https://your-domain.zendesk.com",
        origin_env_var="ZENDESK_URL",
        url_env_var="ZENDESK_URL",
        fields=(
            FieldBinding("username", "ZENDESK_EMAIL", required=False),
            FieldBinding("api_key", "ZENDESK_API_TOKEN"),
        ),
    ),
    "freshdesk": PlatformSpec(
        id="freshdesk",
        name="Freshdesk",
        category="service_desk",
        default_entry="freshdesk",
        default_origin="https://your-domain.freshdesk.com",
        origin_env_var="FRESHDESK_URL",
        url_env_var="FRESHDESK_URL",
        fields=(FieldBinding("api_key", "FRESHDESK_API_KEY"),),
    ),
    "servicenow": PlatformSpec(
        id="servicenow",
        name="ServiceNow",
        category="service_desk",
        default_entry="servicenow",
        default_origin="https://instance.service-now.com",
        origin_env_var="SERVICENOW_URL",
        url_env_var="SERVICENOW_URL",
        fields=(
            FieldBinding("username", "SERVICENOW_USER", required=False),
            FieldBinding("password", "SERVICENOW_PASSWORD"),
        ),
    ),
    # Generic HTTP / JSON
    "generic": PlatformSpec(
        id="generic",
        name="Generic REST / Planfile HTTP",
        category="generic",
        default_entry="generic",
        default_origin="https://tickets.local",
        origin_env_var="TASKINITY_GENERIC_URL",
        url_env_var="TASKINITY_GENERIC_URL",
        fields=(FieldBinding("api_key", "TASKINITY_GENERIC_TOKEN"),),
    ),
}


def list_platforms(category: str | None = None) -> list[dict[str, Any]]:
    cat = (category or "").strip().lower()
    items = [
        spec.to_dict()
        for spec in PLATFORMS.values()
        if not cat or cat == "all" or spec.category == cat
    ]
    return items


def load_platform_overrides(config_path: str | Path | None = None) -> dict[str, dict[str, Any]]:
    """Load optional multi-account / custom-origin overrides from JSON (taskinity-lockerless.json)."""
    candidate = config_path or os.environ.get("TASKINITY_LOCKERLESS_CONFIG")
    if candidate is None:
        default_file = Path("taskinity-lockerless.json")
        if not default_file.is_file():
            return {}
        candidate = default_file
    path = Path(candidate)
    if not path.is_file():
        raise FileNotFoundError(f"Config file not found: {path}")
    data = json.loads(path.read_text(encoding="utf-8"))
    raw = data.get("providers", data) if isinstance(data, dict) else {}
    if not isinstance(raw, dict):
        return {}
    return {str(k).lower(): dict(v) for k, v in raw.items() if isinstance(v, dict)}


def resolve_platform_specs(
    names: list[str] | tuple[str, ...],
    overrides: Mapping[str, Mapping[str, Any]] | None = None,
) -> list[tuple[PlatformSpec, str, str]]:
    """Return [(PlatformSpec, entry_name, origin)] for requested platform or profile names."""
    overrides = overrides or {}
    resolved: list[tuple[PlatformSpec, str, str]] = []
    for raw_name in names:
        key = raw_name.strip().lower()
        if not key:
            continue
        ov = overrides.get(key, {})
        base_id = str(ov.get("provider", key)).strip().lower()
        if base_id not in PLATFORMS:
            supported = ", ".join(sorted(PLATFORMS))
            raise ValueError(f"Unsupported platform {raw_name!r}. Supported: {supported}")
        spec = PLATFORMS[base_id]
        entry = str(ov.get("entry") or ov.get("entry_name") or spec.default_entry).strip()
        origin = spec.normalized_origin(ov.get("origin"))
        resolved.append((spec, entry, origin))
    return resolved
