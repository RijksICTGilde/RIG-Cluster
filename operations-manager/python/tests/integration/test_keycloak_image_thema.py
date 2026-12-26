"""Het NLDD-thema van de eigen Keycloak-image, gemeten door de flows echt te doorlopen.

`task test-keycloak-image` bouwt `images/keycloak-zad/Dockerfile`, start hem met de
startargumenten van de basisdeployment en zet de adressen in de omgeving. Zonder
`KEYCLOAK_IMAGE_TEST_URL` slaat deze module zichzelf over.

Waarom de flows echt doorlopen worden en niet per pagina een URL wordt opgevraagd: een
FreeMarker-pagina van Keycloak heeft geen eigen adres. Je komt er alleen door het
voorgaande formulier te versturen, en precies dat is ook wat gemeten moet worden: een
sjabloon dat niet compileert of een veld dat niet post valt pas daar op.

`login-username.ftl` en `login-password.ftl` horen bij een flow die de twee stappen
splitst, en die bouwt geen enkele blauwdruk van OPI. Ze worden hier gemeten op een tweede
realm met zo'n flow, want een pagina die niemand bekijkt is precies de pagina die stil
terugvalt op de parent `base`.

Wat hier NIET gemeten kan worden, en waarom:
- `login-idp-link-confirm` en `login-idp-link-email`: die vragen een echte externe IdP;
- `select-authenticator`: die verschijnt pas bij meer dan een alternatief in de flow;
- `login-page-expired`: die vraagt een verlopen authenticatiesessie.
Die drie staan in features/keycloak-nldd-thema.md als met de hand te bekijken.
"""

from __future__ import annotations

import html
import re
import time
from typing import TYPE_CHECKING

import httpx
import pytest
from opi.utils.totp import TOTP_PERIOD, totp_now
from tests.integration import keycloak_image
from tests.integration.keycloak_image import TIMEOUT, browser_client, form_action, tijdelijke_realm

if TYPE_CHECKING:
    from collections.abc import Iterator

pytestmark = [pytest.mark.requires_infra, pytest.mark.keycloak_live]

THEMA = "nl-design-system"
REALM = "rc424-thema"
CLIENT = "rc424-probe"

#: Het tweede realm, met een flow die gebruikersnaam en wachtwoord op aparte pagina's zet.
GESPLITST_REALM = "rc424-gesplitst"
GESPLITSTE_FLOW = "rc424-gesplitst-browser"

WACHTWOORD = "Proef-wachtwoord-1234"

CONSENT_CLIENT = "theme-consent"
DEVICE_CLIENT = "theme-device"
DEVICE_CLIENT_NAME = "Theme device"
DEVICE_CLIENT_URIS = {
    "logoUri": "https://client.invalid/logo.svg",
    "tosUri": "https://client.invalid/terms",
    "policyUri": "https://client.invalid/privacy",
}
#: The consent page renders these three straight from the client, so it leans on Keycloak
#: refusing anything but an http or https URL. Pinned by
#: ``test_keycloak_refuses_an_address_that_is_not_http``.
FORBIDDEN_URIS = {
    "logoUri": "javascript:alert(1)",
    "tosUri": "javascript:alert(2)",
    "policyUri": 'https://client.invalid/"><script>alert(3)</script>',
}

#: Wat alleen in ONS thema staat: het wortelelement van de NLDD-schil en het pad van de
#: bundel in de image. Valt een pagina terug op de parent `base`, of geeft Keycloak zijn
#: eigen foutpagina, dan staat er geen van beide in. Het tweede dekt ook de omgekeerde fout:
#: een bundel van een CDN zou een ander pad hebben.
MARKERS = ("<nldd-shell", "/nldd/nldd.min.js")

#: De gebruikers van de proefrealm: naam -> de verplichte acties die hun pagina oproepen.
GEBRUIKERS = {
    "gewoon": [],
    "otp": ["CONFIGURE_TOTP"],
    "wachtwoord": ["UPDATE_PASSWORD"],
    "profiel": ["UPDATE_PROFILE"],
    "mail": ["VERIFY_EMAIL"],
}


