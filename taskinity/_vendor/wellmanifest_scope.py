"""Dependency-free Python reference parser and validator for wellmanifest/scope v0.7.0.

Addressing hierarchy:

    <domain>/<org>/<project>                              project path (3)
    <domain>/<org>/<project>/<workspace>                  workspace path (4)
    <domain>/<org>/<project>/<workspace>/<user>           user path (5)

    scope://<domain>/<org>/<project>                      project scope (3)
    scope://<domain>/<org>/<project>/<workspace>          workspace scope (4)
    scope://<domain>/<org>/<project>/<workspace>/<user>   user scope (5)

    service://<project scope>/<service>                   project service (4)
    service://<workspace scope>/<service>                 workspace service (5)
    service://<user scope>/<service>                      user service (6)

A service reference is always its scope URI plus one trailing `<service>` segment.

    device://<account>/<device>                           a person's computer

A device belongs to one PersonAuth account. It is not a scope tier and grants nothing.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import re
from typing import Any, Mapping

__all__ = [
    "DOMAIN_RE",
    "LABEL_RE",
    "PROJECT_PATH_RE",
    "SCOPE_RE",
    "SERVICE_RE",
    "AVAILABILITY",
    "REVISION_RE",
    "SECRET_KEYS",
    "SECRET_VALUE_PREFIXES",
    "ALLOWED_REF_FIELDS",
    "DEVICE_RE",
    "DeviceReference",
    "Scope",
    "ServiceReference",
    "ScopeError",
    "parse_scope",
    "parse_service_ref",
    "parse_device_ref",
    "parse_project_path",
    "assert_secret_free",
    "validate_project_tree",
    "validate_service_catalog",
    "validate_scope_binding",
    "AUDIENCES",
    "validate_visibility",
    "validate_export",
    "create_export",
    "check_export",
]

DOMAIN_PATTERN = r"[a-z0-9][a-z0-9.-]{0,62}"
LABEL_PATTERN = r"[a-z0-9][a-z0-9-]{0,62}"

DOMAIN_RE = re.compile(rf"^{DOMAIN_PATTERN}$")
LABEL_RE = re.compile(rf"^{LABEL_PATTERN}$")

# Status of a project entry; `available` is bound to one exact commit.
AVAILABILITY = frozenset({"available", "reference"})
REVISION_RE = re.compile(r"[0-9a-f]{40}")

# 3, 4 or 5 segments: project, workspace or user tier.
PROJECT_PATH_RE = re.compile(
    rf"^({DOMAIN_PATTERN})/({LABEL_PATTERN})/({LABEL_PATTERN})"
    rf"(?:/({LABEL_PATTERN})(?:/({LABEL_PATTERN}))?)?$"
)
SCOPE_RE = re.compile(
    rf"^scope://({DOMAIN_PATTERN})/({LABEL_PATTERN})/({LABEL_PATTERN})"
    rf"(?:/({LABEL_PATTERN})(?:/({LABEL_PATTERN}))?)?$"
)
# 4, 5 or 6 segments: a scope URI plus exactly one trailing service segment.
SERVICE_RE = re.compile(
    rf"^service://({DOMAIN_PATTERN})/({LABEL_PATTERN})/({LABEL_PATTERN})"
    rf"(?:/({LABEL_PATTERN}))?(?:/({LABEL_PATTERN}))?/({LABEL_PATTERN})$"
)

# The owner is the opaque PersonAuth subject, so an address reveals no name or e-mail.
DEVICE_RE = re.compile(rf"^device://(pa_[0-9a-f]{{24}})/({LABEL_PATTERN})$")

SECRET_KEYS = frozenset(
    {
        "cookie",
        "cookies",
        "credential",
        "credentials",
        "password",
        "privatekey",
        "private_key",
        "secret",
        "session_key",
        "token",
        "access_token",
        "refresh_token",
        "api_key",
    }
)

# Structural pointer fields that carry only {entry, field, origin} (no raw secret values).
ALLOWED_REF_FIELDS = frozenset(
    {
        "credential_refs",
        "derived_from_credential_ref",
        "derived_credential_ref",
    }
)

# Both runtimes ignore the same characters around a value. `str.strip()` and
# `String.trim()` differ, for example for U+FEFF and U+001C.
ADDRESS_SPACE = " \t\n\r\f\v"
SECRET_SPACE_RE = re.compile(r"^[\s\ufeff\x85\x1c-\x1f]+|[\s\ufeff\x85\x1c-\x1f]+$")

SECRET_VALUE_PREFIXES = (
    "pa_at_",
    "pa_sess_",
    "lk_svc_",
    "lk_sess_",
    "lk_exec_",
    "tmrcpt1.",
    "sk-ant-",
    "sk-",
)


# Readers of an export. A field that lists no audience is never exported.
AUDIENCES = frozenset({"client", "contractor"})
FIELD_RE = re.compile(r"[a-z][a-z0-9_]{0,63}")
GRANT_ID_RE = re.compile(r"[a-zA-Z0-9._:-]{4,128}")


class ScopeError(ValueError):
    """Structured error carrying a stable SCOPE-* diagnostic code."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


