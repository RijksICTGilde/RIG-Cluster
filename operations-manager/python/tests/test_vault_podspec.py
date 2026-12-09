"""What an init container and an extra mount add to a podspec, and what the vault adds.

Two layers in one file, because they measure the same render:

1. the GENERIC half, with a made-up service. ``init_containers`` and ``volume_mounts`` are
   fields of ``ManifestContribution`` and not of the vault, so they have to work without it;
2. the vault half, with the real service: the podspec a deployment gets, and the init
   script that fills it, run against a fake ``bao``.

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
from opi.services.registry import get_service
from opi.services.services_enums import ServiceType
from opi.utils.naming import SHARED_VAULT_SECRET_NAME
from tests.platform_image_fixtures import TEST_IMAGES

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
    "image": TEST_IMAGES["openbao"],
    "jwt_mount": "jwt",
    "kv_mount": "kv",
    "namespace": "zad/sample",
    "role": "zad-project-sample-dep",
    "secret_names": [SHARED_VAULT_SECRET_NAME, "dep"],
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


def _vault_contribution(cluster: str = "sandboxed-local") -> ManifestContribution:
    project = {
        "name": "sample",
        "services": [ServiceType.VAULT.value],
        "components": [{"name": "comp", "services": [ServiceType.VAULT.value]}],
        "deployments": [
            {
                "name": "dep",
                "cluster": cluster,
                "namespace": "sample",
                "components": [{"reference": "comp"}],
            }
        ],
    }
    ctx = ManifestContext(
        deployment_name="dep",
        project_data=project,
        unique_name="dep-comp",
        cluster=cluster,
        get_secret=lambda *args: None,
        component_def={"name": "comp"},
    )
    return get_service(ServiceType.VAULT).contribute_manifest_context(ctx)


@pytest.fixture
def vault_podspec() -> dict[str, Any]:
    """The podspec of a component that ticked the vault, through the service itself."""
    variables = dict(BASE)
    apply_manifest_contributions(variables, [_vault_contribution()])
    return _podspec(variables)


class TestTheVaultHalf:
    def test_the_init_container_fetches_both_secrets(self, vault_podspec: dict[str, Any]) -> None:
        init = vault_podspec["initContainers"][0]
        assert init["name"] == INIT_CONTAINER_NAME
        assert init["image"] == settings.OPENBAO_IMAGE
        env = {entry["name"]: entry["value"] for entry in init["env"]}
        assert env["SECRETS"] == f"{SHARED_VAULT_SECRET_NAME} dep"
        assert env["ROLE"] == "zad-project-sample_dep"
        assert env["SECRETS_PATH"] == SECRETS_WRITE_PATH

    def test_the_keys_live_in_memory_and_the_app_cannot_write_them(self, vault_podspec: dict[str, Any]) -> None:
        volume = next(v for v in vault_podspec["volumes"] if v["name"] == SECRETS_VOLUME_NAME)
        assert volume["emptyDir"]["medium"] == "Memory"
        mounts = [m for m in vault_podspec["containers"][0]["volumeMounts"] if m["name"] == SECRETS_VOLUME_NAME]
        # The directory itself, because which keys are in the two secrets is the team's
        # business and OPI never reads them, so it cannot name a subPath per key.
        assert [(m["mountPath"], m.get("subPath"), m["readOnly"]) for m in mounts] == [
            (settings.OPENBAO_SECRETS_PATH, None, True)
        ]

    def test_nothing_is_mounted_inside_the_service_account_path(self, vault_podspec: dict[str, Any]) -> None:
        """The pod's own service-account token sits under ``/secrets/kubernetes.io``, and a
        mount of ours there would take it away."""
        for container in vault_podspec["containers"] + vault_podspec["initContainers"]:
            for mount in container.get("volumeMounts", []) or []:
                assert "/secrets/kubernetes.io" not in mount["mountPath"]

    def test_the_mountpoint_of_the_service_account_token_is_made_first(self, init_script: str) -> None:
        """The kubelet mounts that token INSIDE our read-only directory, and the runtime
        cannot create the directory for it there: the pod then fails to start with
        "read-only file system" (measured on the sandbox, 08-12-2026)."""
        assert 'mkdir -p "$SECRETS_PATH/kubernetes.io/serviceaccount"' in init_script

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

    def test_a_cluster_without_a_vault_gets_nothing(self) -> None:
        """Every cluster has its own OpenBao, and a cluster without one has no vault to read."""
        contribution = _vault_contribution(cluster="odcn-production")
        assert contribution.init_containers == []
        assert contribution.volume_mounts == []
        assert contribution.env_vars == {}


#: A ``bao`` that answers out of a directory per secret: one file per key, holding its value.
#: It answers the two calls the script makes, in the shape bao 2.7.2 answers them, down to
#: the ``custom_metadata`` in the metadata block that the name parsing has to step over.
FAKE_BAO = """#!/bin/sh
case "$1" in
  write)
    echo "fake-token"
    exit 0
    ;;
  read)
    path="$3"
    dir="$FAKE_DIR/${path##*/}"
    if [ -n "${FAKE_READ_ERROR:-}" ]; then
      echo "$FAKE_READ_ERROR" >&2
      exit "${FAKE_READ_EXIT:-2}"
    fi
    [ -d "$dir" ] || { echo "No value found at $path" >&2; exit 2; }
    printf '{\\n  "data": {\\n    "metadata": {\\n      "custom_metadata": null\\n    },\\n'
    printf '    "subkeys": {\\n'
    for file in "$dir"/*; do
      [ -e "$file" ] || continue
      printf '      "%s": null,\\n' "$(basename "$file")"
    done
    printf '    }\\n  }\\n}\\n'
    exit 0
    ;;
  kv)
    if [ -n "${FAKE_KV_ERROR:-}" ]; then
      echo "$FAKE_KV_ERROR" >&2
      exit "${FAKE_KV_EXIT:-1}"
    fi
    key=""
    path=""
    for arg in "$@"; do
      case "$arg" in
        -field=*) key="${arg#-field=}" ;;
        -*|kv|get) ;;
        *) path="$arg" ;;
      esac
    done
    cat "$FAKE_DIR/${path##*/}/$key"
    exit 0
    ;;
