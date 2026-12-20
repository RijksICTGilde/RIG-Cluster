"""Tests for _fetch_argocd_deployment_status render-error visibility (Bevinding B2).

A deployment that was Healthy can still hit a ComparisonError (sync=Unknown) on its next
compare while its health stays Healthy from the last good reconciliation. The status card
must surface that render error instead of filtering it out behind the old health guard.
"""

from unittest.mock import AsyncMock, MagicMock

import pytest
from opi.core.cluster_config import get_prefixed_namespace
from opi.web.router import _fetch_argocd_deployment_status


@pytest.mark.asyncio
async def test_healthy_with_comparison_error_still_surfaces_it():
    status_data = {
        "status": {
            "health": {"status": "Healthy"},
            "sync": {"status": "Unknown"},
            "conditions": [
                {
                    "type": "ComparisonError",
                    "message": (
                        "failed to generate manifests in 'x': exit status 1: may not add resource "
                        "with an already registered id: PersistentVolumeClaim.v1.[noGrp]/web-data.ns"
                    ),
                }
            ],
        }
    }
    argo = MagicMock()
    argo.get_application_status = AsyncMock(return_value=status_data)
    argo.get_application_resource_tree = AsyncMock(return_value=[])
    kubectl = MagicMock()

    deployment = {"name": "deploy-1", "namespace": "ns", "cluster": "local", "components": [{"reference": "web"}]}
    result = await _fetch_argocd_deployment_status("proj", deployment, argo, kubectl)

    assert result["health"] == "Healthy"
    assert result["sync"] == "Unknown"
    assert result["errors"], "ComparisonError must surface even when health is Healthy"
    assert result["errors"][0]["resource"] == "Configuratiefout (kustomize CMP)"
    assert "already registered id" in result["errors"][0]["message"]
    # The cheap path must not reach for the expensive resource tree / events.
    argo.get_application_resource_tree.assert_not_called()


@pytest.mark.asyncio
async def test_excluded_resource_is_a_warning_not_an_error_and_stays_healthy():
    """A resource that is not on ArgoCD's allowlist (RC-501): the app keeps reporting
    Healthy/Synced, nothing lands in 'errors', and the card gets the warning through
    'excluded_resources'."""
    status_data = {
        "status": {
            "health": {"status": "Healthy"},
            "sync": {"status": "Synced"},
            "conditions": [
                {
                    "type": "ExcludedResourceWarning",
                    "message": "Resource gateway.networking.k8s.io/HTTPRoute web is excluded in the settings",
                }
            ],
        }
    }
    argo = MagicMock()
    argo.get_application_status = AsyncMock(return_value=status_data)
    argo.get_application_resource_tree = AsyncMock(return_value=[])
    kubectl = MagicMock()

    deployment = {"name": "deploy-1", "namespace": "ns", "cluster": "local", "components": [{"reference": "web"}]}
    result = await _fetch_argocd_deployment_status("proj", deployment, argo, kubectl)

    assert result["health"] == "Healthy"
    assert result["sync"] == "Synced"
    assert result["errors"] == []
    [excluded] = result["excluded_resources"]
    assert excluded.kind == "HTTPRoute"
    assert excluded.name == "web"
    # The cheap path must not reach for the expensive resource tree / events.
    argo.get_application_resource_tree.assert_not_called()


@pytest.mark.asyncio
async def test_without_the_condition_excluded_resources_is_empty():
    status_data = {"status": {"health": {"status": "Healthy"}, "sync": {"status": "Synced"}}}
    argo = MagicMock()
    argo.get_application_status = AsyncMock(return_value=status_data)
    argo.get_application_resource_tree = AsyncMock(return_value=[])
    kubectl = MagicMock()

    deployment = {"name": "deploy-1", "namespace": "ns", "cluster": "local", "components": []}
    result = await _fetch_argocd_deployment_status("proj", deployment, argo, kubectl)

    assert result["excluded_resources"] == []


