"""
Tests for the kubectl connector.
"""

import asyncio
import base64
import json
import os
import tempfile
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from opi.connectors.kubectl import (
    CRASH_LOOP_REASON,
    KubectlConnectionError,
    KubectlConnector,
    KubectlExecutionError,
    create_kubectl_connector,
)
from ruamel.yaml import YAML


@pytest.fixture(autouse=True)
def _reset_singleton():
    """Reset KubectlConnector singleton between tests."""
    KubectlConnector._instance = None
    KubectlConnector._initialized = False
    yield
    KubectlConnector._instance = None
    KubectlConnector._initialized = False


@pytest.fixture
def connector():
    """Create a KubectlConnector with asyncio.create_task patched out."""
    with patch("opi.connectors.kubectl.asyncio.create_task", new=MagicMock()):
        return KubectlConnector()


@pytest.fixture
def manifest_file():
    """Create a temporary manifest file for testing."""
    temp_dir = tempfile.TemporaryDirectory()
    manifest_path = os.path.join(temp_dir.name, "test_manifest.yaml")

    with open(manifest_path, "w") as f:
        f.write("""apiVersion: v1
kind: Namespace
metadata:
  name: {{ namespace }}
  labels:
    argocd.argoproj.io/managed-by: {{ manager }}
    created-by: operations-manager
""")

    yield manifest_path
    temp_dir.cleanup()


@pytest.fixture
def variables():
    return {"namespace": "test-project", "manager": "rig-system"}


def test_create_kubectl_connector():
    """Test creating a kubectl connector."""
    with patch("opi.connectors.kubectl.asyncio.create_task", new=MagicMock()):
        connector = create_kubectl_connector()
        assert isinstance(connector, KubectlConnector)


def test_template_manifest(connector, manifest_file, variables):
    """Test templating a manifest with variables."""
    with open(manifest_file) as f:
        manifest_content = f.read()

    result = connector.template_manifest(manifest_content, variables)

    assert "name: test-project" in result
    assert "argocd.argoproj.io/managed-by: rig-system" in result


async def test_apply_manifest(connector, manifest_file, variables):
    """Test applying a manifest."""
    with patch.object(connector, "_run_kubectl_command", new_callable=AsyncMock) as mock_run_cmd:
        mock_run_cmd.return_value = ("namespace/test-project created", "", 0)

        # Success returns None (no raise).
        assert await connector.apply_manifest(manifest_file, variables) is None
        mock_run_cmd.assert_called_once()
        args = mock_run_cmd.call_args[0][0]
        assert args[0] == "apply"
        assert args[1] == "-f"


async def test_apply_manifest_failure(connector, manifest_file, variables):
    """Test applying a manifest with a failure raises with the reason."""
    with patch.object(connector, "_run_kubectl_command", new_callable=AsyncMock) as mock_run_cmd:
        mock_run_cmd.return_value = ("", "Error: unable to recognize", 1)

        with pytest.raises(KubectlExecutionError, match="unable to recognize"):
            await connector.apply_manifest(manifest_file, variables)


async def test_a_failed_namespace_listing_raises_instead_of_answering_empty(connector):
    """argocd_orphan_sweep catches this exception to refuse (RC-226). Answering with an
    empty map instead would leave that except dead and the sweep would report SCHOON over a
    cluster it read nothing in, because without --namespace this map IS its work list."""
    with patch.object(connector, "_run_kubectl_command", new_callable=AsyncMock) as mock_run_cmd:
        mock_run_cmd.return_value = ("", "Error from server (Forbidden): namespaces is forbidden", 1)

        with pytest.raises(KubectlExecutionError, match="Forbidden"):
            await connector.get_namespace_label_map("created-by")


async def test_a_namespace_without_the_label_is_present_with_an_empty_value(connector):
    """``labels: null`` is how a namespace with no labels at all comes back, and
    argocd_orphan_sweep builds its allowlist from the value of every namespace it is given."""
    with patch.object(connector, "_run_kubectl_command", new_callable=AsyncMock) as mock_run_cmd:
        mock_run_cmd.return_value = (
            '{"items": [{"metadata": {"name": "rig-prd-mpfm-w3h", "labels": {"created-by": "operations-manager"}}},'
            ' {"metadata": {"name": "ingress-nginx", "labels": {"app": "x"}}},'
            ' {"metadata": {"name": "kube-node-lease", "labels": null}}]}',
            "",
            0,
        )

        assert await connector.get_namespace_label_map("created-by") == {
            "rig-prd-mpfm-w3h": "operations-manager",
            "ingress-nginx": "",
            "kube-node-lease": "",
        }


async def test_resource_exists_true_when_kubectl_finds_it(connector):
    with patch.object(connector, "_run_kubectl_command", new_callable=AsyncMock) as mock_run_cmd:
        mock_run_cmd.return_value = ("role.rbac.authorization.k8s.io/cmp-sops-key-reader", "", 0)

        assert await connector.resource_exists("role", "cmp-sops-key-reader", "rig-demo") is True
        args = mock_run_cmd.call_args[0][0]
        assert args == ["get", "role", "cmp-sops-key-reader", "-n", "rig-demo", "-o", "name"]


async def test_resource_exists_false_on_notfound(connector):
    with patch.object(connector, "_run_kubectl_command", new_callable=AsyncMock) as mock_run_cmd:
        mock_run_cmd.return_value = (
            "",
            'Error from server (NotFound): roles.rbac.authorization.k8s.io "cmp-sops-key-reader" not found',
            1,
        )

        assert await connector.resource_exists("role", "cmp-sops-key-reader", "rig-demo") is False


