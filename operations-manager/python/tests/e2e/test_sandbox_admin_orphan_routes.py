"""The three admin orphan routes over HTTP, against a running sandbox.

``GET /orphans/report``, ``POST /orphans/confirm`` and ``POST /cleanup/trigger`` want the
bearer token of a platform administrator with a fresh step-up, so until now the sandbox only
ever measured the functions behind them (``test_sandbox_readonly_role_cleanup.py``). The
credential is built here: an authorization code with PKCE on the public ``zad-cli`` client,
then a step-up with a code from a factor the test enrolls for that same user.

The subject is a pair of read-only roles whose owners never existed, built straight on the
shared server: that is the end state in seconds instead of a quarter of an hour of browser
round, and the test keeps measuring something once the strays it was written for are gone.

Neither the factor's seed nor its code ever leaves the pod as a log line, and the teardown
clears the factor again.
"""

from __future__ import annotations

import base64
import hashlib
import html
import json
import logging
import os
import re
import secrets
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from tests.e2e.helpers import cluster

if TYPE_CHECKING:
    from collections.abc import Generator

logger = logging.getLogger(__name__)

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.sandbox,
    pytest.mark.serial,
    pytest.mark.timeout(900),
]

#: The project the stray roles are named after. It has no project file, so nothing claims them.
PROJECT = "rc652orph"
#: Two read-only roles whose owner was never created: what the sweep calls an orphan candidate.
STRAYS = (f"{PROJECT}_een_ro", f"{PROJECT}_twee_ro")

CANDIDATE = "orphan_candidate"
TIMEOUT = 60.0
VERIFY_SSL = os.environ.get("E2E_API_VERIFY_SSL", "false").lower() in ("1", "true", "yes")

KEYCLOAK_URL = os.environ.get("E2E_KEYCLOAK_URL", "https://keycloak.sandbox.rijksapp.dev")
#: The realm of ZAD itself (``OPERATIONS_REALM_NAME``) and its public CLI client.
OPERATIONS_REALM = "operations-manager"
CLI_CLIENT_ID = "zad-cli"
#: The local administrator of that realm, as ``operations-manager-local.yaml`` creates it on
#: a sandbox. Both are sandbox defaults; a cluster with other ones passes them in.
PORTAL_ADMIN = os.environ.get("E2E_PORTAL_ADMIN", "admin")
PORTAL_ADMIN_PASSWORD = os.environ.get("E2E_PORTAL_ADMIN_PASSWORD", "admin1234")
ADMIN_EMAIL = os.environ.get("ZAD_USER_EMAIL", "admin@sandbox.rijksapp.dev")

#: Builds the subject, enrols the factor and hands out one fresh code, with OPI's own
#: settings and connectors. One script, so the pod is entered once per step.
_SCRIPT = """
import asyncio
import json
import sys

from opi.core.cluster_config import get_database_server
from opi.core.config import settings
from opi.connectors.postgres import create_postgres_connector
from opi.services.marked_for_deletion_service import MarkedForDeletionService
from opi.services.user_otp_service import UserOtpService
from opi.utils.passwords import generate_secure_password
from opi.utils.totp import TOTP_PERIOD, totp_now, totp_step

PROJECT, EMAIL = sys.argv[2:4]
STRAYS = sys.argv[4:]
CLUSTER = settings.CLUSTER_MANAGER


def connector():
    return create_postgres_connector(
        get_database_server(CLUSTER), settings.DATABASE_ADMIN_NAME, settings.DATABASE_ADMIN_PASSWORD
    )


async def main():
    action = sys.argv[1]
    out = {}

    if action == "code":
        # A factor of our own, and a code from a step the confirmation did not use up:
        # confirm_registration records its own step, and verify refuses a replay of it.
        service = UserOtpService()
        registration = await service.start_registration(EMAIL)
        step = totp_step()
        code = totp_now(registration.secret, at=step * TOTP_PERIOD)[0]
        assert await service.confirm_registration(EMAIL, code, registration.encrypted_secret)
        while totp_step() <= step:
            await asyncio.sleep(2)
        out["code"] = totp_now(registration.secret)[0]
        print("ORPH:" + json.dumps(out))
        return

    conn = connector()
    service = MarkedForDeletionService()
    if action == "setup":
        for role in STRAYS:
            await conn.create_user(username=role, password=generate_secure_password(), connection_limit=5)
    elif action == "teardown":
        # The factor goes away with the rest: its owner cannot replace a confirmed factor
        # without a code from it, and the reset route refuses to clear your own.
        await UserOtpService().reset(EMAIL, by="orphan routes test")
        for mark in await service.get_marks_for_project(PROJECT):
            await service.delete_mark(mark["id"])
        for role in STRAYS:
            await conn.delete_user(role)

    out["otp"] = (await UserOtpService().status(EMAIL)).registered
    out["roles"] = sorted(r["username"] for r in await conn.list_users() if r["username"].startswith(PROJECT))
    out["marks"] = sorted(
        (mark["resource_type"], mark["resource_name"], (mark["metadata"] or {}).get("readonly_of", ""))
        for mark in await service.get_marks_for_project(PROJECT)
    )
    await conn.close()
    print("ORPH:" + json.dumps(out, default=str))


asyncio.run(main())
"""


