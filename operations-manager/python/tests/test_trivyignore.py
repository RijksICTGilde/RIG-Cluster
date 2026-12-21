"""De uitzonderingslijst van de container-gate: elke uitzondering heeft een reden en verloopt.

Zonder die twee is een uitzondering een stille vrijstelling: niemand weet later nog waarom
hij er staat, en de bevinding komt nooit meer terug. Zie features/security-scanning-pipeline.md.
"""

from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
UITZONDERINGEN = REPO_ROOT / ".trivyignore.yaml"
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "security.yml"
POORT = REPO_ROOT / ".github" / "actions" / "image-gate" / "action.yml"

MAX_GELDIGHEID = timedelta(days=90)


def _is_permanent_secret(kind: str, exception: dict[str, Any]) -> bool:
    """A secret rule scoped to fixed paths may go without expiry; a vulnerability never may."""
    return kind == "secrets" and bool(exception.get("paths")) and "expired_at" not in exception


def _objections(exception: dict[str, Any], today: date, kind: str = "vulnerabilities") -> list[str]:
    """What is wrong with an exception, empty when it is fine."""
    objections = []
    if not str(exception.get("statement") or "").strip():
        objections.append("no statement, so no recorded reason")
    expires = exception.get("expired_at")
    if not _is_permanent_secret(kind, exception):
        if not isinstance(expires, date):
            objections.append(f"no expired_at as a date, found: {expires!r}")
        elif expires - today > MAX_GELDIGHEID:
            objections.append(f"expired_at {expires} is more than {MAX_GELDIGHEID.days} days ahead")
    objections += _bezwaren_purls(exception)
    return objections


def _bezwaren_purls(uitzondering: dict[str, Any]) -> list[str]:
    """Een purls-scope hoort op naamniveau: met een versie erin stopt hij na de eerste bump."""
    purls = uitzondering.get("purls")
    if purls is None:
        return []
    if not isinstance(purls, list) or not purls:
        return [f"purls is leeg of geen lijst, gevonden: {purls!r}"]
    return [f"purl {purl!r} noemt een versie, scope op naamniveau zonder @" for purl in purls if "@" in str(purl)]


def _exceptions() -> list[tuple[str, dict[str, Any]]]:
    """Every exception in the file, each with the kind it is listed under."""
    content = yaml.safe_load(UITZONDERINGEN.read_text()) or {}
    return [(kind, rule) for kind, rules in content.items() for rule in (rules or [])]


def _matrix_images() -> list[dict[str, Any]]:
    return yaml.safe_load(WORKFLOW.read_text())["jobs"]["container-scan"]["strategy"]["matrix"]["image"]


def _pin_rows() -> list[dict[str, Any]]:
    """The rows that build nothing but read a reference from git: argocd-rig and the -pin rows."""
    return [image for image in _matrix_images() if image.get("pin")]


def _resolve_pin_query(pin_file: Path, pin_query: str) -> Any:
    """A minimal resolver for the dotted paths used here, matching what `yq` would read."""
    value: Any = yaml.safe_load(pin_file.read_text())
    for key in pin_query.strip(".").split("."):
        assert isinstance(value, dict), f"{pin_query} hits a non-dict at {key!r}"
        value = value.get(key)
    return value


@pytest.mark.parametrize("image", _pin_rows(), ids=lambda image: image["name"])
def test_every_pin_query_resolves_in_its_own_file(image: dict[str, Any]) -> None:
    """A wrong pin_query or a moved key yields 'null' in the workflow, not a failure at PR time."""
    pin_query = image.get("pin_query", ".spec.version")
    pin_file = REPO_ROOT / image["pin"]
    assert pin_file.is_file(), f"{image['name']}: pin {image['pin']} does not exist"
    assert _resolve_pin_query(pin_file, pin_query), (
        f"{image['name']}: {pin_query} resolves to nothing in {image['pin']}"
    )