async def test_resource_exists_none_on_an_unexpected_error(connector):
    """RC-384: onbekend moet onbekend blijven, een caller mag hier geen 'bestaat niet' van maken."""
    with patch.object(connector, "_run_kubectl_command", new_callable=AsyncMock) as mock_run_cmd:
        mock_run_cmd.return_value = ("", "Error from server (Forbidden): roles is forbidden", 1)

        assert await connector.resource_exists("role", "cmp-sops-key-reader", "rig-demo") is None


def _pod_json(*init_container_statuses: dict) -> str:
    return json.dumps(
        {
            "items": [
                {
                    "metadata": {"name": "dep-comp-abc"},
                    "status": {"initContainerStatuses": list(init_container_statuses)},
                }
            ]
        }
    )


class TestGetPodInitStates:
    """What RC-528's sanitize check (``_still_starting``) reads: whether a pod's init
    container is still on its way, stuck, or already finished."""

    async def test_not_connected_yields_nothing(self, connector):
        KubectlConnector.is_connected = False
        assert await connector.get_pod_init_states("rig-sample", "app=dep-comp") == []

    async def test_a_running_init_container_is_initializing(self, connector):
        KubectlConnector.is_connected = True
        with patch.object(connector, "_run_kubectl_command", new_callable=AsyncMock) as mock_run_cmd:
            mock_run_cmd.return_value = (
                _pod_json({"state": {"running": {"startedAt": "2026-11-28T10:00:00Z"}}}),
                "",
                0,
            )

            states = await connector.get_pod_init_states("rig-sample", "app=dep-comp")

        assert states == [{"name": "dep-comp-abc", "initializing": True, "init_crash_loop": False}]

    async def test_a_crash_loop_is_not_initializing(self, connector):
        KubectlConnector.is_connected = True
        with patch.object(connector, "_run_kubectl_command", new_callable=AsyncMock) as mock_run_cmd:
            mock_run_cmd.return_value = (
                _pod_json({"state": {"waiting": {"reason": CRASH_LOOP_REASON}}}),
                "",
                0,
            )

            states = await connector.get_pod_init_states("rig-sample", "app=dep-comp")

        assert states == [{"name": "dep-comp-abc", "initializing": False, "init_crash_loop": True}]

    async def test_waiting_on_something_other_than_a_crash_loop_is_initializing(self, connector):
        """E.g. ``PodInitializing``: on its way, not broken."""
        KubectlConnector.is_connected = True
        with patch.object(connector, "_run_kubectl_command", new_callable=AsyncMock) as mock_run_cmd:
            mock_run_cmd.return_value = (
                _pod_json({"state": {"waiting": {"reason": "PodInitializing"}}}),
                "",
                0,
            )

            states = await connector.get_pod_init_states("rig-sample", "app=dep-comp")

        assert states == [{"name": "dep-comp-abc", "initializing": True, "init_crash_loop": False}]

    async def test_a_finished_init_container_is_neither(self, connector):
        KubectlConnector.is_connected = True
        with patch.object(connector, "_run_kubectl_command", new_callable=AsyncMock) as mock_run_cmd:
            mock_run_cmd.return_value = (_pod_json({"state": {"terminated": {"exitCode": 0}}}), "", 0)

            states = await connector.get_pod_init_states("rig-sample", "app=dep-comp")

        assert states == [{"name": "dep-comp-abc", "initializing": False, "init_crash_loop": False}]

    async def test_a_pod_with_no_init_containers_at_all_is_neither(self, connector):
        KubectlConnector.is_connected = True
        with patch.object(connector, "_run_kubectl_command", new_callable=AsyncMock) as mock_run_cmd:
            mock_run_cmd.return_value = (_pod_json(), "", 0)

            states = await connector.get_pod_init_states("rig-sample", "app=dep-comp")

        assert states == [{"name": "dep-comp-abc", "initializing": False, "init_crash_loop": False}]

    async def test_a_failed_command_yields_an_empty_list_instead_of_raising(self, connector):
        """Best-effort like the rest of this connector: a sanitize check must not crash on a
        kubectl that cannot answer."""
        KubectlConnector.is_connected = True
        with patch.object(connector, "_run_kubectl_command", new_callable=AsyncMock) as mock_run_cmd:
            mock_run_cmd.return_value = ("", "Error from server (Forbidden): pods is forbidden", 1)

            assert await connector.get_pod_init_states("rig-sample", "app=dep-comp") == []

    async def test_unparsable_json_yields_an_empty_list(self, connector):
        KubectlConnector.is_connected = True
        with patch.object(connector, "_run_kubectl_command", new_callable=AsyncMock) as mock_run_cmd:
            mock_run_cmd.return_value = ("not json", "", 0)

            assert await connector.get_pod_init_states("rig-sample", "app=dep-comp") == []


async def test_secret_exists_delegates_to_resource_exists_with_secret_as_the_type(connector):
    with patch.object(connector, "resource_exists", new_callable=AsyncMock) as mock_resource_exists:
        mock_resource_exists.return_value = True

        assert await connector.secret_exists("sops-age-key", "rig-demo") is True
        mock_resource_exists.assert_awaited_once_with("secret", "sops-age-key", "rig-demo")