#: De velden die elke proefrealm van deze module krijgt.
#: Registratie en wachtwoordherstel staan hier AAN, anders dan in de blauwdrukken van OPI:
#: de pagina's eromheen bestaan in het thema en moeten dus ook gerenderd kunnen worden.
REALM_VELDEN = {
    "loginTheme": THEMA,
    "accountTheme": THEMA,
    "internationalizationEnabled": True,
    "supportedLocales": ["nl", "en"],
    "defaultLocale": "nl",
    "registrationAllowed": True,
    "resetPasswordAllowed": True,
    "rememberMe": True,
    "loginWithEmailAllowed": False,
}


def _redirect(basis_url: str, realm: str = REALM) -> str:
    """De redirect-URI van de proefclient, op Keycloak zelf.

    Deze client volgt redirects, dus een URI naar een dode poort laat httpx op een
    ConnectError vallen zodra een inlog voltooid wordt. Keycloak antwoordt op dit pad met
    een 404, en dat is genoeg: wat gemeten wordt is de URL waar de flow uitkomt.
    """
    return f"{basis_url}/realms/{realm}/rc424-klaar"


def _is_thema(pagina: str) -> None:
    for marker in MARKERS:
        assert marker in pagina, (marker, pagina[:3000])


@pytest.fixture(scope="module")
def basis_url() -> str:
    return keycloak_image.basis_url()


@pytest.fixture(scope="module")
def admin_token(basis_url: str) -> str:
    return keycloak_image.admin_token(basis_url)


def _maak_proefclient(
    admin: str, headers: dict[str, str], redirect: str, client_id: str = CLIENT, *, consent_required: bool = False
) -> None:
    antwoord = httpx.post(
        f"{admin}/clients",
        headers=headers,
        json={
            "clientId": client_id,
            "consentRequired": consent_required,
            "publicClient": True,
            "standardFlowEnabled": True,
            "redirectUris": [f"{redirect}*"],
            "attributes": {"pkce.code.challenge.method": ""},
        },
        timeout=TIMEOUT,
    )
    assert antwoord.status_code in (201, 204), antwoord.text


def _maak_gebruiker(admin: str, headers: dict[str, str], naam: str, acties: list[str]) -> None:
    antwoord = httpx.post(
        f"{admin}/users",
        headers=headers,
        json={
            "username": naam,
            "enabled": True,
            "email": f"{naam}@toets.invalid",
            "emailVerified": naam != "mail",
            "firstName": "Proef",
            "lastName": naam,
            "requiredActions": acties,
            "credentials": [{"type": "password", "value": WACHTWOORD, "temporary": False}],
        },
        timeout=TIMEOUT,
    )
    assert antwoord.status_code == 201, (naam, antwoord.text)


@pytest.fixture(scope="module")
def realm(basis_url: str, admin_token: str) -> Iterator[str]:
    """Een proefrealm die elke pagina van de inventaris bereikbaar maakt."""
    with tijdelijke_realm(basis_url, admin_token, REALM, **REALM_VELDEN) as headers:
        admin = f"{basis_url}/admin/realms/{REALM}"
        _maak_proefclient(admin, headers, _redirect(basis_url))
        _maak_proefclient(admin, headers, _redirect(basis_url), CONSENT_CLIENT, consent_required=True)
        for naam, acties in GEBRUIKERS.items():
            _maak_gebruiker(admin, headers, naam, acties)
        yield REALM


def _create_device_client(basis_url: str, realm: str, client_id: str, uris: dict[str, str]) -> httpx.Response:
    return httpx.post(
        f"{basis_url}/admin/realms/{realm}/clients",
        headers={"Authorization": f"Bearer {keycloak_image.admin_token(basis_url)}"},
        json={
            "clientId": client_id,
            "name": DEVICE_CLIENT_NAME,
            "publicClient": True,
            "standardFlowEnabled": False,
            "attributes": {"oauth2.device.authorization.grant.enabled": "true", **uris},
        },
        timeout=TIMEOUT,
    )