@dataclass(frozen=True)
class Scope:
    """One authority scope at the project, workspace or user tier.

    ``workspace`` and ``user`` are ``None`` when that tier is not addressed.
    The three top-level fields keep the v0.1 ``domain``/``org``/``project`` API.
    """

    domain: str
    org: str
    project: str
    workspace: str | None = None
    user: str | None = None

    @property
    def organization(self) -> str:
        return self.org

    @property
    def tier(self) -> str:
        if self.user is not None:
            return "user"
        if self.workspace is not None:
            return "workspace"
        return "project"

    @property
    def is_project(self) -> bool:
        return self.workspace is None

    @property
    def is_workspace(self) -> bool:
        return self.workspace is not None and self.user is None

    @property
    def is_user(self) -> bool:
        return self.user is not None

    @property
    def segments(self) -> tuple[str, ...]:
        parts = [self.domain, self.org, self.project]
        if self.workspace is not None:
            parts.append(self.workspace)
        if self.user is not None:
            parts.append(self.user)
        return tuple(parts)

    @property
    def path(self) -> str:
        """Full ``[domain]/[org]/[project](/[workspace](/[user]))`` path."""

        return "/".join(self.segments)

    @property
    def project_path(self) -> str:
        """The three-segment project path (always project tier)."""

        return f"{self.domain}/{self.org}/{self.project}"

    @property
    def uri(self) -> str:
        return f"scope://{self.path}"

    @property
    def project_scope(self) -> "Scope":
        return Scope(domain=self.domain, org=self.org, project=self.project)

    @property
    def workspace_scope(self) -> "Scope | None":
        if self.workspace is None:
            return None
        return Scope(
            domain=self.domain,
            org=self.org,
            project=self.project,
            workspace=self.workspace,
        )

    @property
    def parent(self) -> "Scope | None":
        """The next broader tier, or ``None`` for a project scope."""

        if self.user is not None:
            return self.workspace_scope
        if self.workspace is not None:
            return self.project_scope
        return None

    def is_ancestor_of(self, other: "Scope") -> bool:
        """True when ``other`` is this scope or a narrower descendant of it."""

        if not isinstance(other, Scope):
            return False
        own = self.segments
        theirs = other.segments
        return len(theirs) >= len(own) and theirs[: len(own)] == own

    def __lt__(self, other: object) -> bool:
        if not isinstance(other, Scope):
            return NotImplemented
        return self.path < other.path

    def __str__(self) -> str:
        return self.uri


@dataclass(frozen=True)
class ServiceReference:
    scope: Scope
    service: str

    @property
    def tier(self) -> str:
        return self.scope.tier

    def __lt__(self, other: object) -> bool:
        if not isinstance(other, ServiceReference):
            return NotImplemented
        return str(self) < str(other)

    def __str__(self) -> str:
        return f"service://{self.scope.path}/{self.service}"