@pytest.mark.asyncio
async def test_healthy_without_conditions_has_no_errors():
    status_data = {"status": {"health": {"status": "Healthy"}, "sync": {"status": "Synced"}}}
    argo = MagicMock()
    argo.get_application_status = AsyncMock(return_value=status_data)
    argo.get_application_resource_tree = AsyncMock(return_value=[])
    kubectl = MagicMock()

    deployment = {"name": "deploy-1", "namespace": "ns", "cluster": "local", "components": []}
    result = await _fetch_argocd_deployment_status("proj", deployment, argo, kubectl)

    assert result["errors"] == []
    argo.get_application_resource_tree.assert_not_called()


@pytest.mark.asyncio
async def test_green_status_computes_no_deviations():
    status_data = {"status": {"health": {"status": "Healthy"}, "sync": {"status": "Synced"}}}
    argo = MagicMock()
    argo.get_application_status = AsyncMock(return_value=status_data)
    argo.get_application_resource_tree = AsyncMock(return_value=[])
    kubectl = MagicMock()

    deployment = {"name": "deploy-1", "namespace": "ns", "cluster": "local", "components": []}
    result = await _fetch_argocd_deployment_status("proj", deployment, argo, kubectl)

    assert result["deviations"] == []


@pytest.mark.asyncio
async def test_out_of_sync_leftover_becomes_deviation_not_error():
    """Het mb-docs-geval op kaartniveau: OutOfSync door een hangende verwijdering."""
    status_data = {
        "spec": {"syncPolicy": {"automated": {"prune": True}}},
        "status": {
            "health": {"status": "Progressing"},
            "sync": {"status": "OutOfSync"},
            "operationState": {
                "phase": "Succeeded",
                "syncResult": {"resources": [{"kind": "Job", "name": "deploy-1-migrate-171", "status": "Pruned"}]},
            },
            "resources": [
                {
                    "kind": "Job",
                    "name": "deploy-1-migrate-171",
                    "status": "OutOfSync",
                    "requiresPruning": True,
                    "health": {"status": "Progressing"},
                }
            ],
        },
    }
    argo = MagicMock()
    argo.get_application_status = AsyncMock(return_value=status_data)
    argo.get_application_resource_tree = AsyncMock(return_value=[])
    kubectl = MagicMock()
    kubectl.get_namespace_events = AsyncMock(return_value=[])
    # Progressing is not healthy, so this run takes the diagnostics branch and that branch
    # asks for the pods. Without this the mock hands back a MagicMock that cannot be
    # awaited - which the removed blanket except used to swallow.
    kubectl.get_application_pods = AsyncMock(return_value=[])

    deployment = {"name": "deploy-1", "namespace": "ns", "cluster": "local", "components": []}
    result = await _fetch_argocd_deployment_status("proj", deployment, argo, kubectl)

    assert result["errors"] == []
    assert result["deviations"] == [
        {
            "resource": "Job/deploy-1-migrate-171",
            "kind": "Job",
            "reason": "is verwijderd, maar het cluster maakt de verwijdering niet af",
        }
    ]


# ---------------------------------------------------------------------------
# De reikwijdte van de podsamenvatting (RC-162)
# ---------------------------------------------------------------------------
#
# Deze twee zijn geen randgevallen maar de afspraak zelf: welke pod bedient is EXTRA
# informatie voor een kaart die al niet groen is, en kost dus alleen daar een aanroep.
# Een gezonde deployment mag er niets voor betalen. Daarom staan ze vastgelegd.


@pytest.mark.asyncio
async def test_healthy_deployment_does_not_ask_for_pods():
    status_data = {"status": {"health": {"status": "Healthy"}, "sync": {"status": "Synced"}}}
    argo = MagicMock()
    argo.get_application_status = AsyncMock(return_value=status_data)
    argo.get_application_resource_tree = AsyncMock(return_value=[])
    kubectl = MagicMock()
    kubectl.get_application_pods = AsyncMock(return_value=[])

    deployment = {"name": "deploy-1", "namespace": "ns", "cluster": "local", "components": [{"reference": "web"}]}
    result = await _fetch_argocd_deployment_status("proj", deployment, argo, kubectl)

    kubectl.get_application_pods.assert_not_called()
    assert result["pods"] == []


