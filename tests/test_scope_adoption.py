# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

import taskinity
from taskinity._vendor.wellmanifest_scope import ScopeError
from taskinity.access import LOCAL_OPERATOR, Access, Grant, project_scope
from taskinity.personauth import PersonAuthError
from taskinity.platform_cli import main
from taskinity.readiness import readiness_snapshot
from taskinity.ssh_ca_signer import (
    BrokerError,
    validate_scope_uri,
    validate_service_uri,
)

PACKAGE = Path(taskinity.__file__).parent
SCOPE = "scope://github.com/acme/app"
INVALID = [
    "github.com/Acme/app",
    "github.com/acme/my.app",
    "github.com/acme/my_app",
    "gitlab.com/a/b/c",
    "github.com/acme/app-",
]


def grant(scope: str) -> dict:
    return {"iss": "https://personauth.com", "sub": "u1", "scope": scope, "operations": ["tickets.read"]}


def test_the_standard_is_an_unchanged_copy():
    lock = json.loads((PACKAGE / "_vendor" / "scope.lock.json").read_text(encoding="utf-8"))
    for name, item in lock["files"].items():
        assert hashlib.sha256((PACKAGE / "_vendor" / name).read_bytes()).hexdigest() == item["sha256"]
    own = [path for path in PACKAGE.rglob("*.py") if path.parent.name != "_vendor"]
    assert not [path.name for path in own if "^scope://" in path.read_text(encoding="utf-8")], "a second scope grammar"


def test_project_path_and_scope_are_one_to_one():
    for target in ("github.com/acme/app", "https://github.com/acme/app.git", "git@github.com:acme/app.git"):
        assert project_scope(target) == SCOPE
    for target in INVALID:
        with pytest.raises(ScopeError):
            project_scope(target)


def test_a_grant_names_only_a_valid_project_scope():
    assert Grant.parse(grant(SCOPE)).scope == SCOPE
    for scope in [
        *(f"scope://{path}" for path in INVALID),
        SCOPE + "/dev",
        SCOPE + "/",
        "scope://github.com/acme",
        "github.com/acme/app",
    ]:
        with pytest.raises(ValueError):
            Grant.parse(grant(scope))


def test_a_project_without_a_scope_is_refused_only_with_authentication():
    access = Access(grants=(Grant.parse(grant(SCOPE)),), subject="u1")
    for target in INVALID:
        with pytest.raises(PersonAuthError) as caught:
            access.scope_of(target)
        assert caught.value.status == 403
        LOCAL_OPERATOR.require("tickets.read", LOCAL_OPERATOR.scope_of(target))
    assert access.scope_of("github.com/acme/app") == SCOPE


def test_deploy_broker_uses_the_same_grammar():
    assert validate_scope_uri(SCOPE + "/vm-01/tom") == SCOPE + "/vm-01/tom"
    assert validate_service_uri("service://github.com/acme/app/deploy-broker")
    for check, value in (
        (validate_scope_uri, "scope://github.com/Acme/app"),
        (validate_service_uri, "service://github.com/acme/app"),
    ):
        with pytest.raises(BrokerError):
            check(value)


def ticket(ticket_id: str, status: str = "done", revision=3, **extra) -> dict:
    return {"id": ticket_id, "status": status, "revision": revision, "blocked_by": [], **extra}


def confirm(*rows, scope=SCOPE) -> dict:
    return {
        "schema": "taskinity.readiness-confirmations/v1",
        "scope": scope,
        "confirmations": [{"ticket_id": i, "revision": r, "verified_by": "validator"} for i, r in rows],
    }


def facts(tickets, confirmations=None) -> dict:
    rows = readiness_snapshot(SCOPE, tickets, confirmations)["integration_rows"]
    return {row["id"]: (row["evidence_confirmed"], row["blocked"], row["uncertain"]) for row in rows}


def test_done_is_a_claim_until_its_revision_is_confirmed():
    assert facts([ticket("A")]) == {"A": (False, False, False)}
    assert facts([ticket("A")], confirm(("A", 3))) == {"A": (True, False, False)}
    assert facts([ticket("A")], confirm(("A", 2))) == {"A": (False, False, True)}
    assert facts([ticket("A")], confirm(("A", "3"))) == {"A": (False, False, True)}
    assert facts([ticket("A", "open")], confirm(("A", 3))) == {"A": (False, False, False)}


def test_blocked_and_unknown_stay_separate():
    tickets = [
        ticket("A", "open", blocked_by=["B"]),
        ticket("B", "blocked"),
        ticket("C", "open", blocked_by=["Z"]),
        ticket("D", "looks ready"),
        ticket("E", "open", blocked_by=["F"]),
        ticket("F"),
        ticket("G", "canceled"),
    ]
    assert facts(tickets) == {
        "A": (False, True, False),
        "B": (False, True, False),
        "C": (False, False, True),
        "D": (False, False, True),
        "E": (False, False, False),
        "F": (False, False, False),
    }


@pytest.mark.parametrize(
    "bad",
    [
        confirm(("A", 3), scope="scope://github.com/other/app"),
        confirm(("X", 3)),
        {"confirmations": []},
        [],
        {**confirm(), "confirmations": [{"ticket_id": "A", "revision": 3}]},
        confirm(("A", True)),
        confirm(("A", None)),
    ],
)
def test_unclear_confirmations_are_refused(bad):
    with pytest.raises(ValueError):
        readiness_snapshot(SCOPE, [ticket("A")], bad)


def test_command_describes_tickets_without_changing_them(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("taskinity.planfile_bridge._open_real_planfile", lambda path: None)
    common = ["--project", "github.com/acme/app", "--root", str(tmp_path)]
    project = tmp_path / "github.com" / "acme" / "app"
    project.mkdir(parents=True)
    assert main(["tickets", "create", *common, "--title", "Deploy"]) == 0
    assert (
        main(["tickets", "update", json.loads(capsys.readouterr().out)["ticket"]["id"], *common, "--status", "done"])
        == 0
    )
    capsys.readouterr()
    before = {path: path.read_bytes() for path in project.rglob("*") if path.is_file()}
    assert main(["tickets", "readiness", *common]) == 0
    raw = capsys.readouterr().out
    snapshot = json.loads(raw)
    assert snapshot["scope"] == SCOPE and [row["evidence_confirmed"] for row in snapshot["integration_rows"]] == [False]
    assert pytest.importorskip("yaml").safe_load(raw) == snapshot
    assert {path: path.read_bytes() for path in project.rglob("*") if path.is_file()} == before