@dataclass(frozen=True)
class DeviceReference:
    account: str
    device: str

    @property
    def uri(self) -> str:
        return f"device://{self.account}/{self.device}"

    def __str__(self) -> str:
        return self.uri


def _check_domain(domain: str, code: str) -> None:
    if ".." in domain or domain.endswith(".") or domain.endswith("-"):
        raise ScopeError(code, f"Invalid domain segment {domain!r}")


def _check_label(label: str, name: str, code: str) -> None:
    if label.endswith("-"):
        raise ScopeError(code, f"Invalid {name} segment {label!r}")


def _scope_from_groups(groups: tuple[str | None, ...], code: str) -> Scope:
    domain, org, project, workspace, user = groups
    _check_domain(domain or "", code)
    _check_label(org or "", "org", code)
    _check_label(project or "", "project", code)
    if workspace is not None:
        _check_label(workspace, "workspace", code)
    if user is not None:
        _check_label(user, "user", code)
    return Scope(
        domain=domain or "",
        org=org or "",
        project=project or "",
        workspace=workspace,
        user=user,
    )


def parse_scope(value: str) -> Scope:
    if not isinstance(value, str):
        raise ScopeError("SCOPE-URI-001", "Scope must be a string")
    text = value.strip(ADDRESS_SPACE)
    match = SCOPE_RE.fullmatch(text)
    if match is None:
        raise ScopeError(
            "SCOPE-URI-001",
            "Expected scope://<domain>/<org>/<project>"
            "[/<workspace>[/<user>]], got " + repr(value),
        )
    return _scope_from_groups(match.groups(), "SCOPE-URI-001")


def parse_service_ref(value: str) -> ServiceReference:
    if not isinstance(value, str):
        raise ScopeError("SCOPE-URI-002", "Service reference must be a string")
    text = value.strip(ADDRESS_SPACE)
    match = SERVICE_RE.fullmatch(text)
    if match is None:
        raise ScopeError(
            "SCOPE-URI-002",
            "Expected service://<domain>/<org>/<project>"
            "[/<workspace>[/<user>]]/<service>, got " + repr(value),
        )
    *scope_groups, service = match.groups()
    scope = _scope_from_groups(tuple(scope_groups), "SCOPE-URI-002")
    _check_label(service, "service", "SCOPE-URI-002")
    return ServiceReference(scope=scope, service=service)


def parse_device_ref(value: str) -> DeviceReference:
    if not isinstance(value, str):
        raise ScopeError("SCOPE-URI-003", "Device reference must be a string")
    match = DEVICE_RE.fullmatch(value.strip(ADDRESS_SPACE))
    if match is None:
        raise ScopeError(
            "SCOPE-URI-003",
            "Expected device://<PersonAuth sub>/<device>, got " + repr(value),
        )
    account, device = match.groups()
    _check_label(device, "device", "SCOPE-URI-003")
    return DeviceReference(account=account, device=device)


def parse_project_path(value: str) -> Scope:
    if not isinstance(value, str):
        raise ScopeError("SCOPE-PATH-001", "Project path must be a string")
    text = value.strip(ADDRESS_SPACE)
    if "://" in text or text.startswith("/") or text.endswith("/") or ".." in text.split("/"):
        raise ScopeError("SCOPE-PATH-001", f"Invalid project path {value!r}")
    match = PROJECT_PATH_RE.fullmatch(text)
    if match is None:
        raise ScopeError(
            "SCOPE-PATH-001",
            "Expected <domain>/<org>/<project>[/<workspace>[/<user>]], got " + repr(value),
        )
    return _scope_from_groups(match.groups(), "SCOPE-PATH-001")