#: Every own image with a Dockerfile here needs a building row in the matrix.
OWN_IMAGE_DOCKERFILES = {
    "operations-manager": "operations-manager/Dockerfile",
    "rig-backup": "operations-manager/backup-image/Dockerfile",
    "cmp-kustomize-sops": "images/cmp-kustomize-sops/Dockerfile",
    "postgresql-with-dictionaries": "images/postgresql-with-dictionaries/Dockerfile",
    "keycloak-zad": "images/keycloak-zad/Dockerfile",
    "web-application-firewall": "images/web-application-firewall/Dockerfile",
    "zad-waker": "images/zad-waker/Dockerfile",
}


@pytest.mark.parametrize("name", sorted(OWN_IMAGE_DOCKERFILES))
def test_every_own_image_dockerfile_row_exists(name: str) -> None:
    """Without a building row an image is absent from the Security tab and has no gate."""
    rows = {image["name"]: image for image in _matrix_images()}
    assert name in rows, f"{name} has no row in container-scan"
    assert rows[name].get("dockerfile") == OWN_IMAGE_DOCKERFILES[name]


def test_only_the_pin_rows_that_must_not_block_are_advisory() -> None:
    """argocd-rig stays blocking: it is its only scan, there is no Dockerfile build beside it."""
    images = _matrix_images()
    advisory = {image["name"] for image in images if image.get("advisory")}
    assert advisory == {"rig-backup-pin", "web-application-firewall-pin", "zad-waker-pin"}
    argocd = next(image for image in images if image["name"] == "argocd-rig")
    assert "advisory" not in argocd


def test_only_advisory_rows_get_continue_on_error_on_the_gate() -> None:
    steps = yaml.safe_load(WORKFLOW.read_text())["jobs"]["container-scan"]["steps"]
    gate = next(step for step in steps if step.get("name") == "Fail on fixable HIGH or CRITICAL")
    assert gate["id"] == "gate", "the reporting step reads steps.gate.outcome, so this step needs id: gate"
    assert gate["continue-on-error"] == "${{ matrix.image.advisory == true }}"


def test_a_vulnerable_advisory_pin_reports_itself_in_the_summary() -> None:
    """A red advisory scan does not block, but must not vanish silently either."""
    steps = yaml.safe_load(WORKFLOW.read_text())["jobs"]["container-scan"]["steps"]
    report = next(step for step in steps if step.get("name") == "Meld een kwetsbare pin in de samenvatting")
    assert report["if"] == "${{ matrix.image.advisory == true && steps.gate.outcome == 'failure' }}"
    assert "GITHUB_STEP_SUMMARY" in report["run"]
    assert "::warning" in report["run"]


def test_de_gate_verwijst_naar_de_uitzonderingslijst() -> None:
    stappen = yaml.safe_load(WORKFLOW.read_text())["jobs"]["container-scan"]["steps"]
    verwijzingen = [stap.get("with", {}).get("trivyignores") for stap in stappen]
    assert UITZONDERINGEN.name in verwijzingen, (
        f"geen stap in container-scan die {UITZONDERINGEN.name} meegeeft, de lijst doet dan niets"
    )
    assert UITZONDERINGEN.is_file(), f"{UITZONDERINGEN} ontbreekt, terwijl de gate ernaar verwijst"


def test_de_trivy_stappen_pinnen_hun_versie() -> None:
    """Draait de gate een andere scanner dan de meting, dan onderbouwt die meting niets."""
    stappen = yaml.safe_load(WORKFLOW.read_text())["jobs"]["container-scan"]["steps"]
    trivy = [stap for stap in stappen if "trivy-action" in str(stap.get("uses", ""))]
    assert trivy, "geen trivy-action in container-scan"
    zonder = [stap["name"] for stap in trivy if not stap.get("with", {}).get("version")]
    assert not zonder, f"trivy-stappen zonder version, die draaien de default van de action: {zonder}"


