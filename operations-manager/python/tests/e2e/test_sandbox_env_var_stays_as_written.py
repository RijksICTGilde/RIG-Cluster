"""Measured on the cluster: a YAML-shaped env var reaches the container as written.

RC-603. Until this change ``_parse_yaml_env_vars`` read the text with the safe loader
(YAML 1.2) and stringified the result: ``010`` became ``10``, ``True`` became ``true``
and a date was rejected. The same line therefore gave a different value in YAML shape
than in ``KEY=value`` shape.

The measurement reads INSIDE the container and not the Secret: ``envFrom`` is injected
at container start only, so the value in the process is the only proof of what the
running container got.

Both write paths are measured, because they share the parser: the step-up window in the
portal (``A_``) and the ``env_vars`` text field of the component API (``B_``).

Running it (needs a sandbox on this commit)::

    E2E_BASE_URL=https://zad.sandbox.rijksapp.dev \
    E2E_SECRET_KEY=<SECRET_KEY of the sandbox> \
    uv run pytest tests/e2e/test_sandbox_env_var_stays_as_written.py -m "e2e and sandbox" -v -o addopts=""
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import pytest
from tests.e2e.conftest import FORGEJO_VERIFY_SSL, SANDBOX_TEST_USER
from tests.e2e.helpers import cluster, sandbox_api
from tests.e2e.helpers.lifecycle import RUNNABLE_IMAGE, CreatedProject, create_project_via_wizard
from tests.e2e.helpers.step_up import context_with_fresh_step_up, fill_env_vars_window
from tests.e2e.helpers.wizard import unique_project_name

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from collections.abc import Generator

    from playwright.sync_api import Browser, BrowserContext
    from tests.e2e.helpers.forgejo import ForgejoClient

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.sandbox,
    pytest.mark.slow,
    pytest.mark.timeout(1500),
    pytest.mark.own_project(reason="writes env vars on its own component and reads them in the container"),
]

_VERIFY_SSL = FORGEJO_VERIFY_SSL
_COMPONENT = "web"
_API_COMPONENT = "api"

#: Every shape YAML 1.2 would read as something other than the text that was written.
AS_WRITTEN: dict[str, str] = {
    "OCT": "010",
    "ZERO": "007",
    "FLOAT": "1.10",
    "EXP": "1e3",
    "YES": "yes",
    "ON": "on",
    "TRUE": "True",
    "DATE": "2026-01-01",
}
#: Generous: a rollout on the busy Kind sandbox waits for ArgoCD.
_POD_TIMEOUT = 420.0


def _yaml_text(prefix: str) -> str:
    return "\n".join(f"{prefix}_{name}: {value}" for name, value in AS_WRITTEN.items())


@pytest.fixture(scope="module")
def project(
    sandbox_context: BrowserContext,
    sandbox_url: str,
    forgejo: ForgejoClient,
) -> Generator[CreatedProject]:
    """A project of its own with a running component; it cleans itself up."""
    page = sandbox_context.new_page()
    created: CreatedProject | None = None
    try:
        created = create_project_via_wizard(
            page,
            sandbox_url,
            forgejo,
            unique_project_name(),
            user_email=SANDBOX_TEST_USER["email"],
            component_name=_COMPONENT,
        )
        yield created
    finally:
        page.close()
        if created is not None:
            sandbox_api.delete_project_via_api(sandbox_url, created.name, created.api_key, verify_ssl=_VERIFY_SSL)


@pytest.fixture(scope="module")
def namespace(project: CreatedProject) -> str:
    namespaces = cluster._project_namespaces(project.name)
    assert namespaces, f"No namespace for project '{project.name}'"
    return namespaces[0]


def _assert_as_written(namespace: str, pod_prefix: str, prefix: str, probe: str) -> None:
    """Every value stands verbatim in a running pod with this name prefix."""
    first_name, first_value = next(iter(AS_WRITTEN.items()))
    found: list[str] = []

    def _check() -> bool:
        for pod in cluster.running_pod_names(namespace, pod_prefix):
            if cluster.env_in_pod(namespace, pod, f"{prefix}_{first_name}", probe=f"{probe}a") == first_value:
                found.append(pod)
                return True
        return False

    assert cluster.wait_for(_check, timeout=_POD_TIMEOUT, interval=10), (
        f"No pod in {namespace} with {prefix}_{first_name}={first_value}. "
        f"Pods now: {cluster.running_pod_names(namespace, pod_prefix)}"
    )
    pod = found[-1]
    measured = {
        name: cluster.env_in_pod(namespace, pod, f"{prefix}_{name}", probe=f"{probe}{index}")
        for index, name in enumerate(AS_WRITTEN)
    }
    assert measured == dict(AS_WRITTEN.items()), f"The container got other values than written: {measured}"
    logger.info("RC-603 %s in pod %s: %s", prefix, pod, measured)


def test_yaml_from_the_window_reaches_the_container_verbatim(
    project: CreatedProject, sandbox_url: str, namespace: str, browser: Browser
) -> None:
    if not cluster.kubectl_available():
        pytest.skip("kubectl not available")

    context = context_with_fresh_step_up(browser, sandbox_url)
    page = context.new_page()
    try:
        fill_env_vars_window(page, sandbox_url, project.name, _COMPONENT, _yaml_text("A"))
    finally:
        page.close()
        context.close()

    _assert_as_written(namespace, project.deployment_name, "A", "rc603a")


def test_yaml_through_the_api_env_vars_field_reaches_the_container_verbatim(
    project: CreatedProject, sandbox_url: str, namespace: str
) -> None:
    """The text field of the component API reads the same parser as the window."""
    if not cluster.kubectl_available():
        pytest.skip("kubectl not available")

    sandbox_api.add_component(
        sandbox_url,
        project.name,
        project.api_key,
        component_name=_API_COMPONENT,
        image=RUNNABLE_IMAGE,
        deployment_names=[project.deployment_name],
        env_vars=_yaml_text("B"),
        verify_ssl=_VERIFY_SSL,
        timeout=600.0,
    )

    _assert_as_written(namespace, f"{project.deployment_name}-{_API_COMPONENT}", "B", "rc603b")