def _is_forbidden_key(key: str) -> bool:
    normalized = SECRET_SPACE_RE.sub("", key).lower().replace("-", "_")
    if normalized in ALLOWED_REF_FIELDS:
        return False
    return (
        normalized in SECRET_KEYS
        or normalized.endswith("_token")
        or normalized.endswith("_secret")
        or normalized.endswith("_password")
        or normalized.endswith("_api_key")
    )


def assert_secret_free(obj: Any, path: str = "$") -> None:
    if isinstance(obj, Mapping):
        for key, value in obj.items():
            if not isinstance(key, str) or _is_forbidden_key(key):
                raise ScopeError(
                    "SCOPE-SECRET-001",
                    f"Forbidden secret key {key!r} at {path}",
                )
            assert_secret_free(value, f"{path}.{key}")
    elif isinstance(obj, (list, tuple)):
        for index, item in enumerate(obj):
            assert_secret_free(item, f"{path}[{index}]")
    elif isinstance(obj, str):
        stripped = SECRET_SPACE_RE.sub("", obj)
        for prefix in SECRET_VALUE_PREFIXES:
            if stripped.startswith(prefix):
                raise ScopeError(
                    "SCOPE-SECRET-001",
                    f"Secret-like token prefix {prefix!r} at {path}",
                )


def _validate_credential_ref(ref: Mapping[str, Any], path: str) -> tuple[str, str, str]:
    if not isinstance(ref, Mapping):
        raise ScopeError("SCOPE-SCHEMA-001", f"CredentialRef must be an object at {path}")
    entry = ref.get("entry")
    field = ref.get("field")
    origin = ref.get("origin")
    if not isinstance(entry, str) or not entry:
        raise ScopeError("SCOPE-SCHEMA-001", f"CredentialRef missing entry at {path}")
    if not isinstance(field, str) or field not in {"api_key", "username", "password"}:
        raise ScopeError("SCOPE-SCHEMA-001", f"CredentialRef invalid field {field!r} at {path}")
    if not isinstance(origin, str) or not origin.startswith("https://"):
        raise ScopeError("SCOPE-SCHEMA-001", f"CredentialRef requires https:// origin at {path}")
    return entry, field, origin


def _validate_services(
    services: Any,
    scope: Scope,
    path: str,
    require_list: bool = True,
) -> None:
    if services is None and not require_list:
        return
    if not isinstance(services, list):
        raise ScopeError("SCOPE-SCHEMA-001", f"services must be an array at {path}")
    for s_idx, svc in enumerate(services):
        if not isinstance(svc, Mapping):
            raise ScopeError("SCOPE-SCHEMA-001", f"service entry malformed at {path}[{s_idx}]")
        s_ref = parse_service_ref(svc.get("reference"))
        if s_ref.scope != scope:
            raise ScopeError(
                "SCOPE-BIND-001",
                f"service {s_ref} does not belong to scope {scope}",
            )
        src_ref = svc.get("derived_from_credential_ref")
        drv_ref = svc.get("derived_credential_ref")
        src_tuple = (
            _validate_credential_ref(src_ref, f"{path}[{s_idx}].derived_from_credential_ref")
            if src_ref is not None
            else None
        )
        drv_tuple = (
            _validate_credential_ref(drv_ref, f"{path}[{s_idx}].derived_credential_ref")
            if drv_ref is not None
            else None
        )
        if src_tuple is not None and drv_tuple is not None:
            if src_tuple[0] == drv_tuple[0] and src_tuple[2] == drv_tuple[2]:
                raise ScopeError(
                    "SCOPE-DERIVED-001",
                    f"derived service {s_ref} reuses source credential entry {src_tuple[0]!r}",
                )


