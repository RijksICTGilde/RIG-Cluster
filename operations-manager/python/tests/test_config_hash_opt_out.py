"""A service can keep its own secret out of the application's config hash.

The ArgoCD CMP plugin hashes every Secret and ConfigMap in an Application and stamps the
result on each pod template as ``checksum/config``, so pods restart when their
configuration changes. That over-approximates: a service may ship a secret only its own
auxiliary pod reads.

Sleep-mode is the case that proved it. Its waker token Secret exists only while a
deployment sleeps, so pruning it on wake changed the hash and restarted the application a
SECOND time, right after it had just come back up. Measured on the sandbox: three
ReplicaSets whose pod templates differed in nothing but ``checksum/config``, with the
awake one identical to the pre-sleep one.

A service therefore says what its secret is (``include_in_config_hash=False``), and the
platform translates that into the label the plugin filters on.
"""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from opi.generation.manifests import (
    CONFIG_HASH_IGNORE_LABEL_KEY,
    CONFIG_HASH_IGNORE_LABEL_VALUE,
    config_hash_labels,
    render_template,
)
from opi.manager.project.manifests.secrets import secret_labels_for
from opi.manager.project_manager import ProjectManager
from opi.services.catalog.base import SecretFileSpec
from opi.services.project_file_handler import ProjectFileHandler
from ruamel.yaml import YAML
from tests.programma import echt_programma

_PLUGIN = Path(__file__).parent.parent.parent.parent / "bootstrap/rig-system/kustomize/configmap-sops-plugin.yaml"


def _hash_command() -> tuple[list[str], str]:
    """The yq call the plugin hashes its render with: the flags and the expression."""
    script = _PLUGIN.read_text()
    match = re.search(r"CONFIG_HASH=\$\(yq ([^']*)'\n(.*?)'", script, re.DOTALL)
    assert match, "de hash-aanroep staat niet meer waar de test hem zoekt"
    return match.group(1).split(), match.group(2)


def _waking_project() -> dict[str, Any]:
    return {
        "name": "proj",
        "services": [{"name": "sleep-mode", "config": {"enabled": True, "match": ["PR-*"]}}],
        "components": [{"name": "frontend", "services": ["publish-on-web"]}],
        "deployments": [
            {
                "name": "PR-1",
                "cluster": "local",
                "namespace": "proj",
                "components": [{"reference": "frontend"}],
                "sleep": {"state": "waking", "wake-token": "enc"},
            }
        ],
    }


async def _render_waker_manifests(monkeypatch) -> list[dict[str, Any]]:
    """The manifests a waking deployment adds, rendered from the real templates."""
    from opi.services.catalog.sleep_mode import token as sleep_token

    async def fake_decrypt(encrypted: str, project_data: dict[str, Any]) -> str:
        return "plaintoken"

    monkeypatch.setattr(sleep_token, "decrypt", fake_decrypt)

    rendered: list[dict[str, Any]] = []

    def capture(*, template_path: str, values: dict[str, Any], **kwargs: Any) -> str:
        rendered.append(YAML().load(render_template(os.path.basename(template_path), values)))
        return "/tmp/x.yaml"

    project = _waking_project()
    manager = ProjectManager.__new__(ProjectManager)
    manager._manifest_generator = MagicMock()
    manager._manifest_generator.create_manifest_file.side_effect = capture
    manager._project_file_handler = ProjectFileHandler()

    await manager._emit_waker_manifests(
        project_data=project,
        deployment=project["deployments"][0],
        component_name="frontend",
        component_reference="frontend",
        unique_name="PR-1-frontend",
        namespace="rig-proj",
        cluster="local",
        project_name="proj",
        service_port=8080,
        output_dir="/tmp/out",
        created_files=[],
        private_key=None,
    )
    return rendered


def _spec(**kwargs: object) -> SecretFileSpec:
    return SecretFileSpec(secret_name="s", secret_pairs={"A": "1"}, **kwargs)  # type: ignore[arg-type]


def test_a_secret_counts_as_application_config_by_default() -> None:
    """Opting out must be a deliberate act: a secret the app reads and that silently
    stopped counting would leave pods running on stale configuration."""
    assert _spec().include_in_config_hash is True
    assert secret_labels_for(_spec()) == {}


def test_opting_out_adds_the_label_the_plugin_filters_on() -> None:
    labels = secret_labels_for(_spec(include_in_config_hash=False))

    assert labels[CONFIG_HASH_IGNORE_LABEL_KEY] == CONFIG_HASH_IGNORE_LABEL_VALUE


def test_opting_out_keeps_the_service_its_own_labels() -> None:
    labels = secret_labels_for(_spec(include_in_config_hash=False, secret_labels={"eigen": "waarde"}))

    assert labels["eigen"] == "waarde"
    assert labels[CONFIG_HASH_IGNORE_LABEL_KEY] == CONFIG_HASH_IGNORE_LABEL_VALUE


def test_the_service_never_writes_the_label_itself() -> None:
    """The whole point of the boolean: a service states what its secret IS and does not
    need to know that a config hash exists, let alone what it is keyed on."""
    source = (Path(__file__).parent.parent / "opi/services/catalog").rglob("*.py")
    for path in source:
        assert CONFIG_HASH_IGNORE_LABEL_KEY not in path.read_text(), path


