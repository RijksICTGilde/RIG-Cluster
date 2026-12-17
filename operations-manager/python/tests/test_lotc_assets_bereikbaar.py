"""Elk bestand dat <c-page> in de <head> zet, is ook echt op te halen.

Een ontbrekend stijlblad of script is een STILLE storing: de pagina laadt, de HTML klopt,
en het scherm ziet er ongestileerd uit of een component doet niets. Er komt geen enkele
fout voorbij, want een 404 op een <link> of <script> stopt het laden niet.

Twee dingen kunnen dat veroorzaken, en dit bestand dekt ze allebei:

1. ``<c-page>`` noemt een bestand dat de route ``/static/lotc/{rel}`` niet kan vinden. Die
   route loopt een LIJST van filesystem-wortels af (een per geinstalleerd pakket), dus of
   een verwijzing uitkomt hangt af van welk pakket hem levert. NLDD 0.8.83 splitste zijn
   bundel op en zette ``lotc-nldd.css`` en ``lotc-nldd.js`` BUITEN ``dist/``; die komen
   dus langs een ander deel van de wortel dan de rest van het thema.
2. De opsomming in ``tests/e2e/test_sandbox_lotc.py`` raakt achterop. Die toetst dat de
   bestanden in de gebouwde IMAGE zitten, maar hij draait alleen met een sandbox. Komt er
   een bestand bij en wordt die lijst niet bijgewerkt, dan bewaakt hij het niet meer.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from lord_of_the_components.design_system import discover_design_systems
from opi.http.render import templates_lotc as templates_lotc_module
from opi.http.render.static_files import LOTC_VERSIONED_PATH
from opi.http.render.templates_lotc import DESIGN_SYSTEMS, resolve_lotc_static, templates_lotc

if TYPE_CHECKING:
    from pathlib import Path

    import pytest
from tests.e2e.test_sandbox_lotc import STATIC_ASSETS

#: Wat een gerenderde pagina in haar <head> ophaalt, met het /static/lotc/-voorvoegsel.
_VERWIJZING = re.compile(r'(?:href|src)="/static/lotc/([^"?]+)')


def _verwijzingen_van_een_pagina() -> set[str]:
    html = templates_lotc.env.from_string('<c-page title="meting"><c-paragraph>x</c-paragraph></c-page>').render()
    return set(_VERWIJZING.findall(html))


def test_de_pagina_haalt_alles_op_wat_de_design_systems_opgeven() -> None:
    """De <head> komt uit css_urls/js_urls van elk actief design system.

    Levert een nieuwe versie daar een bestand bij, dan staat het zonder verder werk in de
    <head> - en dus ook zonder dat iemand naar de rest van deze bestanden kijkt.
    """
    verwacht: set[str] = set()
    beschikbaar = discover_design_systems()
    for naam in DESIGN_SYSTEMS:
        ds = beschikbaar[naam]
        for url in (*ds.css_urls, *ds.js_urls):
            if url.startswith("/static/lotc/"):
                verwacht.add(url.removeprefix("/static/lotc/"))

    assert verwacht, "geen enkel design system geeft een css- of js-bestand op"
    assert verwacht <= _verwijzingen_van_een_pagina(), "een design system noemt een bestand dat <c-page> niet opneemt"


def test_elke_verwijzing_uit_de_head_is_op_te_halen() -> None:
    """De route /static/lotc/{rel} moet er een bestand bij vinden, anders is het een 404."""
    ontbreekt = sorted(rel for rel in _verwijzingen_van_een_pagina() if resolve_lotc_static(rel) is None)

    assert ontbreekt == [], (
        "<c-page> verwijst naar bestanden die de route niet kan vinden. Ze komen uit de "
        "css_urls/js_urls van een design system; kijk of het pakket ze wel meelevert en of "
        "zijn staticwortel in LOTC_STATIC_ROOTS staat:\n  " + "\n  ".join(ontbreekt)
    )


def test_de_sandboxlijst_noemt_de_bestanden_die_deze_versie_levert() -> None:
    """De opsomming in de sandboxtest telt alleen mee als hij actueel is.

    Hij draait alleen met E2E_BASE_URL gezet en toetst de gebouwde image, dus een
    vergeten regel valt daar nergens op. Deze test hangt hem aan wat het thema NU levert.
    """
    # Zonder de leverdirectory: die wisselt per LOTC-versie, de namen erin niet.
    uit_de_head = {LOTC_VERSIONED_PATH.sub("", pad, count=1) for pad in _verwijzingen_van_een_pagina()}
    genoemd = set(STATIC_ASSETS)

    verdwenen = sorted(genoemd - uit_de_head)
    assert verdwenen == [], (
        f"test_sandbox_lotc.STATIC_ASSETS noemt bestanden die geen enkele pagina meer ophaalt: {verdwenen}"
    )

    # EN DE ANDERE KANT OP, want dat is de kant waarop de lijst achterop raakt. Alleen op
    # verdwenen regels toetsen laat een nieuw bestand ongemerkt buiten de lijst vallen:
    # precies wat er met de vijf bestanden van 0.8.83 gebeurde, en met forms/forms.css en
    # nldd/dist/css/global.css, die er al langer buiten stonden.
    ontbreekt = sorted(uit_de_head - genoemd)
    assert ontbreekt == [], (
        "Elke pagina haalt deze bestanden op, maar test_sandbox_lotc.STATIC_ASSETS noemt ze "
        f"niet, dus niemand toetst of ze in de image zitten: {ontbreekt}"
    )

    # nldd/dist/nldd.js is de kernbundel: zonder dat bestand is elk <nldd-*> een leeg
    # element. Hij heeft de bundelherstructurering van 0.8.83 overleefd, en dat hoort
    # gepind te zijn en niet aangenomen.
    assert "nldd/dist/nldd.js" in uit_de_head
    nldd_js = next(pad for pad in _verwijzingen_van_een_pagina() if pad.endswith("nldd/dist/nldd.js"))
    assert resolve_lotc_static(nldd_js) is not None


def test_elke_verwijzing_uit_de_head_staat_in_een_leverdirectory() -> None:
    """Een vaste URL houdt na een LOTC-upgrade zijn naam, en dan draait de browser de oude
    bundel tegen nieuwe markup: een wit scherm tot de cache leeg is (2 november 2026). In
    een leverdirectory is elke nieuwe LOTC-versie een URL die nog nooit is opgevraagd, ook
    voor wat global.css via @import binnenhaalt."""
    buiten = sorted(pad for pad in _verwijzingen_van_een_pagina() if not LOTC_VERSIONED_PATH.search(pad))

    assert buiten == []


def test_a_null_byte_in_the_path_resolves_to_nothing() -> None:
    existing = next(iter(_verwijzingen_van_een_pagina()))

    assert resolve_lotc_static(existing) is not None
    assert resolve_lotc_static(f"{existing}\x00x") is None
    assert resolve_lotc_static("../../etc/passwd\x00.css") is None


def test_a_path_climbing_out_of_its_root_resolves_to_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A root of its own, with a real file just outside it at the distance the traversal
    has to bridge: on the real LOTC packages the nesting depth decides the outcome."""
    root = tmp_path / "root"
    (root / "lotc").mkdir(parents=True)
    (tmp_path / "secret.txt").write_text("not for the browser")
    monkeypatch.setattr(templates_lotc_module, "LOTC_STATIC_ROOTS", [root])

    assert resolve_lotc_static("../../secret.txt") is None


def test_a_file_symlinked_to_outside_the_root_stays_resolvable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """uv stores an installed package as a symlink into its cache, so the real file lies
    outside the root while belonging under it; ``resolve()`` rejected that as traversal."""
    cache = tmp_path / "uv-cache"
    cache.mkdir()
    real_file = cache / "style.css"
    real_file.write_text("body {}")

    root = tmp_path / "root"
    (root / "lotc").mkdir(parents=True)
    (root / "lotc" / "style.css").symlink_to(real_file)
    monkeypatch.setattr(templates_lotc_module, "LOTC_STATIC_ROOTS", [root])

    assert resolve_lotc_static("style.css") == root / "lotc" / "style.css"
