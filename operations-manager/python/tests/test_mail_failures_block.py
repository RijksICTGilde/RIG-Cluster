"""The refused-mail block on the deployment page, and the endpoint that fills it."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException
from fastapi.responses import HTMLResponse
from opi.http.render.templates_lotc import templates_lotc
from opi.services.catalog.base import DeploymentPageContext
from opi.services.catalog.send_email import SendEmailService
from opi.services.catalog.send_email import web as route_module
from opi.services.catalog.send_email.web import FAILURES_TEMPLATE, SECTION_TEMPLATE, mail_failures_fragment
from opi.services.services_enums import UIEvent

CLUSTER = "sandboxed-local"


def _ctx(*, approved: bool = True, uses_service: bool = True, cluster: str = CLUSTER) -> DeploymentPageContext:
    component: dict[str, Any] = {"name": "web", "services": ["send-email"] if uses_service else []}
    services: list[Any] = [{"name": "send-email", "config": {"approval": {"status": "approved"}}}] if approved else []
    return DeploymentPageContext(
        project_data={
            "name": "demo",
            "services": services,
            "components": [component],
            "deployments": [{"name": "test", "cluster": cluster, "components": [{"reference": "web"}]}],
        },
        deployment={"name": "test", "cluster": cluster, "components": [{"reference": "web"}]},
        user_roles=["admin"],
        current_cluster=CLUSTER,
    )


class TestTheBlock:
    def _blocks(self, monkeypatch: pytest.MonkeyPatch, ctx: DeploymentPageContext, *, approved: bool) -> list[Any]:
        monkeypatch.setattr("opi.services.catalog.send_email.is_approved", lambda _project_data: approved)
        return SendEmailService().handle_ui(UIEvent.DEPLOYMENT_SECTIONS, ctx)

    def test_an_approved_deployment_gets_the_block(self, monkeypatch: pytest.MonkeyPatch) -> None:
        (section,) = self._blocks(monkeypatch, _ctx(), approved=True)
        assert section.template == SECTION_TEMPLATE
        assert section.context == {"project_name": "demo", "deployment_name": "test"}

    def test_without_approval_there_is_no_block(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """No approval means no account, so there is nothing to show either."""
        assert self._blocks(monkeypatch, _ctx(approved=False), approved=False) == []

    def test_a_deployment_that_does_not_use_the_service_gets_no_block(self, monkeypatch: pytest.MonkeyPatch) -> None:
        assert self._blocks(monkeypatch, _ctx(uses_service=False), approved=True) == []

    def test_a_deployment_on_another_cluster_gets_no_block(self, monkeypatch: pytest.MonkeyPatch) -> None:
        assert self._blocks(monkeypatch, _ctx(cluster="odcn-production"), approved=True) == []

    def test_the_block_loads_its_content_from_this_service_own_endpoint(self, monkeypatch: pytest.MonkeyPatch) -> None:
        (section,) = self._blocks(monkeypatch, _ctx(), approved=True)
        html = templates_lotc.env.get_template(section.template).render(section=section)
        assert 'hx-get="/projects/details/demo/deployments/test/mail-failures"' in html


class TestTheEndpoint:
    def _patch(self, monkeypatch: pytest.MonkeyPatch, *, total: int, failures: list[Any]) -> list[dict[str, Any]]:
        store = MagicMock()
        store.exists.return_value = True
        monkeypatch.setattr(route_module, "get_project_store", lambda: store)
        monkeypatch.setattr(route_module, "is_user_authorized_for_project", lambda project_name, email: True)
        monkeypatch.setattr(route_module, "recent_failures", AsyncMock(return_value=(total, failures)))

        rendered: list[dict[str, Any]] = []

        def _render(request: Any, *, template: str, context: dict[str, Any]) -> Any:
            rendered.append(context)
            return HTMLResponse("")

        monkeypatch.setattr(route_module, "render", _render)
        return rendered

    def _request(self) -> Any:
        return SimpleNamespace(state=SimpleNamespace(user={"email": "admin@rijksoverheid.nl"}))

    async def test_the_fragment_gives_the_count_and_the_last_rows(self, monkeypatch: pytest.MonkeyPatch) -> None:
        row = SimpleNamespace(occurred_at=datetime.now(UTC), recipient="iemand@weiger.example", reason="550 fout")
        rendered = self._patch(monkeypatch, total=3, failures=[row])

        answer = await mail_failures_fragment(self._request(), "demo", "test")

        (context,) = rendered
        assert context["total"] == 3
        assert context["retention_days"] == 30
        assert answer.headers["Cache-Control"] == "no-store", "recipient addresses do not belong in a cache"

    async def test_someone_who_is_no_member_gets_403_and_sees_nothing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Without this check the fragment hands back the addresses of someone else's project."""
        rendered = self._patch(monkeypatch, total=1, failures=[])
        monkeypatch.setattr(route_module, "is_user_authorized_for_project", lambda project_name, email: False)

        with pytest.raises(HTTPException) as refused:
            await mail_failures_fragment(self._request(), "demo", "test")

        assert refused.value.status_code == 403
        assert rendered == []


class TestTheRender:
    def _render(self, *, total: int, failures: list[Any]) -> str:
        return templates_lotc.env.get_template(FAILURES_TEMPLATE).render(
            total=total, failures=failures, shown=20, retention_days=30
        )

    def test_the_empty_state_says_there_was_nothing(self) -> None:
        html = self._render(total=0, failures=[])
        assert "Geen geweigerde of niet-afgeleverde mail in de afgelopen 30 dagen" in html

    def test_a_filled_list_shows_time_recipient_and_reason(self) -> None:
        row = SimpleNamespace(
            occurred_at=datetime(2026, 12, 15, 14, 3, tzinfo=UTC),
            recipient="iemand@weiger.example",
            reason="550 5.1.1 Recipient address rejected",
        )
        html = self._render(total=1, failures=[row])
        assert "iemand@weiger.example" in html
        assert "550 5.1.1 Recipient address rejected" in html
        assert "250 OK" in html, "the reader must know that the sending itself did succeed"
        assert "dec 2026" in html

    def test_the_reason_of_the_mail_server_stays_plain_text(self) -> None:
        """text= renders **bold**, so recipient and reason sit in the slot instead."""
        row = SimpleNamespace(
            occurred_at=datetime(2026, 12, 15, 14, 3, tzinfo=UTC),
            recipient="iemand@weiger.example",
            reason="550 [klik](https://example.org) <script>alert(1)</script> **vet**",
        )
        html = self._render(total=1, failures=[row])
        assert "<nldd-text-cell>550 [klik](https://example.org)" in html
        assert "&lt;script&gt;alert(1)&lt;/script&gt; **vet**</nldd-text-cell>" in html
        assert "<script>" not in html
        assert 'text="550' not in html

    def test_above_the_shown_rows_stands_how_many_there_are(self) -> None:
        row = SimpleNamespace(occurred_at=datetime.now(UTC), recipient="a@weiger.example", reason="550")
        html = self._render(total=205, failures=[row] * 20)
        assert "205" in html
        assert "laatste 20" in html