def _in_pod(action: str) -> dict[str, Any]:
    """Run ``_SCRIPT`` in the OPI pod and answer its JSON."""
    encoded = base64.b64encode(_SCRIPT.encode()).decode()
    output = cluster.kubectl(
        "exec",
        cluster.opi_pod(),
        "-n",
        cluster.OPI_NAMESPACE,
        "--",
        "sh",
        "-c",
        f"cd /app && echo {encoded} | base64 -d > /tmp/orphan_routes.py "
        f"&& PYTHONPATH=/app python /tmp/orphan_routes.py {action} {PROJECT} {ADMIN_EMAIL} {' '.join(STRAYS)}",
        timeout=600.0,
    )
    lines = [line for line in output.splitlines() if line.startswith("ORPH:")]
    assert lines, f"no answer from the pod for action '{action}': {output[-800:]}"
    answer = json.loads(lines[-1][len("ORPH:") :])
    if "marks" in answer:
        answer["marks"] = [tuple(mark) for mark in answer["marks"]]
    return answer


def _pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def _form_action(page: str, form_id: str) -> str:
    tag = re.search(rf"<form[^>]*\bid=\"{re.escape(form_id)}\"[^>]*>", page)
    assert tag is not None, f"no form with id {form_id} on the page"
    action = re.search(r'\baction="([^"]+)"', tag.group(0))
    assert action is not None, tag.group(0)
    return html.unescape(action.group(1))


def _code_from_redirect(answer: httpx.Response, redirect_uri: str) -> str:
    """The ``code`` out of the redirect to the loopback, however many steps precede it."""
    for _ in range(5):
        if answer.status_code not in (301, 302, 303, 307, 308):
            break
        location = answer.headers.get("location", "")
        if location.startswith(redirect_uri):
            code = parse_qs(urlparse(location).query).get("code", [""])[0]
            assert code, "the redirect carries no code"
            return code
        answer = httpx.get(location, timeout=TIMEOUT, follow_redirects=False, verify=VERIFY_SSL)
    raise AssertionError("no loopback redirect with a code after signing in")


def _bearer_token() -> str:
    """An SSO token of the portal administrator, along the route the zad-cli walks.

    Authorization code with PKCE on the public ``zad-cli`` client with a loopback redirect:
    the only flow that client offers, since direct access grants are off on purpose. Keycloak
    ignores the port of a loopback redirect, so nothing has to listen for it.
    """
    realm_base = f"{KEYCLOAK_URL}/realms/{OPERATIONS_REALM}/protocol/openid-connect"
    redirect_uri = "http://127.0.0.1/callback"
    verifier, challenge = _pkce_pair()

    with httpx.Client(timeout=TIMEOUT, follow_redirects=True, verify=VERIFY_SSL) as http:
        page = http.get(
            f"{realm_base}/auth",
            params={
                "client_id": CLI_CLIENT_ID,
                "response_type": "code",
                "scope": "openid email profile",
                "redirect_uri": redirect_uri,
                "state": secrets.token_urlsafe(8),
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            },
        )
        assert page.status_code == 200, f"the authorize endpoint answered {page.status_code}"
        answer = http.post(
            _form_action(page.text, "kc-form-login"),
            data={"username": PORTAL_ADMIN, "password": PORTAL_ADMIN_PASSWORD, "credentialId": ""},
            follow_redirects=False,
        )
        code = _code_from_redirect(answer, redirect_uri)
        token = http.post(
            f"{realm_base}/token",
            data={
                "grant_type": "authorization_code",
                "client_id": CLI_CLIENT_ID,
                "code": code,
                "redirect_uri": redirect_uri,
                "code_verifier": verifier,
            },
        )
    assert token.status_code == 200, f"the token endpoint answered {token.status_code}"
    access_token = token.json().get("access_token")
    assert access_token, "no access_token in the answer"
    return str(access_token)


