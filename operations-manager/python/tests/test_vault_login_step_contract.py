"""The names the login step of the vault shares with its manifests, pinned.

Nothing renders one from the other: the Python constants say which auth mount and which
role OPI writes, the Deployment of the login step says which ones it uses, and the wall in
front of it says which paths go there instead of to OpenBao. Drift between them is silent
and total: the exchange answers 403 on every attempt, or the button lands on OpenBao's own
404, and no other test in the suite looks at both sides. Same guard as
tests/test_vault_human_token_ttl.py, for the other couplings of this release.
"""

import re
from pathlib import Path
from typing import Any

import yaml
from opi.connectors.openbao import KV_MOUNT, NAMESPACE_PARENT
from opi.manager.vault_manager import WALL_DEPLOYMENT_NAME, WALL_ROLE
from opi.services.catalog.vault import VAULT_LOGIN_PATH
from opi.services.catalog.vault.policies import OIDC_MOUNT

REPO_ROOT = Path(__file__).resolve().parents[3]
BASE = REPO_ROOT / "infrastructure/bootstrap/infrastructure/openbao/controller/base"
LOGIN_STEP_SOURCE = REPO_ROOT / "images/zad-vault-login/main.go"
WALL_CONFIG = "wall-config.yaml"
LOGIN_STEP_HOST = "openbao-login"
OPENBAO_URI = "http://openbao:8200"


def _deployment(file_name: str) -> dict[str, Any]:
    return yaml.safe_load((BASE / file_name).read_text())


def _container(file_name: str) -> dict[str, Any]:
    return _deployment(file_name)["spec"]["template"]["spec"]["containers"][0]


def _env(file_name: str) -> dict[str, str]:
    return {entry["name"]: entry["value"] for entry in _container(file_name)["env"]}


def _wall_config() -> dict[str, Any]:
    return yaml.safe_load((BASE / WALL_CONFIG).read_text())


def _upstream_for(path: str) -> tuple[str, str]:
    """Which upstream serves ``path``, and the path it arrives there on.

    This mirrors oauth2-proxy v7.15.6 (``sortByPathLongest`` and ``registerHandler`` in
    pkg/upstream/proxy.go), so the test reads the routing out of the config instead of
    repeating it: an upstream with a rewriteTarget matches its path as a regex and goes
    first, the rest match by longest path, and there a trailing slash is a prefix while no
    trailing slash is exact. Measured against the binary of that version (RC-580).
    """
    ordered = sorted(
        _wall_config()["upstreamConfig"]["upstreams"],
        key=lambda upstream: ("rewriteTarget" not in upstream, -len(upstream["path"])),
    )
    for upstream in ordered:
        if "rewriteTarget" in upstream:
            if re.search(upstream["path"], path):
                return upstream["uri"], upstream["rewriteTarget"]
        elif upstream["path"].endswith("/"):
            if path.startswith(upstream["path"]):
                return upstream["uri"], path
        elif path == upstream["path"]:
            return upstream["uri"], path
    raise AssertionError(f"geen upstream voor {path}; de catch-all op / hoort er altijd te zijn")


def test_the_login_step_exchanges_on_the_mount_and_role_opi_writes() -> None:
    env = _env("login-deployment.yaml")

    assert env["OPENBAO_AUTH_MOUNT"] == OIDC_MOUNT
    assert env["OPENBAO_ROLE"] == WALL_ROLE


def test_the_wall_sends_the_paths_of_the_login_step_to_the_login_step() -> None:
    """The button on the project page, the one the UI uses after an expiry, and the bare
    entrance. Anything the wall does not list goes to OpenBao, which answers its own 404.
    oauth2-proxy treats a path with a trailing slash as a prefix and one without as an exact
    match, so the login path is listed both ways."""
    upstreams = _wall_config()["upstreamConfig"]["upstreams"]
    login_step = [upstream["path"] for upstream in upstreams if LOGIN_STEP_HOST in upstream["uri"]]

    assert login_step[:3] == [f"{VAULT_LOGIN_PATH}/", VAULT_LOGIN_PATH, "/ui/vault/auth"]
    # The catch-all to OpenBao, and only that one: a wall that lost the paths above would
    # silently serve OpenBao's login screen again.
    assert [upstream["path"] for upstream in upstreams if upstream["uri"] == OPENBAO_URI] == ["/"]