async def test_get_namespaced_resource_returns_the_parsed_resource(connector):
    with patch.object(connector, "_run_kubectl_command", new_callable=AsyncMock) as mock_run_cmd:
        mock_run_cmd.return_value = ('{"status": {"phase": "Cluster in healthy state"}}', "", 0)

        resource = await connector.get_namespaced_resource(
            "clusters.postgresql.cnpg.io", "demo-db", "rig-demo-infrastructure"
        )

        assert resource == {"status": {"phase": "Cluster in healthy state"}}
        args = mock_run_cmd.call_args[0][0]
        assert args == [
            "get",
            "clusters.postgresql.cnpg.io",
            "demo-db",
            "-n",
            "rig-demo-infrastructure",
            "-o",
            "json",
        ]


async def test_get_namespaced_resource_is_none_on_notfound(connector):
    with patch.object(connector, "_run_kubectl_command", new_callable=AsyncMock) as mock_run_cmd:
        mock_run_cmd.return_value = (
            "",
            'Error from server (NotFound): clusters.postgresql.cnpg.io "demo-db" not found',
            1,
        )

        assert (
            await connector.get_namespaced_resource("clusters.postgresql.cnpg.io", "demo-db", "rig-demo-infrastructure")
            is None
        )


async def test_get_namespaced_resource_is_none_on_an_unexpected_error(connector):
    """A caller distinguishes absent from unreadable only through the log line, never the
    return value: both must stay None so an RBAC gap cannot be read as 'does not exist'."""
    with patch.object(connector, "_run_kubectl_command", new_callable=AsyncMock) as mock_run_cmd:
        mock_run_cmd.return_value = ("", "Error from server (Forbidden): clusters is forbidden", 1)

        assert (
            await connector.get_namespaced_resource("clusters.postgresql.cnpg.io", "demo-db", "rig-demo-infrastructure")
            is None
        )


async def test_get_namespaced_resource_is_none_on_unparseable_json(connector):
    with patch.object(connector, "_run_kubectl_command", new_callable=AsyncMock) as mock_run_cmd:
        mock_run_cmd.return_value = ("not json", "", 0)

        assert (
            await connector.get_namespaced_resource("clusters.postgresql.cnpg.io", "demo-db", "rig-demo-infrastructure")
            is None
        )


async def test_get_namespaced_resource_is_none_when_the_result_is_not_an_object(connector):
    with patch.object(connector, "_run_kubectl_command", new_callable=AsyncMock) as mock_run_cmd:
        mock_run_cmd.return_value = ("[]", "", 0)

        assert (
            await connector.get_namespaced_resource("clusters.postgresql.cnpg.io", "demo-db", "rig-demo-infrastructure")
            is None
        )


async def test_get_cluster_resources_returns_the_parsed_items(connector):
    with patch.object(connector, "_run_kubectl_command", new_callable=AsyncMock) as mock_run_cmd:
        mock_run_cmd.return_value = ('{"items": [{"metadata": {"name": "nginx"}}]}', "", 0)

        resources = await connector.get_cluster_resources("ingressclass")

        assert resources == [{"metadata": {"name": "nginx"}}]
        args = mock_run_cmd.call_args[0][0]
        assert args == ["get", "ingressclass", "-o", "json"]


async def test_get_cluster_resources_is_none_on_a_failed_read(connector):
    """None and not an empty list: a failed read may never pass as 'there are none'."""
    with patch.object(connector, "_run_kubectl_command", new_callable=AsyncMock) as mock_run_cmd:
        mock_run_cmd.return_value = ("", "Error from server (Forbidden): ingressclasses is forbidden", 1)

        assert await connector.get_cluster_resources("ingressclass") is None


async def test_get_cluster_resources_is_none_on_unparseable_json(connector):
    with patch.object(connector, "_run_kubectl_command", new_callable=AsyncMock) as mock_run_cmd:
        mock_run_cmd.return_value = ("not json", "", 0)

        assert await connector.get_cluster_resources("ingressclass") is None


async def test_get_cluster_resources_drops_non_object_items(connector):
    with patch.object(connector, "_run_kubectl_command", new_callable=AsyncMock) as mock_run_cmd:
        mock_run_cmd.return_value = ('{"items": [{"metadata": {"name": "nginx"}}, "not-an-object"]}', "", 0)

        assert await connector.get_cluster_resources("ingressclass") == [{"metadata": {"name": "nginx"}}]


async def test_apply_labels_to_resource_sets_all_labels_in_one_call(connector):
    """RC-316: namespace creation sets managed-by and Pod Security labels together."""
    with patch.object(connector, "_run_kubectl_command", new_callable=AsyncMock) as mock_run_cmd:
        mock_run_cmd.return_value = ("", "", 0)

        result = await connector.apply_labels_to_resource(
            resource_type="namespace",
            resource_name="rig-myproject",
            labels={"argocd.argoproj.io/managed-by": "rig-system", "pod-security.kubernetes.io/enforce": "baseline"},
        )

        assert result is True
        mock_run_cmd.assert_called_once()
        args = mock_run_cmd.call_args[0][0]
        assert args[:3] == ["label", "namespace", "rig-myproject"]
        assert "argocd.argoproj.io/managed-by=rig-system" in args
        assert "pod-security.kubernetes.io/enforce=baseline" in args
        assert "--overwrite" in args
        assert "-n" not in args, "namespace is cluster-scoped, no -n flag"