@pytest.mark.asyncio
async def test_degraded_deployment_asks_for_pods_and_reports_them():
    status_data = {"status": {"health": {"status": "Degraded"}, "sync": {"status": "Synced"}}}
    argo = MagicMock()
    argo.get_application_status = AsyncMock(return_value=status_data)
    argo.get_application_resource_tree = AsyncMock(return_value=[])
    kubectl = MagicMock()
    kubectl.get_namespace_events = AsyncMock(return_value=[])
    kubectl.get_application_pods = AsyncMock(
        return_value=[
            {
                "name": "deploy-1-web-849d475c4-4qp6p",
                "app": "deploy-1-web",
                "pod_template_hash": "849d475c4",
                "deleting": False,
                "ready": True,
                "image": "ghcr.io/x/web:1",
                "restart_count": 0,
                "started_at": "2026-08-18T11:59:12Z",
                "has_previous_attempt": False,
            }
        ]
    )

    deployment = {
        "name": "deploy-1",
        "namespace": "ns",
        "cluster": "local",
        "components": [{"reference": "web", "image": "ghcr.io/x/web:1"}],
    }
    result = await _fetch_argocd_deployment_status("proj", deployment, argo, kubectl)

    kubectl.get_application_pods.assert_awaited_once()
    assert [(s.reference, s.is_serving) for s in result["pods"]] == [("web", True)]


@pytest.mark.asyncio
async def test_a_deployment_that_is_meant_to_have_no_pods_is_not_asked():
    """Slaapstand of uitgeschakeld: nul pods is daar de bedoeling, niet een storing."""
    status_data = {"status": {"health": {"status": "Degraded"}, "sync": {"status": "Synced"}}}
    argo = MagicMock()
    argo.get_application_status = AsyncMock(return_value=status_data)
    argo.get_application_resource_tree = AsyncMock(return_value=[])
    kubectl = MagicMock()
    kubectl.get_namespace_events = AsyncMock(return_value=[])
    kubectl.get_application_pods = AsyncMock(return_value=[])

    slaapt = MagicMock()
    slaapt.expects_no_application_pods = True

    deployment = {"name": "deploy-1", "namespace": "ns", "cluster": "local", "components": [{"reference": "web"}]}
    result = await _fetch_argocd_deployment_status("proj", deployment, argo, kubectl, slaapt)

    kubectl.get_application_pods.assert_not_called()
    assert result["pods"] == []


@pytest.mark.asyncio
async def test_a_running_sync_reports_how_long_it_runs_and_that_it_blocks(monkeypatch):
    """RC-250: "Operatie: Running" stond 45 minuten lang onveranderd op de kaart. Zonder de
    duur en zonder "dit houdt elke volgende sync tegen" is dat niet te beoordelen."""
    status_data = {
        "operation": {"sync": {"revision": "6a0295a671"}},
        "status": {
            "health": {"status": "Progressing"},
            "sync": {"status": "OutOfSync", "revision": "d65d2e8eaf"},
            "resources": [],
            "operationState": {
                "phase": "Running",
                "startedAt": "2026-10-05T14:54:30Z",
                "message": "waiting for healthy state of apps/Deployment/pr-68-website",
                "syncResult": {"revision": "6a0295a671"},
            },
        },
    }
    argo = MagicMock()
    argo.get_application_status = AsyncMock(return_value=status_data)
    argo.get_application_resource_tree = AsyncMock(return_value=[])
    argo.get_application_events = AsyncMock(return_value=[])
    kubectl = MagicMock()
    kubectl.get_application_pods = AsyncMock(return_value=[])

    deployment = {"name": "pr-68", "namespace": "dd-mco", "cluster": "local", "components": [{"reference": "website"}]}
    result = await _fetch_argocd_deployment_status("dd-mco", deployment, argo, kubectl)

    assert result["operation_phase"] == "Running"
    # Een echte duur en niet None: de startedAt staat ver in het verleden.
    duur = result["operation_duration"]
    assert duur is not None
    assert duur.endswith(("uur", "minuten", "minuut"))
    assert result["operation_is_stuck"] is True
    # De terugval op reconciledAt hoort hier niet te slaan: er rondde niets af.
    assert result["last_sync"] is None


