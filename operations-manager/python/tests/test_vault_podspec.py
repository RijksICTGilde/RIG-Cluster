"""What an init container and an extra mount add to a podspec, and what the vault adds.

Two layers in one file, because they measure the same render:

1. the GENERIC half, with a made-up service. ``init_containers`` and ``volume_mounts`` are
   fields of ``ManifestContribution`` and not of the vault, so they have to work without it;
2. the vault half, with the real service: the podspec a deployment with keys gets.

The second half exists because of a bug it catches: ``vault.keys`` in a Jinja template
resolves to the dict's METHOD instead of the list, which made every render of a project with
a vault fall over. A template that is never rendered is a template that does not work.
"""

from __future__ import annotations

import os
import stat
import subprocess
from typing import TYPE_CHECKING, Any

import pytest
import yaml
from opi.core.config import settings
from opi.generation.manifests import render_template
from opi.manager.project.manifests.contributions import apply_manifest_contributions
from opi.services.catalog.base import (
    DeploymentManifestContext,
    ManifestContext,
    ManifestContribution,
    VolumeMountSpec,
)
from opi.services.catalog.vault import (
    INIT_CONTAINER_NAME,
    SECRETS_DIR_ENV_VAR,
    SECRETS_VOLUME_NAME,
    SECRETS_WRITE_PATH,
    TOKEN_VOLUME_NAME,
)
from opi.services.catalog.vault.config_model import MAX_KEYS, VaultDeploymentConfig
from opi.services.registry import get_service
from opi.services.services_enums import ServiceType
from pydantic import ValidationError

if TYPE_CHECKING:
    from pathlib import Path

#: What ``deployment.yaml.jinja`` needs to render at all, with nothing from any service in
#: it. Each test adds its own contribution on top.
BASE: dict[str, Any] = {
    "name": "dep-comp",
    "namespace": "rig-sample",
    "project": {"name": "sample"},
    "imageURL": "ghcr.io/x/y:1",
    "imagePullPolicy": "IfNotPresent",
    "inbound_ports": [8080],
    "cluster": "sandboxed-local",
    "replicas": 1,
    "resources_requests_memory": "64Mi",
    "resources_requests_cpu": "10m",
    "resources_limits_memory": "128Mi",
    "resources_limits_cpu": "100m",
    "probe_scheme": "none",
    "storage_configs": [],
    "env_vars": {},
}

#: The variables the vault's init template reads. Written out here so the generic test can
#: include a template without calling the service.
VAULT_VARS: dict[str, Any] = {
    "address": "http://openbao.rig-system.svc.cluster.local:8200",
    "image": "openbao/openbao:2.7.2",
    "jwt_mount": "jwt",
    "key_names": ["STRIPE_KEY", "MOLLIE_KEY"],
    "kv_mount": "kv",
    "kv_path": "projects/sample",
    "role": "zad-project-sample",
    "secrets_path": SECRETS_WRITE_PATH,
    "secrets_volume": SECRETS_VOLUME_NAME,
    "token_audience": "openbao",
    "token_path": "/vault/token",
    "token_volume": TOKEN_VOLUME_NAME,
}


def _podspec(variables: dict[str, Any]) -> dict[str, Any]:
    return yaml.safe_load(render_template("deployment.yaml.jinja", variables))["spec"]["template"]["spec"]


class TestTheGenericHalf:
    """A service contributes an init container and a mount, without the vault existing."""

    def test_a_contribution_lands_in_the_podspec(self) -> None:
        variables = dict(BASE)
        apply_manifest_contributions(
            variables,
            [
                ManifestContribution(
                    init_containers=["vault"],
                    volume_mounts=[VolumeMountSpec(name="sample-volume", mount_path="/somewhere", read_only=True)],
                    # The template behind the name reads this. The contribution itself is
                    # service-agnostic; the template it points at is not.
                    template_vars={"vault": VAULT_VARS},
                )
            ],
        )
        assert variables["init_containers"] == ["vault"]
        spec = _podspec(variables)
        assert [c["name"] for c in spec["initContainers"]] == ["vault"]
        assert ("sample-volume", "/somewhere", True) in [
            (m["name"], m["mountPath"], m.get("readOnly")) for m in spec["containers"][0]["volumeMounts"]
        ]

    def test_two_contributions_add_up(self) -> None:
        """Additive and not overriding, which is the whole reason they are fields of their own."""
        variables = dict(BASE)
        apply_manifest_contributions(
            variables,
            [
                ManifestContribution(volume_mounts=[VolumeMountSpec(name="one", mount_path="/one")]),
                ManifestContribution(volume_mounts=[VolumeMountSpec(name="two", mount_path="/two")]),
            ],
        )
        assert [m.name for m in variables["extra_volume_mounts"]] == ["one", "two"]

    def test_without_a_contribution_there_are_no_init_containers(self) -> None:
        """The podspec of a project that contributes nothing may not change."""
        assert "initContainers" not in _podspec(dict(BASE))


