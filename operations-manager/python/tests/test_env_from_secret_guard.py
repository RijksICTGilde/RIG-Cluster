"""A rendered pod never reads a Secret this deployment does not write.

The envFrom and the secret file are two separate contributions of one service, and a
service that cannot build its secret used to leave the envFrom behind: the container then
hung on CreateContainerConfigError until the sync timed out. These render a deployment and
run the guard over the result, as ``process_deployment_manifests`` does before the commit.
"""

from __future__ import annotations

import shutil
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from opi.manager.project.errors import ProjectChangeError
from opi.manager.project.manifests.application import ApplicationManifests, deployment_output_dir
from opi.manager.project.manifests.env_from import ensure_env_from_secrets_exist, read_manifest_directory
from opi.manager.project.manifests.repository import RepositoryManifests
from opi.manager.project_manager import ProjectManager
from opi.services.catalog.metrics_scraper import MetricsScraperService
from opi.services.registry import get_service, manifest_services
from opi.services.secrets import (
    DatabaseSecret,
    KeycloakSecret,
    MinIOSecret,
    RedisSecret,
    SeaweedFSSecret,
    SendEmailSecret,
)
from opi.services.services_enums import ServiceType
from opi.utils.age import encrypt_age_content_sync

if TYPE_CHECKING:
    from collections.abc import Callable

pytestmark = pytest.mark.skipif(shutil.which("age-keygen") is None, reason="requires the age-keygen binary")

CLUSTER = "sandboxed-local"
DEPLOYMENT = "main"
TARGET_DIR = "uit"
SCRAPE_TOKEN = "scrape-token-for-this-test"  # a test value, not a secret

#: What provisioning hands the manifest round, one entry per secret map key a service reads.
PROVISIONED_SECRETS: dict[str, Any] = {
    "database": DatabaseSecret(host="db", port=5432, username="u", password="p", database="d", schema="s"),
    "minio": MinIOSecret(host="minio", port=9000, access_key="a", secret_key="s", bucket_name="b"),
    "seaweedfs": SeaweedFSSecret(host="seaweed", port=8333, access_key="a", secret_key="s", bucket_name="b"),
    "keycloak": KeycloakSecret(
        client_id="c",
        client_secret="s",
        public_client_id="p",
        discovery_url="https://kc/realms/r/.well-known/openid-configuration",
        base_url="https://kc",
        realm="r",
    ),
    "redis": RedisSecret(host="redis", port=6379, username="u", password="p", key_prefix="k"),
    ServiceType.SEND_EMAIL.value: SendEmailSecret(
        host="relay", port=587, username="u", password="p", from_address="a@b.nl"
    ),
}


@pytest.fixture
def project_config(monkeypatch: pytest.MonkeyPatch, make_age_keypair: Callable[[], tuple[str, str]]) -> dict[str, str]:
    """A project AGE keypair minted for this test: every manifest path reads it."""
    system_private, system_public = make_age_keypair()
    project_private, project_public = make_age_keypair()
    monkeypatch.setattr("opi.core.config.settings.SOPS_AGE_PRIVATE_KEY", system_private)
    return {
        "age-public-key": project_public,
        "age-private-key": encrypt_age_content_sync(project_private, system_public),
    }


def _project(services: list[str], project_config: dict[str, str]) -> dict[str, Any]:
    return {
        "name": "demo",
        "config": dict(project_config),
        "components": [
            {"name": "web", "type": "single", "ports": {"inbound": [8000]}, "services": services},
        ],
        "deployments": [
            {
                "name": DEPLOYMENT,
                "cluster": CLUSTER,
                "namespace": "demo",
                "components": [{"reference": "web", "image": "nginx:1"}],
            }
        ],
        # The dict form with the approval block: send-email contributes neither envFrom nor
        # secret until the project is approved, and the other services ignore the block.
        "services": [{name: {"config": {"approval": {"status": "approved"}}}} for name in services],
    }


