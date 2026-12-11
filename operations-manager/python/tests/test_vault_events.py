"""The vault as an event source (RC-575): OpenBao reports a write, and the pods restart.

The handler reads one audit line of OpenBao and says which deployments it reaches. Nothing
out of a line but the path, the namespace and the operation may be used, and nothing out of
it may reach a log, so the last class measures that with a recognizable value in the line.

The infra gate at the bottom keeps the socket audit device in the config of OpenBao: without
it OpenBao reports nothing and the whole chain is silently gone.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
import yaml
from opi.connectors.openbao import KV_MOUNT, NAMESPACE_PARENT
from opi.core.config import settings
from opi.services.catalog.vault.endpoint import OPENBAO_POD_LABELS
from opi.services.catalog.vault.events import CAUSE, EVENT_SOCKET_PORT, translate_audit_line, vault_event_source
from opi.services.catalog.vault.policies import OPERATIONS_MANAGER_ROLE
from opi.services.incoming_events.declaration import EventTranslationError
from opi.services.project_environment import Omgeving
from opi.services.project_service import ProjectSummary
from opi.services.registry import get_service
from opi.services.services_enums import ServiceType
from opi.utils.naming import SHARED_VAULT_SECRET_NAME

_REPO_ROOT = Path(__file__).resolve().parents[3]
_OPENBAO_BASE = _REPO_ROOT / "infrastructure/bootstrap/infrastructure/openbao/controller/base"
_OPI_BASE = _REPO_ROOT / "bootstrap/rig-system/kustomize/operations-manager/base"
_SANDBOX_NETWORK_POLICY = (
    _REPO_ROOT / "bootstrap/rig-system/kustomize/operations-manager/overlays/sandboxed-local/network-policy.yaml"
)

#: A recognizable value, to measure that no line content reaches a log.
SECRET_VALUE = "waarde-die-nergens-mag-staan"

PROJECT = {
    "name": "demo",
    "components": [
        {"name": "web", "services": ["vault"]},
        {"name": "worker", "services": ["vault"]},
        {"name": "cron", "services": []},
    ],
    "deployments": [
        {
            "name": "main",
            "cluster": "sandboxed-local",
            "components": [{"reference": "web"}, {"reference": "cron"}],
        },
        {
            "name": "test",
            "cluster": "sandboxed-local",
            "components": [{"reference": "worker"}],
        },
        {
            "name": "elders",
            "cluster": "ander-cluster",
            "components": [{"reference": "web"}],
        },
    ],
}


def _line(
    *,
    secret: str = SHARED_VAULT_SECRET_NAME,
    project: str = "demo",
    operation: str = "update",
    kind: str = "data",
    entry_type: str = "response",
    error: str = "",
    role: str | None = "zad-project-demo_main",
) -> str:
    """One audit line of OpenBao, in the shape its socket device writes."""
    entry: dict[str, Any] = {
        "time": "2026-12-10T12:00:00Z",
        "type": entry_type,
        "error": error,
        "auth": {"client_token": "hmac-sha256:abc", "metadata": {"role": role} if role else {}},
        "request": {
            "operation": operation,
            "mount_type": KV_MOUNT,
            "namespace": {"id": "aBcD1", "path": f"{NAMESPACE_PARENT}/{project}/"},
            "path": f"{KV_MOUNT}/{kind}/{secret}",
            "data": {"data": {"API_KEY": f"hmac-sha256:{SECRET_VALUE}"}},
        },
        "response": {"data": {"version": 2}},
    }
    return json.dumps(entry)


@pytest.fixture
def vault_service():
    return get_service(ServiceType.VAULT)


@pytest.fixture
def project_store():
    """A store that knows project 'demo', as the handler reads it."""
    store = MagicMock()
    store.get.side_effect = lambda name: (
        ProjectSummary(name="demo", filename="demo.yaml", data=PROJECT) if name == "demo" else None
    )
    with patch("opi.services.project_store.get_project_store", return_value=store):
        yield store


@pytest.fixture(autouse=True)
def this_cluster(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "CLUSTER_MANAGER", "sandboxed-local")


def _translate(service: Any, **kwargs: Any) -> list[Any]:
    return translate_audit_line(service, _line(**kwargs))


class TestWhichDeploymentsAWriteReaches:
    def test_the_shared_secret_restarts_every_deployment_on_this_cluster(self, vault_service, project_store) -> None:
        requests = _translate(vault_service)

        assert [(r.deployment, r.components) for r in requests] == [("main", ("web",)), ("test", ("worker",))]
        assert {r.cause for r in requests} == {CAUSE}

    def test_only_the_components_that_ticked_the_vault_restart(self, vault_service, project_store) -> None:
        """'cron' rolls out in 'main' without the vault, so it reads no keys and stays up."""
        requests = _translate(vault_service)

        assert "cron" not in requests[0].components

    def test_the_secret_of_one_deployment_leaves_the_other_alone(self, vault_service, project_store) -> None:
        requests = _translate(vault_service, secret="main")

        assert [r.deployment for r in requests] == ["main"]

    def test_a_deployment_on_another_cluster_is_not_restarted_from_here(self, vault_service, project_store) -> None:
        """This instance manages one cluster, and a restart elsewhere is not its business."""
        assert _translate(vault_service, secret="elders") == []

    def test_removing_a_secret_arrives_on_the_metadata_path(self, vault_service, project_store) -> None:
        requests = _translate(vault_service, kind="metadata", operation="delete")

        assert [r.deployment for r in requests] == ["main", "test"]

    @pytest.mark.parametrize("operation", ["create", "update", "delete"])
    def test_every_operation_that_changes_a_secret_restarts(self, vault_service, project_store, operation) -> None:
        assert _translate(vault_service, operation=operation) != []

    def test_a_production_deployment_is_left_to_the_button(self, vault_service, project_store) -> None:
        """Writing in the vault is a developer's right, restarting production is not."""
        production = dict(PROJECT)
        production["deployments"] = [
            {**PROJECT["deployments"][0], "environment": Omgeving.PRODUCTIE.value},
            PROJECT["deployments"][1],
        ]
        project_store.get.side_effect = lambda name: (
            ProjectSummary(name="demo", filename="demo.yaml", data=production) if name == "demo" else None
        )

        assert [r.deployment for r in _translate(vault_service)] == ["test"]
        assert _translate(vault_service, secret="main") == []


