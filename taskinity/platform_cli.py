# SPDX-License-Identifier: Apache-2.0
"""CLI entrypoint for Taskinity platform commands (PersonAuth, Lockerless, [domain]/[org]/[project], Planfile, OQLLM, Shell, MCP, REST, URI)."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

from .access import project_scope
from .agent_tools import AgentMCPServer, add_agent_parser, run_agent
from .layout import (
    assert_within_root,
    init_project,
    parse_coordinate,
    plan_migrate_legacy,
    scan_workspace,
    workspace_path,
)
from .lockerless_bridge import (
    build_lockerless_client,
    check_providers,
    lease_provider_env,
    planfile_leased_environment,
)
from .mcp_server import serve_stdio
from .oqllm_bridge import OQLLMClient, orchestrate_queue, plan_ticket_process
from .personauth import (
    DEFAULT_CLIENT_ID,
    DEFAULT_ISSUER,
    PersonAuthDeviceClient,
    PersonAuthError,
    clear_token,
    load_token,
    save_token,
)
from .planfile_bridge import (
    create_ticket,
    get_ticket,
    list_tickets,
    process_queue,
    sync_project,
    update_ticket,
)
from .platforms import (
    PLATFORMS,
    list_platforms,
    load_platform_overrides,
    resolve_platform_specs,
)
from .readiness import readiness_snapshot
from .remote import TaskinityRemoteClient
from .remote_cli import add_remote_parser, run_remote
from .rest_api import serve_rest
from .shell import run_shell
from .ssh_deploy_broker import (
    DEFAULT_CA_ENTRY,
    DEFAULT_CA_ORIGIN,
    DEFAULT_DERIVED_REF,
    DEFAULT_SCOPE,
    DEFAULT_SERVICE_REF,
    DEFAULT_SSH_TARGET,
    build_service_manifest,
    serve_deploy_broker,
)
from .wellman_uri import invoke_uri

PLATFORM_COMMANDS = frozenset(
    {
        "agent",
        "auth",
        "vault",
        "workspace",
        "tickets",
        "planfile",
        "oqllm",
        "shell",
        "rest",
        "mcp",
        "uri",
        "deploy-broker",
        "remote",
    }
)


def _parse_csv(raw: str) -> list[str]:
    return [part.strip() for part in raw.split(",") if part.strip()]


def _strip_leading_dash_dash(args: list[str]) -> list[str]:
    return args[1:] if args and args[0] == "--" else list(args)


def _resolve_project_dir(root: str | Path, raw_project: str) -> tuple[str, Path]:
    coord = parse_coordinate(raw_project)
    pdir = workspace_path(root, coord)
    assert_within_root(root, pdir)
    return coord.canonical_path, pdir


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="taskinity",
        description="Taskinity platform: PersonAuth, Lockerless, [domain]/[org]/[project], Planfile (Non-Git & Git), OQLLM, Shell, MCP & REST.",
    )
    parser.add_argument("--config", help="Optional path to taskinity-lockerless.json overrides.")
    parser.add_argument("--lockerless-url", help="Override Lockerless base URL (default: https://lockerless.com).")
    sub = parser.add_subparsers(dest="group", required=True)

    # auth
    auth_p = sub.add_parser("auth", help="Authenticate CLI via personauth.com (RFC 8628).")
    auth_sub = auth_p.add_subparsers(dest="auth_cmd", required=True)
    login_p = auth_sub.add_parser("login", help="Start RFC 8628 device authorization login.")
    login_p.add_argument("--issuer", default=DEFAULT_ISSUER)
    login_p.add_argument("--client-id", default=DEFAULT_CLIENT_ID)
    login_p.add_argument("--scope", default="openid email")
    auth_sub.add_parser("status", help="Show current CLI authentication state.")
    auth_sub.add_parser("logout", help="Revoke and remove saved CLI token.")

    # vault
    vault_p = sub.add_parser("vault", help="Inspect Lockerless entries for all 18 Git & operational ticket platforms.")
    vault_sub = vault_p.add_subparsers(dest="vault_cmd", required=True)
    prov_p = vault_sub.add_parser("providers", help="List supported ticketing platforms and Planfile env var mappings.")
    prov_p.add_argument("--category", default="all", choices=["all", "git", "operational", "service_desk", "generic"])
    doctor_p = vault_sub.add_parser("doctor", help="Check Lockerless entries without revealing secrets.")
    doctor_p.add_argument("--providers", default=",".join(PLATFORMS.keys()))

    # workspace ([domain]/[org]/[project])
    ws_p = sub.add_parser("workspace", help="Manage [domain]/[org]/[project] workspaces (Git & non-Git operational).")
    ws_sub = ws_p.add_subparsers(dest="ws_cmd", required=True)
    res_p = ws_sub.add_parser("resolve", help="Resolve URL or domain/org/project into canonical layout.")
    res_p.add_argument("target")
    res_p.add_argument("--root", default=".")

    init_p = ws_sub.add_parser(
        "init", help="Initialize an operational (non-Git) or Git [domain]/[org]/[project] with .planfile/."
    )
    init_p.add_argument("target")
    init_p.add_argument("--root", default=".")
    init_p.add_argument("--kind", choices=["operational", "git", "hybrid"], default=None)
    init_p.add_argument("--provider", default=None)
    init_p.add_argument("--remote-ref", default=None)
    init_p.add_argument("--oqllm-route", default=None)
    init_p.add_argument("--description", default="")

    scan_p = ws_sub.add_parser("scan", help="Scan workspace root for Git & non-Git operational Planfile projects.")
    scan_p.add_argument("--root", default=".")

    mig_p = ws_sub.add_parser(
        "migrate-plan", help="Read-only migration plan from <org>/<project> to [domain]/[org]/[project]."
    )
    mig_p.add_argument("--from-root", required=True)
    mig_p.add_argument("--to-root", required=True)
    mig_p.add_argument("--default-domain", default="ops.taskinity.com")

    # tickets
    tk_p = sub.add_parser(
        "tickets", help="Manage and sync Planfile tickets in [domain]/[org]/[project] (works without .git)."
    )
    tk_sub = tk_p.add_subparsers(dest="tk_cmd", required=True)

    tk_list = tk_sub.add_parser("list", help="List Planfile tickets.")
    tk_list.add_argument("--project", required=True)
    tk_list.add_argument("--root", default=".")
    tk_list.add_argument("--sprint", default="current")
    tk_list.add_argument("--status", default=None)
    tk_list.add_argument("--label", default=None)

    tk_show = tk_sub.add_parser("show", help="Show one Planfile ticket.")
    tk_show.add_argument("ticket_id")
    tk_show.add_argument("--project", required=True)
    tk_show.add_argument("--root", default=".")

    tk_create = tk_sub.add_parser("create", help="Create a Planfile ticket.")
    tk_create.add_argument("--project", required=True)
    tk_create.add_argument("--root", default=".")
    tk_create.add_argument("--title", required=True)
    tk_create.add_argument("--description", default="")
    tk_create.add_argument("--priority", default="normal")
    tk_create.add_argument("--executor", default="llm")
    tk_create.add_argument("--labels", default="")
    tk_create.add_argument("--dedupe-key", default=None)

    tk_upd = tk_sub.add_parser("update", help="Update a Planfile ticket.")
    tk_upd.add_argument("ticket_id")
    tk_upd.add_argument("--project", required=True)
    tk_upd.add_argument("--root", default=".")
    tk_upd.add_argument("--status", default=None)
    tk_upd.add_argument("--priority", default=None)
    tk_upd.add_argument("--title", default=None)
    tk_upd.add_argument("--note", default=None)

    tk_next = tk_sub.add_parser("next", help="Show runnable Planfile queue & waves.")
    tk_next.add_argument("--project", required=True)
    tk_next.add_argument("--root", default=".")
    tk_next.add_argument("--sprint", default="current")

    tk_ready = tk_sub.add_parser(
        "readiness", help="Describe ticket evidence for the Wellm deployment-readiness profile."
    )
    tk_ready.add_argument("--project", required=True)
    tk_ready.add_argument("--root", default=".")
    tk_ready.add_argument("--sprint", default="current")
    tk_ready.add_argument(
        "--confirmations", default=None, help="JSON file with independently confirmed ticket revisions."
    )

    tk_sync = tk_sub.add_parser("sync", help="Sync external ticketing platform into Planfile (dry-run by default).")
    tk_sync.add_argument("provider")
    tk_sync.add_argument("--project", required=True)
    tk_sync.add_argument("--root", default=".")
    tk_sync.add_argument("--direction", choices=["from", "to", "both"], default="from")
    tk_sync.add_argument("--project-ref", default="")
    tk_sync.add_argument("--origin", default=None)
    tk_sync.add_argument("--use-lockerless", action="store_true")
    tk_sync.add_argument(
        "--apply", action="store_true", help="Write synced tickets to Planfile / remote (default: dry-run)."
    )

    # planfile wrapper
    pf_p = sub.add_parser("planfile", help="Run `planfile` CLI with short-lived Lockerless credential leases.")
    pf_p.add_argument("--providers", required=True)
    pf_p.add_argument("--purpose", default="taskinity planfile sync")
    pf_p.add_argument("--ttl", type=int, default=120)
    pf_p.add_argument("--ticket", default=None)
    pf_p.add_argument("--trace-id", default=None)
    pf_p.add_argument("args", nargs=argparse.REMAINDER)

    # oqllm
    oq_p = sub.add_parser("oqllm", help="Plan and orchestrate Planfile operational/Git processes via OQLLM.")
    oq_p.add_argument("--endpoint", default=None)
    oq_sub = oq_p.add_subparsers(dest="oq_cmd", required=True)
    oq_sub.add_parser("health", help="Check OQLLM gateway health.")
    oq_sub.add_parser("models", help="List available OQLLM models.")
    oq_route = oq_sub.add_parser("route", help="Ask OQLLM to suggest a procedure route.")
    oq_route.add_argument("query")
    oq_route.add_argument("--format", choices=["nl", "uri"], default="nl")

    oq_plan = oq_sub.add_parser("plan-ticket", help="Generate an OQLLM process plan for one Planfile ticket.")
    oq_plan.add_argument("ticket_id")
    oq_plan.add_argument("--project", required=True)
    oq_plan.add_argument("--root", default=".")

    oq_run = oq_sub.add_parser("run-queue", help="Orchestrate runnable Planfile tickets through OQLLM.")
    oq_run.add_argument("--project", required=True)
    oq_run.add_argument("--root", default=".")
    oq_run.add_argument("--limit", type=int, default=5)
    oq_run.add_argument("--apply", action="store_true")

    # shell
    sh_p = sub.add_parser("shell", help="Start interactive / pipeable Taskinity CLI shell.")
    sh_p.add_argument("--root", default=".")
    sh_p.add_argument("--project", default=None)
    sh_p.add_argument("--oqllm-endpoint", default=None)

    # rest
    rest_p = sub.add_parser("rest", help="Start Taskinity loopback REST API server + /openapi.json.")
    rest_p.add_argument("--root", default=".")
    rest_p.add_argument("--port", type=int, default=8765)
    rest_p.add_argument("--oqllm-endpoint", default=None)
    rest_p.add_argument("--require-auth", action="store_true", help="Require a PersonAuth token and an operator grant.")
    rest_p.add_argument("--grants", default=None, help="Access grants file (default: ~/.config/taskinity/grants.json).")

    # mcp
    mcp_p = sub.add_parser("mcp", help="Start Taskinity MCP JSON-RPC 2.0 server over stdio.")
    mcp_p.add_argument("--root", default=None)
    mcp_p.add_argument(
        "--agent", action="store_true", help="Offer only the cloud agent operations, through the REST API."
    )
    mcp_p.add_argument("--api-url", default=None, help="API address for --agent.")

    # uri
    uri_p = sub.add_parser("uri", help="Invoke a Wellman URI process (proc://taskinity/...).")
    uri_p.add_argument("target_uri")
    uri_p.add_argument("payload", nargs="?", default="{}")
    uri_p.add_argument("--root", default=".")
    uri_p.add_argument("--oqllm-endpoint", default=None)

    # deploy-broker
    add_remote_parser(sub)
    add_agent_parser(sub)

    broker_p = sub.add_parser(
        "deploy-broker", help="Start Twinerd/TellMesh SSH & Deploy Broker backed by Lockerless SSH CA."
    )
    broker_p.add_argument("--host", default="127.0.0.1")
    broker_p.add_argument("--port", type=int, default=9443)
    broker_p.add_argument("--scope", default=DEFAULT_SCOPE)
    broker_p.add_argument("--service-ref", default=DEFAULT_SERVICE_REF)
    broker_p.add_argument("--derived-ref", default=DEFAULT_DERIVED_REF)
    broker_p.add_argument("--ca-entry", default=DEFAULT_CA_ENTRY)
    broker_p.add_argument("--ca-origin", default=DEFAULT_CA_ORIGIN)
    broker_p.add_argument("--lockerless-url", default=None)
    broker_p.add_argument("--ssh-target", default=DEFAULT_SSH_TARGET)
    broker_p.add_argument("--known-hosts", default=None)
    broker_p.add_argument("--derived-token-env", default="TASKINITY_BROKER_DERIVED_TOKEN")
    broker_p.add_argument("--print-manifest", action="store_true")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.group == "remote":
        return run_remote(args)
    if args.group == "agent":
        return run_agent(args)
    overrides = load_platform_overrides(args.config)

    if args.group == "auth":
        if args.auth_cmd == "login":
            client = PersonAuthDeviceClient(issuer=args.issuer, client_id=args.client_id)
            start = client.start_device(scope=args.scope)
            verify_url = start.get("verification_uri_complete") or start.get("verification_uri") or ""
            print(f"Open: {verify_url}")
            print(f"Code: {start.get('user_code', '')}")
            tok = client.poll_token(
                str(start["device_code"]),
                interval=int(start.get("interval", 5)),
                expires_in=int(start.get("expires_in", 600)),
            )
            info = client.userinfo(str(tok["access_token"]))
            saved = save_token(
                {
                    "issuer": client.issuer,
                    "client_id": client.client_id,
                    "access_token": tok["access_token"],
                    "email": info.get("email"),
                    "sub": info.get("sub"),
                }
            )
            print(json.dumps({"ok": True, "email": info.get("email"), "saved": str(saved)}, ensure_ascii=False))
            return 0
        if args.auth_cmd == "status":
            stored = load_token()
            if not stored:
                print(json.dumps({"ok": True, "authenticated": False}, ensure_ascii=False))
                return 0
            try:
                client = PersonAuthDeviceClient(issuer=stored.get("issuer"), client_id=stored.get("client_id"))
                info = client.userinfo(str(stored["access_token"]))
                print(
                    json.dumps(
                        {"ok": True, "authenticated": True, "email": info.get("email"), "sub": info.get("sub")},
                        ensure_ascii=False,
                    )
                )
                return 0
            except PersonAuthError as exc:
                print(
                    json.dumps(
                        {"ok": False, "authenticated": False, "error": exc.error or str(exc)}, ensure_ascii=False
                    )
                )
                return 1
        if args.auth_cmd == "logout":
            stored = load_token()
            if stored and stored.get("access_token"):
                try:
                    PersonAuthDeviceClient(issuer=stored.get("issuer"), client_id=stored.get("client_id")).revoke(
                        str(stored["access_token"])
                    )
                except PersonAuthError:
                    pass
            removed = clear_token()
            print(json.dumps({"ok": True, "logged_out": True, "removed": removed}, ensure_ascii=False))
            return 0

    if args.group == "vault":
        if args.vault_cmd == "providers":
            items = list_platforms(args.category)
            print(json.dumps({"ok": True, "count": len(items), "platforms": items}, indent=2, ensure_ascii=False))
            return 0
        if args.vault_cmd == "doctor":
            client = build_lockerless_client(base_url=args.lockerless_url)
            report = check_providers(client, _parse_csv(args.providers), overrides=overrides)
            print(json.dumps({"ok": True, "providers": report}, indent=2, ensure_ascii=False))
            return 0

    if args.group == "workspace":
        if args.ws_cmd == "resolve":
            coord = parse_coordinate(args.target)
            local = workspace_path(args.root, coord)
            print(
                json.dumps(
                    {
                        "ok": True,
                        "domain": coord.domain,
                        "org": coord.org,
                        "project": coord.project,
                        "canonical_path": coord.canonical_path,
                        "local_path": str(local),
                        "provider": coord.detected_provider,
                        "default_kind": coord.default_project_kind,
                        "lockerless_origin": coord.lockerless_origin,
                        "web_url": coord.web_url(),
                    },
                    indent=2,
                    ensure_ascii=False,
                )
            )
            return 0
        if args.ws_cmd == "init":
            res = init_project(
                args.root,
                args.target,
                kind=args.kind,
                provider=args.provider,
                remote_ref=args.remote_ref,
                oqllm_route=args.oqllm_route,
                description=args.description,
            )
            print(json.dumps(res, indent=2, ensure_ascii=False))
            return 0
        if args.ws_cmd == "scan":
            items = scan_workspace(args.root)
            print(
                json.dumps(
                    {"ok": True, "root": str(args.root), "count": len(items), "workspaces": items},
                    indent=2,
                    ensure_ascii=False,
                )
            )
            return 0
        if args.ws_cmd == "migrate-plan":
            plan = plan_migrate_legacy(args.from_root, args.to_root, default_domain=args.default_domain)
            print(json.dumps({"ok": True, "count": len(plan), "plan": plan}, indent=2, ensure_ascii=False))
            return 0

    if args.group == "tickets":
        canonical, pdir = _resolve_project_dir(args.root, args.project)
        if args.tk_cmd == "list":
            items = list_tickets(pdir, sprint=args.sprint, status=args.status, label=args.label)
            print(
                json.dumps(
                    {"ok": True, "project": canonical, "count": len(items), "tickets": items},
                    indent=2,
                    ensure_ascii=False,
                )
            )
            return 0
        if args.tk_cmd == "show":
            ticket = get_ticket(pdir, args.ticket_id)
            if ticket is None:
                print(
                    json.dumps({"ok": False, "error": "ticket_not_found", "ticket_id": args.ticket_id}), file=sys.stderr
                )
                return 1
            print(json.dumps({"ok": True, "project": canonical, "ticket": ticket}, indent=2, ensure_ascii=False))
            return 0
        if args.tk_cmd == "create":
            ticket, created = create_ticket(
                pdir,
                title=args.title,
                description=args.description,
                priority=args.priority,
                executor_kind=args.executor,
                labels=_parse_csv(args.labels),
                dedupe_key=args.dedupe_key,
            )
            print(
                json.dumps(
                    {"ok": True, "project": canonical, "created": created, "ticket": ticket},
                    indent=2,
                    ensure_ascii=False,
                )
            )
            return 0
        if args.tk_cmd == "update":
            updated = update_ticket(
                pdir,
                args.ticket_id,
                status=args.status,
                priority=args.priority,
                title=args.title,
                note=args.note,
            )
            if updated is None:
                print(
                    json.dumps({"ok": False, "error": "ticket_not_found", "ticket_id": args.ticket_id}), file=sys.stderr
                )
                return 1
            print(json.dumps({"ok": True, "project": canonical, "ticket": updated}, indent=2, ensure_ascii=False))
            return 0
        if args.tk_cmd == "next":
            print(
                json.dumps(
                    {"ok": True, "project": canonical, **process_queue(pdir, sprint=args.sprint)},
                    indent=2,
                    ensure_ascii=False,
                )
            )
            return 0
        if args.tk_cmd == "readiness":
            confirmations = None
            if args.confirmations:
                confirmations = json.loads(Path(args.confirmations).read_text(encoding="utf-8"))
            snapshot = readiness_snapshot(
                project_scope(canonical), list_tickets(pdir, sprint=args.sprint), confirmations
            )
            print(json.dumps(snapshot, indent=2, ensure_ascii=False))
            return 0
        if args.tk_cmd == "sync":
            dry_run = not args.apply
            if args.use_lockerless:
                client = build_lockerless_client(base_url=args.lockerless_url)
                with planfile_leased_environment(client, [args.provider], overrides=overrides) as (env, _receipts):
                    res = sync_project(
                        pdir,
                        provider=args.provider,
                        direction=args.direction,
                        project_ref=args.project_ref,
                        origin=args.origin,
                        env=env,
                        dry_run=dry_run,
                    )
            else:
                res = sync_project(
                    pdir,
                    provider=args.provider,
                    direction=args.direction,
                    project_ref=args.project_ref,
                    origin=args.origin,
                    dry_run=dry_run,
                )
            print(json.dumps(res, indent=2, ensure_ascii=False))
            return 0

    if args.group == "planfile":
        raw_cmd = _strip_leading_dash_dash(args.args)
        if not raw_cmd:
            print("Missing arguments after --", file=sys.stderr)
            return 2
        client = build_lockerless_client(base_url=args.lockerless_url)
        with planfile_leased_environment(
            client,
            _parse_csv(args.providers),
            purpose=args.purpose,
            ttl=args.ttl,
            ticket_id=args.ticket,
            trace_id=args.trace_id,
            overrides=overrides,
        ) as (env, _receipts):
            return subprocess.run(["planfile", *raw_cmd], env=env).returncode

    if args.group == "oqllm":
        client = OQLLMClient(endpoint=args.endpoint)
        if args.oq_cmd == "health":
            print(json.dumps(client.health(), indent=2, ensure_ascii=False))
            return 0
        if args.oq_cmd == "models":
            print(json.dumps(client.models(), indent=2, ensure_ascii=False))
            return 0
        if args.oq_cmd == "route":
            print(json.dumps(client.route(args.query, channel=args.format), indent=2, ensure_ascii=False))
            return 0
        if args.oq_cmd == "plan-ticket":
            _, pdir = _resolve_project_dir(args.root, args.project)
            print(json.dumps(plan_ticket_process(pdir, args.ticket_id, client), indent=2, ensure_ascii=False))
            return 0
        if args.oq_cmd == "run-queue":
            _, pdir = _resolve_project_dir(args.root, args.project)
            print(
                json.dumps(
                    orchestrate_queue(pdir, client, dry_run=not args.apply, limit=args.limit),
                    indent=2,
                    ensure_ascii=False,
                )
            )
            return 0

    if args.group == "shell":
        client = OQLLMClient(endpoint=args.oqllm_endpoint)
        return run_shell(args.root, current_project=args.project, oqllm_client=client)

    if args.group == "rest":
        serve_rest(
            args.root,
            port=args.port,
            oqllm_endpoint=args.oqllm_endpoint,
            require_auth=args.require_auth,
            grants=args.grants,
        )
        return 0

    if args.group == "mcp":
        if args.agent:
            return serve_stdio(server=AgentMCPServer(lambda: TaskinityRemoteClient(args.api_url)))
        return serve_stdio(workspace_root=args.root)

    if args.group == "uri":
        payload = json.loads(args.payload)
        client = OQLLMClient(endpoint=args.oqllm_endpoint)
        res = invoke_uri(args.target_uri, payload, workspace_root=args.root, oqllm_client=client)
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0

    if args.group == "deploy-broker":
        if args.print_manifest:
            manifest = build_service_manifest(
                base_url=f"http://{args.host}:{args.port}",
                scope=args.scope,
                service_ref=args.service_ref,
                derived_ref=args.derived_ref,
                ca_entry=args.ca_entry,
                ca_origin=args.ca_origin,
            )
            print(json.dumps(manifest, indent=2, ensure_ascii=False))
            return 0
        import os

        tok = os.environ.get(args.derived_token_env, "").strip() or None
        serve_deploy_broker(
            host=args.host,
            port=args.port,
            scope=args.scope,
            service_ref=args.service_ref,
            derived_ref=args.derived_ref,
            ca_entry=args.ca_entry,
            ca_origin=args.ca_origin,
            ssh_target=args.ssh_target,
            known_hosts_path=args.known_hosts,
            derived_token=tok,
            lockerless_url=args.lockerless_url,
        )
        return 0

    return 2