def test_de_poort_voor_de_push_draait_dezelfde_scanner() -> None:
    """De poort in de publicatiepad en de scan in security.yml meten tegen dezelfde lijst.

    Lopen hun versies uiteen, dan onderbouwt de meting in de kop van .trivyignore.yaml maar
    een van de twee, en kan de een rood zijn waar de ander groen staat.
    """
    in_workflow = yaml.safe_load(WORKFLOW.read_text())["env"]["TRIVY_SCANNER_VERSION"]
    in_poort = yaml.safe_load(POORT.read_text())["inputs"]["trivy-version"]["default"]
    assert in_poort == in_workflow, f"poort draait {in_poort}, security.yml {in_workflow}"


def test_de_poort_geeft_de_uitzonderingslijst_mee() -> None:
    stappen = yaml.safe_load(POORT.read_text())["runs"]["steps"]
    trivy = [stap for stap in stappen if "trivy-action" in str(stap.get("uses", ""))]
    assert trivy, "geen trivy-action in de poort"
    zonder = [stap["name"] for stap in trivy if stap["with"].get("trivyignores") != UITZONDERINGEN.name]
    assert not zonder, f"trivy-stappen in de poort zonder {UITZONDERINGEN.name}: {zonder}"


def test_every_exception_has_a_reason_and_expires() -> None:
    today = datetime.now(tz=UTC).date()
    errors = [
        f"{rule.get('id', '<no id>')}: {objection}"
        for kind, rule in _exceptions()
        for objection in _objections(rule, today, kind)
    ]
    assert not errors, "exceptions without a reason or with too distant an expiry:\n" + "\n".join(errors)


@pytest.mark.parametrize(
    ("uitzondering", "verwacht"),
    [
        ({"id": "CVE-2026-0001", "statement": "niet bereikbaar"}, "expired_at"),
        ({"id": "CVE-2026-0001", "statement": "niet bereikbaar", "expired_at": "binnenkort"}, "expired_at"),
        ({"id": "CVE-2026-0001", "expired_at": date(2026, 11, 16)}, "statement"),
        ({"id": "CVE-2026-0001", "statement": "  ", "expired_at": date(2026, 11, 16)}, "statement"),
        (
            {"id": "CVE-2026-0001", "statement": "niet bereikbaar", "expired_at": date(2027, 6, 1)},
            "more than 90 days",
        ),
        (
            {
                "id": "CVE-2026-0001",
                "purls": ["pkg:deb/ubuntu/openssl@3.5.5-1ubuntu3.3"],
                "statement": "niet bereikbaar",
                "expired_at": date(2026, 11, 16),
            },
            "noemt een versie",
        ),
        (
            {"id": "CVE-2026-0001", "purls": [], "statement": "niet bereikbaar", "expired_at": date(2026, 11, 16)},
            "purls is leeg",
        ),
    ],
)
def test_een_onvolledige_uitzondering_valt_om(uitzondering: dict[str, Any], verwacht: str) -> None:
    bezwaren = _objections(uitzondering, date(2026, 10, 17))
    assert any(verwacht in bezwaar for bezwaar in bezwaren), f"geen bezwaar over {verwacht!r}, wel: {bezwaren}"


def test_a_path_scoped_secret_may_be_permanent() -> None:
    secret = {"id": "private-key", "paths": ["/etc/ssl/private/x.key"], "statement": "placeholder"}
    assert _objections(secret, date(2026, 10, 17), "secrets") == []


@pytest.mark.parametrize(
    ("kind", "exception"),
    [
        ("secrets", {"id": "private-key", "statement": "placeholder"}),
        ("vulnerabilities", {"id": "CVE-2026-0001", "paths": ["/x"], "statement": "not reachable"}),
    ],
    ids=["secret-without-paths", "vulnerability-with-paths"],
)
def test_only_a_path_scoped_secret_skips_the_expiry(kind: str, exception: dict[str, Any]) -> None:
    assert any("expired_at" in objection for objection in _objections(exception, date(2026, 10, 17), kind))