def test_the_plugin_filters_on_exactly_this_label() -> None:
    """Drift guard across a language boundary.

    The plugin is a shell/yq filter and cannot import the constant, so the string lives
    twice. This fails the moment one side is renamed without the other, which would
    otherwise show up only as pods restarting for no reason.
    """
    script = _PLUGIN.read_text()

    assert CONFIG_HASH_IGNORE_LABEL_KEY in script
    assert CONFIG_HASH_IGNORE_LABEL_VALUE in script


def test_a_configmap_follows_the_same_rule_as_a_secret() -> None:
    """One rule for both kinds, so the waker's ConfigMap can opt out the way its Secret does."""
    assert config_hash_labels(include_in_config_hash=True) == {}
    assert config_hash_labels(include_in_config_hash=False) == {
        CONFIG_HASH_IGNORE_LABEL_KEY: CONFIG_HASH_IGNORE_LABEL_VALUE
    }


def test_the_configmap_template_renders_the_opt_out() -> None:
    values = {
        "name": "c",
        "namespace": "ns",
        "project": {"name": "proj"},
        "data": {"A": "1"},
        "extra_labels": config_hash_labels(include_in_config_hash=False),
    }

    doc = YAML().load(render_template("configmap.yaml.jinja", values))

    assert doc["metadata"]["labels"][CONFIG_HASH_IGNORE_LABEL_KEY] == CONFIG_HASH_IGNORE_LABEL_VALUE


class TestAWakeDoesNotChangeTheConfigHash:
    """A deployment rolled out twice per wake, and this is why.

    The waker's ConfigMap and Secret exist only while a deployment sleeps or wakes. Both
    counted in the hash, so pruning them on wake changed ``checksum/config`` and restarted
    the application right after it had come up. With ``Recreate`` that leaves a gap without
    a pod, and in that gap the waker sends another wake.

    Measured here on what the render of a waking deployment ADDS: as long as every object
    the waker adds carries the opt-out, the hash input of ``waking`` is the same set as
    that of ``awake``.
    """

    @pytest.mark.asyncio
    async def test_the_waker_adds_nothing_the_config_hash_counts(self, monkeypatch) -> None:
        hashed = [
            doc
            for doc in await _render_waker_manifests(monkeypatch)
            if doc["kind"] in ("ConfigMap", "Secret")
            and doc["metadata"].get("labels", {}).get(CONFIG_HASH_IGNORE_LABEL_KEY) != CONFIG_HASH_IGNORE_LABEL_VALUE
        ]

        assert hashed == [], f"deze objecten zitten nog in de config-hash: {[d['metadata']['name'] for d in hashed]}"

    @pytest.mark.asyncio
    async def test_the_waker_emits_a_configmap_and_a_secret_at_all(self, monkeypatch) -> None:
        """Guard on the test above: an empty render would make it pass for nothing."""
        kinds = {doc["kind"] for doc in await _render_waker_manifests(monkeypatch)}

        assert {"ConfigMap", "Secret"} <= kinds


class TestTheHashIgnoresWhereTheOptOutSits:
    """The label alone was not enough: the hash also depended on the ORDER of the stream.

    The plugin writes a ``---`` before each folder it builds, and yq keeps that explicit
    document marker on the first document of the stream. Filter that first document out and
    the marker is gone from the hashed text, so an application whose configuration had not
    changed got a new ``checksum/config``. Measured on the sandbox: the app's hash went
    537c71c49c98fd4a -> f67ea4fc7378e88f the moment the waker's ConfigMap (sorted first by
    kustomize) joined the render, and back again once it was pruned. Two ReplicaSets, two
    rollouts per wake. ``yq -N`` drops the markers, so only the documents count.
    """

    _APP_SECRET = """\
apiVersion: v1
kind: Secret
metadata:
  name: app-platform
type: Opaque
stringData:
  A: "1"
"""

    _IGNORED_CONFIGMAP = f"""\
apiVersion: v1
kind: ConfigMap
metadata:
  name: waker-config
  labels:
    {CONFIG_HASH_IGNORE_LABEL_KEY}: {CONFIG_HASH_IGNORE_LABEL_VALUE}
data:
  B: "2"
"""

    def _hash(self, stream: str) -> str:
        yq = echt_programma("yq")
        command, expression = _hash_command()
        result = subprocess.run(
            [yq, *command, expression, "-"], input=stream, capture_output=True, text=True, check=True
        )
        return hashlib.sha256(result.stdout.encode()).hexdigest()[:16]

    def test_an_ignored_document_in_front_does_not_change_the_hash(self) -> None:
        """``---`` first, as the plugin writes it, and then an opted-out document."""
        without = f"---\n{self._APP_SECRET}"
        with_waker = f"---\n{self._IGNORED_CONFIGMAP}---\n{self._APP_SECRET}"

        assert self._hash(with_waker) == self._hash(without)

    def test_a_document_that_counts_still_changes_the_hash(self) -> None:
        """Guard on the test above: a hash that ignores everything would also pass it."""
        extra = self._IGNORED_CONFIGMAP.replace(
            f"    {CONFIG_HASH_IGNORE_LABEL_KEY}: {CONFIG_HASH_IGNORE_LABEL_VALUE}\n", ""
        ).replace("  labels:\n", "")

        assert self._hash(f"---\n{extra}---\n{self._APP_SECRET}") != self._hash(f"---\n{self._APP_SECRET}")