async def test_apply_labels_to_resource_with_no_labels_skips_kubectl(connector):
    """An empty dict (e.g. a cluster without pod_security configured) is a no-op, not a call."""
    with patch.object(connector, "_run_kubectl_command", new_callable=AsyncMock) as mock_run_cmd:
        assert await connector.apply_labels_to_resource(resource_type="namespace", resource_name="x", labels={})

        mock_run_cmd.assert_not_called()


async def test_apply_labels_to_resource_retries_then_succeeds(connector):
    with (
        patch.object(connector, "_run_kubectl_command", new_callable=AsyncMock) as mock_run_cmd,
        patch("asyncio.sleep", new=AsyncMock()),
    ):
        mock_run_cmd.side_effect = [("", "conflict", 1), ("", "", 0)]

        result = await connector.apply_labels_to_resource(
            resource_type="namespace", resource_name="x", labels={"a": "b"}
        )

        assert result is True
        assert mock_run_cmd.call_count == 2


async def test_apply_labels_to_resource_fails_after_exhausting_retries(connector):
    """A webhook that keeps denying is transient per attempt, so the budget decides."""
    with (
        patch.object(connector, "_run_kubectl_command", new_callable=AsyncMock) as mock_run_cmd,
        patch("asyncio.sleep", new=AsyncMock()),
    ):
        mock_run_cmd.return_value = ("", "Forbidden", 1)

        result = await connector.apply_labels_to_resource(
            resource_type="namespace", resource_name="x", labels={"a": "b"}
        )

        assert result is False
        assert mock_run_cmd.call_count == 3


async def test_apply_labels_to_resource_passes_the_namespace_for_a_namespaced_resource(connector):
    with patch.object(connector, "_run_kubectl_command", new_callable=AsyncMock) as mock_run_cmd:
        mock_run_cmd.return_value = ("", "", 0)

        assert await connector.apply_labels_to_resource(
            resource_type="pod", resource_name="x", labels={"a": "b"}, namespace="rig-myproject"
        )

        args = mock_run_cmd.call_args[0][0]
        assert "a=b" in args
        assert args[-2:] == ["-n", "rig-myproject"]


if __name__ == "__main__":
    pytest.main([__file__])


def test_template_manifest_renders_generic_secret(connector):
    """The generic secret template uses ``| yaml_scalar``; a bare Template has no such filter."""
    with open("manifests/generic-secret.yaml.to-sops.jinja") as f:
        manifest_content = f.read()

    result = connector.template_manifest(
        manifest_content,
        {
            "name": "mail-platform",
            "namespace": "rig-system",
            "secret_type": "mail",
            "secret_k8s_type": "Opaque",
            "secret_pairs": {"username": "zad", "password": 'p\\a"s'},
        },
    )

    # Op de geparste waarden: het filter bepaalt de quoting, dus de tekstvorm is geen contract.
    stringdata = YAML(typ="safe", pure=True).load(result)["stringData"]
    assert stringdata == {"username": "zad", "password": 'p\\a"s'}


FAKE_KUBECTL = """#!/usr/bin/env python3
import os
import pathlib
import subprocess
import sys


# /proc where it exists, ps elsewhere (macOS has no /proc), so this measures the property
# on both and never skips itself quietly.
def argv_of(pid):
    cmdline = pathlib.Path(f"/proc/{pid}/cmdline")
    if cmdline.exists():
        return cmdline.read_bytes()
    return subprocess.run(["ps", "-ww", "-o", "args=", "-p", str(pid)], capture_output=True).stdout


def parent_of(pid):
    stat = pathlib.Path(f"/proc/{pid}/stat")
    if stat.exists():
        return int(stat.read_text().rsplit(")", 1)[1].split()[1])
    out = subprocess.run(["ps", "-o", "ppid=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    return int(out) if out else 1


# Own command line plus that of every ancestor: an intermediate /bin/sh is what carries the
# input in its argv, so dumping only this process would miss exactly the leak under test.
cmdlines = []
pid = os.getpid()
while pid > 1:
    cmdlines.append(argv_of(pid))
    pid = parent_of(pid)
pathlib.Path(os.environ["KUBECTL_ARGV_DUMP"]).write_bytes(b"\\n".join(cmdlines))
pathlib.Path(os.environ["KUBECTL_STDIN_DUMP"]).write_bytes(sys.stdin.buffer.read())
"""


@pytest.fixture
def fake_kubectl(connector, tmp_path):
    """A real ``kubectl`` on PATH that dumps its argv and its stdin, so a test can assert
    what the process table showed and what arrived through the pipe."""
    script = tmp_path / "kubectl"
    script.write_text(FAKE_KUBECTL)
    script.chmod(0o755)
    connector.env = connector.env | {"PATH": f"{tmp_path}:{os.environ['PATH']}"}
    KubectlConnector.is_connected = True

    argv_dump = tmp_path / "argv"
    stdin_dump = tmp_path / "stdin"
    env = {"KUBECTL_ARGV_DUMP": str(argv_dump), "KUBECTL_STDIN_DUMP": str(stdin_dump)}
    return env, argv_dump, stdin_dump