async def _render(project: dict[str, Any], tmp_path: Any, *, provisioned: bool) -> str:
    """Render the deployment and return the directory the commit would carry."""
    with patch("opi.manager.project_manager.KubectlConnector"):
        manager = ProjectManager()
    manager.get_contents = AsyncMock(return_value=project)
    manager.get_name = AsyncMock(return_value=project["name"])
    if provisioned:
        for secret_type, secret in PROVISIONED_SECRETS.items():
            manager._add_secret_to_create(DEPLOYMENT, secret_type, secret)
    git = MagicMock()
    git.get_working_dir = AsyncMock(return_value=str(tmp_path))

    await manager.create_application_manifests(project["deployments"][0], git, TARGET_DIR)
    return deployment_output_dir(str(tmp_path), TARGET_DIR, project["name"], DEPLOYMENT)


async def test_metrics_scraper_without_a_token_is_refused(
    tmp_path, monkeypatch: pytest.MonkeyPatch, project_config: dict[str, str]
) -> None:
    monkeypatch.setattr("opi.core.config.settings.PROMETHEUS_METRICS_AUTH_TOKEN", None)
    output_dir = await _render(
        _project([ServiceType.METRICS_SCRAPER.value], project_config), tmp_path, provisioned=True
    )

    with pytest.raises(ProjectChangeError) as refusal:
        ensure_env_from_secrets_exist(output_dir, DEPLOYMENT)
    assert ServiceType.METRICS_SCRAPER.value in str(refusal.value)
    assert f"{DEPLOYMENT}-metrics-auth" in str(refusal.value)
    assert "web" in str(refusal.value)


async def test_a_database_without_provisioned_credentials_is_refused(tmp_path, project_config: dict[str, str]) -> None:
    output_dir = await _render(
        _project([ServiceType.POSTGRESQL_DATABASE.value], project_config), tmp_path, provisioned=False
    )

    with pytest.raises(ProjectChangeError) as refusal:
        ensure_env_from_secrets_exist(output_dir, DEPLOYMENT)
    assert ServiceType.POSTGRESQL_DATABASE.value in str(refusal.value)
    assert f"{DEPLOYMENT}-database" in str(refusal.value)


async def test_keycloak_without_credentials_is_refused(tmp_path, project_config: dict[str, str]) -> None:
    output_dir = await _render(_project([ServiceType.KEYCLOAK.value], project_config), tmp_path, provisioned=False)

    with pytest.raises(ProjectChangeError) as refusal:
        ensure_env_from_secrets_exist(output_dir, DEPLOYMENT)
    assert f"{DEPLOYMENT}-keycloak" in str(refusal.value)


async def test_a_deployment_with_every_secret_passes(
    tmp_path, monkeypatch: pytest.MonkeyPatch, project_config: dict[str, str]
) -> None:
    monkeypatch.setattr("opi.core.config.settings.PROMETHEUS_METRICS_AUTH_TOKEN", SCRAPE_TOKEN)
    services = [
        ServiceType.POSTGRESQL_DATABASE.value,
        ServiceType.KEYCLOAK.value,
        ServiceType.REDIS.value,
        ServiceType.METRICS_SCRAPER.value,
    ]
    output_dir = await _render(_project(services, project_config), tmp_path, provisioned=True)

    ensure_env_from_secrets_exist(output_dir, DEPLOYMENT)


async def test_a_secret_from_an_earlier_round_counts(tmp_path, project_config: dict[str, str]) -> None:
    """A credential secret that is not rewritten stays in git, so the pod keeps its data."""
    output_dir = await _render(
        _project([ServiceType.POSTGRESQL_DATABASE.value], project_config), tmp_path, provisioned=False
    )
    # As SOPS leaves it: kind and metadata.name are ciphertext too, so only the filename
    # still says which Secret this is.
    earlier = (
        "apiVersion: ENC[AES256_GCM,data:68M=,type:str]\nkind: ENC[AES256_GCM,data:0vfu,type:str]\n"
        "metadata:\n    name: ENC[AES256_GCM,data:IZcF,type:str]\n"
        "stringData:\n    DATABASE_DB: ENC[AES256_GCM,data:gEpN,type:str]\n"
    )
    (tmp_path / TARGET_DIR / f"{DEPLOYMENT}-database-secret.sops.yaml").write_text(earlier, encoding="utf-8")

    ensure_env_from_secrets_exist(output_dir, DEPLOYMENT)


