"""Certificate watcher: the threshold, one notice per object, and the read failure."""

import inspect
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
import yaml
from opi import server
from opi.connectors.kubectl import KubectlConnector
from opi.runtime.periodic.certificate_watcher import (
    CERTIFICATE_TYPE,
    CHALLENGE_TYPE,
    CertificateReadError,
    CertificateWatcher,
    evaluate_certificates,
)

NOW = datetime(2026, 12, 18, 12, 0, tzinfo=UTC)


def _moment(minutes_ago: int) -> str:
    return (NOW - timedelta(minutes=minutes_ago)).isoformat().replace("+00:00", "Z")


def _certificate(
    name: str = "app-tls", *, status: str = "False", minutes_ago: int = 60, condition: bool = True
) -> dict[str, Any]:
    certificate: dict[str, Any] = {
        "metadata": {"name": name, "namespace": "rig-prd-fp-unj", "creationTimestamp": _moment(minutes_ago)},
        "spec": {"dnsNames": ["fundament.rijks.app"]},
    }
    if condition:
        certificate["status"] = {
            "conditions": [
                {
                    "type": "Ready",
                    "status": status,
                    "reason": "Pending",
                    "message": "Issuing certificate as Secret does not exist",
                    "lastTransitionTime": _moment(minutes_ago),
                }
            ]
        }
    return certificate


def _challenge(name: str = "app-tls-1", *, state: str = "pending", minutes_ago: int = 60) -> dict[str, Any]:
    return {
        "metadata": {"name": name, "namespace": "rig-prd-fp-unj", "creationTimestamp": _moment(minutes_ago)},
        "spec": {"dnsName": "fundament.rijks.app"},
        "status": {"state": state, "reason": "Waiting for http-01 challenge propagation"},
    }


def test_a_certificate_not_ready_for_longer_than_the_threshold_is_a_case() -> None:
    stuck = evaluate_certificates([_certificate()], [], NOW)
    assert [(s.kind, s.name) for s in stuck] == [("Certificate", "app-tls")]
    assert "Issuing certificate as Secret does not exist" in stuck[0].reason


@pytest.mark.parametrize(("minutes_ago", "cases"), [(5, 0), (14, 0), (16, 1), (60, 1)])
def test_only_past_the_threshold_of_fifteen_minutes(minutes_ago: int, cases: int) -> None:
    assert len(evaluate_certificates([_certificate(minutes_ago=minutes_ago)], [], NOW)) == cases


def test_a_ready_certificate_is_not_a_case() -> None:
    assert evaluate_certificates([_certificate(status="True")], [], NOW) == []


def test_a_certificate_without_conditions_falls_back_on_its_creation_time() -> None:
    assert len(evaluate_certificates([_certificate(condition=False)], [], NOW)) == 1
    assert evaluate_certificates([_certificate(condition=False, minutes_ago=5)], [], NOW) == []


def test_a_pending_challenge_is_a_case_and_a_valid_one_is_not() -> None:
    assert len(evaluate_certificates([], [_challenge()], NOW)) == 1
    assert evaluate_certificates([], [_challenge(state="valid")], NOW) == []
    assert evaluate_certificates([], [_challenge(minutes_ago=5)], NOW) == []


async def _tick_with(watcher: CertificateWatcher, monkeypatch: pytest.MonkeyPatch, rounds: list[Any]) -> AsyncMock:
    send = AsyncMock()
    monkeypatch.setattr(watcher, "_send", send)
    readings = iter(rounds)

    async def _list(resource_type: str) -> list[dict[str, Any]]:
        round_ = next(readings) if resource_type == CERTIFICATE_TYPE else []
        if isinstance(round_, Exception):
            raise round_
        return round_

    monkeypatch.setattr(watcher, "_list", _list)
    for _ in rounds:
        await watcher.tick()
    return send