@pytest.fixture
def vault_podspec() -> dict[str, Any]:
    """The podspec of a deployment with two keys, through the service itself."""
    project = {
        "name": "sample",
        "services": [ServiceType.VAULT.value],
        "deployments": [
            {
                "name": "dep",
                "cluster": "sandboxed-local",
                "namespace": "sample",
                "components": [{"reference": "comp"}],
                "services": [{"name": ServiceType.VAULT.value, "config": {"keys": ["STRIPE_KEY", "MOLLIE_KEY"]}}],
            }
        ],
    }
    ctx = ManifestContext(
        deployment_name="dep",
        project_data=project,
        unique_name="dep-comp",
        cluster="sandboxed-local",
        get_secret=lambda *args: None,
        component_def={"name": "comp"},
    )
    contribution = get_service(ServiceType.VAULT).contribute_manifest_context(ctx)
    variables = dict(BASE)
    apply_manifest_contributions(variables, [contribution])
    return _podspec(variables)


class TestTheVaultHalf:
    def test_the_init_container_fetches_the_named_keys(self, vault_podspec: dict[str, Any]) -> None:
        init = vault_podspec["initContainers"][0]
        assert init["name"] == INIT_CONTAINER_NAME
        assert init["image"] == settings.OPENBAO_IMAGE
        env = {entry["name"]: entry["value"] for entry in init["env"]}
        assert env["KEYS"] == "STRIPE_KEY MOLLIE_KEY"
        assert env["ROLE"] == "zad-project-sample"
        assert env["SECRETS_PATH"] == SECRETS_WRITE_PATH

    def test_the_keys_live_in_memory_and_the_app_cannot_write_them(self, vault_podspec: dict[str, Any]) -> None:
        volume = next(v for v in vault_podspec["volumes"] if v["name"] == SECRETS_VOLUME_NAME)
        assert volume["emptyDir"]["medium"] == "Memory"
        mounts = [m for m in vault_podspec["containers"][0]["volumeMounts"] if m["name"] == SECRETS_VOLUME_NAME]
        assert [(m["mountPath"], m["subPath"], m["readOnly"]) for m in mounts] == [
            (f"{settings.OPENBAO_SECRETS_PATH}/STRIPE_KEY", "STRIPE_KEY", True),
            (f"{settings.OPENBAO_SECRETS_PATH}/MOLLIE_KEY", "MOLLIE_KEY", True),
        ]

    def test_nothing_is_mounted_over_the_service_account_token(self, vault_podspec: dict[str, Any]) -> None:
        """A mount on the secrets directory itself hides /run/secrets/kubernetes.io, and with
        it every call the application makes to the Kubernetes API."""
        forbidden = {"/run/secrets", "/var/run/secrets"}
        for container in vault_podspec["containers"] + vault_podspec["initContainers"]:
            for mount in container.get("volumeMounts", []) or []:
                path = mount["mountPath"].rstrip("/")
                assert path not in forbidden
                assert "/secrets/kubernetes.io" not in path

    def test_the_app_is_told_where_its_keys_are(self, vault_podspec: dict[str, Any]) -> None:
        env = {entry["name"]: entry["value"] for entry in vault_podspec["containers"][0]["env"]}
        assert env[SECRETS_DIR_ENV_VAR] == settings.OPENBAO_SECRETS_PATH
        assert [name for name in env if name.startswith("VAULT_")] == [SECRETS_DIR_ENV_VAR], (
            "VAULT_ADDR and VAULT_TOKEN belong to a vault client, and the application is not one"
        )

    def test_the_pod_logs_in_with_a_token_of_its_own(self, vault_podspec: dict[str, Any]) -> None:
        """A projected token with the audience of the JWT mount, and mounted nowhere but in
        the init container: the application has no business seeing the login token."""
        volume = next(v for v in vault_podspec["volumes"] if v["name"] == TOKEN_VOLUME_NAME)
        source = volume["projected"]["sources"][0]["serviceAccountToken"]
        assert source["audience"] == settings.OPENBAO_TOKEN_AUDIENCE
        assert TOKEN_VOLUME_NAME not in [m["name"] for m in vault_podspec["containers"][0]["volumeMounts"]]

    def test_the_init_container_carries_requests_and_a_tight_security_context(
        self, vault_podspec: dict[str, Any]
    ) -> None:
        """Without requests the Capsule quota on ODCN refuses the whole pod."""
        init = vault_podspec["initContainers"][0]
        assert init["resources"]["requests"]["cpu"]
        assert init["resources"]["requests"]["memory"]
        assert init["securityContext"]["allowPrivilegeEscalation"] is False
        assert init["securityContext"]["runAsNonRoot"] is True
        assert init["securityContext"]["capabilities"]["drop"] == ["ALL"]

    def test_a_deployment_without_keys_gets_nothing(self) -> None:
        """No keys means no init container: otherwise every pod start waits on OpenBao for a
        project that reads nothing out of it."""
        project = {
            "name": "sample",
            "services": [ServiceType.VAULT.value],
            "deployments": [{"name": "dep", "cluster": "sandboxed-local", "namespace": "sample"}],
        }
        ctx = ManifestContext(
            deployment_name="dep",
            project_data=project,
            unique_name="dep-comp",
            cluster="sandboxed-local",
            get_secret=lambda *args: None,
        )
        contribution = get_service(ServiceType.VAULT).contribute_manifest_context(ctx)
        assert contribution.init_containers == []
        assert contribution.volume_mounts == []
        assert contribution.env_vars == {}