@pytest.fixture(scope="module")
def device_client(basis_url: str, realm: str) -> None:
    """A client that may start the device flow, with every optional part of the consent page."""
    # Measured on the stylesheet and not on the pages: a page that falls back to `base` must fail.
    with browser_client() as http:
        stylesheet = re.search(r'href="([^"]+/css/login\.css)"', _inlogpagina(http, basis_url).text)
        assert stylesheet is not None
        if "#kc-client-logo" not in http.get(stylesheet.group(1)).text:
            pytest.skip("this image predates the device flow pages in the theme")
    created = _create_device_client(basis_url, realm, DEVICE_CLIENT, DEVICE_CLIENT_URIS)
    assert created.status_code == 201, created.text


@pytest.fixture(scope="module")
def user_code_provider(basis_url: str) -> None:
    answer = httpx.get(
        f"{basis_url}/admin/serverinfo",
        headers={"Authorization": f"Bearer {keycloak_image.admin_token(basis_url)}"},
        timeout=TIMEOUT,
    )
    assert answer.status_code == 200, answer.text
    if "zad-device-code" not in answer.json()["providers"]["login"]["providers"]:
        pytest.skip("this image predates the user code on the consent page")


def _stap_verplicht(admin: str, headers: dict[str, str], flow: str, provider: str) -> None:
    """Hangt een authenticator onder een flow en zet hem op REQUIRED.

    Een nieuwe execution komt als DISABLED binnen; de requirement gaat in een tweede
    aanroep mee, met het execution-object dat de flow teruggeeft.
    """
    gemaakt = httpx.post(
        f"{admin}/authentication/flows/{flow}/executions/execution",
        headers=headers,
        json={"provider": provider},
        timeout=TIMEOUT,
    )
    assert gemaakt.status_code in (201, 204), (provider, gemaakt.text)

    executions = httpx.get(f"{admin}/authentication/flows/{flow}/executions", headers=headers, timeout=TIMEOUT)
    assert executions.status_code == 200, executions.text
    stap = next((e for e in executions.json() if e.get("providerId") == provider), None)
    assert stap is not None, (provider, executions.text)

    bijgewerkt = httpx.put(
        f"{admin}/authentication/flows/{flow}/executions",
        headers=headers,
        json={**stap, "requirement": "REQUIRED"},
        timeout=TIMEOUT,
    )
    assert bijgewerkt.status_code in (202, 204), (provider, bijgewerkt.text)


@pytest.fixture(scope="module")
def gesplitst_realm(basis_url: str, admin_token: str) -> Iterator[str]:
    """Een realm met een browser flow die de gebruikersnaam en het wachtwoord splitst.

    Alleen zo'n flow rendert `login-username.ftl` en `login-password.ftl`. Geen blauwdruk
    van OPI bouwt hem, dus hij staat hier: de twee sjablonen bestaan in het thema en mogen
    niet stil terugvallen op de parent `base`.
    """
    with tijdelijke_realm(basis_url, admin_token, GESPLITST_REALM, **REALM_VELDEN) as headers:
        admin = f"{basis_url}/admin/realms/{GESPLITST_REALM}"
        _maak_proefclient(admin, headers, _redirect(basis_url, GESPLITST_REALM))
        _maak_gebruiker(admin, headers, "gewoon", [])

        flow = httpx.post(
            f"{admin}/authentication/flows",
            headers=headers,
            json={
                "alias": GESPLITSTE_FLOW,
                "description": "Gebruikersnaam en wachtwoord op aparte pagina's",
                "providerId": "basic-flow",
                "topLevel": True,
                "builtIn": False,
            },
            timeout=TIMEOUT,
        )
        assert flow.status_code in (201, 204), flow.text

        _stap_verplicht(admin, headers, GESPLITSTE_FLOW, "auth-username-form")
        _stap_verplicht(admin, headers, GESPLITSTE_FLOW, "auth-password-form")

        # De hele representatie terug, met alleen `browserFlow` anders: een PUT met twee
        # velden erin laat de rest staan, maar daar wil deze toets niet van afhangen.
        huidig = httpx.get(f"{basis_url}/admin/realms/{GESPLITST_REALM}", headers=headers, timeout=TIMEOUT)
        assert huidig.status_code == 200, huidig.text
        gebonden = httpx.put(
            f"{basis_url}/admin/realms/{GESPLITST_REALM}",
            headers=headers,
            json={**huidig.json(), "browserFlow": GESPLITSTE_FLOW},
            timeout=TIMEOUT,
        )
        assert gebonden.status_code == 204, gebonden.text

        yield GESPLITST_REALM


