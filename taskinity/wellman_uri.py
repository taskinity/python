# SPDX-License-Identifier: Apache-2.0
"""Wellman URI & URI Bus process adapter (proc://taskinity/... and proc://uribus/...)."""

from __future__ import annotations

import json
import os
import re
import secrets
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .layout import assert_within_root, parse_coordinate, scan_workspace, workspace_path
from .oqllm_bridge import OQLLMClient, plan_ticket_process
from .planfile_bridge import list_tickets, process_queue
from .platforms import list_platforms

SUPPORTED_URIS = (
    "proc://uribus/system/ping",
    "proc://uribus/metrics/plan-to-log",
    "proc://taskinity/platforms/list",
    "proc://taskinity/workspace/resolve",
    "proc://taskinity/workspace/scan",
    "proc://taskinity/tickets/list",
    "proc://taskinity/processes/queue",
    "proc://taskinity/oqllm/plan",
    "proc://taskinity/oqllm/route",
)
FORBIDDEN_URIS = frozenset({"proc://uribus/brief/get"})
URIBUS_PROFILE_SCHEMA = "wellmanifest.logs/uribus-autonomy-profile/v1"
TRACE_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{4,96}$")
SECRET_KEY_PARTS = ("secret", "token", "password", "api_key", "private_key")


def new_trace_id(raw: str | None = None) -> str:
    candidate = str(raw or "").strip()
    if candidate and TRACE_ID_RE.fullmatch(candidate):
        return candidate
    return f"ub_{secrets.token_hex(8)}"


def new_span_id() -> str:
    return f"sp_{secrets.token_hex(6)}"


def redact_sensitive(obj: Any) -> Any:
    """Apply vaultRedactionDefault so no secret/token/password enters the URI Bus ledger."""
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            kl = str(k).lower()
            if any(part in kl for part in SECRET_KEY_PARTS):
                out[str(k)] = "[REDACTED]"
            else:
                out[str(k)] = redact_sensitive(v)
        return out
    if isinstance(obj, list):
        return [redact_sensitive(item) for item in obj]
    return obj


def resolve_ledger_path(ledger_path: str | Path | None = None, *, workspace_root: str | Path = ".") -> Path | None:
    raw = str(ledger_path or os.environ.get("TASKINITY_URIBUS_LEDGER") or "").strip()
    if not raw:
        return None
    p = Path(raw).expanduser()
    if not p.is_absolute():
        p = Path(workspace_root).expanduser().resolve() / p
    return p


def _append_ledger_event(
    ledger: Path | None,
    *,
    phase: str,
    uri: str,
    trace_id: str,
    span_id: str,
    status: str,
    detail: dict[str, Any],
) -> None:
    if ledger is None:
        return
    ledger.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "schema": "wellmanifest.logs/uribus-event/v1",
        "phase": phase,
        "uri": uri,
        "trace_id": trace_id,
        "span_id": span_id,
        "status": status,
        "detail": redact_sensitive(detail),
    }
    with ledger.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")


def compute_plan_to_log_metrics(ledger: Path | None, *, exclude_span_id: str | None = None) -> dict[str, Any]:
    if ledger is None or not ledger.is_file():
        return {"ledger_configured": ledger is not None, "plan_count": 0, "log_count": 0, "ratio": 1.0}
    plan_count = 0
    log_count = 0
    for line in ledger.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if exclude_span_id and row.get("span_id") == exclude_span_id:
            continue
        phase = row.get("phase")
        if phase == "plan":
            plan_count += 1
        elif phase == "log":
            log_count += 1
    ratio = 1.0 if plan_count == 0 and log_count == 0 else round(log_count / max(1, plan_count), 4)
    return {
        "ledger_configured": True,
        "ledger_path": str(ledger),
        "plan_count": plan_count,
        "log_count": log_count,
        "ratio": ratio,
    }


