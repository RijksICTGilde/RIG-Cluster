"""Platform administration leaves its audit rows on a running cluster (RC-594).

The unit tests weigh the decision on the request; this one weighs the ROW: a write by a
platform admin, the same write without a fresh step-up, and both by an ordinary user, each
read back out of ``notification_events`` on the sandbox database.

Without a browser: the administration pages are forms, so a session cookie, the
``csrf_token`` cookie back in the header and an ``Origin`` on the same host are all they
need, the same three requirements as ``sandbox_api.geef_projecttoken``.
"""

from __future__ import annotations

import os
import re
import secrets
import time
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

import httpx
import pytest
from tests.e2e.conftest import E2E_SECRET_KEY, SANDBOX_TEST_USER
from tests.e2e.helpers import cluster, sandbox_api

if TYPE_CHECKING:
    from collections.abc import Generator

pytestmark = [pytest.mark.e2e, pytest.mark.sandbox, pytest.mark.timeout(1800)]

_VERIFY_SSL = os.environ.get("E2E_API_VERIFY_SSL", "false").lower() in ("1", "true", "yes")
_NAMESPACE = "rig-system"
_DB_HOST = "rig-db-rw"
_DB_NAME = "operations_manager"
_ADMIN_SECRET = "postgres-admin-credentials"

#: The user this test creates and removes again. Its address is also the ordinary user of
#: the refusal steps: a row in ``users`` is what puts an address on the sign-in list.
_TEST_USER = f"rc594-{int(time.time())}-{secrets.token_hex(3)}@sandbox.rijksapp.dev"


@pytest.fixture(scope="module")
def db_password(sandbox_url: str) -> str:
    """The admin password of the sandbox database, with ``sandbox_url`` as the gate."""
    try:
        return cluster.secret_values(_NAMESPACE, _ADMIN_SECRET)["password"]
    except (RuntimeError, KeyError, OSError) as error:
        pytest.skip(f"geen toegang tot het wachtwoord in {_ADMIN_SECRET} ({_NAMESPACE}): {error}")


def _session(email: str, *, fresh_step_up: bool) -> str:
    """A signed session cookie for this address, with or without a step-up stamp."""
    data: dict[str, Any] = {"user": {**SANDBOX_TEST_USER, "email": email}}
    if fresh_step_up:
        data[sandbox_api.STEP_UP_SESSION_KEY] = datetime.now(UTC).isoformat()
    return sandbox_api.make_session_cookie(data, secret=E2E_SECRET_KEY)


class _Portal:
    """A signed-in caller on the portal, which keeps its own csrf cookie."""

    def __init__(self, base_url: str, cookie: str) -> None:
        self.base = base_url.rstrip("/")
        self.client = httpx.Client(verify=_VERIFY_SSL, timeout=60.0, follow_redirects=False)
        self.client.cookies.set("session", cookie, domain=urlparse(self.base).hostname or "")

    def get(self, path: str) -> httpx.Response:
        return self.client.get(f"{self.base}{path}")

    def post(self, path: str, data: dict[str, str] | None = None) -> httpx.Response:
        csrf = self.client.cookies.get(sandbox_api.CSRF_COOKIE_NAME)
        assert csrf, f"geen {sandbox_api.CSRF_COOKIE_NAME}-cookie; doe eerst een GET"
        return self.client.post(
            f"{self.base}{path}",
            data={**(data or {}), "csrf_token": csrf},
            headers={sandbox_api.CSRF_HEADER_NAME: csrf, "Origin": self.base},
        )

    def close(self) -> None:
        self.client.close()


@pytest.fixture(scope="module")
def admin(sandbox_url: str, db_password: str) -> Generator[_Portal]:
    """The platform admin with a fresh step-up, and the test user they create."""
    portal = _Portal(sandbox_url, _session(SANDBOX_TEST_USER["email"], fresh_step_up=True))
    overview = portal.get("/admin/users")
    assert overview.status_code == 200, f"/admin/users gaf HTTP {overview.status_code} voor de beheerder"
    created = portal.post("/admin/users/create", {"email": _TEST_USER, "full_name": "RC-594 testgebruiker"})
    assert created.status_code in (200, 303), f"de testgebruiker aanmaken gaf HTTP {created.status_code}"
    yield portal
    portal.get("/admin/users")
    portal.post(f"/admin/users/{_user_id(portal)}/delete")
    portal.close()


def _user_id(portal: _Portal) -> str:
    """The id of the test user, out of the overview page.

    The buttons of a row stand AFTER its address, so the first id behind the address is
    the one of this user; an id before it belongs to the row above.
    """
    page = portal.get("/admin/users")
    assert page.status_code == 200, f"/admin/users gaf HTTP {page.status_code}"
    assert _TEST_USER in page.text, f"{_TEST_USER} staat niet op /admin/users"
    after = page.text.split(_TEST_USER)[1]
    ids = re.findall(r"/admin/users/([0-9a-f-]{36})/", after)
    assert ids, f"geen id gevonden voor {_TEST_USER} op /admin/users"
    return ids[0]