def _inlogpagina(
    http: httpx.Client,
    basis_url: str,
    taal: str = "nl",
    client_id: str = CLIENT,
    realm: str = REALM,
) -> httpx.Response:
    params = {
        "client_id": client_id,
        "response_type": "code",
        "scope": "openid",
        "redirect_uri": _redirect(basis_url, realm),
        "kc_locale": taal,
    }
    return http.get(f"{basis_url}/realms/{realm}/protocol/openid-connect/auth", params=params)


def _log_in(http: httpx.Client, basis_url: str, gebruiker: str, taal: str = "nl") -> httpx.Response:
    """Vult het inlogformulier in en verstuurt het, zoals een browser dat zou doen."""
    pagina = _inlogpagina(http, basis_url, taal=taal)
    assert pagina.status_code == 200, pagina.text[:2000]
    _is_thema(pagina.text)
    return http.post(
        form_action(pagina.text, "kc-form-login"),
        data={"username": gebruiker, "password": WACHTWOORD, "credentialId": ""},
    )


class TestElkePaginaRendertInHetThema:
    """De inventaris uit features/keycloak-nldd-thema.md, pagina voor pagina.

    Geen van deze pagina's mag terugvallen op de opmaak van de parent `base`: dat is precies
    wat het vorige thema deed voor alles buiten login, register en error.
    """

    @pytest.mark.parametrize("taal", ["nl", "en"])
    def test_de_inlogpagina(self, basis_url: str, realm: str, taal: str) -> None:
        with browser_client() as http:
            pagina = _inlogpagina(http, basis_url, taal=taal)
            assert pagina.status_code == 200, pagina.text[:2000]
            _is_thema(pagina.text)
            assert 'name="username"' in pagina.text
            assert 'name="password"' in pagina.text
            assert "login-actions/authenticate" in pagina.text

    def test_de_inlogpagina_met_een_afgekeurd_wachtwoord(self, basis_url: str, realm: str) -> None:
        """De foutweg van het thema: `invalid` op het veld en de melding in de lijst."""
        with browser_client() as http:
            pagina = _inlogpagina(http, basis_url)
            antwoord = http.post(
                form_action(pagina.text, "kc-form-login"),
                data={"username": "gewoon", "password": "fout-wachtwoord", "credentialId": ""},
            )
            assert antwoord.status_code == 200, antwoord.text[:2000]
            _is_thema(antwoord.text)
            assert "nldd-validation-item" in antwoord.text, antwoord.text[:3000]
            assert 'unmet="error-username"' in antwoord.text, antwoord.text[:3000]

    def test_de_registratiepagina(self, basis_url: str, realm: str) -> None:
        with browser_client() as http:
            pagina = _inlogpagina(http, basis_url)
            # De link naar registreren staat in de melding onderaan de inlogpagina.
            url = re.search(r'href="([^"]*registration[^"]*)"', pagina.text)
            assert url is not None, pagina.text[:3000]
            registratie = http.get(html.unescape(url.group(1)))
            assert registratie.status_code == 200, registratie.text[:2000]
            _is_thema(registratie.text)
            assert 'id="kc-register-form"' in registratie.text

    def test_de_pagina_voor_een_vergeten_wachtwoord_en_de_melding_erna(self, basis_url: str, realm: str) -> None:
        """After the reset form, Keycloak 26.8 returns to the login page with a success message, not `info.ftl`."""
        with browser_client() as http:
            pagina = _inlogpagina(http, basis_url)
            url = re.search(r'href="([^"]*reset-credentials[^"]*)"', pagina.text)
            assert url is not None, pagina.text[:3000]
            herstel = http.get(html.unescape(url.group(1)))
            assert herstel.status_code == 200, herstel.text[:2000]
            _is_thema(herstel.text)

            terug = http.post(form_action(herstel.text, "kc-reset-password-form"), data={"username": "gewoon"})
            assert terug.status_code == 200, terug.text[:2000]
            _is_thema(terug.text)
            assert 'data-page-id="login-login"' in terug.text, terug.text[:3000]
            assert '<nldd-banner variant="success">' in terug.text, terug.text[:3000]

    def test_de_pagina_die_een_authenticator_instelt(self, basis_url: str, realm: str) -> None:
        with browser_client() as http:
            pagina = _log_in(http, basis_url, "otp")
            assert pagina.status_code == 200, pagina.text[:2000]
            _is_thema(pagina.text)
            assert 'id="kc-totp-settings-form"' in pagina.text, pagina.text[:3000]
            assert 'name="totpSecret"' in pagina.text

    def test_de_pagina_die_een_wachtwoord_laat_wijzigen(self, basis_url: str, realm: str) -> None:
        with browser_client() as http:
            pagina = _log_in(http, basis_url, "wachtwoord")
            assert pagina.status_code == 200, pagina.text[:2000]
            _is_thema(pagina.text)
            assert 'id="kc-passwd-update-form"' in pagina.text, pagina.text[:3000]
            assert 'name="password-new"' in pagina.text
            assert 'name="password-confirm"' in pagina.text

    def test_de_pagina_die_het_profiel_laat_bijwerken(self, basis_url: str, realm: str) -> None:
        with browser_client() as http:
            pagina = _log_in(http, basis_url, "profiel")
            assert pagina.status_code == 200, pagina.text[:2000]
            _is_thema(pagina.text)
            assert 'id="kc-update-profile-form"' in pagina.text, pagina.text[:3000]
            assert 'name="firstName"' in pagina.text

    def test_de_pagina_die_om_een_mailbevestiging_vraagt(self, basis_url: str, realm: str) -> None:
        with browser_client() as http:
            pagina = _log_in(http, basis_url, "mail")
            assert pagina.status_code == 200, pagina.text[:2000]
            _is_thema(pagina.text)
            assert "mail@toets.invalid" in pagina.text, pagina.text[:3000]

    def test_de_foutpagina(self, basis_url: str, realm: str) -> None:
        """Een onbekende client: Keycloak rendert `error.ftl` in het thema van het realm."""
        with browser_client() as http:
            pagina = _inlogpagina(http, basis_url, client_id="bestaat-niet")
            assert pagina.status_code >= 400, pagina.status_code
            _is_thema(pagina.text)

    def test_de_pagina_die_het_uitloggen_laat_bevestigen(self, basis_url: str, realm: str) -> None:
        with browser_client() as http:
            klaar = _log_in(http, basis_url, "gewoon")
            assert "code=" in str(klaar.url), klaar.url

            bevestiging = http.get(f"{basis_url}/realms/{REALM}/protocol/openid-connect/logout")
            assert bevestiging.status_code == 200, bevestiging.text[:2000]
            _is_thema(bevestiging.text)
            assert 'id="kc-logout-confirm"' in bevestiging.text, bevestiging.text[:3000]