class TestWhatTheHandlerThrowsAway:
    def test_a_read_changes_nothing(self, vault_service, project_store) -> None:
        assert _translate(vault_service, operation="read") == []

    def test_a_request_line_waits_for_its_response(self, vault_service, project_store) -> None:
        """OpenBao writes two lines per call; only the response says it happened."""
        assert _translate(vault_service, entry_type="request") == []

    def test_a_failed_write_changes_nothing(self, vault_service, project_store) -> None:
        assert _translate(vault_service, error="permission denied") == []

    def test_opi_laying_down_the_empty_secrets_gives_no_restart(self, vault_service, project_store) -> None:
        """OPI creates the two secrets on every processing run, and that is no change."""
        assert _translate(vault_service, role=OPERATIONS_MANAGER_ROLE) == []

    def test_a_project_this_instance_does_not_have_gives_nothing(self, vault_service, project_store) -> None:
        assert _translate(vault_service, project="anders") == []

    def test_a_secret_that_is_no_deployment_and_not_the_shared_one_gives_nothing(
        self, vault_service, project_store
    ) -> None:
        assert _translate(vault_service, secret="iets-anders") == []

    @pytest.mark.parametrize("name", ["Demo", "demo_main", "../demo", "9demo"])
    def test_a_project_name_that_breaks_the_name_rule_is_never_looked_up(
        self, vault_service, project_store, name
    ) -> None:
        """The name comes off the network, so it meets the rule before it is used."""
        assert translate_audit_line(vault_service, _line().replace("zad/demo/", f"zad/{name}/")) == []
        assert project_store.get.call_args_list == []

    def test_a_path_outside_the_parent_namespace_gives_nothing(self, vault_service, project_store) -> None:
        assert translate_audit_line(vault_service, _line().replace('"zad/demo/"', '"elders/demo/"')) == []

    def test_a_path_outside_the_kv_mount_gives_nothing(self, vault_service, project_store) -> None:
        line = _line().replace(f'"{KV_MOUNT}/data/', '"sys/policies/')
        assert translate_audit_line(vault_service, line) == []

    def test_a_nested_path_is_not_a_secret_of_ours(self, vault_service, project_store) -> None:
        line = _line().replace(f"data/{SHARED_VAULT_SECRET_NAME}", f"data/map/{SHARED_VAULT_SECRET_NAME}")
        assert translate_audit_line(vault_service, line) == []

    @pytest.mark.parametrize("message", ["geen json", "[]", '"tekst"'])
    def test_a_line_that_is_no_audit_entry_is_refused(self, vault_service, project_store, message) -> None:
        """The generic layer counts and logs this without its content."""
        with pytest.raises(EventTranslationError):
            translate_audit_line(vault_service, message)


