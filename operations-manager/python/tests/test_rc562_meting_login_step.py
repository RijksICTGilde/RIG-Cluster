"""Tests for the throwaway RC-562 measuring tools under scripts/rc562-meting/.

These scripts are not production code (see scripts/rc562-meting/README.md), but the
security properties they measure (the open-redirect guard, the token shape the OpenBao
UI expects, and the no-token-in-logs rule) are exactly what the PR's report claims.
"""

from __future__ import annotations

import json
import sys
import threading
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

_METING_DIR = Path(__file__).resolve().parents[3] / "scripts" / "rc562-meting"
if str(_METING_DIR) not in sys.path:
    sys.path.insert(0, str(_METING_DIR))

import login_step  # type: ignore[reportMissingImports]  # noqa: E402


@pytest.mark.parametrize(
    ("namespace", "expected"),
    [
        ("zad-mijnproject", "mijnproject"),
        ("zad-a", "a"),
        ("", ""),
        ("mijnproject", ""),
        ("zad-", ""),
    ],
)
def test_project_from_namespace_param_strips_only_known_prefix(namespace: str, expected: str) -> None:
    class Fake:
        path = f"/ui/vault/auth?namespace={namespace}" if namespace else "/ui/vault/auth"

    assert login_step.Handler.project_from_namespace_param(Fake()) == expected


@pytest.mark.parametrize(
    "project",
    ["mijnproject", "a", "a" * 41, "valide-naam-123"],
)
def test_project_pattern_accepts_ordinary_project_names(project: str) -> None:
    assert login_step.PROJECT_PATTERN.match(project)


@pytest.mark.parametrize(
    "project",
    [
        "../etc/passwd",
        "..",
        "project/../other",
        "https://evil.example/",
        "a" * 42,
        "UPPERCASE",
        "",
        "proj ect",
    ],
)
def test_project_pattern_rejects_redirect_targets_outside_the_namespace(project: str) -> None:
    """The redirect target is built from this match, so a reject here is the open-redirect guard."""
    assert login_step.PROJECT_PATTERN.match(project) is None


def test_token_data_matches_the_shape_the_ui_auth_service_reads() -> None:
    auth = {
        "client_token": "s.abc123",
        "policies": ["zad-mijnproject"],
        "renewable": True,
        "entity_id": "entity-1",
        "lease_duration": 3600,
    }
    data = login_step.token_data(auth, "zad-mijnproject")

    assert data["token"] == "s.abc123"
    assert data["userRootNamespace"] == "zad-mijnproject"
    assert data["policies"] == ["zad-mijnproject"]
    assert data["renewable"] is True
    assert data["entity_id"] == "entity-1"
    assert data["ttl"] == 3600
    assert data["backend"]["type"] == "oidc"


def test_token_data_defaults_when_optional_fields_are_absent() -> None:
    data = login_step.token_data({"client_token": "s.x"}, "zad-p")

    assert data["ttl"] == 0
    assert data["policies"] == []
    assert data["renewable"] is False
    assert data["entity_id"] == ""


class _FakeUpstream(BaseHTTPRequestHandler):
    """Stands in for OpenBao: answers jwt-login with a canned auth block, or 403."""

    reject = False

    def log_message(self, fmt: str, *args: object) -> None:
        pass

    def do_POST(self) -> None:
        if self.reject:
            self.send_response(403)
            self.end_headers()
            return
        body = json.dumps(
            {"auth": {"client_token": "s.secret-token", "policies": ["p"], "lease_duration": 60}}
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture
def running_login_step():
    upstream = HTTPServer(("127.0.0.1", 0), _FakeUpstream)
    _FakeUpstream.reject = False
    threading.Thread(target=upstream.serve_forever, daemon=True).start()

    login_step.Handler.upstream = f"http://127.0.0.1:{upstream.server_port}"
    login_step.Handler.mount = "oidc-wall"
    login_step.Handler.role = "zad-mens"
    server = HTTPServer(("127.0.0.1", 0), login_step.Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    try:
        yield server.server_port
    finally:
        server.shutdown()
        upstream.shutdown()


def _get(port: int, path: str, headers: dict[str, str] | None = None) -> tuple[int, dict[str, str], bytes]:
    conn = HTTPConnection("127.0.0.1", port, timeout=5)
    conn.request("GET", path, headers=headers or {})
    response = conn.getresponse()
    body = response.read()
    conn.close()
    return response.status, dict(response.headers), body


def test_login_step_rejects_a_project_name_outside_the_pattern(running_login_step: int) -> None:
    status, _, body = _get(running_login_step, "/zad/vault/..", {"Authorization": "Bearer x"})

    assert status == 400
    assert b"onbekend project" in body


def test_login_step_requires_a_bearer_token(running_login_step: int) -> None:
    status, _, body = _get(running_login_step, "/zad/vault/mijnproject")

    assert status == 401
    assert b"geen id-token" in body


def test_login_step_surfaces_an_upstream_rejection(running_login_step: int) -> None:
    _FakeUpstream.reject = True
    status, _, _ = _get(running_login_step, "/zad/vault/mijnproject", {"Authorization": "Bearer x"})

    assert status == 403


def test_login_step_page_never_puts_the_token_outside_the_nonced_script(running_login_step: int) -> None:
    status, headers, body = _get(running_login_step, "/zad/vault/mijnproject", {"Authorization": "Bearer x"})
    page = body.decode()

    assert status == 200
    assert headers["Cache-Control"] == "no-store"
    nonce = headers["Content-Security-Policy"].split("nonce-")[1].rstrip("'")
    assert f'<script nonce="{nonce}">' in page
    # The token is only valid HTML/JS inside that one nonced script tag.
    before_script = page.split(f'<script nonce="{nonce}">')[0]
    assert "s.secret-token" not in before_script


def test_login_step_redirect_target_is_built_from_the_matched_project_not_the_raw_path(
    running_login_step: int,
) -> None:
    status, _, body = _get(running_login_step, "/zad/vault/mijnproject", {"Authorization": "Bearer x"})
    page = body.decode()

    assert status == 200
    assert "location.replace(" in page
    assert "/ui/vault/secrets/kv/list?namespace=zad-mijnproject" in page


def test_login_step_log_message_never_includes_the_authorization_header(
    running_login_step: int, capsys: pytest.CaptureFixture[str]
) -> None:
    _get(running_login_step, "/zad/vault/mijnproject?token=s.secret-token", {"Authorization": "Bearer s.secret-token"})

    out = capsys.readouterr().out
    assert "s.secret-token" not in out
