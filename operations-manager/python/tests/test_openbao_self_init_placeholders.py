"""The placeholders the self-initialization of OpenBao depends on (RC-542).

``statefulset.yaml`` substitutes ``TOKEN_ISSUER_PLACEHOLDER`` and ``OPI_SUBJECT_PLACEHOLDER``
in the config template with a ``sed`` command before OpenBao reads it, using the overlay's
own ``TOKEN_ISSUER`` env value and the pod's own namespace and service account. Nothing
here is typechecked: a mismatched placeholder name, or a cluster overlay patching the wrong
env index, leaves the literal placeholder text in the rendered server config, and OpenBao's
``initialize`` block then binds its JWT role to a string that is never a real subject or
issuer. The same run also catches one overlay's issuer leaking into the other's config.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml
from tests.test_vault_policies import _capabilities

_REPO_ROOT = Path(__file__).resolve().parents[3]
_BASE = _REPO_ROOT / "infrastructure/bootstrap/infrastructure/openbao/controller/base"
_OVERLAYS = _REPO_ROOT / "infrastructure/bootstrap/infrastructure/openbao/controller/overlays"


def _require_kustomize() -> None:
    if shutil.which("kustomize") is None:
        pytest.skip("kustomize ontbreekt")


def _rendered_statefulset(overlay: str) -> dict[str, Any]:
    """The StatefulSet of *overlay*, with the overlay's own patches applied."""
    rendered = subprocess.run(
        ["kustomize", "build", str(_OVERLAYS / overlay), "--load-restrictor", "LoadRestrictionsNone"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    return next(
        document
        for document in yaml.safe_load_all(rendered)
        if document and document["kind"] == "StatefulSet" and document["metadata"]["name"] == "openbao"
    )


def _env_value(container: dict[str, Any], name: str) -> str:
    return next(entry["value"] for entry in container["env"] if entry["name"] == name)


def _substituted_config(container: dict[str, Any], *, namespace: str, service_account: str) -> str:
    """Run the container's own sed script against the real config template, the way the
    init args do at pod startup, stopping before the ``wget`` wait that only a live OpenBao
    answers."""
    script = container["args"][0]
    sed_only = script.split("\nuntil wget", 1)[0]
    config_hcl = yaml.safe_load((_BASE / "configmap.yaml").read_text())["data"]["config.hcl"]
    source = Path.cwd() / "config-template" / "config.hcl"
    target = Path.cwd() / "config" / "config.hcl"
    source.parent.mkdir(parents=True, exist_ok=True)
    target.parent.mkdir(parents=True, exist_ok=True)
    source.write_text(config_hcl)
    sed_only = sed_only.replace("/openbao/config-template/config.hcl", str(source))
    sed_only = sed_only.replace("/openbao/config/config.hcl", str(target))
    env = {
        "HOSTNAME": "openbao-0",
        "TOKEN_ISSUER": _env_value(container, "TOKEN_ISSUER"),
        "POD_NAMESPACE": namespace,
        "OPI_SERVICE_ACCOUNT": service_account,
        "PATH": "/usr/bin:/bin",
    }
    subprocess.run(["/bin/sh", "-ec", sed_only], env=env, check=True, capture_output=True, text=True)
    return target.read_text()


class TestPlaceholderSubstitution:
    @pytest.mark.parametrize("overlay", ["odcn", "odcn-staging"])
    def test_every_placeholder_is_replaced(self, overlay: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _require_kustomize()
        monkeypatch.chdir(tmp_path)
        statefulset = _rendered_statefulset(overlay)
        container = statefulset["spec"]["template"]["spec"]["containers"][0]

        config = _substituted_config(container, namespace="rig-system", service_account="namespace-manager")

        assert "PLACEHOLDER" not in config

    @pytest.mark.parametrize("overlay", ["odcn", "odcn-staging"])
    def test_the_issuer_in_the_config_is_this_overlay_s_own_patched_value(
        self, overlay: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Not the base's placeholder, and not whatever the sibling overlay patched: the
        substitution has to pick up THIS overlay's own ``TOKEN_ISSUER`` env value."""
        _require_kustomize()
        monkeypatch.chdir(tmp_path)
        statefulset = _rendered_statefulset(overlay)
        container = statefulset["spec"]["template"]["spec"]["containers"][0]
        patched_issuer = _env_value(container, "TOKEN_ISSUER")

        config = _substituted_config(container, namespace="rig-system", service_account="namespace-manager")

        assert f'bound_issuer            = "{patched_issuer}"' in config

    def test_the_subject_binds_to_the_namespace_and_service_account_passed_in(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _require_kustomize()
        monkeypatch.chdir(tmp_path)
        statefulset = _rendered_statefulset("odcn")
        container = statefulset["spec"]["template"]["spec"]["containers"][0]

        config = _substituted_config(container, namespace="rig-prd-operations", service_account="namespace-manager")

        assert 'bound_subject           = "system:serviceaccount:rig-prd-operations:namespace-manager"' in config


class TestOpiMayLayDownAKeyButNeverOverwriteOne:
    """RC-557: ``create_key_if_absent`` leans on the ACL being the stronger of its two
    guards (``tests/test_openbao_connector.py``). That only holds if this self-init policy,
    which is the ACL OPI actually logs in with, keeps ``create`` and never gains ``update``
    on a project's key paths."""

    def _policy(self) -> str:
        config_hcl = yaml.safe_load((_BASE / "configmap.yaml").read_text())["data"]["config.hcl"]
        return config_hcl.split('acl/zad-operations-manager"', 1)[1]

    def test_opi_may_create_a_key_but_never_update_one(self) -> None:
        capabilities = _capabilities(self._policy(), "zad/+/kv/data/*")
        assert "create" in capabilities
        assert "update" not in capabilities

    def test_opi_still_reads_and_deletes_for_the_export_on_delete(self) -> None:
        capabilities = _capabilities(self._policy(), "zad/+/kv/data/*")
        assert {"read", "delete"} <= set(capabilities)

    def test_opi_may_not_write_in_the_layout_the_keys_are_moving_out_of(self) -> None:
        """The two paths in root are there for the one-off move only: read it, write it in
        the namespace, remove it there. Never a create, so OPI cannot put anything back."""
        capabilities = _capabilities(self._policy(), "kv/data/projects/*")
        assert set(capabilities) == {"read", "delete"}

    def test_opi_reaches_nothing_outside_the_parent_namespace_of_the_projects(self) -> None:
        """Every project path carries zad/, so the root, the parent itself and any other
        namespace stay out of reach (measured on 2.7.2, RC-562 A-extra)."""
        policy = self._policy()
        assert _capabilities(policy, "sys/namespaces/*") == []
        assert _capabilities(policy, "zad/sys/namespaces/*") != []