class TestNothingOutOfALineReachesALog:
    def test_a_handled_line_logs_no_value_and_no_key_name(
        self, vault_service, project_store, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.DEBUG):
            _translate(vault_service)

        assert SECRET_VALUE not in caplog.text
        assert "API_KEY" not in caplog.text

    def test_a_refused_line_logs_no_value(self, vault_service, project_store, caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level(logging.DEBUG), pytest.raises(EventTranslationError):
            translate_audit_line(vault_service, f"geen json, maar wel {SECRET_VALUE}")

        assert SECRET_VALUE not in caplog.text


class TestTheSourceAndItsGuard:
    def test_the_source_opens_only_the_socket_and_names_its_sender(self, vault_service) -> None:
        """Without a declared sender the listener refuses to open the port, and an audit
        device offers no token, so the HTTP way in is not opened for it."""
        source = vault_event_source(vault_service)

        assert source.socket_port == EVENT_SOCKET_PORT
        assert source.socket_sender == {"app": "openbao"}
        assert source.service_accounts == ()

    def test_the_service_declares_that_one_source(self, vault_service) -> None:
        assert [source.name for source in vault_service.event_sources()] == ["vault"]


class TestOpenBaoKeepsReportingWrites:
    """The gate the plan asks for: without the socket audit device nothing arrives, and
    nothing in the chain fails visibly. The stdout device next to it is what keeps a write
    working while OPI is away, because OpenBao only refuses a request when NO device can
    write."""

    def _config(self) -> str:
        return (_OPENBAO_BASE / "config.hcl").read_text()

    def test_openbao_writes_its_audit_lines_to_the_event_socket_of_opi(self) -> None:
        assert 'audit "socket"' in self._config()

    def test_the_socket_device_skips_the_test_probe(self) -> None:
        # Without it, an OPI that is down when OpenBao creates the device keeps the node in standby.
        socket_block = self._config().split('audit "socket"', 1)[1].split("\n}", 1)[0]
        assert 'skip_test     = "true"' in socket_block

    def test_the_stdout_device_stays_next_to_it(self) -> None:
        assert 'audit "file" "to-stdout"' in self._config()

    def test_the_socket_device_writes_to_the_port_the_source_declares(self) -> None:
        statefulset = yaml.safe_load((_OPENBAO_BASE / "statefulset.yaml").read_text())
        container = statefulset["spec"]["template"]["spec"]["containers"][0]
        port = next(entry["value"] for entry in container["env"] if entry["name"] == "EVENT_SOCKET_PORT")

        assert int(port) == EVENT_SOCKET_PORT

    def test_opi_offers_that_port_on_its_service_and_its_pod(self) -> None:
        service = yaml.safe_load((_OPI_BASE / "service.yaml").read_text())
        deployment = yaml.safe_load((_OPI_BASE / "deployment.yaml").read_text())
        container = deployment["spec"]["template"]["spec"]["containers"][0]

        assert EVENT_SOCKET_PORT in [entry["port"] for entry in service["spec"]["ports"]]
        assert EVENT_SOCKET_PORT in [entry["containerPort"] for entry in container["ports"]]


class TestTheNetworkPolicyIsTheOnlyGuardOnTheSocket:
    """The handler trusts every line its socket receives (``translate_audit_line`` reads no
    token), so the NetworkPolicy admitting only the OpenBao pods IS the authentication. A
    rule that opens the event port to any source silently removes that guard."""

    def _event_rule(self) -> dict[str, Any]:
        policy = yaml.safe_load(_SANDBOX_NETWORK_POLICY.read_text())
        return next(
            rule for rule in policy["spec"]["ingress"] if any(p["port"] == EVENT_SOCKET_PORT for p in rule["ports"])
        )

    def test_only_the_openbao_pods_may_reach_the_event_port(self) -> None:
        assert self._event_rule()["from"] == [{"podSelector": {"matchLabels": OPENBAO_POD_LABELS}}]

    def test_the_restricted_rule_covers_only_the_event_port(self) -> None:
        assert [p["port"] for p in self._event_rule()["ports"]] == [EVENT_SOCKET_PORT]

    def test_the_other_ports_stay_open_without_a_source_restriction(self) -> None:
        policy = yaml.safe_load(_SANDBOX_NETWORK_POLICY.read_text())
        open_rules = [rule for rule in policy["spec"]["ingress"] if "from" not in rule]

        assert EVENT_SOCKET_PORT not in [p["port"] for rule in open_rules for p in rule["ports"]]
