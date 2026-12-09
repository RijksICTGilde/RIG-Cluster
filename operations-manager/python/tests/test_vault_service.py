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
    """The link on the project page goes to the login step, which puts the member in the
    namespace of their project without a login screen of OpenBao."""

    def _sections(self, monkeypatch: pytest.MonkeyPatch) -> list[Any]:
        monkeypatch.setattr(settings, "CLUSTER_MANAGER", WITH_OPENBAO)
        ctx = ProjectPageContext(project_data={"name": "demo", "services": ["vault"]}, can=lambda _action: True)
        return SERVICE.handle_ui(UIEvent.PROJECT_SECTIONS, ctx)

    def test_the_url_is_the_login_step_with_the_project_on_it(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The project travels in the path, because that one segment is what tells the login
        step which namespace to put the member in."""
        (section,) = self._sections(monkeypatch)
        assert section.context["url"].endswith("/zad/vault/demo")

    def test_without_the_list_right_there_is_no_link(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(settings, "CLUSTER_MANAGER", WITH_OPENBAO)
        ctx = ProjectPageContext(project_data={"name": "demo", "services": ["vault"]}, can=lambda _action: False)
        assert SERVICE.handle_ui(UIEvent.PROJECT_SECTIONS, ctx) == []
