"""The CI test job installs its binaries before the test run, at the version pinned elsewhere.

Since RC-566 `.github/actions/install-tools` does that, out of `.tool-versions`. These tests
measure the same two properties as before: the order (install first, then test) and equality
with the pin elsewhere (sops with the Dockerfile, kustomize with images/cmp-kustomize-sops).
Plus the other side of that same agreement: which crypto binaries the image ships.
"""

import re
import sys
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
CI_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci.yml"
INTEGRATION_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "integration-tests.yaml"
DOCKERFILE = REPO_ROOT / "operations-manager" / "Dockerfile"
KUSTOMIZE_DOCKERFILE = REPO_ROOT / "images" / "cmp-kustomize-sops" / "Dockerfile"

sys.path.insert(0, str(REPO_ROOT / "scripts"))

from tool_releases import tool_versions  # noqa: E402

INSTALL_ACTION = "./.github/actions/install-tools"


@pytest.fixture(scope="module")
def ci_test_steps() -> list[dict]:
    return yaml.safe_load(CI_WORKFLOW.read_text())["jobs"]["test-shard"]["steps"]


def _index_of(steps: list[dict], pattern: str) -> int:
    hits = [i for i, step in enumerate(steps) if re.search(pattern, step.get("run", ""))]
    assert hits, f"geen stap in deze job die {pattern!r} draait"
    return hits[0]


def _install_index(steps: list[dict], tool: str) -> int:
    """The step that installs this tool, matched on the action and its `tools` input.

    On the input and not on the step name: how the binary gets there is the action's
    business, these tests are about the order and the version.
    """
    hits = [
        index
        for index, step in enumerate(steps)
        if step.get("uses") == INSTALL_ACTION and tool in str(step.get("with", {}).get("tools", "")).split()
    ]
    assert hits, f"geen stap in deze job die {tool!r} via {INSTALL_ACTION} installeert"
    return hits[0]


def _tasks_live_steps() -> list[dict]:
    return yaml.safe_load(INTEGRATION_WORKFLOW.read_text())["jobs"]["tasks-live"]["steps"]


def test_sops_is_installed_before_the_tests_run(ci_test_steps: list[dict]) -> None:
    pytest_run = _index_of(ci_test_steps, r"\bpytest\b")
    assert _install_index(ci_test_steps, "sops") < pytest_run, (
        "sops wordt pas na de testrun geinstalleerd, de sops-tests slaan dan over"
    )


def test_tasks_live_installs_age_and_sops_before_the_run() -> None:
    """Creating a project needs age-keygen and sops; without them every task fails on a 500."""
    steps = _tasks_live_steps()
    run = _index_of(steps, r"task test-taken")
    assert _install_index(steps, "age") < run
    assert _install_index(steps, "sops") < run


def test_sops_version_matches_the_dockerfile() -> None:
    """A half-raise would make the test run measure a different sops than the image runs."""
    dockerfile_version = re.search(r"^ARG SOPS_VERSION=(\S+)$", DOCKERFILE.read_text(), re.MULTILINE)
    assert dockerfile_version, "ARG SOPS_VERSION ontbreekt in de Dockerfile"

    assert f"v{tool_versions()['sops']}" == dockerfile_version[1], (
        f".tool-versions pint sops {tool_versions()['sops']}, de Dockerfile {dockerfile_version[1]}"
    )


def test_kustomize_version_matches_the_cmp_image() -> None:
    image_version = re.search(r"^ARG KUSTOMIZE_VERSION=(\S+)$", KUSTOMIZE_DOCKERFILE.read_text(), re.MULTILINE)
    assert image_version, "ARG KUSTOMIZE_VERSION ontbreekt in images/cmp-kustomize-sops/Dockerfile"

    assert tool_versions()["kustomize"] == image_version[1], (
        f".tool-versions pint kustomize {tool_versions()['kustomize']}, "
        f"images/cmp-kustomize-sops/Dockerfile {image_version[1]}"
    )


def test_kustomize_is_installed_before_the_tests_run(ci_test_steps: list[dict]) -> None:
    """Zonder kustomize op het PATH slaan test_keycloak_eigen_image en test_sandbox_build_push
    stil over, waaronder de acceptatie van RC-212 (de sandbox rendert de verse tag, odcn de oude).
    """
    pytest_run = _index_of(ci_test_steps, r"\bpytest\b")
    assert _install_index(ci_test_steps, "kustomize") < pytest_run, (
        "kustomize wordt pas na de testrun geinstalleerd, die toetsen slaan dan over"
    )


def _apt_pakketten(dockerfile: str) -> set[str]:
    """De pakketnamen uit elke ``apt-get install`` in de Dockerfile, een eventuele versiepin eraf."""
    doorlopend = re.sub(r"\\\n\s*", " ", dockerfile)
    namen: set[str] = set()
    for blok in re.findall(r"apt-get install\s+(.*?)(?:&&|$)", doorlopend, re.MULTILINE):
        for woord in blok.split():
            if not woord.startswith("-"):
                namen.add(woord.split("=")[0])
    return namen


def test_de_image_installeert_het_age_binary_nog() -> None:
    """Ontsleutelen loopt sinds RC-218 in het proces, maar versleutelen en SOPS draaien nog op
    het binary; zie features/age-ontsleuteling-in-proces.md. Zonder deze toets is het een
    voor de hand liggend pakket om weg te halen bij de volgende opruimronde van de image.
    """
    pakketten = _apt_pakketten(DOCKERFILE.read_text())
    assert "age" in pakketten, f"de Dockerfile installeert age niet meer, wel {sorted(pakketten)}"