def _validate_availability(node: Mapping[str, Any], path: str) -> None:
    """A project is `available` at one exact revision, or it is only a `reference`."""
    revision = node.get("revision")
    if "availability" in node:
        status = node["availability"]
        if not isinstance(status, str) or status not in AVAILABILITY:
            raise ScopeError("SCOPE-AVAIL-001", f"Unknown availability {status!r} at {path}")
        if status == "available":
            if not isinstance(revision, str) or REVISION_RE.fullmatch(revision) is None:
                raise ScopeError(
                    "SCOPE-AVAIL-001",
                    f"available project needs an exact commit revision at {path}",
                )
            return
    if "revision" in node:
        raise ScopeError(
            "SCOPE-AVAIL-001", f"revision requires availability 'available' at {path}"
        )


def _validate_users(users: Any, workspace_scope: Scope, path: str) -> None:
    if users is None:
        return
    if not isinstance(users, list):
        raise ScopeError("SCOPE-SCHEMA-001", f"users must be an array at {path}")
    for u_idx, u_node in enumerate(users):
        if not isinstance(u_node, Mapping):
            raise ScopeError("SCOPE-SCHEMA-001", "user entry malformed")
        user = u_node.get("user")
        if not isinstance(user, str):
            raise ScopeError("SCOPE-SCHEMA-001", "user must be a string")
        user_scope = parse_scope(u_node.get("scope"))
        user_path = parse_project_path(u_node.get("path"))
        if user_scope != user_path:
            raise ScopeError(
                "SCOPE-PATH-001",
                f"path {u_node.get('path')!r} != scope {u_node.get('scope')!r}",
            )
        expected = Scope(
            domain=workspace_scope.domain,
            org=workspace_scope.org,
            project=workspace_scope.project,
            workspace=workspace_scope.workspace,
            user=user,
        )
        if user_scope != expected or user_path != expected:
            raise ScopeError(
                "SCOPE-PATH-001",
                f"user {user!r} does not belong to workspace {workspace_scope.path}",
            )
        _validate_services(
            u_node.get("services"),
            user_scope,
            f"{path}.users[{u_idx}].services",
            require_list=False,
        )


def _validate_workspaces(workspaces: Any, project_scope: Scope, path: str) -> None:
    if workspaces is None:
        return
    if not isinstance(workspaces, list):
        raise ScopeError("SCOPE-SCHEMA-001", f"workspaces must be an array at {path}")
    for w_idx, w_node in enumerate(workspaces):
        if not isinstance(w_node, Mapping):
            raise ScopeError("SCOPE-SCHEMA-001", "workspace entry malformed")
        workspace = w_node.get("workspace")
        if not isinstance(workspace, str):
            raise ScopeError("SCOPE-SCHEMA-001", "workspace must be a string")
        workspace_scope = parse_scope(w_node.get("scope"))
        workspace_path = parse_project_path(w_node.get("path"))
        if workspace_scope != workspace_path:
            raise ScopeError(
                "SCOPE-PATH-001",
                f"path {w_node.get('path')!r} != scope {w_node.get('scope')!r}",
            )
        expected = Scope(
            domain=project_scope.domain,
            org=project_scope.org,
            project=project_scope.project,
            workspace=workspace,
        )
        if workspace_scope != expected or workspace_path != expected:
            raise ScopeError(
                "SCOPE-PATH-001",
                f"workspace {workspace!r} does not belong to project {project_scope.path}",
            )
        _validate_services(
            w_node.get("services"),
            workspace_scope,
            f"{path}.workspaces[{w_idx}].services",
            require_list=False,
        )
        _validate_users(w_node.get("users"), workspace_scope, f"{path}.workspaces[{w_idx}]")


