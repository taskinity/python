# SPDX-License-Identifier: Apache-2.0
"""Interactive & pipeable CLI shell for Taskinity ([domain]/[org]/[project], Planfile, OQLLM)."""

from __future__ import annotations

import json
import shlex
import sys
from pathlib import Path
from typing import Any, TextIO

from .layout import (
    assert_within_root,
    init_project,
    parse_coordinate,
    scan_workspace,
    workspace_path,
)
from .lockerless_bridge import build_lockerless_client, check_providers
from .oqllm_bridge import OQLLMClient, OQLLMError, orchestrate_queue, plan_ticket_process
from .personauth import load_token
from .planfile_bridge import (
    PlanfileUnavailableError,
    ask_natural_language,
    create_ticket,
    get_ticket,
    list_tickets,
    process_queue,
    sync_project,
    update_ticket,
)
from .platforms import list_platforms


def _parse_kv_tokens(tokens: list[str]) -> tuple[list[str], dict[str, str]]:
    positional: list[str] = []
    kv: dict[str, str] = {}
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok.startswith("--"):
            key = tok[2:].replace("-", "_")
            if i + 1 < len(tokens) and not tokens[i + 1].startswith("--"):
                kv[key] = tokens[i + 1]
                i += 2
                continue
            kv[key] = "true"
            i += 1
        elif "=" in tok:
            k, v = tok.split("=", 1)
            kv[k.strip()] = v.strip()
            i += 1
        else:
            positional.append(tok)
            i += 1
    return positional, kv