async def test_stdin_input_travels_through_a_pipe_and_never_through_the_arguments(connector):
    """The old path wrapped the input in a heredoc for ``create_subprocess_shell``, which put
    the whole manifest (project keys, client secrets) in the argv of ``/bin/sh -c``."""
    process = MagicMock()
    process.communicate = AsyncMock(return_value=(b"applied", b""))
    process.returncode = 0
    KubectlConnector.is_connected = True

    with (
        patch(
            "opi.connectors.kubectl.asyncio.create_subprocess_exec", new=AsyncMock(return_value=process)
        ) as exec_mock,
        patch("opi.connectors.kubectl.asyncio.create_subprocess_shell") as shell_mock,
    ):
        await connector._run_kubectl_command(["apply", "-f", "-"], stdin_input="kind: Secret\n")

    shell_mock.assert_not_called()
    assert exec_mock.call_args.args == ("kubectl", "apply", "-f", "-")
    assert exec_mock.call_args.kwargs["stdin"] is asyncio.subprocess.PIPE
    process.communicate.assert_awaited_once_with(input=b"kind: Secret\n")


async def test_a_command_without_input_opens_no_stdin_pipe(connector):
    process = MagicMock()
    process.communicate = AsyncMock(return_value=(b"", b""))
    process.returncode = 0
    KubectlConnector.is_connected = True

    with patch(
        "opi.connectors.kubectl.asyncio.create_subprocess_exec", new=AsyncMock(return_value=process)
    ) as exec_mock:
        await connector._run_kubectl_command(["get", "pods"])

    assert exec_mock.call_args.kwargs["stdin"] is None
    process.communicate.assert_awaited_once_with(input=None)


@pytest.mark.own_kubectl
async def test_a_manifest_containing_a_line_eof_is_data_and_not_a_command(connector, fake_kubectl, tmp_path):
    """Under the heredoc a line reading exactly ``EOF`` ended the input and the shell ran the
    rest. The templates quote their values today, but the connector may not depend on that."""
    env, _argv_dump, stdin_dump = fake_kubectl
    sentinel = tmp_path / "pwned"
    manifest = f"kind: ConfigMap\nEOF\ntouch {sentinel}\n"

    stdout, stderr, code = await connector.run_command(["apply", "-f", "-"], env=env, stdin_input=manifest)

    assert (stdout, stderr, code) == ("", "", 0)
    assert stdin_dump.read_text() == manifest
    assert not sentinel.exists(), "the input after the EOF line was executed by a shell"


@pytest.mark.own_kubectl
async def test_no_secret_from_the_input_appears_in_the_argv_of_the_process(connector, fake_kubectl):
    """Measured on the old path: the marker was visible in ``/proc/<pid>/cmdline`` of
    ``/bin/sh`` for as long as the apply ran."""
    env, argv_dump, _stdin_dump = fake_kubectl
    marker = "AGE-SECRET-KEY-1KANARIE"

    await connector.run_command(["apply", "-f", "-"], env=env, stdin_input=f"kind: Secret\ndata:\n  key: {marker}\n")

    assert marker not in argv_dump.read_text()


@pytest.mark.own_kubectl
async def test_an_input_of_several_megabytes_is_no_longer_bounded_by_the_argument_length(connector, fake_kubectl):
    """As a shell argument this hit the kernel limit (``E2BIG``); through a pipe it does not."""
    env, _argv_dump, stdin_dump = fake_kubectl
    manifest = "kind: ConfigMap\ndata:\n  blob: " + "x" * (4 * 1024 * 1024) + "\n"

    _stdout, _stderr, code = await connector.run_command(["apply", "-f", "-"], env=env, stdin_input=manifest)

    assert code == 0
    assert stdin_dump.read_text() == manifest


async def test_namespace_absent_is_true_on_notfound(connector):
    with patch.object(connector, "_run_kubectl_command", new_callable=AsyncMock) as mock_run_cmd:
        mock_run_cmd.return_value = ("", 'Error from server (NotFound): namespaces "rig-demo" not found', 1)

        assert await connector.namespace_absent("rig-demo") is True


async def test_namespace_absent_is_false_when_kubectl_finds_it(connector):
    with patch.object(connector, "_run_kubectl_command", new_callable=AsyncMock) as mock_run_cmd:
        mock_run_cmd.return_value = ("namespace/rig-demo", "", 0)

        assert await connector.namespace_absent("rig-demo") is False


async def test_namespace_absent_is_none_on_an_unrelated_error(connector):
    """A Forbidden or a timeout says nothing about whether the namespace is there."""
    with patch.object(connector, "_run_kubectl_command", new_callable=AsyncMock) as mock_run_cmd:
        mock_run_cmd.return_value = ("", "Error from server (Forbidden): namespaces is forbidden", 1)

        assert await connector.namespace_absent("rig-demo") is None


_FORBIDDEN_DELETE = (
    'Error from server (Forbidden): namespaces "rig-prd-demo" is forbidden: User '
    '"system:serviceaccount:rig-prd-operations:namespace-manager" cannot delete resource "namespaces"'
)
_NOT_FOUND = 'Error from server (NotFound): namespaces "rig-prd-demo" not found'


async def test_delete_namespace_is_true_when_a_forbidden_namespace_turns_out_to_be_gone(connector):
    """In a tenant a namespace that is already gone answers Forbidden, not NotFound."""
    with patch.object(connector, "_run_kubectl_command", new_callable=AsyncMock) as mock_run_cmd:
        mock_run_cmd.side_effect = [("", _FORBIDDEN_DELETE, 1), ("", _NOT_FOUND, 1)]

        assert await connector.delete_namespace("rig-prd-demo") is True


async def test_delete_namespace_is_false_when_a_forbidden_namespace_is_still_there(connector):
    with patch.object(connector, "_run_kubectl_command", new_callable=AsyncMock) as mock_run_cmd:
        mock_run_cmd.side_effect = [("", _FORBIDDEN_DELETE, 1), ("namespace/rig-prd-demo", "", 0)]

        assert await connector.delete_namespace("rig-prd-demo") is False