def validate_project_tree(doc: Mapping[str, Any]) -> None:
    if not isinstance(doc, Mapping) or doc.get("schema") != "wellmanifest.scope/project-tree/v1":
        raise ScopeError("SCOPE-SCHEMA-001", "Expected schema 'wellmanifest.scope/project-tree/v1'")
    assert_secret_free(doc)
    domains = doc.get("domains")
    if not isinstance(domains, list):
        raise ScopeError("SCOPE-SCHEMA-001", "domains must be an array")
    for d_node in domains:
        if not isinstance(d_node, Mapping) or not isinstance(d_node.get("domain"), str):
            raise ScopeError("SCOPE-SCHEMA-001", "domain entry malformed")
        domain = d_node["domain"]
        orgs = d_node.get("orgs")
        if not isinstance(orgs, list):
            raise ScopeError("SCOPE-SCHEMA-001", f"orgs must be an array for domain {domain}")
        for o_node in orgs:
            if not isinstance(o_node, Mapping) or not isinstance(o_node.get("org"), str):
                raise ScopeError("SCOPE-SCHEMA-001", "org entry malformed")
            org = o_node["org"]
            projects = o_node.get("projects")
            if not isinstance(projects, list):
                raise ScopeError("SCOPE-SCHEMA-001", f"projects must be an array for {domain}/{org}")
            for p_node in projects:
                if not isinstance(p_node, Mapping):
                    raise ScopeError("SCOPE-SCHEMA-001", "project entry malformed")
                scope = parse_scope(p_node.get("scope"))
                path_scope = parse_project_path(p_node.get("path"))
                if scope != path_scope:
                    raise ScopeError("SCOPE-PATH-001", f"path {p_node.get('path')!r} != scope {p_node.get('scope')!r}")
                if scope.tier != "project":
                    raise ScopeError(
                        "SCOPE-PATH-001",
                        f"project entry {scope} must be a project scope with 3 segments",
                    )
                if p_node.get("domain") != domain or p_node.get("org") != org or p_node.get("project") != scope.project:
                    raise ScopeError("SCOPE-PATH-001", "project domain/org/project fields mismatch tree placement")
                if scope.domain != domain or scope.org != org:
                    raise ScopeError("SCOPE-PATH-001", "scope URI mismatches parent domain/org node")
                _validate_availability(p_node, f"$.{scope.project_path}")
                credential_refs = p_node.get("credential_refs", [])
                if not isinstance(credential_refs, list):
                    raise ScopeError("SCOPE-SCHEMA-001", "credential_refs must be an array")
                for idx, cref in enumerate(credential_refs):
                    _validate_credential_ref(cref, f"$.{scope.project_path}.credential_refs[{idx}]")
                _validate_services(
                    p_node.get("services"),
                    scope,
                    f"$.{scope.project_path}.services",
                    require_list=False,
                )
                _validate_workspaces(
                    p_node.get("workspaces"),
                    scope,
                    f"$.{scope.project_path}",
                )


def validate_service_catalog(doc: Mapping[str, Any]) -> None:
    if not isinstance(doc, Mapping) or doc.get("schema") not in {
        "wellmanifest.scope/service-catalog/v1",
        "prepanel.service-catalog/v1",
    }:
        raise ScopeError("SCOPE-SCHEMA-001", "Invalid service catalog schema")
    assert_secret_free(doc)
    services = doc.get("services")
    if not isinstance(services, list):
        raise ScopeError("SCOPE-SCHEMA-001", "services must be an array")
    seen: set[str] = set()
    for svc in services:
        if not isinstance(svc, Mapping):
            raise ScopeError("SCOPE-SCHEMA-001", "service entry must be an object")
        s_ref = parse_service_ref(svc.get("reference"))
        key = str(s_ref)
        if key in seen:
            raise ScopeError("SCOPE-SCHEMA-001", f"Duplicate service reference {key}")
        seen.add(key)