class TestDeGesplitsteInlogflow:
    """`login-username.ftl` en `login-password.ftl`, op het realm met de gesplitste flow.

    Geen blauwdruk van OPI splitst de twee stappen, dus dit is de enige plek waar deze twee
    sjablonen gerenderd worden. Zonder deze toets zouden ze stil kunnen terugvallen op de
    parent `base` zonder dat iemand het ziet.
    """

    def test_de_pagina_die_alleen_om_de_gebruikersnaam_vraagt(self, basis_url: str, gesplitst_realm: str) -> None:
        with browser_client() as http:
            pagina = _inlogpagina(http, basis_url, realm=gesplitst_realm)
            assert pagina.status_code == 200, pagina.text[:2000]
            _is_thema(pagina.text)
            assert 'name="username"' in pagina.text, pagina.text[:3000]
            assert 'name="password"' not in pagina.text, pagina.text[:3000]

    def test_de_pagina_die_daarna_alleen_om_het_wachtwoord_vraagt(self, basis_url: str, gesplitst_realm: str) -> None:
        with browser_client() as http:
            gebruikersnaam = _inlogpagina(http, basis_url, realm=gesplitst_realm)
            wachtwoord = http.post(
                form_action(gebruikersnaam.text, "kc-form-login"),
                data={"username": "gewoon"},
            )
            assert wachtwoord.status_code == 200, wachtwoord.text[:2000]
            _is_thema(wachtwoord.text)
            assert 'name="password"' in wachtwoord.text, wachtwoord.text[:3000]

            klaar = http.post(
                form_action(wachtwoord.text, "kc-form-login"),
                data={"password": WACHTWOORD},
            )
            assert str(klaar.url).startswith(_redirect(basis_url, gesplitst_realm)), klaar.url
            assert "code=" in str(klaar.url), klaar.url


