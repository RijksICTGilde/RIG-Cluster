#!/usr/bin/env python3
"""Zet de literale sha256-sommen gelijk aan de versies die ernaast staan.

Renovate hoogt wel een `ARG <TOOL>_VERSION` in een Dockerfile of een pin in
`.tool-versions` op, maar niet de som ernaast, en dan faalt de bouw op `sha256sum -c` of
weigert `scripts/install_tools.py` de download. Renovate draait dit als postUpgradeTasks,
zodat de nieuwe sommen in dezelfde PR staan. Met de hand ophogen gaat net zo, zie
images/README.md.

Het raakt alleen de sommen van een versie die in deze werkboom wijzigt. Een som opnieuw
pinnen zonder versiewijziging zou de grendel van RC-294 ontwapenen: dan valt een upstream
dat zijn artefact onder een bestaande tag vervangt niet meer op `sha256sum -c`. Met
`--alles` rekent het alles door, voor wie met de hand wil nalopen.

Waar de artefacten staan, staat in `scripts/tool_releases.py`: dezelfde tabel die
`install_tools.py` gebruikt.

Alleen de standaardbibliotheek: op de Renovate-runner draait dit als `python3`.
"""

from __future__ import annotations

import hashlib
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from tool_releases import (  # noqa: E402
    CHECKSUM_ARCHES,
    INSTALLABLE,
    RELEASES,
    REPO_ROOT,
    TOOL_CHECKSUMS,
    checksum_for,
    fetch,
    release_of,
    tool_versions,
)
from tool_releases import Unknown as Onvindbaar  # noqa: E402

ARG_VERSIE = re.compile(r"^ARG ([A-Z0-9_]+)_VERSION=(\S+)$", re.MULTILINE)
ARG_SOM = re.compile(r"^ARG ([A-Z0-9_]+)_SHA256_([A-Z0-9]+)=([0-9a-f]{64})$", re.MULTILINE)
LITERALE_SOM = re.compile(r'echo "([0-9a-f]{64}) {2}(\S+)"')
URL_IN_INSTRUCTIE = re.compile(r'https?://[^\s"\'\\|)]+')


