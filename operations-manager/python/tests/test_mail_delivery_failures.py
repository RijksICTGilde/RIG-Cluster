"""The refused mail of a deployment, against a real Postgres (``orm_db``).

The payload below is the shape Stalwart v0.11.8 sends: ``{"events": [...]}`` with per event
a ``type``, a ``createdAt`` and a ``data`` that holds the keys of the event itself (``to``,
``code``, ``details``) together with those of the surrounding span (``from``), see
``crates/trc/src/serializers/json.rs``. The addresses are fake.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from opi.core.db import session_scope
from opi.core.metrics import mail_delivery_failures_total
from opi.services.catalog.send_email import SendEmailService
from opi.services.catalog.send_email.delivery_failures import (
    MAX_REASON_LENGTH,
    MAX_ROWS_PER_DAY,
    SIGNATURE_HEADER,
    MailFailureOwner,
    recent_failures,
    record_delivery_failures,
    run_retention,
)
from opi.services.persistence.mail_delivery_failures import MailDeliveryFailure, MailDeliveryFailureDay
from opi.services.project_service import ProjectSummary
from opi.services.registry import retention_services
from opi.utils.naming import mail_deployment_label
from sqlalchemy import select

CLUSTER = "sandboxed-local"
PROJECT = "demo"
DEPLOYMENT = "test"

#: The label the relay puts in the envelope of this deployment's account.
LABEL = mail_deployment_label(PROJECT, DEPLOYMENT)

PROJECT_DATA: dict[str, Any] = {
    "name": PROJECT,
    "services": [{"name": "send-email", "config": {}}],
    "components": [{"name": "web", "services": ["send-email"]}],
    "deployments": [{"name": DEPLOYMENT, "cluster": CLUSTER, "components": [{"reference": "web"}]}],
}


def _event(
    *,
    sender: str = f"noreply-rijksapp+{LABEL}@rijksoverheid.nl",
    recipient: str = "iemand@weiger.example",
    details: str = "5.1.1 <iemand@weiger.example>: Recipient address rejected",
    event_type: str = "delivery.dsn-perm-fail",
    moment: datetime | None = None,
) -> dict[str, Any]:
    return {
        "id": "1765831234567",
        "createdAt": (moment or datetime.now(UTC)).isoformat(),
        "type": event_type,
        "data": {
            "spanId": 1234,
            "queueId": 5678,
            "from": sender,
            "to": recipient,
            "hostname": "rig-mail-sink",
            "code": 550,
            "details": details,
            "total": 1,
        },
    }


def _body(*events: dict[str, Any]) -> str:
    return json.dumps({"events": list(events)})


@pytest.fixture
def service(monkeypatch: pytest.MonkeyPatch):
    """The service plus a store that knows one approved project, as the writer reads it."""
    store = MagicMock()
    store.get_all.return_value = [ProjectSummary(name=PROJECT, filename=f"{PROJECT}.yaml", data=PROJECT_DATA)]
    monkeypatch.setattr("opi.core.config.settings.CLUSTER_MANAGER", CLUSTER)
    with (
        patch("opi.services.catalog.send_email.delivery_failures.get_project_store", return_value=store),
        patch("opi.services.catalog.send_email.delivery_failures.is_approved", return_value=True),
    ):
        yield SendEmailService()


async def _rows() -> list[MailDeliveryFailure]:
    async with session_scope() as session:
        return list(await session.scalars(select(MailDeliveryFailure).order_by(MailDeliveryFailure.occurred_at)))


async def _day_count() -> int:
    async with session_scope() as session:
        rows = list(await session.scalars(select(MailDeliveryFailureDay)))
    return sum(row.count for row in rows)


@pytest.mark.asyncio
async def test_a_refusal_becomes_a_row_for_its_deployment(orm_db: None, service: SendEmailService) -> None:
    assert await record_delivery_failures(service, _body(_event())) == 1

    (row,) = await _rows()
    assert (row.project, row.deployment) == (PROJECT, DEPLOYMENT)
    assert row.recipient == "iemand@weiger.example"
    assert row.reason.startswith("550 5.1.1")
    assert await _day_count() == 1


@pytest.mark.asyncio
async def test_the_label_of_a_deployment_that_is_gone_writes_nothing(orm_db: None, service: SendEmailService) -> None:
    body = _body(_event(sender=f"noreply-rijksapp+{mail_deployment_label(PROJECT, 'weg')}@rijksoverheid.nl"))
    assert await record_delivery_failures(service, body) == 0
    assert await _rows() == []
    assert await _day_count() == 0


@pytest.mark.asyncio
async def test_the_platform_account_writes_nothing(orm_db: None, service: SendEmailService) -> None:
    """Login mail leaves under the bare address and belongs to no deployment."""
    assert await record_delivery_failures(service, _body(_event(sender="noreply-rijksapp@rijksoverheid.nl"))) == 0
    assert await _rows() == []


@pytest.mark.asyncio
async def test_another_event_writes_nothing(orm_db: None, service: SendEmailService) -> None:
    """Only the permanent failure. The other two would double a row or name no recipient."""
    body = _body(
        _event(event_type="delivery.rcpt-to-rejected"),
        _event(event_type="delivery.double-bounce"),
        _event(event_type="delivery.dsn-temp-fail"),
    )
    assert await record_delivery_failures(service, body) == 0
    assert await _rows() == []


@pytest.mark.asyncio
async def test_a_broken_body_writes_nothing(orm_db: None, service: SendEmailService) -> None:
    with pytest.raises(json.JSONDecodeError):
        await record_delivery_failures(service, "dit is geen json")
    assert await _rows() == []


@pytest.mark.asyncio
async def test_the_reason_is_truncated(orm_db: None, service: SendEmailService) -> None:
    await record_delivery_failures(service, _body(_event(details="x" * 2000)))

    (row,) = await _rows()
    assert len(row.reason) == MAX_REASON_LENGTH


@pytest.mark.asyncio
async def test_the_daily_cap_holds_the_rows_back_but_not_the_counter(orm_db: None, service: SendEmailService) -> None:
    """A project with a broken address list fills the counter, not the table."""
    moment = datetime.now(UTC)
    over_the_cap = MAX_ROWS_PER_DAY + 5
    body = _body(*[_event(recipient=f"nummer-{index}@weiger.example", moment=moment) for index in range(over_the_cap)])

    assert await record_delivery_failures(service, body) == MAX_ROWS_PER_DAY
    assert len(await _rows()) == MAX_ROWS_PER_DAY
    assert await _day_count() == over_the_cap

    total, shown = await recent_failures(PROJECT, DEPLOYMENT, 20)
    assert total == over_the_cap, "the number in the block stays true while the list is capped"
    assert len(shown) == 20


@pytest.mark.asyncio
async def test_nothing_out_of_an_event_reaches_the_log(
    orm_db: None, service: SendEmailService, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.DEBUG):
        await record_delivery_failures(service, _body(_event()))

    logged = caplog.text
    assert "@" not in logged
    assert LABEL not in logged
    assert "Recipient address rejected" not in logged


@pytest.mark.asyncio
async def test_retention_drops_what_is_older_than_the_term(orm_db: None, service: SendEmailService) -> None:
    now = datetime.now(UTC)
    await record_delivery_failures(service, _body(_event(recipient="jong@weiger.example", moment=now)))
    await record_delivery_failures(
        service, _body(_event(recipient="oud@weiger.example", moment=now - timedelta(days=31)))
    )

    assert await run_retention(now) == {"failures": 1, "days": 1}

    (row,) = await _rows()
    assert row.recipient == "jong@weiger.example"


@pytest.mark.asyncio
async def test_the_service_hook_drops_the_same_rows_as_run_retention(orm_db: None, service: SendEmailService) -> None:
    """``Service.retention()`` is a thin delegate: the scheduler calls it, not ``run_retention``."""
    await record_delivery_failures(
        service, _body(_event(recipient="oud@weiger.example", moment=datetime.now(UTC) - timedelta(days=31)))
    )

    assert await service.retention() == {"failures": 1, "days": 1}
    assert await _rows() == []


def test_the_service_is_a_retention_service_in_the_real_registry() -> None:
    """The nightly scheduler finds this service through the registry, not by name."""
    assert any(isinstance(s, SendEmailService) for s in retention_services())


def test_the_mail_source_signs_in_the_header_the_relay_actually_uses() -> None:
    """The relay (``config.toml``) signs its webhook in ``X-Signature``; a mismatch is a 401 nobody sees coming."""
    (source,) = SendEmailService().event_sources()
    assert source.signature_header == SIGNATURE_HEADER == "X-Signature"


@pytest.mark.asyncio
async def test_recent_failures_is_empty_for_a_deployment_without_any(orm_db: None, service: SendEmailService) -> None:
    assert await recent_failures(PROJECT, DEPLOYMENT, 20) == (0, [])


def _metric(owner: str) -> float:
    return mail_delivery_failures_total.labels(owner=owner)._value.get()


@pytest.mark.asyncio
async def test_a_deployment_refusal_counts_under_owner_deployment(orm_db: None, service: SendEmailService) -> None:
    before = _metric(MailFailureOwner.DEPLOYMENT)
    await record_delivery_failures(service, _body(_event()))
    assert _metric(MailFailureOwner.DEPLOYMENT) == before + 1


@pytest.mark.asyncio
async def test_the_platform_account_counts_under_owner_platform(orm_db: None, service: SendEmailService) -> None:
    before = _metric(MailFailureOwner.PLATFORM)
    await record_delivery_failures(service, _body(_event(sender="noreply-rijksapp@rijksoverheid.nl")))
    assert _metric(MailFailureOwner.PLATFORM) == before + 1


@pytest.mark.asyncio
async def test_a_label_this_instance_cannot_place_counts_under_owner_unmatched(
    orm_db: None, service: SendEmailService
) -> None:
    """The guard the sandbox acceptance checks: a made-up label writes no row but does count."""
    before = _metric(MailFailureOwner.UNMATCHED)
    body = _body(_event(sender=f"noreply-rijksapp+{mail_deployment_label(PROJECT, 'weg')}@rijksoverheid.nl"))

    assert await record_delivery_failures(service, body) == 0
    assert _metric(MailFailureOwner.UNMATCHED) == before + 1


@pytest.mark.asyncio
async def test_a_project_whose_approval_was_withdrawn_writes_nothing(
    orm_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Withdrawn approval means no account, so its label is no longer anyone's."""
    store = MagicMock()
    store.get_all.return_value = [ProjectSummary(name=PROJECT, filename=f"{PROJECT}.yaml", data=PROJECT_DATA)]
    monkeypatch.setattr("opi.core.config.settings.CLUSTER_MANAGER", CLUSTER)
    with (
        patch("opi.services.catalog.send_email.delivery_failures.get_project_store", return_value=store),
        patch("opi.services.catalog.send_email.delivery_failures.is_approved", return_value=False),
    ):
        service = SendEmailService()
        assert await record_delivery_failures(service, _body(_event())) == 0
    assert await _rows() == []