esac
"""


def _run_init_script(
    script: str,
    tmp_path: Path,
    content: dict[str, dict[str, str]],
    timeout: float = 10,
    **extra_env: str,
) -> subprocess.CompletedProcess[str]:
    """Run the init container's script against a fake ``bao`` holding *content*.

    *content* maps a secret name to its keys and values. Returns the finished process and
    leaves the secrets directory at ``tmp_path / "secrets"``.
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    bao_path = bin_dir / "bao"
    bao_path.write_text(FAKE_BAO)
    bao_path.chmod(bao_path.stat().st_mode | stat.S_IEXEC)

    fake_dir = tmp_path / "vault"
    for secret, keys in content.items():
        (fake_dir / secret).mkdir(parents=True)
        for key, value in keys.items():
            (fake_dir / secret / key).write_text(value)

    secrets_dir = tmp_path / "secrets"
    secrets_dir.mkdir()
    token_dir = tmp_path / "token"
    token_dir.mkdir()
    (token_dir / "token").write_text("sa-token")

    env = dict(os.environ)
    env["PATH"] = f"{bin_dir}:{env['PATH']}"
    env["JWT_MOUNT"] = "jwt"
    env["ROLE"] = "zad-project-sample-dep"
    env["KV_MOUNT"] = "kv"
    env["NAMESPACE"] = "zad/sample"
    env["SECRETS"] = f"{SHARED_VAULT_SECRET_NAME} dep"
    env["SECRETS_PATH"] = str(secrets_dir)
    env["TOKEN_FILE"] = str(token_dir / "token")
    env["FAKE_DIR"] = str(fake_dir)
    env.update(extra_env)

    return subprocess.run(["/bin/sh", "-eu", "-c", script], capture_output=True, text=True, env=env, timeout=timeout)


@pytest.fixture
def init_script(vault_podspec: dict[str, Any]) -> str:
    return str(vault_podspec["initContainers"][0]["args"][0])


class TestTheInitScriptWritesEveryKeyOfBothSecrets:
    def test_both_secrets_land_as_files(self, init_script: str, tmp_path: Path) -> None:
        content = {SHARED_VAULT_SECRET_NAME: {"SHARED": "s"}, "dep": {"OWN": "o"}}

        result = _run_init_script(init_script, tmp_path, content)

        assert result.returncode == 0, result.stdout + result.stderr
        assert (tmp_path / "secrets" / "SHARED").read_text() == "s"
        assert (tmp_path / "secrets" / "OWN").read_text() == "o"

    def test_the_deployment_wins_a_key_that_is_in_both(self, init_script: str, tmp_path: Path) -> None:
        content = {SHARED_VAULT_SECRET_NAME: {"BOTH": "van-het-project"}, "dep": {"BOTH": "van-de-deployment"}}

        _run_init_script(init_script, tmp_path, content)

        assert (tmp_path / "secrets" / "BOTH").read_text() == "van-de-deployment"

    def test_a_multiline_value_keeps_its_trailing_newline(self, init_script: str, tmp_path: Path) -> None:
        """RC-538: ``bao kv get`` writes straight to the file, because command substitution
        strips a trailing newline and a certificate has to land byte-for-byte."""
        content = {SHARED_VAULT_SECRET_NAME: {"TLS_CERT": "line-one\nline-two\n"}, "dep": {}}

        result = _run_init_script(init_script, tmp_path, content)

        assert result.returncode == 0, result.stdout + result.stderr
        assert (tmp_path / "secrets" / "TLS_CERT").read_bytes() == b"line-one\nline-two\n"

    def test_a_secret_that_does_not_exist_is_no_error(self, init_script: str, tmp_path: Path) -> None:
        """A project that only filled the shared secret has no secret of its own yet."""
        result = _run_init_script(init_script, tmp_path, {SHARED_VAULT_SECRET_NAME: {"SHARED": "s"}})

        assert result.returncode == 0, result.stdout + result.stderr
        assert [path.name for path in (tmp_path / "secrets").iterdir() if path.is_file()] == ["SHARED"]

    def test_a_name_that_is_not_a_safe_filename_is_skipped(self, init_script: str, tmp_path: Path) -> None:
        """A key name is a filename in the pod, and the team types it in the vault itself, so
        the script is the only place that can refuse one."""
        content = {
            SHARED_VAULT_SECRET_NAME: {"GOED": "g", "niet goed": "x", ".verborgen": "y", "kubernetes.io": "z"},
            "dep": {},
        }

        result = _run_init_script(init_script, tmp_path, content)

        assert result.returncode == 0, result.stdout + result.stderr
        assert [path.name for path in (tmp_path / "secrets").iterdir() if path.is_file()] == ["GOED"]
        assert "overgeslagen" in result.stderr


