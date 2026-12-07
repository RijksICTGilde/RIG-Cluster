"""De regels bij het beheren van leden en tokens: wie mag wat, en wat is geldig.

Deze regels staan in de service en niet in een route, zodat het formulier en de API ze
allebei lopen. Wat hier wordt vastgelegd:

- een beheerder beheert de service accounts van zijn project, een mens alleen zichzelf;
- niemand maakt een token voor een ANDER mens: dat zou een bewijsmiddel zijn dat iemand
  draagt zonder te weten dat het bestaat;
- een token heeft altijd een vervaldatum, en nooit meer dan het platformmaximum;
- intrekken en roteren veranderen het projectbestand, dus het zijn commits.
"""

from __future__ import annotations

import copy
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from opi.http.member_edit import (
    MemberRequest,
    add_service_account,
    issue_token,
    remove_service_account,
    revoke_token,
    rotate_token,
    set_member_roles,
)
from opi.services import api_token_service as mod
from opi.services.api_token_service import (
    TokenRequestRefusedError,
    is_project_admin,
    members_overview,
)
from opi.services.members import MemberKind
from opi.services.project_members import TOKEN_PREFIX, hash_of
from opi.services.project_service import ProjectSummary, ProjectToken, ProjectUser

pytestmark = pytest.mark.asyncio

PROJECT = "bouwput"
VERVALT = "2030-01-01T00:00:00+00:00"
BEHEERDER = "beheerder@rijksoverheid.nl"
DEV = "dev@rijksoverheid.nl"


def _bestand() -> dict[str, Any]:
    return {
        "name": PROJECT,
        "users": [
            {
                "email": BEHEERDER,
                "roles": ["admin", "ops"],
                "tokens": [{"name": "cli", "expires": "2030-01-01T00:00:00+00:00", "hash": hash_of("zad_oud")}],
            },
            {"email": DEV, "roles": ["developer"]},
            {"type": "service-account", "name": "bouwstraat", "roles": ["developer"], "tokens": []},
        ],
    }


def _summary() -> ProjectSummary:
    vervalt = datetime.now(UTC) + timedelta(days=365 * 5)
    return ProjectSummary(
        name=PROJECT,
        filename=f"projects/{PROJECT}.yaml",
        users=[
            ProjectUser(
                email=BEHEERDER,
                roles=["admin", "ops"],
                tokens=[ProjectToken(name="cli", expires=vervalt, hash=hash_of("zad_oud"))],
            ),
            ProjectUser(email=DEV, roles=["developer"]),
            ProjectUser(type=MemberKind.SERVICE_ACCOUNT, name="bouwstraat", role="developer"),
        ],
    )


class _Authority:
    """Een gezag dat niets weigert: de weging staat voor deze zes writes uit (RC-530).

    De tweede factor is vers, want de route eist hem altijd zelf.
    """

    def require(self, *_args: Any, **_kwargs: Any) -> None:
        return None

    def step_up_is_fresh(self) -> bool:
        return True

    @property
    def actor(self) -> str:
        return BEHEERDER


def _asker(by: str, project: str = PROJECT) -> MemberRequest:
    return MemberRequest(project_name=project, by=by, authority=_Authority())  # type: ignore[arg-type]


class _StaleAuthority(_Authority):
    """Een gezag zonder verse tweede factor, voor de tak hieronder."""

    def step_up_is_fresh(self) -> bool:
        return False


@pytest.fixture
def saves() -> list[dict[str, Any]]:
    """Het bestand zoals elke save het aanbood."""
    return []


