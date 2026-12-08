"""Where the ``vault`` service exists, and what it refuses.

Availability is not a property of the code here but of the ``openbao`` block in the cluster
configuration: without it there is no address to talk to. There is no second half any more,
because OPI logs in with its own service account rather than with a token somebody put in
its env-secret (RC-542).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from opi.core.config import settings
from opi.services.catalog.base import ProjectPageContext
from opi.services.registry import get_service
from opi.services.services_enums import ServiceType, UIEvent

if TYPE_CHECKING:
    import pytest

SERVICE = get_service(ServiceType.VAULT)

WITH_OPENBAO = "sandboxed-local"
WITHOUT_OPENBAO = "odcn-production"


class TestAvailability:
    def test_a_cluster_without_an_openbao_block_does_not_offer_it(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(settings, "CLUSTER_MANAGER", WITHOUT_OPENBAO)
        assert SERVICE.available_on_cluster(WITHOUT_OPENBAO) is False

    def test_a_cluster_with_the_block_offers_it(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(settings, "CLUSTER_MANAGER", WITH_OPENBAO)
        assert SERVICE.available_on_cluster(WITH_OPENBAO) is True

    def test_another_cluster_answers_on_its_own_configuration(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Nothing about the OPI that happens to ask: the block of the cluster being asked
        about is the whole answer."""
        monkeypatch.setattr(settings, "CLUSTER_MANAGER", WITHOUT_OPENBAO)
        assert SERVICE.available_on_cluster(WITH_OPENBAO) is True


class TestProjectLink:
    """The link on the project page lands on the project's own path in the OpenBao UI."""

    def _sections(self, monkeypatch: pytest.MonkeyPatch) -> list[Any]:
        monkeypatch.setattr(settings, "CLUSTER_MANAGER", WITH_OPENBAO)
        ctx = ProjectPageContext(project_data={"name": "demo", "services": ["vault"]}, can=lambda _action: True)
        return SERVICE.handle_ui(UIEvent.PROJECT_SECTIONS, ctx)

    def test_the_url_is_the_route_the_ui_serves(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """One mount segment: OpenBao 2.7.2 answers ``/ui/vault/secrets/<mount>/list/<path>/``
        and gives a 404 page on a doubled one (measured 07-12-2026 on the sandbox)."""
        (section,) = self._sections(monkeypatch)
        assert section.context["url"].endswith("/ui/vault/secrets/kv/list/projects/demo/")

    def test_the_session_lifetime_reads_as_dutch(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(settings, "OPENBAO_TOKEN_TTL", "1h")
        (section,) = self._sections(monkeypatch)
        assert section.context["token_ttl"] == "1 uur"

    def test_a_lifetime_the_parser_does_not_know_is_shown_as_configured(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(settings, "OPENBAO_TOKEN_TTL", "1h30m")
        (section,) = self._sections(monkeypatch)
        assert section.context["token_ttl"] == "1h30m"

    def test_without_the_list_right_there_is_no_link(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(settings, "CLUSTER_MANAGER", WITH_OPENBAO)
        ctx = ProjectPageContext(project_data={"name": "demo", "services": ["vault"]}, can=lambda _action: False)
        assert SERVICE.handle_ui(UIEvent.PROJECT_SECTIONS, ctx) == []