def invoke_uri(
    uri: str,
    payload: dict[str, Any] | None = None,
    *,
    workspace_root: str | Path = ".",
    oqllm_client: OQLLMClient | None = None,
    trace_id: str | None = None,
    ledger_path: str | Path | None = None,
) -> dict[str, Any]:
    if uri in FORBIDDEN_URIS:
        raise PermissionError(f"Forbidden URI Bus route per autonomy profile: {uri!r}")

    data = dict(payload or {})
    tid = new_trace_id(trace_id or data.get("trace_id") or os.environ.get("TASKINITY_URIBUS_TRACE_ID"))
    sid = new_span_id()
    root = Path(workspace_root).expanduser().resolve()
    ledger = resolve_ledger_path(ledger_path, workspace_root=root)

    _append_ledger_event(
        ledger,
        phase="plan",
        uri=uri,
        trace_id=tid,
        span_id=sid,
        status="planned",
        detail={"workspace_root": str(root), "payload": data},
    )

    oqllm = oqllm_client or OQLLMClient(trace_id=tid)
    try:
        if uri == "proc://uribus/system/ping":
            res: Any = {
                "bus": "uribus",
                "profile_schema": URIBUS_PROFILE_SCHEMA,
                "trace_id": tid,
                "bus_grants_execution_authority": False,
                "bus_grants_lease_authority": False,
                "bus_grants_merge_authority": False,
                "supported_uris": list(SUPPORTED_URIS),
            }
        elif uri == "proc://uribus/metrics/plan-to-log":
            res = compute_plan_to_log_metrics(ledger, exclude_span_id=sid)
        elif uri == "proc://taskinity/platforms/list":
            res = {"platforms": list_platforms(data.get("category"))}
        elif uri == "proc://taskinity/workspace/resolve":
            coord = parse_coordinate(str(data.get("target") or ""))
            res = {
                "canonical_path": coord.canonical_path,
                "local_path": str(workspace_path(root, coord)),
                "provider": coord.detected_provider,
                "default_kind": coord.default_project_kind,
            }
        elif uri == "proc://taskinity/workspace/scan":
            res = {"root": str(root), "workspaces": scan_workspace(root)}
        elif uri == "proc://taskinity/oqllm/route":
            query = str(data.get("query") or "")
            channel = str(data.get("channel") or "nl")
            res = oqllm.route(query, channel=channel, trace_id=tid)
        elif uri in {
            "proc://taskinity/tickets/list",
            "proc://taskinity/processes/queue",
            "proc://taskinity/oqllm/plan",
        }:
            coord = parse_coordinate(str(data.get("project") or ""))
            pdir = workspace_path(root, coord)
            assert_within_root(root, pdir)
            if not pdir.is_dir():
                raise FileNotFoundError(f"Project not found: {coord.canonical_path}")
            if uri == "proc://taskinity/tickets/list":
                res = {"project": coord.canonical_path, "tickets": list_tickets(pdir, status=data.get("status"))}
            elif uri == "proc://taskinity/processes/queue":
                res = {"project": coord.canonical_path, **process_queue(pdir)}
            else:
                res = plan_ticket_process(pdir, str(data.get("ticket_id") or ""), oqllm)
        else:
            raise ValueError(f"Unsupported Taskinity URI: {uri!r}")
    except Exception as exc:
        _append_ledger_event(
            ledger,
            phase="log",
            uri=uri,
            trace_id=tid,
            span_id=sid,
            status="error",
            detail={"error": type(exc).__name__, "message": str(exc)},
        )
        raise

    _append_ledger_event(
        ledger,
        phase="log",
        uri=uri,
        trace_id=tid,
        span_id=sid,
        status="ok",
        detail={"ok": True},
    )

    return {
        "schema": "uriprocess.invocation-result/v1",
        "uri": uri,
        "ok": True,
        "trace_id": tid,
        "span_id": sid,
        "plan_to_log_paired": ledger is not None,
        "result": res,
    }


def register_processes(workspace_root: str | Path = ".", oqllm_client: OQLLMClient | None = None) -> list[str]:
    """Optionally register proc://taskinity/... & proc://uribus/... handlers into Wellman URI."""
    try:
        from wellman import uri as wellman_uri  # type: ignore
    except ImportError:
        return []
    register = getattr(wellman_uri, "register", None)
    if callable(register):
        for target_uri in SUPPORTED_URIS:
            register(
                target_uri,
                lambda payload=None, _u=target_uri: invoke_uri(
                    _u, payload, workspace_root=workspace_root, oqllm_client=oqllm_client
                ),
            )
    return list(SUPPORTED_URIS)