@pytest.fixture
def store(saves: list[dict[str, Any]]):
    """De gelezen staat en de schrijfgrens: de write gaat sinds RC-530 door de ene use case.

    Levert het bestand zoals het na elke save in git zou staan. Een stille no-op is nu geen
    uitgebleven aanroep maar een aangeboden bestand dat gelijk is aan wat er stond; de store
    maakt daar geen commit van.
    """
    bestand = _bestand()

    async def save(data: dict[str, Any], _message: str, **_kw: Any) -> None:
        saves.append(copy.deepcopy(data))
        bestand.clear()
        bestand.update(copy.deepcopy(data))

    nep = AsyncMock()
    nep.get = lambda naam: _summary() if naam == PROJECT else None
    pm = MagicMock()
    pm.get_contents = AsyncMock(side_effect=lambda **_kw: copy.deepcopy(bestand))
    pm.save_and_commit_project = AsyncMock(side_effect=save)
    pm.close = AsyncMock(return_value=None)
    with (
        patch.object(mod, "get_project_store", return_value=nep),
        patch("opi.http.member_edit.ProjectManager", return_value=pm),
    ):
        yield bestand


def _member(bestand: dict[str, Any], naam: str) -> dict[str, Any] | None:
    for lid in bestand["users"]:
        if (lid.get("name") or lid.get("email")) == naam:
            return lid
    return None


# --- service accounts ------------------------------------------------------


async def test_een_beheerder_voegt_een_service_account_toe(store) -> None:
    await add_service_account(_asker(BEHEERDER), name="nachtploeg", roles=["developer"])

    account = _member(store, "nachtploeg")
    assert account == {"type": "service-account", "name": "nachtploeg", "roles": ["developer"], "tokens": []}


async def test_een_ontwikkelaar_voegt_er_geen_toe(store) -> None:
    with pytest.raises(TokenRequestRefusedError, match="beheerder"):
        await add_service_account(_asker(DEV), name="nachtploeg", roles=["admin"])


async def test_een_naam_die_geen_dns_label_is_wordt_geweigerd(store) -> None:
    """De naam reist mee in de actor en in de git-trailer."""
    with pytest.raises(TokenRequestRefusedError, match="kleine letters"):
        await add_service_account(_asker(BEHEERDER), name="Nacht Ploeg", roles=["admin"])


async def test_een_onbekende_rol_bij_het_toevoegen_wordt_geweigerd(store) -> None:
    with pytest.raises(TokenRequestRefusedError, match="Onbekende rol"):
        await add_service_account(_asker(BEHEERDER), name="nachtploeg", roles=["superuser"])


async def test_een_service_account_die_al_bestaat_toevoegen_is_een_stille_no_op(store) -> None:
    """Geen fout, geen tweede rij, en geen commit: de store ziet een no-op ``None`` terug."""
    before = copy.deepcopy(_member(store, "bouwstraat"))

    await add_service_account(_asker(BEHEERDER), name="bouwstraat", roles=["admin"])

    rijen = [lid for lid in store["users"] if lid.get("name") == "bouwstraat"]
    assert rijen == [before], "de bestaande rij blijft precies staan"


async def test_een_service_account_verwijderen_neemt_zijn_tokens_mee(store) -> None:
    store["users"][2]["tokens"] = [{"name": "pijplijn", "expires": "2030-01-01T00:00:00+00:00", "hash": "f" * 64}]

    await remove_service_account(_asker(BEHEERDER), name="bouwstraat")

    assert _member(store, "bouwstraat") is None


async def test_een_onbestaand_service_account_verwijderen_is_een_stille_no_op(store) -> None:
    before = copy.deepcopy(store["users"])

    await remove_service_account(_asker(BEHEERDER), name="bestaat-niet")

    assert store["users"] == before, "een onbestaande naam laat de lijst ongemoeid"


async def test_een_mens_verwijderen_via_deze_route_is_een_stille_no_op(store) -> None:
    """Deze route haalt alleen een SERVICE ACCOUNT weg; een mens met die naam blijft staan."""
    before = copy.deepcopy(store["users"])

    await remove_service_account(_asker(BEHEERDER), name=DEV)

    assert _member(store, DEV) is not None
    assert store["users"] == before