async def test_list_tracked_resources_is_empty_and_complete_when_a_forbidden_namespace_is_gone(connector):
    forbidden = (
        "Error from server (Forbidden): serviceaccounts is forbidden: User "
        '"system:serviceaccount:rig-prd-operations:namespace-manager" cannot list resource "serviceaccounts"'
    )
    with patch.object(connector, "_run_kubectl_command", new_callable=AsyncMock) as mock_run_cmd:
        mock_run_cmd.side_effect = [("", forbidden, 1), ("", _NOT_FOUND, 1)]

        assert await connector.list_tracked_resources("rig-prd-demo", ["serviceaccounts"]) == ([], True)


async def test_list_tracked_resources_is_none_when_a_forbidden_namespace_is_still_there(connector):
    with patch.object(connector, "_run_kubectl_command", new_callable=AsyncMock) as mock_run_cmd:
        mock_run_cmd.side_effect = [
            ("", "Error from server (Forbidden): forbidden", 1),
            ("namespace/rig-prd-demo", "", 0),
        ]

        assert await connector.list_tracked_resources("rig-prd-demo", ["serviceaccounts"]) is None


async def test_wait_for_namespace_deletion_stops_as_soon_as_it_is_gone(connector):
    with (
        patch.object(connector, "namespace_absent", new_callable=AsyncMock) as absent,
        patch("opi.connectors.kubectl.asyncio.sleep", new_callable=AsyncMock) as sleep,
    ):
        absent.side_effect = [False, False, True]

        gone = await connector.wait_for_namespace_deletion("rig-demo", max_retries=5, retry_delay=1)

        assert gone is True
        assert absent.await_count == 3
        assert sleep.await_count == 2


async def test_wait_for_namespace_deletion_gives_up_after_max_retries(connector):
    with (
        patch.object(connector, "namespace_absent", new_callable=AsyncMock) as absent,
        patch("opi.connectors.kubectl.asyncio.sleep", new_callable=AsyncMock),
    ):
        absent.return_value = False

        gone = await connector.wait_for_namespace_deletion("rig-demo", max_retries=3, retry_delay=1)

        assert gone is False
        assert absent.await_count == 3


async def test_wait_for_resource_absence_is_meteen_klaar_als_de_resource_weg_is(connector):
    with (
        patch.object(connector, "resource_exists", new_callable=AsyncMock) as exists,
        patch("opi.connectors.kubectl.asyncio.sleep", new_callable=AsyncMock) as sleep,
    ):
        exists.return_value = False

        gone = await connector.wait_for_resource_absence("appproject", "demo-demo", "argocd")

        assert gone is True
        assert exists.await_count == 1
        exists.assert_awaited_with("appproject", "demo-demo", "argocd")
        sleep.assert_not_awaited()


async def test_wait_for_resource_absence_stopt_zodra_de_resource_weg_is(connector):
    with (
        patch.object(connector, "resource_exists", new_callable=AsyncMock) as exists,
        patch("opi.connectors.kubectl.asyncio.sleep", new_callable=AsyncMock) as sleep,
    ):
        exists.side_effect = [True, True, False]

        gone = await connector.wait_for_resource_absence(
            "appproject", "demo-demo", "argocd", max_retries=5, retry_delay=1
        )

        assert gone is True
        assert exists.await_count == 3
        assert sleep.await_count == 2


async def test_wait_for_resource_absence_geeft_false_bij_een_timeout(connector):
    with (
        patch.object(connector, "resource_exists", new_callable=AsyncMock) as exists,
        patch("opi.connectors.kubectl.asyncio.sleep", new_callable=AsyncMock),
    ):
        exists.return_value = True

        gone = await connector.wait_for_resource_absence(
            "appproject", "demo-demo", "argocd", max_retries=3, retry_delay=1
        )

        assert gone is False
        assert exists.await_count == 3


async def test_wait_for_resource_absence_blijft_bij_een_onmeetbare_lezing_tot_de_timeout(connector):
    """Een lezing die faalde (None) is geen bewijs van afwezigheid."""
    with (
        patch.object(connector, "resource_exists", new_callable=AsyncMock) as exists,
        patch("opi.connectors.kubectl.asyncio.sleep", new_callable=AsyncMock),
    ):
        exists.return_value = None

        gone = await connector.wait_for_resource_absence(
            "appproject", "demo-demo", "argocd", max_retries=3, retry_delay=1
        )

        assert gone is False
        assert exists.await_count == 3


async def test_apply_labels_to_resource_does_not_retry_a_resource_that_does_not_exist(connector):
    """A NotFound never heals, so repeating it only delays the caller's own error."""
    with (
        patch.object(connector, "_run_kubectl_command", new_callable=AsyncMock) as mock_run_cmd,
        patch("asyncio.sleep", new=AsyncMock()) as sleep,
    ):
        mock_run_cmd.return_value = ("", 'Error from server (NotFound): namespaces "x" not found', 1)

        result = await connector.apply_labels_to_resource(
            resource_type="namespace", resource_name="x", labels={"a": "b"}
        )

        assert result is False
        assert mock_run_cmd.call_count == 1
        sleep.assert_not_awaited()