def test_the_bare_entrance_of_the_wall_gets_the_explanation_of_the_login_step() -> None:
    """Opening the vault without a project lands on the explanation with the link to ZAD,
    not on "Sign in to OpenBao" (RC-580). The webapp of OpenBao jumps to /ui/vault/auth in
    the BROWSER, so the upstream for that path is never reached on a bare entrance."""
    for path in ("/", "/ui", "/ui/"):
        uri, path_at_upstream = _upstream_for(path)

        assert LOGIN_STEP_HOST in uri, path
        assert path_at_upstream == VAULT_LOGIN_PATH, path


def test_the_ui_of_openbao_keeps_going_to_openbao() -> None:
    """Anything under /ui/ with something behind it, or the API: rewriting those would break
    the UI for a member who is already signed in."""
    for path in ("/ui/vault/secrets/kv/list", "/ui/assets/app.js", "/v1/kv/data/x", "/ui/vault"):
        uri, path_at_upstream = _upstream_for(path)

        assert uri == OPENBAO_URI, path
        assert path_at_upstream == path, path


def test_the_wall_reads_its_upstreams_from_the_config_it_mounts() -> None:
    """A mount path or a file name that drifts only fails at pod start, where nothing in the
    suite looks."""
    deployment = _deployment("wall-deployment.yaml")
    container = _container("wall-deployment.yaml")
    mount = next(entry for entry in container["volumeMounts"] if entry["name"] == "oauth2-config")
    volume = next(
        entry for entry in deployment["spec"]["template"]["spec"]["volumes"] if entry["name"] == "oauth2-config"
    )

    assert f"--alpha-config={mount['mountPath']}/{WALL_CONFIG}" in container["args"]
    assert volume["configMap"]["name"] == f"{WALL_DEPLOYMENT_NAME}-config"


def test_the_wall_mounts_the_sign_in_card_the_bootstrap_lays_down_for_it() -> None:
    """The generated ConfigMap in the bootstrap is named after the wall, and the wall does
    not start at all while it is absent. See tests/test_vault_wall_signin_configmap.py."""
    deployment = _deployment("wall-deployment.yaml")
    volume = next(v for v in deployment["spec"]["template"]["spec"]["volumes"] if "configMap" in v)

    assert deployment["metadata"]["name"] == WALL_DEPLOYMENT_NAME
    assert volume["configMap"]["name"] == f"{WALL_DEPLOYMENT_NAME}-oauth2-signin"


def test_the_login_step_falls_back_on_the_same_names_as_opi_uses() -> None:
    """Its Deployment leaves these two to the fallback in the code, so the fallback is what
    has to match: a project's namespace is ``<parent>/<project>`` with mount ``<kv>``."""
    source = LOGIN_STEP_SOURCE.read_text()

    assert f'envOr("OPENBAO_NAMESPACE_PARENT", "{NAMESPACE_PARENT}")' in source
    assert f'envOr("OPENBAO_KV_MOUNT", "{KV_MOUNT}")' in source
    assert f'const loginPath = "{VAULT_LOGIN_PATH}/"' in source


def test_the_wall_overwrites_an_authorization_header_a_client_sends_itself() -> None:
    """The login step trusts the Authorization header blindly, so the wall has to own it.

    ``preserveRequestValue: false`` drops the value a client sends before the wall sets its
    own, measured on v7.15.6: with a client Bearer alongside a valid session, no upstream saw
    that Bearer. The one way a request reaches an upstream unauthenticated is a skip-auth
    route, so this wall has none.
    """
    authorization = next(
        header for header in _wall_config()["injectRequestHeaders"] if header["name"] == "Authorization"
    )

    assert authorization["preserveRequestValue"] is False
    assert authorization["values"] == [{"claimSource": {"claim": "id_token", "prefix": "Bearer "}}]
    assert [arg for arg in _container("wall-deployment.yaml")["args"] if arg.startswith("--skip-auth")] == []


def test_the_wall_keeps_the_forwarded_headers_the_flags_used_to_set() -> None:
    """An own injectRequestHeaders REPLACES the default list of oauth2-proxy instead of adding
    to it, so the four X-Forwarded headers have to be named here or they silently disappear."""
    injected = [header["name"] for header in _wall_config()["injectRequestHeaders"]]

    assert set(injected) == {
        "X-Forwarded-Groups",
        "X-Forwarded-User",
        "X-Forwarded-Email",
        "X-Forwarded-Preferred-Username",
        "Authorization",
    }
