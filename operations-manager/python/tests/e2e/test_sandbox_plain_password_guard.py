"""RC-648 on a live sandbox: the sandbox may hold ``plain:`` passwords, no other cluster may.

The sandbox runs with four ``plain:`` values in its overlay configmap, so the normal
course here is a pod that comes up and a log without a refusal. The refusal is measured on the
same running pod with the same real values, by calling the guard with ``ENVIRONMENT=production``:
it has to name every carrying setting and never the value behind it.

The project-file half is measured three times: over every file already in the sandbox
``zad-projects``, over one project created through the wizard in this run, and by offering the
service-config API a ``plain:`` secret, which has to be refused without a commit. All three only
read the form, never a value.

Run with:

    eval "$(sandbox-gegevens --env)"
    uv run pytest tests/e2e/test_sandbox_plain_password_guard.py -m "e2e and sandbox" -v
"""

from __future__ import annotations

import subprocess
from typing import TYPE_CHECKING

import httpx
import pytest
import yaml
from opi.runtime.startup.startup import PLAIN_GUARDED_SETTINGS, PLAIN_REFUSAL_FRAGMENT
from opi.utils.age import PLAIN_PREFIX, carries_encrypted_value
from tests.e2e.conftest import SANDBOX_TEST_USER
from tests.e2e.helpers import cluster, sandbox_api
from tests.e2e.helpers.lifecycle import API_VERIFY_SSL, create_project_via_wizard
from tests.e2e.helpers.wizard import unique_project_name

if TYPE_CHECKING:
    from collections.abc import Iterator

    from playwright.sync_api import BrowserContext
    from tests.e2e.helpers.forgejo import ForgejoClient
    from tests.e2e.helpers.lifecycle import CreatedProject

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.sandbox,
    pytest.mark.serial,
    pytest.mark.own_project(reason="the fresh-project fixture creates and deletes its own project"),
]

#: A value with no secret in it, for the run that has to pass. It travels through argv.
BARE_STAND_IN = "not-a-secret"

#: The service-config field the API has to refuse unencrypted: one private registry whose token
#: carries the prefix. ``image-registries`` at project level declares it AGE-encrypted.
PLAIN_REGISTRY_CONFIG = {
    "registries": [
        {
            "name": "plainprobe",
            "upstream": "ghcr.io/plainprobe",
            "username": "plainprobe",
            "password": f"{PLAIN_PREFIX}{BARE_STAND_IN}",
        }
    ]
}

#: Printed by the probe once the guard let it through, so "no refusal" is a positive signal
#: instead of an empty output.
STARTED_MARKER = "GUARD-PASSED"

#: Says whether the refusal carried a value. Weighed inside the pod, so the real secret never
#: leaves it; the settings come from the mounted configmap, not from the pod's environment.
NO_LEAK_MARKER = "LEAK=no"

PROBE = f"""
from opi.core.config import settings
from opi.runtime.startup.startup import PLAIN_GUARDED_SETTINGS, refuse_plain_passwords_outside_development

print("ENVIRONMENT=" + settings.ENVIRONMENT)
carrying = [n for n in PLAIN_GUARDED_SETTINGS if (getattr(settings, n) or "").startswith("{PLAIN_PREFIX}")]
print("CARRYING=" + ",".join(carrying))
try:
    refuse_plain_passwords_outside_development()
except RuntimeError as refusal:
    bodies = [(getattr(settings, n) or "").removeprefix("{PLAIN_PREFIX}") for n in carrying]
    leaked = [b for b in bodies if b and b in str(refusal)]
    print("LEAK=" + ("yes" if leaked else "no"))
    raise
print("{STARTED_MARKER}")
"""


def _probe_the_guard(*env_pairs: str) -> subprocess.CompletedProcess[str]:
    """Run the guard inside the running OPI pod, with ``env_pairs`` layered on its own env."""
    return subprocess.run(
        [
            "kubectl",
            "exec",
            f"deploy/{cluster.OPI_DEPLOYMENT}",
            "-n",
            cluster.OPI_NAMESPACE,
            "--",
            "env",
            "ENVIRONMENT=production",
            "PYTHONPATH=/app",
            *env_pairs,
            "python",
            "-c",
            PROBE,
        ],
        capture_output=True,
        text=True,
        timeout=180.0,
        check=False,
    )


@pytest.fixture(scope="module", autouse=True)
def _needs_the_cluster() -> None:
    if not cluster.kubectl_available():
        pytest.skip("no reachable cluster")


def test_the_sandbox_pod_runs_with_its_plain_passwords() -> None:
    """The sandbox is a development environment, so the guard lets its four values through."""
    pod = cluster.opi_pod()
    ready = cluster.kubectl(
        "get", "pod", pod, "-n", cluster.OPI_NAMESPACE, "-o", "jsonpath={.status.conditions[?(@.type=='Ready')].status}"
    )
    assert ready.strip() == "True", f"OPI pod {pod} is not Ready"

    log = cluster.kubectl("logs", pod, "-n", cluster.OPI_NAMESPACE, "--tail=-1", timeout=120.0)
    assert PLAIN_REFUSAL_FRAGMENT not in log, "the sandbox pod logged the plain-password refusal"