class TestDeFormulierenPostenEcht:
    """Een NLDD-invoerveld is een form-associated custom element: zijn waarde komt pas in de
    POST als de bundel is geladen. Deze toetsen doen de POST zelf, dus wat ze meten is dat de
    VELDNAMEN kloppen die Keycloak verwacht. Dat de componenten ze in een browser ook echt
    meesturen meet de Playwright-ronde van `scripts/keycloak_thema_shots.py`."""

    def test_inloggen_met_gebruikersnaam_en_wachtwoord_komt_bij_de_redirect_uri_uit(
        self, basis_url: str, realm: str
    ) -> None:
        with browser_client() as http:
            klaar = _log_in(http, basis_url, "gewoon")
            assert str(klaar.url).startswith(_redirect(basis_url)), klaar.url
            assert "code=" in str(klaar.url), klaar.url

    def test_inloggen_met_een_otp_komt_bij_de_redirect_uri_uit(self, basis_url: str, realm: str) -> None:
        """Instellen en daarna gebruiken, allebei via het formulier.

        De gebruiker `otp` heeft CONFIGURE_TOTP, dus de eerste inlog levert het geheim en de
        tweede gebruikt het. Zo is de OTP-weg in zijn geheel gemeten en niet alleen de
        pagina die hem instelt.
        """
        with browser_client() as http:
            instellen = _log_in(http, basis_url, "otp")
            geheim = re.search(r'name="totpSecret" value="([^"]+)"', instellen.text)
            assert geheim is not None, instellen.text[:3000]

            klaar = http.post(
                form_action(instellen.text, "kc-totp-settings-form"),
                data={
                    "totp": totp_now(geheim.group(1))[0],
                    "totpSecret": geheim.group(1),
                    "userLabel": "proef-app",
                },
            )
            assert str(klaar.url).startswith(_redirect(basis_url)), klaar.text[:3000]

        with browser_client() as http:
            otp_pagina = _log_in(http, basis_url, "otp")
            assert 'id="kc-otp-login-form"' in otp_pagina.text, otp_pagina.text[:3000]
            _is_thema(otp_pagina.text)

            # Keycloak refuses a code that was already used, and setup used the current one.
            # The next period's code falls inside Keycloak's look-around window.
            klaar = http.post(
                form_action(otp_pagina.text, "kc-otp-login-form"),
                data={"otp": totp_now(geheim.group(1), at=time.time() + TOTP_PERIOD)[0]},
            )
            assert str(klaar.url).startswith(_redirect(basis_url)), klaar.text[:3000]
            assert "code=" in str(klaar.url), klaar.url


def _start_device_flow(basis_url: str) -> dict[str, str]:
    answer = httpx.post(
        f"{basis_url}/realms/{REALM}/protocol/openid-connect/auth/device",
        data={"client_id": DEVICE_CLIENT, "scope": "openid"},
        timeout=TIMEOUT,
    )
    assert answer.status_code == 200, answer.text
    return answer.json()


def _poll_token(basis_url: str, device_code: str) -> httpx.Response:
    return httpx.post(
        f"{basis_url}/realms/{REALM}/protocol/openid-connect/token",
        data={
            "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
            "client_id": DEVICE_CLIENT,
            "device_code": device_code,
        },
        timeout=TIMEOUT,
    )