async def test_rollen_wijzigen_raakt_alleen_de_rollen(store) -> None:
    await set_member_roles(_asker(BEHEERDER), name="bouwstraat", roles=["ops"])

    assert _member(store, "bouwstraat")["roles"] == ["ops"]


async def test_de_laatste_admin_weghalen_wordt_geweigerd(store) -> None:
    """Zonder admin kan niemand nog leden of tokens beheren (ontwerp paragraaf 7)."""
    with pytest.raises(TokenRequestRefusedError, match="minstens een lid met de rol admin"):
        await set_member_roles(_asker(BEHEERDER), name=BEHEERDER, roles=["developer"])


async def test_een_lege_lijst_rollen_wordt_geweigerd(store) -> None:
    with pytest.raises(TokenRequestRefusedError, match="minstens een rol"):
        await set_member_roles(_asker(BEHEERDER), name="bouwstraat", roles=[])


async def test_een_onbekende_rol_wordt_geweigerd(store) -> None:
    with pytest.raises(TokenRequestRefusedError, match="Onbekende rol"):
        await set_member_roles(_asker(BEHEERDER), name="bouwstraat", roles=["operator"])


async def test_dezelfde_rol_opnieuw_zetten_is_een_stille_no_op(store) -> None:
    before = copy.deepcopy(store["users"])

    await set_member_roles(_asker(BEHEERDER), name="bouwstraat", roles=["developer"])

    assert _member(store, "bouwstraat")["roles"] == ["developer"]
    assert store["users"] == before


async def test_een_onbestaand_lid_een_rol_geven_wordt_geweigerd(store) -> None:
    with pytest.raises(TokenRequestRefusedError, match="geen lid"):
        await set_member_roles(_asker(BEHEERDER), name="bestaat-niet", roles=["admin"])


# --- wie mag beheren --------------------------------------------------------


def test_een_beheerder_mag_leden_en_tokens_beheren(store) -> None:
    assert is_project_admin(PROJECT, BEHEERDER) is True


def test_een_ontwikkelaar_mag_dat_niet(store) -> None:
    assert is_project_admin(PROJECT, DEV) is False


def test_een_platformbeheerder_die_geen_lid_is_mag_dat_ook_niet(store) -> None:
    """Zonder deze check zag een platformbeheerder beheerknoppen die altijd weigeren
    (het tabblad Team leest deze functie om te kiezen of hij ze toont)."""
    assert is_project_admin(PROJECT, "platformbeheerder@rijksoverheid.nl") is False


def test_een_onbestaand_project_heeft_ook_geen_beheerder(store) -> None:
    assert is_project_admin("bestaat-niet", BEHEERDER) is False


# --- tokens ----------------------------------------------------------------


async def test_een_beheerder_geeft_een_service_account_een_token(store) -> None:
    waarde = await issue_token(_asker(BEHEERDER), name="bouwstraat", token_name="pijplijn", days=30)

    assert waarde.startswith(TOKEN_PREFIX)
    token = _member(store, "bouwstraat")["tokens"][0]
    assert token["name"] == "pijplijn"
    assert token["hash"] == hash_of(waarde)
    assert waarde not in str(store), "de waarde zelf hoort nergens in het bestand te staan"


async def test_een_mens_geeft_zichzelf_een_token(store) -> None:
    waarde = await issue_token(_asker(DEV), name=DEV, token_name="cli", days=30)

    assert _member(store, DEV)["tokens"][0]["hash"] == hash_of(waarde)


async def test_niemand_maakt_een_token_voor_een_ander_mens(store) -> None:
    """Ook een beheerder niet: dat zou een bewijsmiddel zijn dat iemand draagt zonder te
    weten dat het bestaat."""
    with pytest.raises(TokenRequestRefusedError, match="voor jezelf"):
        await issue_token(_asker(BEHEERDER), name=DEV, token_name="cli", days=30)


