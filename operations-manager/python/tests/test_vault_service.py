"""Where the ``vault`` service exists, and what it refuses.

Availability is not a property of the code here but of the ``openbao`` block in the cluster
configuration: without it there is no address to talk to. There is no second half any more,
because OPI logs in with its own service account rather than with a token somebody put in
its env-secret (RC-542).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from opi.core.config import settings
from opi.services.registry import get_service
from opi.services.services_enums import ServiceType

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
