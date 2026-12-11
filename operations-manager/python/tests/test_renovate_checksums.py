"""Tests voor scripts/renovate_checksums.py.

Renovate hoogt een `ARG <TOOL>_VERSION` op maar niet de `ARG <TOOL>_SHA256_<ARCH>` ernaast,
en dan faalt de bouw op `sha256sum -c`. Dit script schrijft die sommen mee. Wat hier wordt
gemeten is het lezen van de vier vormen waarin een project zijn som publiceert, en het
terugschrijven in het Dockerfile. Het net ophalen zit in een fixture: deze tests gaan niet
het internet op.

Those shapes and the artefact URLs live in scripts/tool_releases.py since RC-566, the same
table scripts/install_tools.py uses.
"""

from __future__ import annotations

import contextlib
import hashlib
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
_SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import renovate_checksums as tool  # noqa: E402
import tool_releases as releases  # noqa: E402


@contextlib.contextmanager
def _no_network(payload: bytes | None = None, *, side_effect: BaseException | None = None):
    """Replace the fetch in BOTH modules: `checksum_for` reads `fetch` out of tool_releases,
    `_literale_sommen` out of renovate_checksums."""
    kwargs = {"side_effect": side_effect} if side_effect is not None else {"return_value": payload}
    with patch.object(releases, "fetch", **kwargs), patch.object(tool, "fetch", **kwargs):
        yield


SOM_AMD64 = "a" * 64
SOM_ARM64 = "b" * 64

GORELEASER = f"""{SOM_AMD64}  kopia-0.23.1-linux-x64.tar.gz
{SOM_ARM64}  kopia-0.23.1-linux-arm64.tar.gz
"""

YQ_ORDE = "CRC32\nMD5\nSHA-1\nSHA-256\nSHA-512\n"
YQ_TABEL = f"yq_linux_amd64  1167c4b7  731c8ac2  9dc0ad19  {SOM_AMD64}  deadbeef\n"


def test_goreleaser_checksums_kiest_de_regel_van_het_artefact() -> None:
    assert releases.checksum_from_sha256sum_file(GORELEASER, "kopia-0.23.1-linux-arm64.tar.gz") == SOM_ARM64


def test_een_ster_voor_de_bestandsnaam_telt_niet_mee() -> None:
    tekst = f"{SOM_AMD64} *helmfile_1.7.1_linux_amd64.tar.gz\n{SOM_ARM64} *helmfile_1.7.1_linux_arm64.tar.gz\n"

    assert releases.checksum_from_sha256sum_file(tekst, "helmfile_1.7.1_linux_amd64.tar.gz") == SOM_AMD64


def test_een_sha256sum_naast_een_artefact_mag_een_andere_naam_noemen() -> None:
    """minio noemt het bestand in zijn .sha256sum anders dan in de download-URL."""
    tekst = f"{SOM_AMD64} mc.RELEASE.2025-08-13T08-35-41Z\n"

    assert releases.checksum_from_sha256sum_file(tekst, "mc.linux-amd64.RELEASE.2025-08-13T08-35-41Z") == SOM_AMD64


def test_een_bestand_met_alleen_de_som() -> None:
    assert releases.checksum_from_sha256sum_file(f"{SOM_AMD64}\n", "kubectl") == SOM_AMD64


def test_een_onbekend_artefact_in_het_checksumbestand_is_een_fout() -> None:
    with pytest.raises(releases.Unknown):
        releases.checksum_from_sha256sum_file(GORELEASER, "kopia-0.23.1-linux-riscv.tar.gz")


def test_de_hashtabel_van_yq_volgt_de_kolomvolgorde_ernaast() -> None:
    assert releases.checksum_from_hash_table(YQ_TABEL, YQ_ORDE, "yq_linux_amd64") == SOM_AMD64


def test_zonder_checksumbestand_rekent_het_script_over_het_artefact(capsys: pytest.CaptureFixture[str]) -> None:
    artefact = b"een .deb dat code-server niet van een som voorziet"
    release = releases.Release(artefact="https://example/code-server_{bare}_{arch}.deb")

    with patch.object(releases, "fetch", return_value=artefact):
        som, bron = releases.checksum_for(release, "4.141.0", "amd64")

    assert som == hashlib.sha256(artefact).hexdigest()
    assert bron.startswith("computed over ")


def _dockerfile(tmp_path: Path, versie: str, som: str) -> Path:
    pad = tmp_path / "Dockerfile"
    pad.write_text(
        "FROM alpine:3.24\n"
        "# renovate: datasource=github-releases depName=kopia/kopia extractVersion=^v(?<version>.+)$\n"
        f"ARG KOPIA_VERSION={versie}\n"
        f"ARG KOPIA_SHA256_X64={som}\n"
        'RUN wget -q "https://github.com/kopia/kopia/releases/download/v${KOPIA_VERSION}/'
        'kopia-${KOPIA_VERSION}-linux-x64.tar.gz" -O /tmp/kopia.tar.gz \\\n'
        '    && echo "${KOPIA_SHA256_X64}  /tmp/kopia.tar.gz" | sha256sum -c -\n'
    )
    return pad