def _form_of_button(page: str, button_id: str) -> tuple[str, dict[str, str]]:
    """The action and the hidden fields of the form that holds this button."""
    forms = re.findall(r"<form\b.*?</form>", page, re.DOTALL)
    form = next((f for f in forms if f'id="{button_id}"' in f), None)
    assert form is not None, page[:3000]
    action = re.search(r'\baction="([^"]+)"', form)
    assert action is not None, form
    fields = dict(re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)"', form))
    return html.unescape(action.group(1)), {name: html.unescape(value) for name, value in fields.items()}


def _submit_user_code(http: httpx.Client, page: str, user_code: str) -> httpx.Response:
    """Posts the user code, asking for HTML: on `*/*` Keycloak treats it as a device's own request."""
    return http.post(
        form_action(page, "kc-user-verify-device-user-code-form"),
        data={"device_user_code": user_code},
        headers={"Accept": "text/html"},
    )


def _submit_login(http: httpx.Client, page: str) -> httpx.Response:
    return http.post(
        form_action(page, "kc-form-login"),
        data={"username": "gewoon", "password": WACHTWOORD, "credentialId": ""},
    )


def _open_device_consent(http: httpx.Client, basis_url: str, user_code: str) -> httpx.Response:
    """Enters the user code, logs in and returns the consent page."""
    entry = http.get(f"{basis_url}/realms/{REALM}/device")
    return _submit_login(http, _submit_user_code(http, entry.text, user_code).text)


@pytest.mark.usefixtures("device_client")
class TestDeviceFlow:
    """`login-oauth2-device-verify-user-code.ftl` and `login-oauth-grant.ftl`."""

    @pytest.mark.parametrize(("language", "title"), [("nl", "Apparaatlogin"), ("en", "Device Login")])
    def test_code_entry_page_renders_in_the_theme(self, basis_url: str, language: str, title: str) -> None:
        with browser_client() as http:
            page = http.get(f"{basis_url}/realms/{REALM}/device", headers={"Accept-Language": language})
        assert page.status_code == 200, page.text[:2000]
        _is_thema(page.text)
        assert title in page.text
        assert 'name="device_user_code"' in page.text

    def test_unknown_code_shows_the_error_on_the_entry_page(self, basis_url: str) -> None:
        with browser_client() as http:
            entry = http.get(f"{basis_url}/realms/{REALM}/device")
            page = _submit_user_code(http, entry.text, "XXXX-XXXX")
        _is_thema(page.text)
        assert '<nldd-banner variant="critical">' in page.text, page.text[:3000]
        assert 'name="device_user_code"' in page.text

    def test_consent_page_shows_scopes_terms_policy_and_logo(self, basis_url: str) -> None:
        device = _start_device_flow(basis_url)
        with browser_client() as http:
            page = _open_device_consent(http, basis_url, device["user_code"])
        assert page.status_code == 200, page.text[:2000]
        _is_thema(page.text)
        assert 'data-page-id="login-login-oauth-grant"' in page.text, page.text[:3000]
        assert DEVICE_CLIENT_NAME in page.text
        assert re.search(r"<li>[^<$]+</li>", page.text), page.text
        for uri in DEVICE_CLIENT_URIS.values():
            assert f'"{uri}"' in page.text, uri

    @pytest.mark.parametrize("field", sorted(FORBIDDEN_URIS))
    def test_keycloak_refuses_an_address_that_is_not_http(self, basis_url: str, realm: str, field: str) -> None:
        """The page renders these three without a check of its own, so this is their guard."""
        answer = _create_device_client(
            basis_url, realm, f"theme-device-{field.lower()}", {field: FORBIDDEN_URIS[field]}
        )
        assert answer.status_code == 400, answer.text
        assert "invalid_input" in answer.text, answer.text

    @pytest.mark.usefixtures("user_code_provider")
    @pytest.mark.parametrize("entry", ["typed", "verification_uri_complete"])
    def test_consent_page_shows_the_user_code(self, basis_url: str, entry: str) -> None:
        device = _start_device_flow(basis_url)
        with browser_client() as http:
            if entry == "typed":
                page = _open_device_consent(http, basis_url, device["user_code"])
            else:
                page = _submit_login(http, http.get(device["verification_uri_complete"]).text)
        code = re.search(r'id="kc-device-user-code"[^>]*>([^<]+)<', page.text)
        assert code is not None, page.text[:3000]
        assert code.group(1) == device["user_code"]

    def test_consent_outside_the_device_flow_shows_no_user_code(self, basis_url: str) -> None:
        with browser_client() as http:
            login = _inlogpagina(http, basis_url, client_id=CONSENT_CLIENT)
            page = _submit_login(http, login.text)
            assert 'data-page-id="login-login-oauth-grant"' in page.text, page.text[:3000]
            assert "kc-device-user-code" not in page.text
            action, fields = _form_of_button(page.text, "kc-login")
            done = http.post(action, data=fields)
        assert "code=" in str(done.url), done.url

    def test_yes_completes_the_device_login(self, basis_url: str) -> None:
        device = _start_device_flow(basis_url)
        with browser_client() as http:
            page = _open_device_consent(http, basis_url, device["user_code"])
            action, fields = _form_of_button(page.text, "kc-login")
            assert fields.keys() == {"accept", "session_code"}
            done = http.post(action, data=fields)
        _is_thema(done.text)
        assert 'id="kc-info-message"' in done.text, done.text[:3000]
        token = _poll_token(basis_url, device["device_code"])
        assert token.status_code == 200, token.text

    def test_no_denies_the_device_login(self, basis_url: str) -> None:
        device = _start_device_flow(basis_url)
        with browser_client() as http:
            page = _open_device_consent(http, basis_url, device["user_code"])
            action, fields = _form_of_button(page.text, "kc-cancel")
            assert fields.keys() == {"cancel", "session_code"}
            http.post(action, data=fields)
        token = _poll_token(basis_url, device["device_code"])
        assert token.status_code == 400, token.text
        assert token.json()["error"] == "access_denied"


