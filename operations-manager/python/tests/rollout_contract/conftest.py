"""The ArgoCD Application payload these tests judge, in one builder.

Every test in this package reads the same shape, so a field that moves is one change here
instead of thirty. ``test_payload_builder.py`` holds it against recorded payloads from a real
cluster.
"""

from __future__ import annotations

from typing import Any


def _present(**fields: Any) -> dict[str, Any]:  # any JSON value of a payload
    """The fields that were given a value, in the order they were passed."""
    return {key: value for key, value in fields.items() if value is not None}


def argo_application(
    name: str = "wies-d1",
    *,
    sync: str = "Synced",
    health: str = "Healthy",
    reconciled_at: str | None = None,
    compared_revision: str | None = None,
    compared_revisions: list[str] | None = None,
    rolled_out_revision: str | None = None,
    operation_phase: str | None = None,
    operation_started_at: str | None = None,
    operation_finished_at: str | None = None,
    operation_message: str | None = None,
    operation_attached: bool = False,
    conditions: list[dict[str, str]] | None = None,
    resources: list[dict[str, str]] | None = None,
    health_transitioned_at: str | None = None,
    automated_sync: bool = False,
) -> dict[str, Any]:
    """One Application payload, as argocd-server and ``kubectl get application`` both give it.

    ``compared_revisions`` fills ``status.sync.revisions`` and leaves ``revision`` empty, which
    is what a multi-source Application looks like. ``automated_sync`` adds the sync policy a
    recovery sync needs to see.
    """
    status: dict[str, Any] = {
        "sync": _present(status=sync, revision=compared_revision, revisions=compared_revisions),
        "health": _present(status=health, lastTransitionTime=health_transitioned_at),
        **_present(reconciledAt=reconciled_at, conditions=conditions, resources=resources),
    }
    operation_state = _present(
        phase=operation_phase,
        startedAt=operation_started_at,
        finishedAt=operation_finished_at,
        message=operation_message,
        syncResult=_present(revision=rolled_out_revision) or None,
    )
    if operation_state:
        status["operationState"] = operation_state

    return {
        "metadata": {"name": name},
        "status": status,
        **({"operation": {"sync": {"revision": rolled_out_revision or "HEAD"}}} if operation_attached else {}),
        **({"spec": {"syncPolicy": {"automated": {"prune": False}}}} if automated_sync else {}),
    }


def deployment_resource(name: str, status: str = "Synced") -> dict[str, str]:
    """One row of ``status.resources`` for a Deployment."""
    return {"group": "apps", "version": "v1", "kind": "Deployment", "name": name, "status": status}


def terminal_condition(condition_type: str = "ComparisonError", message: str = "kaboom") -> dict[str, str]:
    """One app-level condition of a type the wait treats as terminal."""
    return {"type": condition_type, "message": message}