def test_een_nieuwe_versie_krijgt_de_som_van_die_versie(tmp_path: Path) -> None:
    pad = _dockerfile(tmp_path, "0.23.1", "c" * 64)

    with _no_network(GORELEASER.encode()):
        gewijzigd = tool.werk_bij(pad)

    assert gewijzigd
    assert f"ARG KOPIA_SHA256_X64={SOM_AMD64}" in pad.read_text()
    assert "ARG KOPIA_VERSION=0.23.1" in pad.read_text()


def test_een_som_die_al_klopt_laat_het_bestand_met_rust(tmp_path: Path) -> None:
    pad = _dockerfile(tmp_path, "0.23.1", SOM_AMD64)
    voor = pad.read_text()

    with _no_network(GORELEASER.encode()):
        gewijzigd = tool.werk_bij(pad)

    assert not gewijzigd
    assert pad.read_text() == voor


def _dockerfile_met_uitgeschreven_som(tmp_path: Path) -> tuple[Path, str]:
    url = "https://github.com/een-project/een-gereedschap/releases/download/v1.4.3/thema.jar"
    pad = tmp_path / "Dockerfile"
    pad.write_text(
        "FROM maven:3.10-eclipse-temurin-21\n"
        "RUN curl -fsSL -o thema.jar \\\n"
        f'      "{url}" \\\n'
        f' && echo "{"d" * 64}  thema.jar" \\\n'
        "    | sha256sum -c -\n"
    )
    return pad, url


def test_een_uitgeschreven_som_zonder_arg_wordt_ook_bijgewerkt(tmp_path: Path) -> None:
    """De vorm waarin de versie in de URL staat en niet als ARG; zie _literale_sommen."""
    jar = b"de jar van het thema"
    pad, _ = _dockerfile_met_uitgeschreven_som(tmp_path)

    with _no_network(jar):
        assert tool.werk_bij(pad)

    assert f'echo "{hashlib.sha256(jar).hexdigest()}  thema.jar"' in pad.read_text()


def test_een_som_zonder_bekende_release_is_een_fout(tmp_path: Path) -> None:
    pad = tmp_path / "Dockerfile"
    pad.write_text("ARG ONBEKEND_VERSION=1.0.0\nARG ONBEKEND_SHA256_AMD64=" + "e" * 64 + "\n")

    with pytest.raises(releases.Unknown, match="ONBEKEND"):
        tool.werk_bij(pad)


def test_elke_som_in_de_repo_heeft_een_release_in_de_tabel() -> None:
    """Een nieuw gereedschap zonder tabelregel zou pas bij de eerste Renovate-PR omvallen."""
    ontbreekt: list[str] = []
    for pad in tool.dockerfiles():
        for gereedschap, achtervoegsel, _ in tool.ARG_SOM.findall(pad.read_text()):
            release = releases.RELEASES.get(gereedschap)
            if release is None or achtervoegsel not in release.arches:
                ontbreekt.append(f"{pad.name}: {gereedschap}_SHA256_{achtervoegsel}")

    assert ontbreekt == []


def test_een_som_van_een_ongewijzigde_versie_blijft_staan(tmp_path: Path) -> None:
    """De grendel van RC-294: zonder versiewijziging mag een som niet opnieuw gepind worden."""
    pad = _dockerfile(tmp_path, "0.23.1", "c" * 64)
    voor = pad.read_text()

    with _no_network(side_effect=AssertionError("mag niets ophalen")):
        gewijzigd = tool.werk_bij(pad, toegevoegd=[])

    assert not gewijzigd
    assert pad.read_text() == voor


def test_een_gewijzigde_versie_krijgt_wel_een_nieuwe_som(tmp_path: Path) -> None:
    pad = _dockerfile(tmp_path, "0.23.1", "c" * 64)

    with _no_network(GORELEASER.encode()):
        gewijzigd = tool.werk_bij(pad, toegevoegd=["ARG KOPIA_VERSION=0.23.1"])

    assert gewijzigd
    assert f"ARG KOPIA_SHA256_X64={SOM_AMD64}" in pad.read_text()


def test_een_uitgeschreven_som_blijft_staan_zolang_de_url_niet_wijzigt(tmp_path: Path) -> None:
    pad, _ = _dockerfile_met_uitgeschreven_som(tmp_path)
    voor = pad.read_text()

    with _no_network(side_effect=AssertionError("mag niets ophalen")):
        assert not tool.werk_bij(pad, toegevoegd=["ARG IETS_ANDERS=1.0.0"])

    assert pad.read_text() == voor


def test_een_uitgeschreven_som_volgt_een_gewijzigde_url(tmp_path: Path) -> None:
    pad, url = _dockerfile_met_uitgeschreven_som(tmp_path)
    jar = b"de jar van het thema"

    with _no_network(jar):
        assert tool.werk_bij(pad, toegevoegd=[f'      "{url}" '])

    assert f'echo "{hashlib.sha256(jar).hexdigest()}  thema.jar"' in pad.read_text()


