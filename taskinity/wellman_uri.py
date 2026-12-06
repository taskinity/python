# SPDX-License-Identifier: Apache-2.0
"""Wellman URI process adapter (proc://taskinity/...) returning uriprocess.invocation-result/v1."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .layout import assert_within_root, parse_coordinate, scan_workspace, workspace_path
from .oqllm_bridge import OQLLMClient, plan_ticket_process
from .planfile_bridge import list_tickets, process_queue
from .platforms import list_platforms

SUPPORTED_URIS = (
    "proc://taskinity/platforms/list",
    "proc://taskinity/workspace/resolve",
    "proc://taskinity/workspace/scan",
    "proc://taskinity/tickets/list",
    "proc://taskinity/processes/queue",
    "proc://taskinity/oqllm/plan",
)


def invoke_uri(
    uri: str,
    payload: dict[str, Any] | None = None,
    *,
    workspace_root: str | Path = ".",
    oqllm_client: OQLLMClient | None = None,
) -> dict[str, Any]:
    data = dict(payload or {})
    root = Path(workspace_root).expanduser().resolve()
    oqllm = oqllm_client or OQLLMClient()

    if uri == "proc://taskinity/platforms/list":
        res: Any = {"platforms": list_platforms(data.get("category"))}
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
    elif uri in {"proc://taskinity/tickets/list", "proc://taskinity/processes/queue", "proc://taskinity/oqllm/plan"}:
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

    return {
        "schema": "uriprocess.invocation-result/v1",
        "uri": uri,
        "ok": True,
        "result": res,
    }


def register_processes(workspace_root: str | Path = ".", oqllm_client: OQLLMClient | None = None) -> list[str]:
    """Optionally register proc://taskinity/... handlers into an installed Wellman URI registry."""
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
