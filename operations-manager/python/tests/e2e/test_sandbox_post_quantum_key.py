"""A project created on the sandbox gets a post-quantum AGE key, and its deployment comes up.

The proof for step 3 of the RC-540 acceptance: ``generate_age_key_pair`` now makes a hybrid
ML-KEM-768 + X25519 pair, so every new project carries one, and the namespace secret the CMP
renders with holds that same key type. See ``features/age-post-quantum.md``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from opi.utils.age import PQ_IDENTITY_PREFIX, PQ_RECIPIENT_PREFIX, carries_encrypted_value
from tests.e2e.helpers import cluster

if TYPE_CHECKING:
    from tests.e2e.helpers.forgejo import ForgejoClient
    from tests.e2e.helpers.lifecycle import CreatedProject

pytestmark = [pytest.mark.e2e, pytest.mark.sandbox]


def test_a_new_project_holds_a_post_quantum_key(shared_project: CreatedProject, forgejo: ForgejoClient) -> None:
    """The project file carries the new key type, and its private half stays wrapped."""
    project = forgejo.get_project_yaml(shared_project.name)
    assert project is not None, f"no project file for {shared_project.name}"

    public_key = project["config"]["age-public-key"]
    assert public_key.startswith(PQ_RECIPIENT_PREFIX), f"not a post-quantum recipient: {public_key[:12]}"
    assert len(public_key) == 1959, f"a post-quantum recipient is 1959 characters, this one is {len(public_key)}"
    assert carries_encrypted_value(project["config"]["age-private-key"]), "the private half is not stored encrypted"


def test_the_namespace_secret_holds_a_post_quantum_identity(shared_project: CreatedProject) -> None:
    """What the CMP renders the project's SOPS files with is the same key type."""
    if not cluster.kubectl_available():
        pytest.skip("no kubectl against the sandbox cluster")

    namespace = f"rig-{shared_project.name}"
    assert cluster.wait_for(lambda: cluster.namespace_exists(namespace), timeout=180.0), (
        f"namespace {namespace} did not appear"
    )

    values = cluster.secret_values(namespace, "sops-age-key")
    identity = next((value for value in values.values() if PQ_IDENTITY_PREFIX in value), None)
    assert identity is not None, f"no post-quantum identity in secret sops-age-key of {namespace}"


def test_the_deployment_of_a_post_quantum_project_comes_up(shared_project: CreatedProject) -> None:
    """A project whose secrets sit under a post-quantum key still rolls out."""
    if not cluster.kubectl_available():
        pytest.skip("no kubectl against the sandbox cluster")

    assert cluster.wait_for_project_apps_healthy(shared_project.name, timeout=600.0), (
        f"the ArgoCD applications of {shared_project.name} did not become healthy"
    )