@pytest.mark.parametrize(
    "service_type",
    [
        pytest.param(provider.service_type, id=provider.service_type.value)
        for provider in manifest_services()
        if provider.manifest_secret_class is not None and provider.available_on_cluster(CLUSTER)
    ],
)
async def test_every_service_with_a_secret_renders_it(
    service_type: ServiceType, tmp_path, monkeypatch: pytest.MonkeyPatch, project_config: dict[str, str]
) -> None:
    """A service that adds an envFrom writes the secret behind it, for every service there is."""
    monkeypatch.setattr("opi.core.config.settings.PROMETHEUS_METRICS_AUTH_TOKEN", SCRAPE_TOKEN)
    output_dir = await _render(_project([service_type.value], project_config), tmp_path, provisioned=True)

    ensure_env_from_secrets_exist(output_dir, DEPLOYMENT)
    secret_names, requirements = read_manifest_directory(output_dir)
    # Not vacuous: this service really did put its own secret in the pod's envFrom.
    expected = get_service(service_type).manifest_secret_class
    assert expected is not None
    assert expected.get_secret_name(DEPLOYMENT) in {requirement.secret_name for requirement in requirements}
    assert expected.get_secret_name(DEPLOYMENT) in secret_names


def test_metrics_scraper_needs_the_token_on_the_cluster(monkeypatch: pytest.MonkeyPatch) -> None:
    service = MetricsScraperService()
    monkeypatch.setattr("opi.core.config.settings.PROMETHEUS_METRICS_AUTH_TOKEN", None)
    assert service.available_on_cluster(CLUSTER) is False
    monkeypatch.setattr("opi.core.config.settings.PROMETHEUS_METRICS_AUTH_TOKEN", SCRAPE_TOKEN)
    assert service.available_on_cluster(CLUSTER) is True


async def test_process_deployment_manifests_wires_the_guard_in_before_the_commit(
    tmp_path, project_config: dict[str, str]
) -> None:
    """``ensure_env_from_secrets_exist`` is a function on its own; this is the one line in
    ``process_deployment_manifests`` that actually calls it. Calling the guard directly, as
    the other tests here do, would still pass with that line deleted.
    """
    deployment = {"name": DEPLOYMENT, "cluster": CLUSTER, "namespace": "demo", "repository": "r", "components": []}
    secret_name = f"{DEPLOYMENT}-database"

    with patch("opi.manager.project_manager.KubectlConnector"):
        manager = ProjectManager()
    manager.get_contents = AsyncMock(
        return_value={"name": "demo", "config": dict(project_config), "deployments": [deployment]}
    )
    manager.get_name = AsyncMock(return_value="demo")
    manager.get_repository_path = AsyncMock(return_value="")

    git_connector = MagicMock()
    git_connector.get_working_dir = AsyncMock(return_value=str(tmp_path))

    async def _write_a_stray_env_from(*_args: Any, **_kwargs: Any) -> list[str]:
        # What a service that returns [] from build_secret_files leaves behind: the envFrom
        # without the secret file it names.
        target = tmp_path / CLUSTER / "demo" / DEPLOYMENT
        target.mkdir(parents=True, exist_ok=True)
        (target / "web-deployment.yaml").write_text(
            "kind: Deployment\nmetadata:\n  name: web\nspec:\n  template:\n    spec:\n      containers:\n"
            f"        - envFrom:\n            - secretRef:\n                name: {secret_name}\n"
        )
        return ["web-deployment.yaml"]

    with (
        patch.object(ApplicationManifests, "create_application_manifests", side_effect=_write_a_stray_env_from),
        patch.object(ApplicationManifests, "create_kustomization_file", AsyncMock()) as kustomization,
        patch.object(RepositoryManifests, "prune_obsolete_component_manifests", MagicMock()),
        patch("opi.manager.project.manifests.repository.prune_obsolete_service_manifests"),
        patch("opi.manager.project.manifests.repository.get_prefixed_namespace", return_value="rig-demo"),
        patch("opi.manager.project.manifests.repository.apply_rules_to_directory"),
        patch("opi.manager.project.manifests.repository.encrypt_to_sops_files_or_fail") as encrypt,
        pytest.raises(ProjectChangeError) as refusal,
    ):
        await manager._process_deployment_manifests(deployment, git_connector)

    assert secret_name in str(refusal.value)
    # The refusal happens before anything that would carry the round into git.
    kustomization.assert_not_called()
    encrypt.assert_not_called()
