# SPDX-License-Identifier: Apache-2.0
"""Which project and operation an authenticated PersonAuth subject may use over REST.

PersonAuth proves who is calling. It does not say what they may do here, so the
operator lists that in a grants file. The file is read again for every request:
removing a grant takes effect at once. Anything missing, expired or unreadable
means no access.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Mapping

from ._vendor.wellmanifest_scope import ScopeError, parse_project_path, parse_scope
from .layout import parse_coordinate
from .personauth import DEFAULT_ISSUER, PersonAuthError

GRANTS_SCHEMA = "taskinity.access-grants/v1"
_MAX_GRANTS_BYTES = 1_048_576

TICKETS_READ = "tickets.read"
TICKETS_PROPOSE = "tickets.propose"
TICKETS_PRIORITY = "tickets.priority"
TICKETS_WRITE = "tickets.write"
TICKETS_SYNC = "tickets.sync"
EVIDENCE_SUBMIT = "evidence.submit"
WORKSPACE_INIT = "workspace.init"
OQLLM_PLAN = "oqllm.plan"
OQLLM_ROUTE = "oqllm.route"

OPERATIONS = frozenset(
    {
        TICKETS_READ,
        TICKETS_PROPOSE,
        TICKETS_PRIORITY,
        TICKETS_WRITE,
        TICKETS_SYNC,
        EVIDENCE_SUBMIT,
        WORKSPACE_INIT,
        OQLLM_PLAN,
        OQLLM_ROUTE,
    }
)


def grants_path() -> Path:
    explicit = os.environ.get("TASKINITY_GRANTS_PATH", "").strip()
    if explicit:
        return Path(explicit).expanduser()
    base = os.environ.get("XDG_CONFIG_HOME")
    config_root = Path(base).expanduser() if base else (Path.home() / ".config")
    return config_root / "taskinity" / "grants.json"


def project_scope(target: str) -> str:
    """Canonical ``scope://<domain>/<org>/<project>`` of a project URL or path.

    The grammar comes from the pinned wellmanifest/scope standard. A project whose path is not a valid scope, for
    example ``github.com/Acme/My.App``, raises ``ScopeError``: folding the name would let two projects share a scope.
    """
    scope = parse_project_path(parse_coordinate(target).canonical_path)
    if scope.workspace is not None:
        # gitlab.com/a/b/c is project c of the nested group a/b, not workspace c of project a/b.
        raise ScopeError("SCOPE-PATH-001", "a nested group has no project scope")
    return str(scope)


def _forbidden(message: str) -> PersonAuthError:
    return PersonAuthError(message, status=403, error="insufficient_scope")


def _invalid(message: str) -> PersonAuthError:
    return PersonAuthError(message, status=401, error="invalid_token")


def _required_text(source: Mapping[str, Any], key: str) -> str:
    value = source.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{key} must be a non-empty string")
    return value.strip()


@dataclass(frozen=True)
class Grant:
    issuer: str
    subject: str
    scope: str
    operations: frozenset[str]
    expires_at: float | None = None

    @classmethod
    def parse(cls, raw: Any) -> Grant:
        if not isinstance(raw, dict):
            raise ValueError("grant must be an object")
        unknown = set(raw) - {"iss", "sub", "scope", "operations", "expires_at"}
        if unknown:
            raise ValueError(f"unknown grant fields: {sorted(unknown)}")
        operations = raw.get("operations")
        if not isinstance(operations, list) or not operations or not all(isinstance(op, str) for op in operations):
            raise ValueError("operations must be a non-empty list of names")
        if set(operations) - OPERATIONS:
            raise ValueError(f"unknown operations: {sorted(set(operations) - OPERATIONS)}")
        scope = _required_text(raw, "scope")
        parsed = parse_scope(scope)
        if str(parsed) != scope or parsed.workspace is not None:
            raise ValueError("scope must be canonical scope://<domain>/<org>/<project>")
        expires_at = None
        if raw.get("expires_at") is not None:
            moment = datetime.fromisoformat(_required_text(raw, "expires_at").replace("Z", "+00:00"))
            if moment.tzinfo is None:
                raise ValueError("expires_at must include a time zone")
            expires_at = moment.timestamp()
        return cls(
            issuer=_required_text(raw, "iss").rstrip("/"),
            subject=_required_text(raw, "sub"),
            scope=scope,
            operations=frozenset(operations),
            expires_at=expires_at,
        )


@dataclass(frozen=True)
class Access:
    """What one authenticated request may do."""

    grants: tuple[Grant, ...] = ()
    unrestricted: bool = False
    subject: str = ""

    @property
    def actor(self) -> str:
        """Name recorded in the ticket history."""
        return f"personauth:{self.subject}" if self.subject else "taskinity"

    def allows(self, operation: str, scope: str | None = None) -> bool:
        if self.unrestricted:
            return True
        return any(operation in grant.operations and scope in (None, grant.scope) for grant in self.grants)

    def require(self, operation: str, scope: str | None = None) -> None:
        if not self.allows(operation, scope):
            raise _forbidden(f"No active grant for {operation}" + (f" on {scope}" if scope else ""))

    def scope_of(self, target: str) -> str | None:
        """Scope of a project for ``allows`` and ``require``. The local operator needs none."""
        if self.unrestricted:
            return None
        try:
            return project_scope(target)
        except ScopeError:
            raise _forbidden("This project path is not a valid scope, so no grant can name it") from None


# Without --require-auth the loopback server acts for the local operator, as before.
LOCAL_OPERATOR = Access(unrestricted=True)


class AccessPolicy:
    def __init__(self, path: str | Path | None = None, *, now: Callable[[], float] = time.time) -> None:
        self.path = Path(path).expanduser() if path else grants_path()
        self.now = now

    def _load(self) -> tuple[str, frozenset[str], tuple[Grant, ...]]:
        try:
            with self.path.open("rb") as handle:
                raw = handle.read(_MAX_GRANTS_BYTES + 1)
            if len(raw) > _MAX_GRANTS_BYTES:
                raise ValueError("grants file is too large")
            data = json.loads(raw.decode("utf-8"))
            if not isinstance(data, dict) or data.get("schema") != GRANTS_SCHEMA:
                raise ValueError(f"schema must be {GRANTS_SCHEMA}")
            audiences = data.get("audiences")
            if not isinstance(audiences, list) or not all(isinstance(aud, str) and aud for aud in audiences):
                raise ValueError("audiences must be a list of client ids")
            if not isinstance(data.get("grants"), list):
                raise ValueError("grants must be a list")
            issuer = str(data.get("issuer") or DEFAULT_ISSUER).rstrip("/")
            return issuer, frozenset(audiences), tuple(Grant.parse(item) for item in data["grants"])
        except (OSError, ValueError):
            # The reason stays out of the response: it may quote the file.
            raise _forbidden("Access grants are missing or invalid on this server") from None

    def authorize(self, identity: Mapping[str, Any] | None) -> Access:
        """Check token claims and return the caller's active grants."""
        claims = identity if isinstance(identity, Mapping) else {}
        issuer, audiences, grants = self._load()
        now = self.now()

        subject = claims.get("sub")
        if not isinstance(subject, str) or not subject:
            raise _invalid("Token has no subject")
        if str(claims.get("iss") or "").rstrip("/") != issuer:
            raise _invalid("Token was issued by another issuer")
        audience = claims.get("aud")
        if not isinstance(audience, str) or audience not in audiences:
            raise _invalid("Token was issued for another audience")
        if claims.get("client_id") not in (None, audience):
            raise _invalid("Token audience and client do not match")
        expires = claims.get("exp")
        if isinstance(expires, bool) or not isinstance(expires, (int, float)) or expires <= now:
            raise _invalid("Token has expired")

        return Access(
            subject=subject,
            grants=tuple(
                grant
                for grant in grants
                if grant.issuer == issuer
                and grant.subject == subject
                and (grant.expires_at is None or grant.expires_at > now)
            ),
        )


def patch_operations(body: Mapping[str, Any]) -> set[str]:
    """Operations needed to apply a ticket PATCH body."""
    needed = set()
    if body.get("priority") is not None:
        needed.add(TICKETS_PRIORITY)
    if body.get("note"):
        needed.add(EVIDENCE_SUBMIT)
    if any(body.get(key) is not None for key in ("status", "title", "execution_state")):
        needed.add(TICKETS_WRITE)
    return needed or {TICKETS_WRITE}


def proposal_operations(body: Mapping[str, Any]) -> set[str]:
    """Operations needed to create a ticket: choosing how it runs takes more than proposing it."""
    needed = {TICKETS_PROPOSE}
    if body.get("labels") or body.get("uri_processes") or body.get("executor_kind") not in (None, "", "human"):
        needed.add(TICKETS_WRITE)
    if body.get("priority") not in (None, "", "normal"):
        needed.add(TICKETS_PRIORITY)
    return needed