async def test_one_notice_per_object_and_re_arming_after_recovery(monkeypatch: pytest.MonkeyPatch) -> None:
    watcher = CertificateWatcher()
    send = await _tick_with(
        watcher,
        monkeypatch,
        [
            [_certificate()],  # stuck: notify
            [_certificate()],  # still stuck: quiet
            [_certificate(status="True")],  # healthy: re-arm
            [_certificate()],  # stuck again: notify
        ],
    )
    assert send.await_count == 2
    assert "certificaat komt niet rond" in send.await_args_list[0].args[0]
    assert "rig-prd-fp-unj/app-tls" in send.await_args_list[0].args[1]


async def test_a_read_failure_notifies_and_does_not_report_everything_in_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    watcher = CertificateWatcher()
    send = await _tick_with(
        watcher,
        monkeypatch,
        [CertificateReadError("kubectl gaf 1: forbidden"), CertificateReadError("kubectl gaf 1: forbidden")],
    )
    assert send.await_count == 1
    assert send.await_args_list[0].args[0].endswith("kan certificaten niet lezen")
    assert "in orde" not in send.await_args_list[0].args[1]


async def test_the_body_holds_no_value_from_a_data_field(monkeypatch: pytest.MonkeyPatch) -> None:
    certificate = _certificate()
    certificate["data"] = {"tls.key": "c2VjcmV0"}
    watcher = CertificateWatcher()
    send = await _tick_with(watcher, monkeypatch, [[certificate]])
    assert "c2VjcmV0" not in send.await_args_list[0].args[1]


async def test_the_round_reads_both_resource_types(monkeypatch: pytest.MonkeyPatch) -> None:
    watcher = CertificateWatcher()
    monkeypatch.setattr(watcher, "_send", AsyncMock())
    listed: list[str] = []

    async def _list(resource_type: str) -> list[dict[str, Any]]:
        listed.append(resource_type)
        return []

    monkeypatch.setattr(watcher, "_list", _list)
    await watcher.tick()
    assert listed == [CERTIFICATE_TYPE, CHALLENGE_TYPE]


@pytest.mark.parametrize(
    "answer",
    [
        ("", "certificates.cert-manager.io is forbidden", 1),  # a refusal from Capsule
        ("not json", "", 0),  # unparsable output
    ],
)
async def test_every_failing_read_raises_instead_of_reporting_zero(
    monkeypatch: pytest.MonkeyPatch, answer: tuple[str, str, int]
) -> None:
    monkeypatch.setattr(KubectlConnector, "is_connected", True)
    monkeypatch.setattr(KubectlConnector, "run_command", AsyncMock(return_value=answer))
    with pytest.raises(CertificateReadError):
        await CertificateWatcher()._list(CERTIFICATE_TYPE)


async def test_without_a_kubectl_connection_the_read_fails_too(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(KubectlConnector, "is_connected", False)
    with pytest.raises(CertificateReadError):
        await CertificateWatcher()._list(CERTIFICATE_TYPE)


@pytest.mark.parametrize(
    ("overlay", "enabled"), [("odcn-production", True), ("odcn-staging", True), ("sandboxed-local", False)]
)
def test_the_watch_is_on_where_there_are_real_certificates(overlay: str, enabled: bool) -> None:
    """The sandbox has no cert-manager controller, so there it would only report a read failure."""
    configmap = yaml.safe_load(
        (
            Path(__file__).resolve().parents[3]
            / "bootstrap/rig-system/kustomize/operations-manager/overlays"
            / overlay
            / "configmap.yaml"
        ).read_text()
    )
    lines = [line.strip() for line in configmap["data"][".env"].splitlines()]
    assert ("CERTIFICATE_WATCH_ENABLED=true" in lines) is enabled


def test_the_lifespan_starts_and_stops_the_watcher() -> None:
    """Without this wiring, every check above measures a watcher that never runs."""
    source = inspect.getsource(server)
    assert "CertificateWatcher()" in source
    assert "app.state.certificate_watcher" in source
    assert "certificate_watcher.stop()" in source