def _rows(db_password: str, since: str) -> list[list[str]]:
    """The platform rows written after *since*, without actor and origin."""
    code, output = cluster.run_psql(
        "SELECT data->>'action', data->>'cause', data->>'step_up', coalesce(project, 'NULL'), "
        "actor_kind, summary FROM notification_events "
        f"WHERE time > '{since}'::timestamptz AND data->>'action' LIKE 'platform.%' ORDER BY time",
        host=_DB_HOST,
        user="postgres",
        database=_DB_NAME,
        password=db_password,
        namespace=_NAMESPACE,
    )
    assert code == 0, f"de audittabel lezen mislukte: {output}"
    rows = []
    for line in output.splitlines():
        parts = [part.strip() for part in line.split("|")]
        if len(parts) == 6 and parts[0].startswith("platform."):
            rows.append(parts)
    return rows


def _now(db_password: str) -> str:
    """The clock of the DATABASE, so the window does not depend on this machine's clock."""
    code, output = cluster.run_psql(
        "SELECT now()",
        host=_DB_HOST,
        user="postgres",
        database=_DB_NAME,
        password=db_password,
        namespace=_NAMESPACE,
    )
    assert code == 0, f"de klok van de database lezen mislukte: {output}"
    stamps = [line.strip() for line in output.splitlines() if re.match(r"^\s*\d{4}-\d\d-\d\d", line)]
    assert stamps, f"geen tijdstip in de uitvoer: {output}"
    return stamps[0]


def test_an_opened_admin_page_leaves_no_row(admin: _Portal, db_password: str) -> None:
    """An allowed read gets no row, so the page itself leaves the table alone."""
    since = _now(db_password)
    assert admin.get("/admin/users").status_code == 200

    assert [row for row in _rows(db_password, since) if row[0] == "platform.users"] == []


def test_a_write_by_an_elevated_admin_is_one_allowed_row(admin: _Portal, db_password: str) -> None:
    since = _now(db_password)
    user_id = _user_id(admin)

    answer = admin.post(f"/admin/users/{user_id}/revoke-sessions")
    assert answer.status_code in (200, 303), f"sessies intrekken gaf HTTP {answer.status_code}"

    rows = [row for row in _rows(db_password, since) if row[0] == "platform.users"]
    assert len(rows) == 1, f"verwacht een rij, kreeg: {rows}"
    action, cause, step_up, project, actor_kind, summary = rows[0]
    assert (cause, step_up, project, actor_kind) == ("", "true", "NULL", "user")
    assert summary.startswith("platform:")
    assert "@" not in summary


def test_the_same_write_without_a_fresh_step_up_is_one_refusal(
    sandbox_url: str, admin: _Portal, db_password: str
) -> None:
    """The portal order: the step-up refuses before the guard runs.

    The window starts AFTER the page, because the refused page is a row of its own: an
    admin without a fresh step-up is refused on the overview as well.
    """
    user_id = _user_id(admin)
    stale = _Portal(sandbox_url, _session(SANDBOX_TEST_USER["email"], fresh_step_up=False))
    try:
        stale.get("/admin/users")
        since = _now(db_password)
        answer = stale.post(f"/admin/users/{user_id}/revoke-sessions")
    finally:
        stale.close()

    assert answer.status_code == 403
    rows = [row for row in _rows(db_password, since) if row[0] == "platform.users"]
    assert len(rows) == 1, f"verwacht een rij, kreeg: {rows}"
    assert rows[0][1] == "step-up-required"
    assert rows[0][3] == "NULL"


def test_an_ordinary_user_is_refused_on_the_page_and_on_the_write(
    sandbox_url: str, admin: _Portal, db_password: str
) -> None:
    """A page and a write, both refused, both a row.

    The write says ``step-up-required`` and not ``insufficient-role``: in the portal the
    step-up decorator sits around the handler and refuses before its body reaches the
    guard. A refusal either way, but the cause names the first check that said no.
    """
    user_id = _user_id(admin)
    ordinary = _Portal(sandbox_url, _session(_TEST_USER, fresh_step_up=False))
    since = _now(db_password)
    try:
        page = ordinary.get("/admin/users")
        write = ordinary.post(f"/admin/users/{user_id}/revoke-sessions")
    finally:
        ordinary.close()

    assert page.status_code == 403
    assert write.status_code == 403
    rows = [row for row in _rows(db_password, since) if row[0] == "platform.users"]
    assert len(rows) == 2, f"verwacht twee rijen, kreeg: {rows}"
    assert [row[1] for row in rows] == ["insufficient-role", "step-up-required"]
    assert all(row[3] == "NULL" for row in rows)