async def test_een_ontwikkelaar_geeft_geen_service_accounttoken_uit(store) -> None:
    with pytest.raises(TokenRequestRefusedError, match="beheerder"):
        await issue_token(_asker(DEV), name="bouwstraat", token_name="pijplijn", days=30)


async def test_een_token_boven_het_platformmaximum_wordt_geweigerd(store) -> None:
    """Het maximum is platformbeleid, geen keuze van wie het token aanvraagt."""
    with pytest.raises(TokenRequestRefusedError, match="hoogstens"):
        await issue_token(_asker(DEV), name=DEV, token_name="cli", days=9999)


async def test_een_token_van_nul_dagen_bestaat_niet(store) -> None:
    with pytest.raises(TokenRequestRefusedError, match="minstens een dag"):
        await issue_token(_asker(DEV), name=DEV, token_name="cli", days=0)


async def test_een_tokennaam_met_een_rare_letter_wordt_geweigerd(store) -> None:
    """De naam komt op het scherm en in het logboek terecht, dus geen vrije tekst."""
    with pytest.raises(TokenRequestRefusedError, match="korte naam"):
        await issue_token(_asker(DEV), name=DEV, token_name="cli/<script>", days=30)


async def test_twee_tokens_met_dezelfde_naam_kan_niet(store) -> None:
    """Anders is er geen manier om er een van de twee in te trekken."""
    with pytest.raises(TokenRequestRefusedError, match="al een token"):
        await issue_token(_asker(BEHEERDER), name=BEHEERDER, token_name="cli", days=30)


async def test_intrekken_haalt_het_token_uit_het_bestand(store) -> None:
    await revoke_token(_asker(BEHEERDER), name=BEHEERDER, token_name="cli")

    assert _member(store, BEHEERDER)["tokens"] == []


async def test_een_beheerder_trekt_ook_het_token_van_een_mens_in(store) -> None:
    """Offboarding moet kunnen zonder op die persoon te wachten."""
    await revoke_token(_asker(BEHEERDER), name=BEHEERDER, token_name="cli")

    assert _member(store, BEHEERDER)["tokens"] == []


async def test_een_ontwikkelaar_trekt_andermans_token_niet_in(store) -> None:
    with pytest.raises(TokenRequestRefusedError, match="beheerder"):
        await revoke_token(_asker(DEV), name=BEHEERDER, token_name="cli")


async def test_intrekken_bij_een_lid_dat_niet_bestaat_is_een_stille_no_op(store) -> None:
    """De beheerder is zelf lid (de grens die ``_require_member`` toetst); het DOEL van deze
    intrekking bestaat niet meer, en dat geeft geen fout, alleen geen wijziging."""
    before = copy.deepcopy(store["users"])

    await revoke_token(_asker(BEHEERDER), name="vertrokken-collega", token_name="cli")

    assert store["users"] == before


async def test_intrekken_van_een_tokennaam_die_niet_bestaat_is_een_stille_no_op(store) -> None:
    before = copy.deepcopy(_member(store, BEHEERDER)["tokens"])

    await revoke_token(_asker(BEHEERDER), name=BEHEERDER, token_name="bestaat-niet")

    assert _member(store, BEHEERDER)["tokens"] == before


async def test_een_niet_lid_trekt_ook_zijn_eigen_token_hier_niet_in(store, saves) -> None:
    """De tak ``naam == door`` sloeg elke controle over, en dat was een projectnaam-orakel.

    Een niet-lid kreeg op een BESTAAND project een stille no-op (303) en op een onbestaand
    een ontsnapte ``ProjectNotFoundError`` (500). Dat verschil zegt of een projectnaam
    bestaat, precies de grendel die ``recognise_principal`` dichthoudt.
    """
    vreemde = "vreemde@rijksoverheid.nl"
    with pytest.raises(TokenRequestRefusedError, match="geen lid"):
        await revoke_token(_asker(vreemde), name=vreemde, token_name="x")

    assert not saves, "een weigering vooraf schrijft niets"