def validate_scope_binding(doc: Mapping[str, Any]) -> None:
    if not isinstance(doc, Mapping) or doc.get("schema") != "wellmanifest.scope/binding/v1":
        raise ScopeError("SCOPE-SCHEMA-001", "Expected schema 'wellmanifest.scope/binding/v1'")
    assert_secret_free(doc)
    top_scope = parse_scope(doc.get("scope"))
    for section in ("custody", "runtime", "delivery"):
        block = doc.get(section)
        if not isinstance(block, Mapping):
            raise ScopeError("SCOPE-SCHEMA-001", f"Missing {section} block")
        block_scope = parse_scope(block.get("scope"))
        if block_scope != top_scope:
            raise ScopeError(
                "SCOPE-BIND-001",
                f"{section}.scope ({block_scope}) differs from binding scope ({top_scope})",
            )
    runtime = doc["runtime"]
    if "device_ref" in runtime:
        device = parse_device_ref(runtime["device_ref"])
        identity = doc.get("identity")
        if not isinstance(identity, Mapping) or identity.get("sub") != device.account:
            raise ScopeError(
                "SCOPE-DEVICE-001",
                f"runtime.device_ref ({device}) does not belong to identity.sub",
            )
    elif not isinstance(runtime.get("vm_id"), str):
        raise ScopeError("SCOPE-SCHEMA-001", "runtime requires vm_id, device_ref or both")
    s_ref = parse_service_ref(doc["delivery"].get("service_ref"))
    if not s_ref.scope.is_ancestor_of(top_scope):
        raise ScopeError(
            "SCOPE-BIND-001",
            f"delivery.service_ref ({s_ref}) belongs to {s_ref.scope}, expected {top_scope} or an ancestor",
        )
    consumer = doc.get("consumer")
    if consumer is not None:
        if not isinstance(consumer, Mapping):
            raise ScopeError("SCOPE-SCHEMA-001", "consumer must be an object")
        c_scope = parse_scope(consumer.get("scope"))
        if c_scope != top_scope:
            raise ScopeError(
                "SCOPE-BIND-001",
                f"consumer.scope ({c_scope}) differs from binding scope ({top_scope})",
            )


def _exact_fields(doc: Any, schema: str, fields: set[str], code: str) -> None:
    if not isinstance(doc, Mapping) or doc.get("schema") != schema:
        raise ScopeError("SCOPE-SCHEMA-001", f"Expected schema {schema!r}")
    if set(doc) != fields:
        raise ScopeError(code, f"{schema} needs exactly the fields {sorted(fields)}")


def _check_audience(audience: Any, code: str) -> None:
    if not isinstance(audience, str) or audience not in AUDIENCES:
        raise ScopeError(code, f"Unknown audience {audience!r}")


def validate_visibility(doc: Mapping[str, Any]) -> None:
    """The owner's private list of who may read each field of a record."""
    code = "SCOPE-VISIBILITY-001"
    _exact_fields(doc, "wellmanifest.scope/visibility/v1", {"schema", "scope", "fields"}, code)
    parse_scope(doc["scope"])
    fields = doc["fields"]
    if not isinstance(fields, Mapping) or not fields:
        raise ScopeError(code, "fields must be a non-empty object")
    for name, audiences in fields.items():
        if not isinstance(name, str) or FIELD_RE.fullmatch(name) is None:
            raise ScopeError(code, f"Invalid field name {name!r}")
        if not isinstance(audiences, list):
            raise ScopeError(code, f"Audiences of {name!r} must be an array")
        for audience in audiences:
            _check_audience(audience, code)
        if len(set(audiences)) != len(audiences):
            raise ScopeError(code, f"Duplicate audience of {name!r}")


def validate_export(doc: Mapping[str, Any]) -> None:
    """Check the form of an export. Only `check_export` can find a private field."""
    schema = "wellmanifest.scope/export/v1"
    if isinstance(doc, Mapping) and doc.get("schema") == schema and "grant_id" not in doc:
        raise ScopeError("SCOPE-GRANT-001", "An export names the grant that allowed it")
    _exact_fields(doc, schema, {"schema", "scope", "audience", "grant_id", "data"}, "SCOPE-SCHEMA-001")
    parse_scope(doc["scope"])
    _check_audience(doc["audience"], "SCOPE-SCHEMA-001")
    if not isinstance(doc["grant_id"], str) or GRANT_ID_RE.fullmatch(doc["grant_id"]) is None:
        raise ScopeError("SCOPE-GRANT-001", "Invalid grant_id")
    if not isinstance(doc["data"], Mapping):
        raise ScopeError("SCOPE-SCHEMA-001", "data must be an object")
    assert_secret_free(doc)