class TestDePaginaHaaltNietsBuitenDeEigenHost:
    """De inlogpagina is de plek waar een derde partij het minst mag meekijken.

    Een CDN valt niet op zolang de browser er wel bij kan; op een afgesloten cluster is het
    een pagina zonder opmaak, zonder lettertype en zonder werkende invoervelden.
    """

    def test_elke_verwijzing_in_de_inlogpagina_blijft_op_de_eigen_host(self, basis_url: str, realm: str) -> None:
        with browser_client() as http:
            pagina = _inlogpagina(http, basis_url)
            verwijzingen = re.findall(r'(?:src|href)="(https?://[^"]+)"', pagina.text)
            vreemd = [u for u in verwijzingen if not u.startswith(basis_url)]
            assert vreemd == [], vreemd

    def test_de_stijlbladen_en_de_bundel_halen_zelf_ook_niets_op(self, basis_url: str, realm: str) -> None:
        """Een @import of een url() naar een andere host zou pas in de browser blijken."""
        with browser_client() as http:
            pagina = _inlogpagina(http, basis_url)
            # Keycloak 26.8 renders resource URLs relative to the host; the client resolves them.
            bronnen = [
                str(http.base_url.join(bron)) for bron in re.findall(r'(?:src|href)="([^"]+\.(?:css|js))"', pagina.text)
            ]
            assert bronnen, pagina.text[:3000]

            gezien: set[str] = set()
            te_doen = list(bronnen)
            while te_doen:
                url = te_doen.pop()
                if url in gezien:
                    continue
                gezien.add(url)
                bestand = http.get(url)
                assert bestand.status_code == 200, (url, bestand.status_code)
                for geimporteerd in re.findall(r'@import\s+(?:url\()?["\']([^"\']+)["\']', bestand.text):
                    assert not geimporteerd.startswith(("http://", "https://")), (url, geimporteerd)
                    te_doen.append(str(httpx.URL(url).join(geimporteerd)))
                for verwezen in re.findall(r"url\(\s*['\"]?(https?://[^'\")]+)", bestand.text):
                    raise AssertionError(f"{url} verwijst naar {verwezen}")

            # De bundel en de volledige stijlketen zijn langsgekomen, niet alleen global.css.
            assert any(u.endswith("nldd.min.js") for u in gezien), sorted(gezien)
            assert any(u.endswith("variables.css") for u in gezien), sorted(gezien)