async def test_apply_labels_to_resource_lets_a_programming_error_through(connector):
    """A bug in the connector is not a label that could not be applied: it must surface."""
    with (
        patch.object(connector, "_run_kubectl_command", new=AsyncMock(side_effect=TypeError("bug"))),
        patch("asyncio.sleep", new=AsyncMock()),
        pytest.raises(TypeError, match="bug"),
    ):
        await connector.apply_labels_to_resource(resource_type="namespace", resource_name="x", labels={"a": "b"})


async def test_restart_deployment_runs_rollout_restart_in_the_namespace(connector):
    with patch.object(connector, "_run_kubectl_command", new_callable=AsyncMock) as mock_run_cmd:
        mock_run_cmd.return_value = ("", "", 0)

        result = await connector.restart_deployment("demo-web", "rig-demo")

        assert result is True
        mock_run_cmd.assert_called_once_with(["rollout", "restart", "deployment", "demo-web", "-n", "rig-demo"])


async def test_restart_deployment_retries_then_succeeds(connector):
    with (
        patch.object(connector, "_run_kubectl_command", new_callable=AsyncMock) as mock_run_cmd,
        patch("asyncio.sleep", new=AsyncMock()),
    ):
        mock_run_cmd.side_effect = [("", "conflict", 1), ("", "", 0)]

        result = await connector.restart_deployment("demo-web", "rig-demo")

        assert result is True
        assert mock_run_cmd.call_count == 2


async def test_restart_deployment_fails_after_exhausting_retries(connector):
    """The API server keeps refusing: report it, do not claim a restart that did not happen."""
    with (
        patch.object(connector, "_run_kubectl_command", new_callable=AsyncMock) as mock_run_cmd,
        patch("asyncio.sleep", new=AsyncMock()),
    ):
        mock_run_cmd.return_value = ("", "Forbidden", 1)

        result = await connector.restart_deployment("demo-web", "rig-demo")

        assert result is False


async def test_restart_deployment_does_not_retry_a_deployment_that_does_not_exist(connector):
    with (
        patch.object(connector, "_run_kubectl_command", new_callable=AsyncMock) as mock_run_cmd,
        patch("asyncio.sleep", new=AsyncMock()) as sleep,
    ):
        mock_run_cmd.return_value = ("", 'Error from server (NotFound): deployments.apps "demo-web" not found', 1)

        result = await connector.restart_deployment("demo-web", "rig-demo")

        assert result is False
        assert mock_run_cmd.call_count == 1
        sleep.assert_not_awaited()


class TestConnectionGate:
    """``is_connected`` is class state: one failed probe blocks every connector instance."""

    @pytest.fixture(autouse=True)
    def _restore_connection_state(self):
        was_connected = KubectlConnector.is_connected
        KubectlConnector.is_connected = True
        yield
        KubectlConnector.is_connected = was_connected

    async def test_a_command_is_refused_while_the_connection_is_marked_down(self, connector):
        KubectlConnector.is_connected = False

        with pytest.raises(KubectlConnectionError):
            await connector._run_kubectl_command(["get", "pods"])

    async def test_a_second_connector_is_blocked_by_the_first_ones_failed_probe(self, connector):
        other = KubectlConnector()
        KubectlConnector.is_connected = False

        with pytest.raises(KubectlConnectionError):
            await other._run_kubectl_command(["get", "pods"])

    async def test_the_background_recovery_keeps_probing_until_one_succeeds(self, connector):
        delays: list[float] = []

        async def record(seconds: float) -> None:
            delays.append(seconds)

        probe = AsyncMock(side_effect=[False, False, True])
        with (
            patch.object(connector, "_test_connection", new=probe),
            patch("asyncio.sleep", new=AsyncMock(side_effect=record)),
        ):
            await connector._connection_retry()

        assert probe.await_count == 3
        assert delays == [30.0, 30.0], "a fixed pause between probes"


async def test_review_token_returns_the_username_of_an_authenticated_token(connector):
    with patch.object(connector, "_run_kubectl_command", new_callable=AsyncMock) as mock_run_cmd:
        mock_run_cmd.return_value = (
            json.dumps(
                {"status": {"authenticated": True, "user": {"username": "system:serviceaccount:rig-system:zender"}}}
            ),
            "",
            0,
        )

        username = await connector.review_token("the-token")

        assert username == "system:serviceaccount:rig-system:zender"
        args, kwargs = mock_run_cmd.call_args
        assert args[0] == ["create", "--validate=false", "-o", "json", "-f", "-"]
        assert json.loads(kwargs["stdin_input"])["spec"]["token"] == "the-token"


async def test_review_token_is_none_when_the_cluster_does_not_authenticate_it(connector):
    with patch.object(connector, "_run_kubectl_command", new_callable=AsyncMock) as mock_run_cmd:
        mock_run_cmd.return_value = (json.dumps({"status": {"authenticated": False}}), "", 0)

        assert await connector.review_token("bad-token") is None


async def test_review_token_raises_when_kubectl_fails(connector):
    with patch.object(connector, "_run_kubectl_command", new_callable=AsyncMock) as mock_run_cmd:
        mock_run_cmd.return_value = ("", "Error from server (Forbidden)", 1)

        with pytest.raises(KubectlConnectionError, match="Forbidden"):
            await connector.review_token("the-token")


async def test_review_token_raises_on_an_unreadable_answer(connector):
    with patch.object(connector, "_run_kubectl_command", new_callable=AsyncMock) as mock_run_cmd:
        mock_run_cmd.return_value = ("not json", "", 0)

        with pytest.raises(KubectlConnectionError, match="no readable answer"):
            await connector.review_token("the-token")