def toegevoegde_regels(pad: Path) -> list[str]:
    """De regels die deze werkboom aan het bestand toevoegt ten opzichte van HEAD.

    Renovate schrijft de opgehoogde versies in de werkboom voordat het de postUpgradeTasks
    draait en pas daarna commit, dus hier staat wat deze branch aan versies wijzigt.
    """
    uit = subprocess.run(  # noqa: S603
        ["git", "diff", "-U0", "HEAD", "--", str(pad)],  # noqa: S607
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    return [regel[1:] for regel in uit.stdout.splitlines() if regel.startswith("+") and not regel.startswith("+++")]


def instructies(inhoud: str) -> list[str]:
    """De instructies van het Dockerfile, met voortgezette regels samengevoegd."""
    uit: list[str] = []
    lopend = ""
    for regel in inhoud.splitlines():
        lopend += regel
        if regel.rstrip().endswith("\\"):
            lopend = lopend.rstrip()[:-1]
            continue
        uit.append(lopend)
        lopend = ""
    if lopend:
        uit.append(lopend)
    return uit


def _arg_sommen(inhoud: str, toegevoegd: list[str] | None) -> list[tuple[str, str]]:
    """Wat er aan `ARG <TOOL>_SHA256_<ARCH>` moet veranderen, als (oude regel, nieuwe regel)."""
    versies = dict(ARG_VERSIE.findall(inhoud))
    wijzigingen: list[tuple[str, str]] = []
    for tool, achtervoegsel, oud in ARG_SOM.findall(inhoud):
        if tool not in RELEASES:
            raise Onvindbaar(f"geen release bekend voor ARG {tool}_SHA256_{achtervoegsel}")
        if tool not in versies:
            raise Onvindbaar(f"ARG {tool}_SHA256_{achtervoegsel} zonder ARG {tool}_VERSION")
        release = RELEASES[tool]
        if achtervoegsel not in release.arches:
            raise Onvindbaar(f"onbekende architectuur in ARG {tool}_SHA256_{achtervoegsel}")
        if toegevoegd is not None and not any(r.startswith(f"ARG {tool}_VERSION=") for r in toegevoegd):
            continue
        nieuw, bron = checksum_for(release, versies[tool], release.arches[achtervoegsel])
        regel = f"ARG {tool}_SHA256_{achtervoegsel}="
        print(f"  {tool}_SHA256_{achtervoegsel} {versies[tool]}: {nieuw} ({bron})")
        if nieuw != oud:
            wijzigingen.append((f"{regel}{oud}", f"{regel}{nieuw}"))
    return wijzigingen


def _literale_sommen(inhoud: str, toegevoegd: list[str] | None) -> list[tuple[str, str]]:
    """Wat er aan een uitgeschreven som in een RUN-instructie moet veranderen.

    Die vorm komt voor waar de versie bewust geen ARG is, en er dus ook geen ARG is om de
    som in te zetten. De instructie moet dan precies een URL noemen. Sinds RC-424 gebruikt
    geen Dockerfile in deze repo hem nog; de vorm blijft omdat de volgende die hem nodig
    heeft er niets voor hoeft te bouwen.
    """
    wijzigingen: list[tuple[str, str]] = []
    for instructie in instructies(inhoud):
        treffers = LITERALE_SOM.findall(instructie)
        if not treffers:
            continue
        urls = URL_IN_INSTRUCTIE.findall(instructie)
        if len(treffers) != 1 or len(urls) != 1:
            raise Onvindbaar(f"een uitgeschreven som hoort bij precies een URL: {instructie[:80]}")
        (oud, naam), url = treffers[0], urls[0]
        if toegevoegd is not None and not any(url in r for r in toegevoegd):
            continue
        nieuw = hashlib.sha256(fetch(url)).hexdigest()
        print(f"  {naam}: {nieuw} (berekend over {url})")
        if nieuw != oud:
            wijzigingen.append((f'echo "{oud}  {naam}"', f'echo "{nieuw}  {naam}"'))
    return wijzigingen


def werk_bij(pad: Path, toegevoegd: list[str] | None = None) -> bool:
    """Zet de sommen in dit Dockerfile gelijk aan zijn versies. Geeft terug of er iets wijzigde.

    `toegevoegd` zijn de regels die deze werkboom toevoegt: alleen een som waarvan de versie
    daarin staat wordt aangeraakt. `None` rekent alles door.
    """
    inhoud = pad.read_text()
    print(f"{pad}:")
    nieuwe_inhoud = inhoud
    for oud, nieuw in _arg_sommen(inhoud, toegevoegd) + _literale_sommen(inhoud, toegevoegd):
        nieuwe_inhoud = nieuwe_inhoud.replace(oud, nieuw)
    if nieuwe_inhoud == inhoud:
        return False
    pad.write_text(nieuwe_inhoud)
    return True


def _gelezen_sommen() -> dict[tuple[str, str, str], str]:
    """`.tool-checksums` als (tool, versie, arch) -> sha256, of leeg als het nog niet bestaat."""
    if not TOOL_CHECKSUMS.exists():
        return {}
    gelezen: dict[tuple[str, str, str], str] = {}
    for regel in TOOL_CHECKSUMS.read_text(encoding="utf-8").splitlines():
        velden = regel.split("#", 1)[0].split()
        if len(velden) == 4:
            gelezen[(velden[0], velden[1], velden[2])] = velden[3]
    return gelezen


def werk_tool_sommen_bij(alles: bool = False) -> bool:
    """Zet `.tool-checksums` gelijk aan de pins in `.tool-versions`. Geeft terug of er iets wijzigde.

    Een som van een versie die er al staat wordt NIET opnieuw opgehaald: dat zou de grendel
    van RC-294 ontwapenen, waar een upstream zijn artefact onder een bestaande tag vervangt.
    Een nieuwe versie heeft een nieuwe sleutel en wordt dus wel opgehaald.
    """
    gelezen = _gelezen_sommen()
    print(f"{TOOL_CHECKSUMS}:")
    regels = [
        "# GEGENEREERD door python3 scripts/renovate_checksums.py. De sommen van het",
        "# gereedschap dat scripts/install_tools.py in CI installeert, bij de versie uit",
        "# .tool-versions. Vorm: <tool> <versie> <arch> <sha256>.",
    ]
    pins = tool_versions()
    for tool in INSTALLABLE:
        release, versie = release_of(tool)
        for arch, achtervoegsel in CHECKSUM_ARCHES.items():
            sleutel = (tool, pins[tool], arch)
            if not alles and sleutel in gelezen:
                som = gelezen[sleutel]
            else:
                som, bron = checksum_for(release, versie, release.arches[achtervoegsel])
                print(f"  {tool} {versie} {arch}: {som} ({bron})")
            regels.append(f"{tool} {pins[tool]} {arch} {som}")
    nieuw = "\n".join(regels) + "\n"
    if TOOL_CHECKSUMS.exists() and TOOL_CHECKSUMS.read_text(encoding="utf-8") == nieuw:
        return False
    TOOL_CHECKSUMS.write_text(nieuw, encoding="utf-8")
    return True


def dockerfiles() -> list[Path]:
    uit = subprocess.run(
        ["git", "ls-files", "*Dockerfile", "**/Dockerfile"],  # noqa: S607
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    return [REPO_ROOT / pad for pad in sorted(set(uit.stdout.split()))]


def main(argumenten: list[str]) -> int:
    alles = "--alles" in argumenten
    genoemd = [Path(a).resolve() for a in argumenten if a != "--alles"]
    paden = genoemd or dockerfiles()
    gewijzigd = [pad for pad in paden if werk_bij(pad, None if alles else toegevoegde_regels(pad))]
    if not genoemd and werk_tool_sommen_bij(alles):
        gewijzigd.append(TOOL_CHECKSUMS)
    print(f"gewijzigd: {len(gewijzigd)} van {len(paden) + (0 if genoemd else 1)}")
    for pad in gewijzigd:
        print(f"  {pad}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
