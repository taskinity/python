#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Pilot of the agent sign-in (RFC 8628) on this computer: the real PersonAuth portal, Taskinity CLI and REST code.

    python3 scripts/device_sign_in_pilot.py --portal ../../personauth/personauth-com

Everything runs on loopback with a temporary database and two invented people. It never contacts personauth.com and
never prints a token. The portal needs PHP and its vendored library (``php app/bin/vendor.php``).
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from taskinity import personauth, planfile_bridge, platform_cli  # noqa: E402
from taskinity.access import AccessPolicy  # noqa: E402
from taskinity.rest_api import TaskinityRestServer  # noqa: E402

CLIENT = "taskinity-agent"
GRANTED, OTHER = "github.com/acme/app", "github.com/acme/other"
TOKEN_SECONDS = 60
# The e-mail code step is not part of the pilot, so the people are already signed in.
SESSIONS = """require getenv('PILOT_PORTAL') . '/app/lib/Portal.php'; $c = Personauth\\Portal\\Portal::boot();
foreach (['owner', 'other'] as $n) { $u = $c['store']->userForEmail($n . '@example.com', time());
echo $u['sub'], ' ', $c['session']->create((int)$u['id']), "\\n"; }"""


def call(method: str, url: str, body: dict | None = None, headers: dict | None = None) -> tuple[int, dict]:
    data = None if body is None else json.dumps(body).encode()
    request = Request(url, method=method, data=data, headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urlopen(request, timeout=10) as response:
            return response.status, json.loads(response.read())
    except HTTPError as error:
        return error.code, json.loads(error.read())


class Pilot:
    def __init__(self, portal: Path, work: Path) -> None:
        self.work, self.results = work, []
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        self.issuer = f"http://127.0.0.1:{port}"
        (work / "data").mkdir()
        config = {
            "issuer": self.issuer,
            "data_dir": str(work / "data"),
            "clients": {
                CLIENT: {
                    "name": "Taskinity agent",
                    "redirect_uris": [],
                    "scopes": ["openid"],
                    "device_token_ttl": TOKEN_SECONDS,
                },
                "lockerless-cli": {"name": "lockerless CLI", "redirect_uris": [], "scopes": ["openid", "email"]},
            },
        }
        (work / "config.json").write_text(json.dumps(config), encoding="utf-8")
        (work / "config.php").write_text("<?php return json_decode(file_get_contents(__DIR__ . '/config.json'), true);")
        env = {**os.environ, "PERSONAUTH_CONFIG": str(work / "config.php"), "PILOT_PORTAL": str(portal)}
        made = subprocess.run(
            ["php", "-r", SESSIONS], env=env, capture_output=True, text=True, check=True
        ).stdout.split()
        self.owner, self.owner_session, _, self.other_session = made
        self.log = work / "portal.log"
        with self.log.open("w") as log:
            self.php = subprocess.Popen(
                ["php", "-S", f"127.0.0.1:{port}", str(portal / "app/public/index.php")],
                env=env,
                stdout=log,
                stderr=log,
            )

    def check(self, name: str, passed: bool) -> None:
        self.results.append(passed)
        print("ok  " if passed else "FAIL", name)

    def portal(self, session: str, body: dict) -> tuple[int, dict]:
        return call(
            "POST",
            self.issuer + "/device",
            body,
            {"X-Requested-With": "personauth", "Cookie": f"personauth_session={session}"},
        )

    def sign_in(self, session: str, *, approve: bool = True, client: str = CLIENT) -> dict:
        """`taskinity auth login`, while a person decides between its first and second question to the portal."""
        printed, seen = io.StringIO(), {"waits": []}

        def wait(seconds: float) -> None:
            seen["waits"].append(seconds)
            code = {"user_code": printed.getvalue().split("Code: ")[1].split()[0]}
            if len(seen["waits"]) == 1:
                seen["shown"] = self.portal(session, code)[1]
            if len(seen["waits"]) == 2:
                seen["decisions"] = [self.portal(session, {**code, "approve": approve})[0] for _ in range(2)]
            time.sleep(seconds)

        real = personauth.PersonAuthDeviceClient.poll_token
        personauth.PersonAuthDeviceClient.poll_token = lambda self, code, **kw: real(self, code, sleep_fn=wait, **kw)
        try:
            with contextlib.redirect_stdout(printed):
                platform_cli.main(
                    ["auth", "login", "--issuer", self.issuer, "--client-id", client, "--scope", "openid email"]
                )
            seen["token"] = (personauth.load_token() or {}).get("access_token", "")
        except personauth.PersonAuthError as error:
            seen["error"] = error.error
        finally:
            personauth.PersonAuthDeviceClient.poll_token = real
        return {**seen, "printed": printed.getvalue()}

    def run(self) -> bool:
        for _ in range(50):
            with contextlib.suppress(OSError):
                urlopen(self.issuer + "/.well-known/openid-configuration", timeout=1).close()
                break
            time.sleep(0.1)
        for project in (GRANTED, OTHER):
            (self.work / "projects" / project).mkdir(parents=True)
            planfile_bridge.create_ticket(self.work / "projects" / project, title="Pilot")
        grants = self.work / "grants.json"
        grants.write_text(
            json.dumps(
                {
                    "schema": "taskinity.access-grants/v1",
                    "issuer": self.issuer,
                    "audiences": [CLIENT],
                    "grants": [
                        {
                            "iss": self.issuer,
                            "sub": self.owner,
                            "scope": f"scope://{GRANTED}",
                            "operations": ["tickets.read"],
                        }
                    ],
                }
            )
        )
        server = TaskinityRestServer(
            self.work / "projects",
            port=0,
            require_auth=True,
            access_policy=AccessPolicy(grants),
            token_verifier=lambda token: personauth.verify_bearer_token(token, issuer=self.issuer),
        )
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            self.scenario(f"http://127.0.0.1:{server.server_port}/api/v1/projects/")
        finally:
            server.shutdown()
            server.server_close()
        return all(self.results)

    def scenario(self, api: str) -> None:
        def ask(token: str, project: str = GRANTED, method: str = "GET", ticket: str = "", body: dict | None = None):
            return call(
                method, f"{api}{project}/tickets{ticket}", body, {"Authorization": f"Bearer {token}"} if token else {}
            )

        # This token gets old while the other checks run.
        aging = self.sign_in(self.other_session)["token"]
        aging_ends = time.monotonic() + TOKEN_SECONDS + 2
        self.check("a person without a grant is refused", ask(aging)[0] == 403)
        first = self.sign_in(self.owner_session)
        token = first["token"]
        self.check("the owner sees which client asks", first["shown"].get("client") == "Taskinity agent")
        self.check("one approval counts, a second is refused", first["decisions"] == [200, 404])
        self.check("the CLI waits at least the interval between questions", min(first["waits"]) >= 5)
        self.check("the CLI prints no token", token not in first["printed"])
        self.check("the token file is private", stat.S_IMODE(personauth.token_store_path().stat().st_mode) == 0o600)
        who = personauth.verify_bearer_token(token, issuer=self.issuer)
        self.check(
            "issuer, client and subject are exact",
            (who["iss"], who["aud"], who["client_id"], who["sub"]) == (self.issuer, CLIENT, CLIENT, self.owner),
        )
        self.check(
            "the token is short and has no wider scope",
            who["exp"] - time.time() <= TOKEN_SECONDS and who["scope"] == "openid",
        )
        status, listed = ask(token)
        self.check("the granted project can be read", status == 200 and len(listed["tickets"]) == 1)
        self.check("another project is refused", ask(token, OTHER)[0] == 403)
        ticket = "/" + listed["tickets"][0]["id"]
        for body in ({"priority": "high"}, {"note": "x"}, {"status": "done"}):
            self.check(
                f"changing {next(iter(body))} is refused",
                ask(token, method="PATCH", ticket=ticket, body=body)[0] == 403,
            )
        self.check("creating a ticket is refused", ask(token, method="POST", body={"title": "x"})[0] == 403)
        self.check("a request without a token is refused", ask("")[0] == 401)
        with contextlib.redirect_stdout(io.StringIO()):
            platform_cli.main(["auth", "logout"])
        self.check("a revoked token is refused", ask(token)[0] == 401)
        self.check(
            "the owner can refuse", self.sign_in(self.owner_session, approve=False).get("error") == "access_denied"
        )
        self.check(
            "a token of another client is refused",
            ask(self.sign_in(self.owner_session, client="lockerless-cli")["token"])[0] == 401,
        )
        time.sleep(max(0.0, aging_ends - time.monotonic()))
        self.check("an expired token is refused", ask(aging)[0] == 401)
        self.check("the portal log holds no token", not any(item in self.log.read_text() for item in (token, aging)))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--portal", type=Path, required=True, help="checkout of personauth/personauth-com")
    portal = parser.parse_args().portal.resolve()
    if "device_token_ttl" not in (portal / "app/vendor/personauth/Provider.php").read_text(encoding="utf-8"):
        parser.error("the portal's vendored personauth/php is too old; run: php app/bin/vendor.php")
    planfile_bridge._open_real_planfile = lambda path: None  # the pilot's projects use the built-in store
    with tempfile.TemporaryDirectory(prefix="taskinity-pilot-") as work:
        os.environ["TASKINITY_AUTH_PATH"] = str(Path(work) / "auth" / "auth.json")
        pilot = Pilot(portal, Path(work))
        try:
            passed = pilot.run()
        finally:
            pilot.php.terminate()
            pilot.php.wait()
    print(f"{sum(pilot.results)} of {len(pilot.results)} checks passed")
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