FAKE_BAO = """#!/bin/sh
case "$1" in
  write)
    echo "fake-token"
    exit 0
    ;;
  kv)
    if [ -n "${FAKE_KV_ERROR:-}" ]; then
      echo "$FAKE_KV_ERROR" >&2
      exit "${FAKE_KV_EXIT:-1}"
    fi
    printf '%s' "$FAKE_VALUE"
    exit 0
    ;;
esac
"""


def _run_init_script(
    script: str, tmp_path: Path, timeout: float = 10, **extra_env: str
) -> subprocess.CompletedProcess[str]:
    """Run the init container's script against a fake ``bao`` on PATH.

    Returns the finished process and leaves the secrets directory at ``tmp_path / "secrets"``.
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    bao_path = bin_dir / "bao"
    bao_path.write_text(FAKE_BAO)
    bao_path.chmod(bao_path.stat().st_mode | stat.S_IEXEC)

    secrets_dir = tmp_path / "secrets"
    secrets_dir.mkdir()
    token_dir = tmp_path / "token"
    token_dir.mkdir()
    (token_dir / "token").write_text("sa-token")

    env = dict(os.environ)
    env["PATH"] = f"{bin_dir}:{env['PATH']}"
    env["JWT_MOUNT"] = "jwt"
    env["ROLE"] = "zad-project-sample"
    env["KV_MOUNT"] = "kv"
    env["KV_PATH"] = "projects/sample"
    env["KEYS"] = "TLS_CERT"
    env["SECRETS_PATH"] = str(secrets_dir)
    env["TOKEN_FILE"] = str(token_dir / "token")
    env["FAKE_VALUE"] = ""
    env.update(extra_env)

    return subprocess.run(["/bin/sh", "-eu", "-c", script], capture_output=True, text=True, env=env, timeout=timeout)


class TestTheInitScriptWritesTheValueDirectly:
    """RC-538: ``bao kv get`` writes straight to the secrets file instead of going through
    ``$(...)``, because command substitution strips a trailing newline, and a certificate or
    any other multi-line value must land in the pod byte-for-byte."""

    def test_a_multiline_value_keeps_its_trailing_newline(self, vault_podspec: dict[str, Any], tmp_path: Path) -> None:
        script = vault_podspec["initContainers"][0]["args"][0]

        result = _run_init_script(script, tmp_path, FAKE_VALUE="line-one\nline-two\n")

        assert result.returncode == 0, result.stdout + result.stderr
        assert (tmp_path / "secrets" / "TLS_CERT").read_bytes() == b"line-one\nline-two\n"


class TestAKeyWithoutAValueStopsTheInitContainer:
    """RC-557: a key that ZAD named but nobody filled in yet carries the placeholder, which
    has no field ``value``. The messages are the ones bao 2.7.2 prints itself
    (``internal/command/util.go:132`` and ``kv_get.go:198``), because the script decides on
    the text: anything it does not recognise is a temporary failure it keeps retrying.
    """

    @pytest.mark.parametrize(
        ("message", "exit_code", "expected"),
        [
            ('Field "value" not present in map', "1", "heeft nog geen waarde"),
            ("No data found at kv/data/projects/sample/TLS_CERT", "2", "staat niet in de vault"),
            ("No value found at kv/data/projects/sample/TLS_CERT", "2", "staat niet in de vault"),
        ],
    )
    def test_a_definitive_answer_fails_instead_of_waiting(
        self, vault_podspec: dict[str, Any], tmp_path: Path, message: str, exit_code: str, expected: str
    ) -> None:
        script = vault_podspec["initContainers"][0]["args"][0]

        result = _run_init_script(script, tmp_path, FAKE_KV_ERROR=message, FAKE_KV_EXIT=exit_code)

        assert result.returncode == 1, result.stdout + result.stderr
        assert expected in result.stderr
        assert "TLS_CERT" in result.stderr
        assert "over 5s opnieuw" not in result.stdout

    def test_a_message_the_script_does_not_know_is_retried(self, vault_podspec: dict[str, Any], tmp_path: Path) -> None:
        """The other half of the rule: an unknown failure keeps the pod on ``Init:0/1``."""
        script = vault_podspec["initContainers"][0]["args"][0]

        with pytest.raises(subprocess.TimeoutExpired) as waiting:
            _run_init_script(script, tmp_path, timeout=2, FAKE_KV_ERROR="connection refused", FAKE_KV_EXIT="2")

        # TimeoutExpired carries the output as bytes, text=True or not.
        assert b"over 5s opnieuw" in (waiting.value.stdout or b"")


class TestAKeyNameCannotEscapeItsPath:
    """A key name becomes a path segment in the vault AND a filename in the pod.

    So this is not a formatting rule: a name with a ``/`` or a ``..`` in it would reach for
    another project's keys, or write a file outside the mount. Both halves of the rule are
    measured here, because the form and the API both lean on this model.
    """

    @pytest.mark.parametrize(
        "name",
        ["../X", "A/B", "/ABS", "A..B", "X" * 64, "stripe-key", "-LEAD", "", "A.B", "kubernetes.io", "1KEY", "A-B"],
    )
    def test_a_name_that_is_not_a_safe_segment_is_refused(self, name: str) -> None:
        with pytest.raises(ValidationError):
            VaultDeploymentConfig(keys=[name])

    def test_an_ordinary_list_is_accepted(self) -> None:
        """An environment-variable name in capitals, which is what the app reads as a file."""
        assert VaultDeploymentConfig(keys=["STRIPE_KEY", "_X"]).keys == ["STRIPE_KEY", "_X"]

    def test_the_same_name_twice_is_refused(self) -> None:
        """Two equal names give two mounts on one mountPath, which the API server refuses."""
        with pytest.raises(ValidationError):
            VaultDeploymentConfig(keys=["STRIPE_KEY", "STRIPE_KEY"])

    def test_there_is_a_bound_on_how_many_keys_one_deployment_mounts(self) -> None:
        """Every key is a file in a tmpfs volume and a call before the pod can serve."""
        assert VaultDeploymentConfig(keys=[f"K{i}" for i in range(MAX_KEYS)]).keys
        with pytest.raises(ValidationError):
            VaultDeploymentConfig(keys=[f"K{i}" for i in range(MAX_KEYS + 1)])


def _deployment_manifests(keys: list[str], ticked: tuple[str, ...] = ("comp",)) -> list:
    """What the service contributes for a deployment that names *keys*, with the vault
    ticked on the components in *ticked*."""
    deployment = {
        "name": "dep",
        "cluster": "sandboxed-local",
        "namespace": "sample",
        "components": [{"reference": "comp"}, {"reference": "other"}],
        "services": [{"name": ServiceType.VAULT.value, "config": {"keys": keys}}] if keys else [],
    }
    ctx = DeploymentManifestContext(
        project_name="sample",
        project_data={
            "name": "sample",
            "services": [ServiceType.VAULT.value],
            "components": [
                {"name": name, "services": [ServiceType.VAULT.value] if name in ticked else []}
                for name in ("comp", "other")
            ],
            "deployments": [deployment],
        },
        deployment=deployment,
        cluster="sandboxed-local",
        namespace="rig-sample",
    )
    return get_service(ServiceType.VAULT).contribute_deployment_manifests(ctx)


class TestTheEgressPolicyFollowsTheKeys:
    """The pods need a rule towards OpenBao, and only while they actually read from it.

    The absence matters as much as the presence: the symmetric prune keys on the filename,
    so a deployment that stops naming keys has to stop producing the file, otherwise the
    rule stays behind forever.
    """

    def test_a_deployment_with_keys_gets_an_egress_rule(self) -> None:
        specs = _deployment_manifests(["STRIPE_KEY"])
        assert len(specs) == 1
        egress = specs[0].values["egress"]
        assert egress[0]["ports"] == [8200]
        assert egress[0]["peer"]["pod_labels"] == {"app": "openbao"}
        assert specs[0].values["ingress"] == [], "the ingress side belongs to OpenBao itself"

    def test_the_filename_carries_the_prefix_the_prune_keys_on(self) -> None:
        assert _deployment_manifests(["STRIPE_KEY"])[0].filename.startswith(f"dep-{ServiceType.VAULT.value}-")

    def test_a_deployment_without_keys_gets_no_rule(self) -> None:
        assert _deployment_manifests([]) == []

    def test_only_the_ticked_components_get_a_rule(self) -> None:
        """RC-557: the vault is ticked per component, so a component that reads nothing out
        of it must not be allowed to reach OpenBao either."""
        specs = _deployment_manifests(["STRIPE_KEY"], ticked=("comp",))
        assert [spec.values["pod_selector"]["app"] for spec in specs] == ["dep-comp"]

    def test_both_ticked_components_get_their_own_rule(self) -> None:
        specs = _deployment_manifests(["STRIPE_KEY"], ticked=("comp", "other"))
        assert [spec.values["pod_selector"]["app"] for spec in specs] == ["dep-comp", "dep-other"]

    def test_no_ticked_component_means_no_rule(self) -> None:
        assert _deployment_manifests(["STRIPE_KEY"], ticked=()) == []


class TestTheKeyEditableRejectsABadName:
    """The form path (``VAULT_KEY_ITEM_EDITABLE``) must refuse exactly what the config
    model refuses, since both are the user's only two ways to set a key name."""

    def test_a_lowercase_name_is_rejected(self) -> None:
        from opi.services.catalog.vault.editables import VAULT_KEY_ITEM_EDITABLE

        assert VAULT_KEY_ITEM_EDITABLE.validator.validate("stripe-key") != []

    def test_an_uppercase_name_is_accepted(self) -> None:
        from opi.services.catalog.vault.editables import VAULT_KEY_ITEM_EDITABLE

        assert VAULT_KEY_ITEM_EDITABLE.validator.validate("STRIPE_KEY") == []

    def test_a_name_longer_than_the_model_allows_is_rejected(self) -> None:
        from opi.services.catalog.vault.config_model import MAX_KEY_LENGTH
        from opi.services.catalog.vault.editables import VAULT_KEY_ITEM_EDITABLE

        assert VAULT_KEY_ITEM_EDITABLE.validator.validate("A" * (MAX_KEY_LENGTH + 1)) != []
        assert VAULT_KEY_ITEM_EDITABLE.validator.validate("A" * MAX_KEY_LENGTH) == []


class TestTheDeploymentModalFlow:
    """The key list is edited per deployment, through the generic indexed-flow
    machinery (``modal-edit-vault-deployment-N``)."""

    def test_the_modal_flow_exists_for_a_deployment_index(self) -> None:
        from opi.forms.visualizers.flows import get_flow

        flow = get_flow("modal-edit-vault-deployment-1")

        assert flow.target is not None
        assert (flow.target.list_key, flow.target.index) == ("deployments", 1)
        assert len(flow.sections) == 1

    def test_a_different_index_targets_its_own_deployment_and_field_path(self) -> None:
        from opi.forms.visualizers.flows import get_flow

        flow = get_flow("modal-edit-vault-deployment-0")

        assert flow.target.index == 0
        field_names = [seq.field_name for fieldset in flow.sections[0].layout for seq in fieldset.children]
        assert field_names == ["deployments[0]/services{vault}/config/keys"]