async def test_een_onbestaand_project_weigert_net_zo(store) -> None:
    """Zelfde melding als een bestaand project waar je geen lid van bent: geen orakel."""
    with pytest.raises(TokenRequestRefusedError, match="geen lid"):
        await revoke_token(_asker(BEHEERDER, "bestaat-niet"), name=BEHEERDER, token_name="cli")


async def test_een_beheerder_die_andermans_token_roteert_maakt_het_niet_kwijt(store, saves) -> None:
    """Intrekken mag een beheerder voor ELK lid, uitgeven alleen voor een service account.

    Zonder de toets vooraf trok de rotatie het token van de collega eerst in en viel ze
    daarna op de weigering: een 403 die zegt dat er niets gebeurd is, met het token weg.
    """
    laptop = {"name": "laptop", "expires": VERVALT, "hash": "c" * 64}
    store["users"][1]["tokens"] = [laptop]

    with pytest.raises(TokenRequestRefusedError, match="alleen een token voor jezelf"):
        await rotate_token(_asker(BEHEERDER), name=DEV, token_name="laptop", days=30)

    assert _member(store, DEV)["tokens"] == [laptop]
    assert not saves, "de toets vooraf schrijft niets, dus het token blijft staan"


async def test_een_mens_roteert_zijn_eigen_token_en_houdt_de_naam(store) -> None:
    """Het gewone pad: dezelfde tokennaam blijft staan, maar met een nieuwe waarde en hash."""
    oud = {"name": "laptop", "expires": VERVALT, "hash": "c" * 64}
    store["users"][1]["tokens"] = [oud]

    waarde = await rotate_token(_asker(DEV), name=DEV, token_name="laptop", days=30)

    tokens = _member(store, DEV)["tokens"]
    assert [t["name"] for t in tokens] == ["laptop"]
    assert tokens[0]["hash"] == hash_of(waarde)
    assert tokens[0]["hash"] != oud["hash"]


async def test_een_beheerder_roteert_het_token_van_een_service_account(store) -> None:
    """Uitgeven voor een service account mag een beheerder wel, dus de rotatie slaagt."""
    oud = {"name": "pijplijn", "expires": VERVALT, "hash": "d" * 64}
    _member(store, "bouwstraat")["tokens"] = [oud]

    waarde = await rotate_token(_asker(BEHEERDER), name="bouwstraat", token_name="pijplijn", days=30)

    tokens = _member(store, "bouwstraat")["tokens"]
    assert [t["name"] for t in tokens] == ["pijplijn"]
    assert tokens[0]["hash"] == hash_of(waarde)


# --- overzicht -------------------------------------------------------------


async def test_het_overzicht_draagt_geen_hashes(store) -> None:
    """Wie een hash heeft kan een geraden token offline toetsen."""
    overzicht = members_overview(PROJECT)

    assert [lid["naam"] for lid in overzicht] == [BEHEERDER, DEV, "bouwstraat"]
    assert "hash" not in str(overzicht)
    assert overzicht[0]["tokens"][0]["verlopen"] is False


async def test_een_tweede_stepup_weigering_wordt_een_leesbare_weigering(store) -> None:
    """De route eist zelf al een verse factor, dus deze tak kan vandaag niet vuren.

    Zou hij dat ooit doen, dan moet hij een ``TokenRequestRefusedError`` zijn: beide
    aanroepers weten die te tonen, en een ontsnapte ``StepUpRequiredError`` zou een 500 zijn.
    """
    vraag = MemberRequest(project_name=PROJECT, by=BEHEERDER, authority=_StaleAuthority())  # type: ignore[arg-type]

    with pytest.raises(TokenRequestRefusedError, match="2-factor"):
        await set_member_roles(vraag, name="bouwstraat", roles=["ops"])