class TestOnlyADefinitiveAnswerFailsTheInitContainer:
    """Waiting is normal, failing is not: as long as the answer may change, the pod stays on
    ``Init:0/1`` rather than in CrashLoopBackOff. The messages are the ones bao 2.7.2 prints
    itself, because the script decides on the text.
    """

    def test_no_right_to_a_secret_fails(self, init_script: str, tmp_path: Path) -> None:
        result = _run_init_script(
            init_script,
            tmp_path,
            {SHARED_VAULT_SECRET_NAME: {}},
            FAKE_READ_ERROR="Code: 403. Errors: * permission denied",
        )

        assert result.returncode == 1, result.stdout + result.stderr
        assert "geen recht op secret" in result.stderr

    def test_a_key_without_an_ordinary_value_fails(self, init_script: str, tmp_path: Path) -> None:
        result = _run_init_script(
            init_script,
            tmp_path,
            {SHARED_VAULT_SECRET_NAME: {"RAAR": "x"}, "dep": {}},
            FAKE_KV_ERROR='Field "RAAR" not present in map',
            FAKE_KV_EXIT="1",
        )

        assert result.returncode == 1, result.stdout + result.stderr
        assert "geen gewone waarde" in result.stderr

    def test_a_message_the_script_does_not_know_is_retried(self, init_script: str, tmp_path: Path) -> None:
        """The other half of the rule: an unknown failure keeps the pod on ``Init:0/1``."""
        with pytest.raises(subprocess.TimeoutExpired) as waiting:
            _run_init_script(
                init_script,
                tmp_path,
                {SHARED_VAULT_SECRET_NAME: {}},
                timeout=2,
                FAKE_READ_ERROR="connection refused",
            )

        # TimeoutExpired carries the output as bytes, text=True or not.
        assert b"over 5s opnieuw" in (waiting.value.stdout or b"")


def _deployment_manifests(ticked: tuple[str, ...] = ("comp",)) -> list:
    """What the service contributes for a deployment, with the vault ticked on *ticked*."""
    deployment = {
        "name": "dep",
        "cluster": "sandboxed-local",
        "namespace": "sample",
        "components": [{"reference": "comp"}, {"reference": "other"}],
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


class TestTheEgressPolicyFollowsTheTick:
    """The pods need a rule towards OpenBao, and only the ones that read from it.

    The absence matters as much as the presence: the symmetric prune keys on the filename,
    so unticking a component has to stop producing the file, otherwise the rule stays behind
    forever.
    """

    def test_a_ticked_component_gets_an_egress_rule(self) -> None:
        specs = _deployment_manifests()
        assert len(specs) == 1
        egress = specs[0].values["egress"]
        assert egress[0]["ports"] == [8200]
        assert egress[0]["peer"]["pod_labels"] == {"app": "openbao"}
        assert specs[0].values["ingress"] == [], "the ingress side belongs to OpenBao itself"

    def test_the_filename_carries_the_prefix_the_prune_keys_on(self) -> None:
        assert _deployment_manifests()[0].filename.startswith(f"dep-{ServiceType.VAULT.value}-")

    def test_only_the_ticked_components_get_a_rule(self) -> None:
        """RC-557: the vault is ticked per component, so a component that reads nothing out
        of it must not be allowed to reach OpenBao either."""
        assert [spec.values["pod_selector"]["app"] for spec in _deployment_manifests(ticked=("comp",))] == ["dep-comp"]

    def test_both_ticked_components_get_their_own_rule(self) -> None:
        specs = _deployment_manifests(ticked=("comp", "other"))
        assert [spec.values["pod_selector"]["app"] for spec in specs] == ["dep-comp", "dep-other"]

    def test_no_ticked_component_means_no_rule(self) -> None:
        assert _deployment_manifests(ticked=()) == []