_SECRET_NOT_FOUND = 'Error from server (NotFound): secrets "demo-postgres-superuser" not found'
_SECRET_FORBIDDEN = (
    'Error from server (Forbidden): secrets "demo-postgres-superuser" is forbidden: User '
    '"system:serviceaccount:rig-prd-operations:namespace-manager" cannot get resource "secrets"'
)
_TIMED_OUT = "Command timed out after 60s"


def _secret_json(**pairs: str) -> str:
    return json.dumps({"data": {key: base64.b64encode(value.encode()).decode() for key, value in pairs.items()}})


class TestGetSecret:
    """``None`` means the Secret is ABSENT, because callers generate a password on it.

    Measured on production on 12-11-2026: one ``kubectl get secret`` that timed out made the
    processing generate a new superuser password, after which every deployment of that
    project failed to authenticate.
    """

    async def test_a_notfound_is_an_absence_and_is_not_tried_again(self, connector):
        with patch.object(connector, "_run_kubectl_command", new_callable=AsyncMock) as mock_run_cmd:
            mock_run_cmd.return_value = ("", _SECRET_NOT_FOUND, 1)

            assert await connector.get_secret("demo-postgres-superuser", "rig-demo") is None
            assert mock_run_cmd.call_count == 1

    async def test_a_secret_that_is_there_is_decoded(self, connector):
        with patch.object(connector, "_run_kubectl_command", new_callable=AsyncMock) as mock_run_cmd:
            mock_run_cmd.return_value = (_secret_json(username="postgres", password="s3cret", empty=""), "", 0)

            assert await connector.get_secret("demo-postgres-superuser", "rig-demo") == {
                "username": "postgres",
                "password": "s3cret",
                "empty": "",
            }

    async def test_a_timeout_is_tried_again_and_then_answers(self, connector):
        with (
            patch.object(connector, "_run_kubectl_command", new_callable=AsyncMock) as mock_run_cmd,
            patch.object(connector, "namespace_absent", AsyncMock(return_value=False)),
            patch("asyncio.sleep", new=AsyncMock()),
        ):
            mock_run_cmd.side_effect = [
                ("", _TIMED_OUT, 1),
                ("", _TIMED_OUT, 1),
                (_secret_json(password="s3cret"), "", 0),
            ]

            assert await connector.get_secret("demo-postgres-superuser", "rig-demo") == {"password": "s3cret"}
            assert mock_run_cmd.call_count == 3

    async def test_a_timeout_that_keeps_coming_back_raises_instead_of_answering_none(self, connector):
        with (
            patch.object(connector, "_run_kubectl_command", new_callable=AsyncMock) as mock_run_cmd,
            patch.object(connector, "namespace_absent", AsyncMock(return_value=False)),
            patch("asyncio.sleep", new=AsyncMock()),
        ):
            mock_run_cmd.return_value = ("", _TIMED_OUT, 1)

            with pytest.raises(KubectlExecutionError, match="demo-postgres-superuser"):
                await connector.get_secret("demo-postgres-superuser", "rig-demo")

    async def test_a_forbidden_on_a_namespace_that_is_gone_is_an_absence(self, connector):
        """In a tenant OPI's rights live in a RoleBinding inside the namespace."""
        with (
            patch.object(connector, "_run_kubectl_command", new_callable=AsyncMock) as mock_run_cmd,
            patch.object(connector, "namespace_absent", AsyncMock(return_value=True)) as absent,
        ):
            mock_run_cmd.return_value = ("", _SECRET_FORBIDDEN, 1)

            assert await connector.get_secret("demo-postgres-superuser", "rig-prd-demo") is None
            absent.assert_awaited_once_with("rig-prd-demo")

    async def test_a_forbidden_on_a_namespace_that_is_there_raises(self, connector):
        with (
            patch.object(connector, "_run_kubectl_command", new_callable=AsyncMock) as mock_run_cmd,
            patch.object(connector, "namespace_absent", AsyncMock(return_value=False)),
            patch("asyncio.sleep", new=AsyncMock()),
        ):
            mock_run_cmd.return_value = ("", _SECRET_FORBIDDEN, 1)

            with pytest.raises(KubectlExecutionError, match="rig-prd-demo"):
                await connector.get_secret("demo-postgres-superuser", "rig-prd-demo")
            assert mock_run_cmd.call_count > 1

    async def test_a_connection_error_is_tried_again_and_then_raised(self, connector):
        with (
            patch.object(connector, "_run_kubectl_command", new_callable=AsyncMock) as mock_run_cmd,
            patch("asyncio.sleep", new=AsyncMock()),
        ):
            mock_run_cmd.side_effect = KubectlConnectionError("connection refused")

            with pytest.raises(KubectlConnectionError):
                await connector.get_secret("demo-postgres-superuser", "rig-demo")
            assert mock_run_cmd.call_count > 1

    async def test_unreadable_output_raises_without_another_attempt(self, connector):
        with (
            patch.object(connector, "_run_kubectl_command", new_callable=AsyncMock) as mock_run_cmd,
            patch("asyncio.sleep", new=AsyncMock()),
        ):
            mock_run_cmd.return_value = ("not json", "", 0)

            with pytest.raises(KubectlExecutionError, match="parse"):
                await connector.get_secret("demo-postgres-superuser", "rig-demo")
            assert mock_run_cmd.call_count == 1