@pytest.fixture(scope="module")
def subject() -> Generator[None]:
    """Two read-only roles whose owner never existed, and nothing of ours left behind."""
    if not cluster.kubectl_available():
        pytest.skip("no kubectl access to the sandbox cluster")

    try:
        state = _in_pod("setup")
        assert state["roles"] == sorted(STRAYS), state["roles"]
        yield
    finally:
        left = _in_pod("teardown")
        assert left["roles"] == [], left["roles"]
        assert left["marks"] == [], left["marks"]
        assert left["otp"] is False, "the second factor of the administrator is still there"


@pytest.fixture(scope="module")
def admin_client(sandbox_url: str, subject: None) -> Generator[httpx.Client]:
    """A client whose bearer token carries a fresh step-up, through the step-up route itself."""
    client = httpx.Client(
        base_url=sandbox_url,
        timeout=TIMEOUT,
        verify=VERIFY_SSL,
        headers={"Authorization": f"Bearer {_bearer_token()}"},
    )
    with client:
        answer = client.post("/api/v2/step-up", json={"code": _in_pod("code")["code"]})
        assert answer.status_code == 200, f"the step-up answered {answer.status_code}: {answer.text[:300]}"
        yield client


class TestTheOrphanRoutesOverHttp:
    def test_the_report_names_both_strays_as_a_candidate(self, admin_client: httpx.Client) -> None:
        answer = admin_client.get("/api/v2/admin/orphans/report")

        assert answer.status_code == 200, answer.text[:300]
        by_name = {entry["name"]: entry for entry in answer.json()["postgresql_roles"]}
        for stray in STRAYS:
            assert by_name[stray]["classification"] == CANDIDATE, by_name[stray]
            assert by_name[stray]["readonly_of"] == stray.removesuffix("_ro")

    def test_confirming_them_marks_both_with_their_owner(self, admin_client: httpx.Client) -> None:
        answer = admin_client.post(
            "/api/v2/admin/orphans/confirm",
            json={"items": [{"type": "postgresql_user", "name": stray, "project_name": PROJECT} for stray in STRAYS]},
        )

        assert answer.status_code == 200, answer.text[:300]
        body = answer.json()
        assert sorted(item["name"] for item in body["accepted"]) == sorted(STRAYS), body
        assert body["rejected"] == [], body
        assert _in_pod("read")["marks"] == [
            ("postgresql_user", stray, stray.removesuffix("_ro")) for stray in sorted(STRAYS)
        ]

    def test_a_dry_run_drops_nothing_and_the_real_run_drops_both(self, admin_client: httpx.Client) -> None:
        dry = admin_client.post(
            "/api/v2/admin/cleanup/trigger",
            params={"project_name": PROJECT, "grace_period_days": 0, "dry_run": True},
        )
        assert dry.status_code == 200, dry.text[:300]
        assert sorted(item["name"] for item in dry.json()["purged"]) == sorted(STRAYS), dry.json()
        assert _in_pod("read")["roles"] == sorted(STRAYS)

        real = admin_client.post(
            "/api/v2/admin/cleanup/trigger",
            params={"project_name": PROJECT, "grace_period_days": 0, "dry_run": False},
        )
        assert real.status_code == 200, real.text[:300]
        assert real.json()["errors"] == [], real.json()
        after = _in_pod("read")
        assert after["roles"] == [], after["roles"]
        assert after["marks"] == [], after["marks"]