def _visible(value: Any, fields: Mapping[str, Any], audience: str, path: str) -> Any:
    """Copy a value without the fields that the audience may not read."""
    if isinstance(value, Mapping):
        result = {}
        for name, item in value.items():
            if name not in fields:
                raise ScopeError("SCOPE-VISIBILITY-001", f"Unclassified field {name!r} at {path}")
            if audience in fields[name]:
                result[name] = _visible(item, fields, audience, f"{path}.{name}")
        return result
    if isinstance(value, (list, tuple)):
        return [_visible(item, fields, audience, f"{path}[{i}]") for i, item in enumerate(value)]
    return value


def _visibility_fields(visibility: Mapping[str, Any], scope: Scope) -> Mapping[str, Any]:
    validate_visibility(visibility)
    if not parse_scope(visibility["scope"]).is_ancestor_of(scope):
        raise ScopeError(
            "SCOPE-VISIBILITY-001", f"Visibility of {visibility['scope']} does not cover {scope}"
        )
    return visibility["fields"]


def _check_grant(grant: Any, scope: Scope, audience: str, now: datetime) -> str:
    code = "SCOPE-GRANT-001"
    if not isinstance(grant, Mapping):
        raise ScopeError(code, "An export needs a grant; a scope URI is not one")
    expected = {"scope": scope.uri, "audience": audience, "operation": "export"}
    for claim, value in expected.items():
        if grant.get(claim) != value:
            raise ScopeError(code, f"Grant {claim} is {grant.get(claim)!r}, expected {value!r}")
    grant_id = grant.get("grant_id")
    if not isinstance(grant_id, str) or GRANT_ID_RE.fullmatch(grant_id) is None:
        raise ScopeError(code, "Grant has no valid grant_id")
    try:
        expiry = datetime.strptime(grant.get("expires_at"), "%Y-%m-%dT%H:%M:%SZ")
    except (TypeError, ValueError):
        raise ScopeError(code, "Grant expires_at must be a UTC time such as 2026-12-24T10:00:00Z") from None
    if expiry.replace(tzinfo=timezone.utc) <= now:
        raise ScopeError(code, f"Grant {grant_id} has expired")
    return grant_id


def create_export(
    record: Mapping[str, Any],
    *,
    scope: str,
    audience: str,
    visibility: Mapping[str, Any],
    grant: Any,
    now: datetime,
) -> dict[str, Any]:
    """Export the fields of a record that one audience may read.

    `scope` selects, `grant` allows and `visibility` filters; none replaces another.
    The caller verifies with the issuer that the grant is genuine and not revoked.
    `now` is an aware datetime.
    """
    selected = parse_scope(scope)
    _check_audience(audience, "SCOPE-GRANT-001")
    grant_id = _check_grant(grant, selected, audience, now)
    fields = _visibility_fields(visibility, selected)
    if not isinstance(record, Mapping):
        raise ScopeError("SCOPE-SCHEMA-001", "record must be an object")
    document = {
        "schema": "wellmanifest.scope/export/v1",
        "scope": selected.uri,
        "audience": audience,
        "grant_id": grant_id,
        "data": _visible(record, fields, audience, "$"),
    }
    validate_export(document)
    return document


def check_export(doc: Mapping[str, Any], visibility: Mapping[str, Any]) -> None:
    """Prove that an export holds only fields that its audience may read."""
    validate_export(doc)
    fields = _visibility_fields(visibility, parse_scope(doc["scope"]))
    if _visible(doc["data"], fields, doc["audience"], "$") != doc["data"]:
        raise ScopeError(
            "SCOPE-VISIBILITY-001", f"Export holds a field that is not visible to {doc['audience']}"
        )