@pytest.mark.asyncio
async def test_a_detached_running_state_blocks_nothing(monkeypatch):
    """Dezelfde stand zonder ``.operation``: wat achterblijft na een beeindiging. Rapporteren
    ja, maar niet als blokkade, want auto-sync is dan vrij."""
    status_data = {
        "status": {
            "health": {"status": "Progressing"},
            "sync": {"status": "OutOfSync", "revision": "d65d2e8eaf"},
            "resources": [],
            "operationState": {"phase": "Running", "startedAt": "2026-10-05T14:54:30Z"},
        },
    }
    argo = MagicMock()
    argo.get_application_status = AsyncMock(return_value=status_data)
    argo.get_application_resource_tree = AsyncMock(return_value=[])
    argo.get_application_events = AsyncMock(return_value=[])
    kubectl = MagicMock()
    kubectl.get_application_pods = AsyncMock(return_value=[])

    deployment = {"name": "pr-68", "namespace": "dd-mco", "cluster": "local", "components": [{"reference": "website"}]}
    result = await _fetch_argocd_deployment_status("dd-mco", deployment, argo, kubectl)

    assert result["operation_phase"] == "Running"
    assert result["operation_is_stuck"] is False


@pytest.mark.asyncio
async def test_a_blocking_sync_without_a_start_reports_no_duration():
    """RC-250: zonder leesbare ``startedAt`` is er geen duur, en "loopt al onbekend lang" op
    de kaart zetten antwoordt de vraag niet waarvoor die regel er staat. De blokkade zelf
    blijft wel staan: aan een aangehechte operation zonder begin verandert niets meer."""
    status_data = {
        "operation": {"sync": {"revision": "6a0295a671"}},
        "status": {
            "health": {"status": "Progressing"},
            "sync": {"status": "OutOfSync", "revision": "d65d2e8eaf"},
            "resources": [],
            "operationState": {"phase": "Running"},
        },
    }
    argo = MagicMock()
    argo.get_application_status = AsyncMock(return_value=status_data)
    argo.get_application_resource_tree = AsyncMock(return_value=[])
    argo.get_application_events = AsyncMock(return_value=[])
    kubectl = MagicMock()
    kubectl.get_application_pods = AsyncMock(return_value=[])

    deployment = {"name": "pr-68", "namespace": "dd-mco", "cluster": "local", "components": [{"reference": "website"}]}
    result = await _fetch_argocd_deployment_status("dd-mco", deployment, argo, kubectl)

    assert result["operation_duration"] is None
    assert result["operation_is_stuck"] is True