def test_toegevoegde_regels_leest_de_werkboom(tmp_path: Path) -> None:
    """Renovate schrijft de ophoging in de werkboom en commit pas na de postUpgradeTasks."""
    pad = _dockerfile(tmp_path, "0.23.0", "c" * 64)
    for argumenten in (
        ["init", "-q"],
        ["add", "Dockerfile"],
        ["-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "basis"],
    ):
        subprocess.run(["git", *argumenten], cwd=tmp_path, check=True, capture_output=True)
    pad.write_text(pad.read_text().replace("KOPIA_VERSION=0.23.0", "KOPIA_VERSION=0.23.1"))

    with patch.object(tool, "REPO_ROOT", tmp_path):
        toegevoegd = tool.toegevoegde_regels(pad)

    assert toegevoegd == ["ARG KOPIA_VERSION=0.23.1"]


def _pin_a_throwaway_tool(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: str) -> None:
    """A throwaway `mytool <version>` entry in RELEASES/.tool-versions, as a bare binary."""
    pins = tmp_path / ".tool-versions"
    pins.write_text(f"mytool {version}\n")
    monkeypatch.setattr(releases, "TOOL_VERSIONS", pins)
    monkeypatch.setitem(
        releases.RELEASES,
        "MYTOOL",
        releases.Release(artefact="https://example.invalid/mytool-{version}-{arch}"),
    )
    monkeypatch.setattr(tool, "INSTALLABLE", ("mytool",))


def test_recorded_tool_checksums_reads_tool_version_arch_sha(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / ".tool-checksums"
    path.write_text(f"mytool 1.0.0 amd64 {SOM_AMD64}\nmytool 1.0.0 arm64 {SOM_ARM64}\n")
    monkeypatch.setattr(tool, "TOOL_CHECKSUMS", path)

    assert tool._gelezen_sommen() == {
        ("mytool", "1.0.0", "amd64"): SOM_AMD64,
        ("mytool", "1.0.0", "arm64"): SOM_ARM64,
    }


def test_recorded_tool_checksums_is_empty_without_a_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tool, "TOOL_CHECKSUMS", tmp_path / "missing")

    assert tool._gelezen_sommen() == {}


def test_update_tool_checksums_writes_the_file_the_first_time(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _pin_a_throwaway_tool(tmp_path, monkeypatch, "1.0.0")
    checksums = tmp_path / ".tool-checksums"
    monkeypatch.setattr(tool, "TOOL_CHECKSUMS", checksums)
    payload = b"the artefact bytes"
    expected = hashlib.sha256(payload).hexdigest()

    with _no_network(payload):
        changed = tool.werk_tool_sommen_bij()

    assert changed
    text = checksums.read_text()
    assert f"mytool 1.0.0 amd64 {expected}" in text
    assert f"mytool 1.0.0 arm64 {expected}" in text


def test_update_tool_checksums_does_not_refetch_an_already_recorded_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The RC-294 guard, now on `.tool-checksums`: an already recorded version stays put."""
    _pin_a_throwaway_tool(tmp_path, monkeypatch, "1.0.0")
    checksums = tmp_path / ".tool-checksums"
    monkeypatch.setattr(tool, "TOOL_CHECKSUMS", checksums)
    with _no_network(b"the first content"):
        tool.werk_tool_sommen_bij()
    before = checksums.read_text()

    with _no_network(side_effect=AssertionError("mag niets ophalen")):
        changed = tool.werk_tool_sommen_bij()

    assert not changed
    assert checksums.read_text() == before


def test_update_tool_checksums_does_fetch_a_new_version(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _pin_a_throwaway_tool(tmp_path, monkeypatch, "1.0.0")
    checksums = tmp_path / ".tool-checksums"
    monkeypatch.setattr(tool, "TOOL_CHECKSUMS", checksums)
    with _no_network(b"the first content"):
        tool.werk_tool_sommen_bij()

    pins = tmp_path / ".tool-versions"
    pins.write_text("mytool 2.0.0\n")
    new_content = b"the second content"
    expected = hashlib.sha256(new_content).hexdigest()

    with _no_network(new_content):
        changed = tool.werk_tool_sommen_bij()

    assert changed
    text = checksums.read_text()
    assert f"mytool 2.0.0 amd64 {expected}" in text
    assert "mytool 1.0.0" not in text


def test_update_tool_checksums_with_everything_refetches_a_known_key_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _pin_a_throwaway_tool(tmp_path, monkeypatch, "1.0.0")
    checksums = tmp_path / ".tool-checksums"
    monkeypatch.setattr(tool, "TOOL_CHECKSUMS", checksums)
    with _no_network(b"the first content"):
        tool.werk_tool_sommen_bij()

    fetched: list[str] = []

    def _fetch_and_record(url: str) -> bytes:
        fetched.append(url)
        return b"the first content"

    with (
        patch.object(releases, "fetch", side_effect=_fetch_and_record),
        patch.object(tool, "fetch", side_effect=_fetch_and_record),
    ):
        tool.werk_tool_sommen_bij(alles=True)

    assert fetched, "--alles must refetch an already known key too"