def test_the_guard_refuses_the_real_sandbox_values_outside_development() -> None:
    result = _probe_the_guard()

    assert result.returncode != 0, f"the guard let production through: {result.stdout}"
    assert "ENVIRONMENT=production" in result.stdout
    carrying = _carrying(result.stdout)
    assert carrying, "no setting on the sandbox carries the prefix, so nothing was measured"
    for name in carrying:
        assert name in result.stderr, f"{name} carries the prefix but the refusal does not name it"
    assert STARTED_MARKER not in result.stdout
    assert NO_LEAK_MARKER in result.stdout, "the refusal wrote the value down"


def test_the_guard_passes_with_bare_values() -> None:
    result = _probe_the_guard(*(f"{name}={BARE_STAND_IN}" for name in PLAIN_GUARDED_SETTINGS))

    assert result.returncode == 0, f"a bare value was refused: {result.stderr[-800:]}"
    assert _carrying(result.stdout) == [], "the stand-in values did not reach the settings"
    assert STARTED_MARKER in result.stdout


def test_no_project_file_on_the_sandbox_carries_a_plain_password(forgejo: ForgejoClient) -> None:
    names = sorted(forgejo.list_project_names())
    assert names, "no project file in the sandbox zad-projects, so nothing was measured"

    for name in names:
        raw = forgejo.get_project_file(name)
        assert raw is not None, f"project file of '{name}' could not be read"
        assert PLAIN_PREFIX not in raw, f"project file of '{name}' carries a {PLAIN_PREFIX} value"
        for repository in yaml.safe_load(raw).get("repositories") or []:
            password = repository.get("password")
            if password:
                assert carries_encrypted_value(password), (
                    f"repository '{repository.get('name')}' of '{name}' holds its password unencrypted"
                )


@pytest.fixture(scope="module")
def fresh_project(
    sandbox_context: BrowserContext,
    sandbox_url: str,
    forgejo: ForgejoClient,
) -> Iterator[CreatedProject]:
    """One project born in this run, shared by the two tests below and removed afterwards."""
    page = sandbox_context.new_page()
    created = None
    try:
        created = create_project_via_wizard(
            page,
            sandbox_url,
            forgejo,
            unique_project_name(),
            user_email=SANDBOX_TEST_USER["email"],
        )
        yield created
    finally:
        page.close()
        if created is not None:
            sandbox_api.delete_project_via_api(sandbox_url, created.name, created.api_key, verify_ssl=API_VERIFY_SSL)


def test_a_freshly_created_project_file_carries_its_password_encrypted(
    fresh_project: CreatedProject, forgejo: ForgejoClient
) -> None:
    """A project born in this run writes its repository password encrypted, never as ``plain:``."""
    raw = forgejo.get_project_file(fresh_project.name)
    assert raw is not None, f"the wizard reported '{fresh_project.name}' but no project file was written"
    assert PLAIN_PREFIX not in raw, f"the fresh project file of '{fresh_project.name}' carries a {PLAIN_PREFIX} value"

    repositories = yaml.safe_load(raw).get("repositories") or []
    assert repositories, "the fresh project file holds no repository to measure"
    assert carries_encrypted_value(repositories[0]["password"]), (
        "the fresh project file holds its repository password unencrypted"
    )


def test_the_service_config_api_refuses_a_plain_secret(
    fresh_project: CreatedProject, sandbox_url: str, forgejo: ForgejoClient
) -> None:
    """A ``plain:`` registry token offered to the service-config API is refused, and nothing commits."""
    before = len(forgejo.project_commits(fresh_project.name))

    with httpx.Client(verify=API_VERIFY_SSL, timeout=60.0) as client:
        response = client.put(
            f"{sandbox_url.rstrip('/')}/api/v2/projects/{fresh_project.name}/services/image-registries/config/project",
            json=PLAIN_REGISTRY_CONFIG,
            headers={"X-API-Key": fresh_project.api_key, "Content-Type": "application/json"},
        )

    assert 400 <= response.status_code < 500, f"the API accepted a {PLAIN_PREFIX} token: {response.status_code}"
    assert "password" in response.text, f"the refusal does not name the field: {response.text[:400]}"
    assert len(forgejo.project_commits(fresh_project.name)) == before, (
        f"the refused {PLAIN_PREFIX} token still produced a commit in zad-projects"
    )

    raw = forgejo.get_project_file(fresh_project.name)
    assert raw is not None
    assert PLAIN_PREFIX not in raw, "the refused token landed in the project file after all"


def _carrying(stdout: str) -> list[str]:
    """The settings the probe reported as carrying the prefix."""
    for line in stdout.splitlines():
        if line.startswith("CARRYING="):
            return [name for name in line.removeprefix("CARRYING=").split(",") if name]
    raise AssertionError(f"the probe printed no CARRYING line: {stdout}")