def run_shell(
    workspace_root: str | Path = ".",
    *,
    current_project: str | None = None,
    oqllm_client: OQLLMClient | None = None,
    lockerless_client: Any | None = None,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    in_stream = stdin or sys.stdin
    out_stream = stdout or sys.stdout
    err_stream = stderr or sys.stderr
    root = Path(workspace_root).expanduser().resolve()
    interactive = hasattr(in_stream, "isatty") and in_stream.isatty()

    active_coord = current_project
    oqllm = oqllm_client or OQLLMClient()

    def _emit(payload: dict[str, Any]) -> None:
        out_stream.write(json.dumps(payload, ensure_ascii=False) + "\n")
        out_stream.flush()

    def _require_project_dir() -> Path:
        if not active_coord:
            raise ValueError("No active project. Use: use <domain/org/project> or init <domain/org/project>")
        coord = parse_coordinate(active_coord)
        target = workspace_path(root, coord)
        assert_within_root(root, target)
        if not target.is_dir():
            raise FileNotFoundError(f"Project directory does not exist: {coord.canonical_path}")
        return target

    if interactive:
        err_stream.write(
            "Taskinity Shell. Commands: help, projects, use <coord>, init <coord>, tickets, create, update, queue, sync, plan, oqllm, ask, /exit\n"
        )
        err_stream.flush()

    had_error = False
    while True:
        if interactive:
            label = active_coord or "."
            err_stream.write(f"taskinity[{label}]> ")
            err_stream.flush()

        line = in_stream.readline()
        if not line:
            break
        raw = line.strip()
        if not raw:
            continue
        if raw in {"/exit", "exit", "quit"}:
            break

        try:
            tokens = shlex.split(raw)
            cmd = tokens[0].lower()
            rest = tokens[1:]
            pos, kv = _parse_kv_tokens(rest)

            if cmd == "help":
                _emit(
                    {
                        "ok": True,
                        "commands": [
                            "help",
                            "platforms",
                            "auth status",
                            "vault providers | doctor",
                            "projects | scan",
                            "resolve <url|domain/org/project>",
                            "init <domain/org/project> [--kind operational|git] [--provider ...]",
                            "use <domain/org/project>",
                            "tickets [status=open]",
                            "show <ticket_id>",
                            "create <title> [priority=high]",
                            "update <ticket_id> status=done",
                            "queue",
                            "sync <provider> [--apply]",
                            "plan <ticket_id>",
                            "run-queue [--apply]",
                            "oqllm <query>",
                            "ask <natural-language-query>",
                            "/exit",
                        ],
                    }
                )
            elif cmd == "platforms":
                _emit({"ok": True, "platforms": list_platforms(kv.get("category"))})
            elif cmd == "auth":
                tok = load_token()
                _emit({"ok": True, "authenticated": bool(tok), "email": tok.get("email") if tok else None})
            elif cmd == "vault":
                sub = pos[0].lower() if pos else "providers"
                if sub == "providers":
                    _emit({"ok": True, "platforms": list_platforms()})
                elif sub == "doctor":
                    client = lockerless_client or build_lockerless_client()
                    provs = [
                        p.strip()
                        for p in kv.get("providers", "github,gitlab,onedev,jira,linear").split(",")
                        if p.strip()
                    ]
                    _emit({"ok": True, "providers": check_providers(client, provs)})
                else:
                    raise ValueError(f"Unknown vault subcommand: {sub}")
            elif cmd in {"projects", "scan"}:
                items = scan_workspace(root)
                _emit({"ok": True, "root": str(root), "count": len(items), "projects": items})
            elif cmd == "resolve":
                if not pos:
                    raise ValueError("Usage: resolve <url|domain/org/project>")
                coord = parse_coordinate(pos[0])
                _emit(
                    {
                        "ok": True,
                        "canonical_path": coord.canonical_path,
                        "local_path": str(workspace_path(root, coord)),
                        "provider": coord.detected_provider,
                        "default_kind": coord.default_project_kind,
                    }
                )
            elif cmd == "use":
                if not pos:
                    raise ValueError("Usage: use <domain/org/project>")
                coord = parse_coordinate(pos[0])
                active_coord = coord.canonical_path
                _emit({"ok": True, "active_project": active_coord})
            elif cmd == "init":
                if not pos:
                    raise ValueError("Usage: init <domain/org/project> [--kind operational|git]")
                res = init_project(
                    root,
                    pos[0],
                    kind=kv.get("kind"),
                    provider=kv.get("provider"),
                    remote_ref=kv.get("remote_ref"),
                )
                active_coord = res["coordinate"]
                _emit(res)
            elif cmd == "tickets":
                pdir = _require_project_dir()
                items = list_tickets(pdir, status=kv.get("status"), label=kv.get("label"))
                _emit({"ok": True, "project": active_coord, "count": len(items), "tickets": items})
            elif cmd == "show":
                if not pos:
                    raise ValueError("Usage: show <ticket_id>")
                pdir = _require_project_dir()
                ticket = get_ticket(pdir, pos[0])
                if ticket is None:
                    raise KeyError(f"Ticket not found: {pos[0]}")
                _emit({"ok": True, "ticket": ticket})
            elif cmd == "create":
                if not pos:
                    raise ValueError("Usage: create <title> [priority=high]")
                pdir = _require_project_dir()
                ticket, created = create_ticket(
                    pdir,
                    title=" ".join(pos),
                    description=kv.get("description", ""),
                    priority=kv.get("priority", "normal"),
                    executor_kind=kv.get("executor", "llm"),
                )
                _emit({"ok": True, "created": created, "ticket": ticket})
            elif cmd == "update":
                if not pos:
                    raise ValueError("Usage: update <ticket_id> status=done")
                pdir = _require_project_dir()
                updated = update_ticket(
                    pdir,
                    pos[0],
                    status=kv.get("status"),
                    priority=kv.get("priority"),
                    title=kv.get("title"),
                    note=kv.get("note"),
                )
                if updated is None:
                    raise KeyError(f"Ticket not found: {pos[0]}")
                _emit({"ok": True, "ticket": updated})
            elif cmd == "queue":
                pdir = _require_project_dir()
                _emit({"ok": True, "project": active_coord, **process_queue(pdir)})
            elif cmd == "sync":
                if not pos:
                    raise ValueError("Usage: sync <provider> [--apply]")
                pdir = _require_project_dir()
                res = sync_project(
                    pdir,
                    provider=pos[0],
                    direction=kv.get("direction", "from"),
                    project_ref=kv.get("project_ref", ""),
                    dry_run=(kv.get("apply") != "true"),
                )
                _emit(res)
            elif cmd == "plan":
                if not pos:
                    raise ValueError("Usage: plan <ticket_id>")
                pdir = _require_project_dir()
                _emit(plan_ticket_process(pdir, pos[0], oqllm))
            elif cmd == "run-queue":
                pdir = _require_project_dir()
                _emit(
                    orchestrate_queue(
                        pdir,
                        oqllm,
                        dry_run=(kv.get("apply") != "true"),
                        limit=int(kv.get("limit", "5")),
                    )
                )
            elif cmd == "oqllm":
                if not pos:
                    raise ValueError("Usage: oqllm <query>")
                _emit({"ok": True, "route": oqllm.route(" ".join(pos))})
            elif cmd == "ask":
                if not pos:
                    raise ValueError("Usage: ask <query>")
                pdir = _require_project_dir()
                _emit({"ok": True, **ask_natural_language(pdir, " ".join(pos))})
            else:
                raise ValueError(f"Unknown command: {cmd}")
        except (ValueError, KeyError, FileNotFoundError, OQLLMError, PlanfileUnavailableError) as exc:
            had_error = True
            err_stream.write(f"taskinity shell error: {exc}\n")
            err_stream.flush()
            if not interactive:
                _emit({"ok": False, "error": str(exc)})

    return 1 if had_error else 0
