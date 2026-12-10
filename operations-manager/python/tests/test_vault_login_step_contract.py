"""The names the login step of the vault shares with its manifests, pinned.

Nothing renders one from the other: the Python constants say which auth mount and which
role OPI writes, the Deployment of the login step says which ones it uses, and the wall in
front of it says which paths go there instead of to OpenBao. Drift between them is silent
and total: the exchange answers 403 on every attempt, or the button lands on OpenBao's own
404, and no other test in the suite looks at both sides. Same guard as
tests/test_vault_human_token_ttl.py, for the other couplings of this release.
"""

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


def _deployment(file_name: str) -> dict[str, Any]:
    return yaml.safe_load((BASE / file_name).read_text())


def _container(file_name: str) -> dict[str, Any]:
    return _deployment(file_name)["spec"]["template"]["spec"]["containers"][0]


def _env(file_name: str) -> dict[str, str]:
    return {entry["name"]: entry["value"] for entry in _container(file_name)["env"]}


def test_the_login_step_exchanges_on_the_mount_and_role_opi_writes() -> None:
    env = _env("login-deployment.yaml")

    assert env["OPENBAO_AUTH_MOUNT"] == OIDC_MOUNT
    assert env["OPENBAO_ROLE"] == WALL_ROLE


def test_the_wall_sends_the_two_paths_of_the_login_step_to_the_login_step() -> None:
    """The button on the project page and the one the UI uses after an expiry. Anything the
    wall does not list here goes to OpenBao, which answers its own 404. oauth2-proxy treats a
    path with a trailing slash as a prefix and one without as an exact match, so the login
    path is listed both ways."""
    upstreams = [arg for arg in _container("wall-deployment.yaml")["args"] if arg.startswith("--upstream=")]
    login_step = [arg for arg in upstreams if "openbao-login" in arg]

    assert [arg.split("openbao-login", 1)[1] for arg in login_step] == [
        f"{VAULT_LOGIN_PATH}/",
        VAULT_LOGIN_PATH,
        "/ui/vault/auth",
    ]
    # The catch-all last: oauth2-proxy answers on the most specific path, and a wall that
    # lost these two would silently serve OpenBao's login screen again.
    assert "openbao-login" not in upstreams[-1]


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

    oauth2-proxy deletes and re-sets every header it injects, so on an AUTHENTICATED request
    a client's own Authorization header never reaches the upstream. The one way a request
    reaches an upstream unauthenticated is a skip-auth route, and there ``--skip-auth-strip-
    headers`` is what removes the header instead of passing it on. Hence both halves here:
    the flag, and no skip-auth route on this wall.
    """
    args = _container("wall-deployment.yaml")["args"]

    assert "--pass-authorization-header=true" in args
    assert "--skip-auth-strip-headers=true" in args
    assert [arg for arg in args if arg.startswith("--skip-auth")] == ["--skip-auth-strip-headers=true"]
