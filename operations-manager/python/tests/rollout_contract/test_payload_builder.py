"""The builder puts the contract's fields where a real cluster puts them.

The two payloads under ``tests/fixtures/argocd_applications/`` were recorded on the sandbox
with ``kubectl --context kind-rig-sandbox get application -o json``, with
``kubectl.kubernetes.io/last-applied-configuration`` and the CMP plugin environment stripped
away. Without this test the builder could drift into a shape ArgoCD never produces, and every
other test in this package would keep passing.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from opi.services.argocd_operation import compared_revisions, read_sync_operation
from tests.rollout_contract.conftest import argo_application

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "argocd_applications"

#: The recorded payloads, by what they are: a deployment application and the umbrella.
DEPLOYMENT_APPLICATION = "deployment-application.json"
UMBRELLA_APPLICATION = "umbrella-application.json"


def _recorded(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


@pytest.mark.parametrize("name", [DEPLOYMENT_APPLICATION, UMBRELLA_APPLICATION])
def test_the_readers_find_the_same_fields_in_a_recorded_payload(name: str) -> None:
    """Every reader of the contract answers on the real payload, without raising."""
    recorded = _recorded(name)
    status = recorded["status"]

    assert read_sync_operation(recorded).phase == status["operationState"]["phase"]
    assert compared_revisions(status["sync"])
    assert status["reconciledAt"]
    assert status["health"]["status"]


def test_the_rolled_out_revision_of_a_deployment_application_is_readable() -> None:
    recorded = _recorded(DEPLOYMENT_APPLICATION)

    assert read_sync_operation(recorded).revision == recorded["status"]["operationState"]["syncResult"]["revision"]


@pytest.mark.contract_deviation("D3")
def test_the_rolled_out_revision_of_a_multi_source_application_is_not_readable() -> None:
    """A multi-source sync result fills ``revisions``; the reader only knows ``revision``."""
    recorded = _recorded(UMBRELLA_APPLICATION)
    sync_result = recorded["status"]["operationState"]["syncResult"]

    assert sync_result["revisions"], "the umbrella rolled out a revision"
    assert sync_result["revision"] == ""
    assert read_sync_operation(recorded).revision is None


def test_the_builder_matches_a_recorded_deployment_application() -> None:
    """One source, so the compared revision sits in ``revision``."""
    recorded = _recorded(DEPLOYMENT_APPLICATION)
    status = recorded["status"]
    built = argo_application(
        name=recorded["metadata"]["name"],
        sync=status["sync"]["status"],
        health=status["health"]["status"],
        reconciled_at=status["reconciledAt"],
        compared_revision=status["sync"]["revision"],
        rolled_out_revision=status["operationState"]["syncResult"]["revision"],
        operation_phase=status["operationState"]["phase"],
        operation_started_at=status["operationState"]["startedAt"],
        operation_finished_at=status["operationState"]["finishedAt"],
        operation_message=status["operationState"].get("message"),
    )

    assert read_sync_operation(built) == read_sync_operation(recorded)
    assert compared_revisions(built["status"]["sync"]) == compared_revisions(status["sync"])
    assert built["status"]["reconciledAt"] == status["reconciledAt"]


def test_the_builder_matches_a_recorded_multi_source_application() -> None:
    """``user-applications`` has ``spec.sources``, so its revisions sit in ``revisions``."""
    recorded = _recorded(UMBRELLA_APPLICATION)
    status = recorded["status"]
    assert "revision" not in status["sync"], "the umbrella is no longer multi-source"

    built = argo_application(
        name=recorded["metadata"]["name"],
        sync=status["sync"]["status"],
        health=status["health"]["status"],
        reconciled_at=status["reconciledAt"],
        compared_revisions=status["sync"]["revisions"],
    )

    assert compared_revisions(built["status"]["sync"]) == compared_revisions(status["sync"])
    assert built["status"]["sync"].get("revision") is None