@pytest.mark.asyncio
async def test_a_component_that_cannot_pull_reaches_the_card():
    """The card's block is fed from here, and nothing else fills that key.

    Without this the card renders correctly in its own tests and shows nothing in the
    product: the key is absent, ``status.get('image_pull_failures', [])`` is empty, and
    the component that cannot pull is invisible. That is the state RC-243 replaced the
    auto-disable with, so the wiring is the deliverable, not a detail.

    Read on the HEALTHY branch deliberately: a pod in ImagePullBackOff keeps the
    application Degraded, but if ArgoCD ever says otherwise the card still has to say
    what is wrong.
    """
    from opi.services import image_pull_report
    from opi.services.image_pull_report import read_image_pull_failure

    status_data = {"status": {"health": {"status": "Healthy"}, "sync": {"status": "Synced"}}}
    argo = MagicMock()
    argo.get_application_status = AsyncMock(return_value=status_data)
    argo.get_application_resource_tree = AsyncMock(return_value=[])
    kubectl = MagicMock()

    deployment = {
        "name": "deploy-1",
        "namespace": "ns",
        "cluster": "local",
        "components": [{"reference": "web", "image": "ghcr.io/org/app:bad-tag"}],
    }
    pod = {
        "metadata": {
            "name": "deploy-1-web-abc-1",
            "namespace": get_prefixed_namespace("local", "ns"),
            "labels": {"app": "deploy-1-web", "component": "application"},
            "creationTimestamp": "2026-10-03T08:00:00Z",
        },
        "status": {
            "containerStatuses": [
                {
                    "name": "app",
                    "image": "ghcr.io/org/app:bad-tag",
                    "state": {"waiting": {"reason": "ImagePullBackOff", "message": "manifest unknown"}},
                }
            ]
        },
    }
    image_pull_report._snapshot = (read_image_pull_failure(pod),)
    try:
        result = await _fetch_argocd_deployment_status("proj", deployment, argo, kubectl)
    finally:
        image_pull_report._snapshot = ()

    assert [f.reference for f in result["image_pull_failures"]] == ["web"]


@pytest.mark.asyncio
async def test_a_readiness_failure_on_a_sidecar_reaches_the_card_with_its_container():
    """The whole road, from the kubelet event to what the card renders.

    ``productie-mono`` on 15 December 2026: the pod was Running 2/2, the application's own
    health check kept failing and the user saw nothing. The gate on the events is
    ``app_health == "Degraded" or errors``, and a Progressing Deployment carries a message,
    so the gate opens; what hid the second container was the deduplication on reason plus
    pod. Both containers must come out, each with its own.
    """
    status_data = {
        "status": {
            "health": {"status": "Progressing"},
            "sync": {"status": "Synced"},
            "resources": [
                {
                    "kind": "Deployment",
                    "name": "productie-mono",
                    "health": {
                        "status": "Progressing",
                        "message": "Waiting for rollout to finish: 0 of 1 updated replicas are available...",
                    },
                }
            ],
        }
    }
    pod = "productie-mono-849d475c4-4qp6p"
    argo = MagicMock()
    argo.get_application_status = AsyncMock(return_value=status_data)
    # The pod as the resource tree carries it: running but not ready is Progressing, which
    # is what lets its events past the tree check.
    argo.get_application_resource_tree = AsyncMock(
        return_value=[{"kind": "Pod", "name": pod, "health": {"status": "Progressing"}}]
    )
    kubectl = MagicMock()
    kubectl.get_namespace_events = AsyncMock(
        return_value=[
            {
                "type": "Warning",
                "reason": "Unhealthy",
                "object": pod,
                "kind": "Pod",
                "container": "app",
                "message": 'Readiness probe failed: Get "http://10.42.0.9:8000/ready": context deadline exceeded',
                "time": "2026-12-15T11:30:00Z",
            },
            {
                "type": "Warning",
                "reason": "Unhealthy",
                "object": pod,
                "kind": "Pod",
                "container": "web-application-firewall",
                "message": "Readiness probe failed: dial tcp 10.42.0.9:8081: connect: connection refused",
                "time": "2026-12-15T11:30:00Z",
            },
        ]
    )
    kubectl.get_application_pods = AsyncMock(return_value=[])

    deployment = {
        "name": "productie",
        "namespace": "etvs-jds",
        "cluster": "local",
        "components": [{"reference": "mono"}],
    }
    result = await _fetch_argocd_deployment_status("etvs-jds", deployment, argo, kubectl)

    kubectl.get_namespace_events.assert_called_once()
    by_container = {e.get("container"): e for e in result["errors"] if e.get("container")}
    assert set(by_container) == {"app", "web-application-firewall"}
    assert "container 'app' op poort 8000" in by_container["app"]["suggestion"]
    assert "sidecar 'web-application-firewall' op poort 8081" in by_container["web-application-firewall"]["suggestion"]
    assert "komt van het platform" in by_container["web-application-firewall"]["suggestion"]
