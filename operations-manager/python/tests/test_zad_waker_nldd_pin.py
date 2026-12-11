"""The zad-waker and the Keycloak theme use the same NLDD design system version.

Both images embed their own copy of @nldd/design-system, because their build contexts are
separate directories and neither may reach outside its own. Two pins that drift apart give
the sign-in page and the wake page a different look, in the same browser, minutes apart.

Renovate groups npm updates (groupName "npm" in renovate.json), so both pins move in one
pull request; this guard is what makes a half-applied update fail instead of ship.
"""

import json
import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
PACKAGE = "@nldd/design-system"
MANIFESTS = {
    "zad-waker": REPO_ROOT / "images/zad-waker/web",
    "keycloak-zad": REPO_ROOT / "images/keycloak-zad/theme",
}


def _pinned_version(source: Path) -> str:
    return json.loads((source / "package.json").read_text())["dependencies"][PACKAGE]


def _locked_entry(source: Path) -> dict:
    lockfile = json.loads((source / "package-lock.json").read_text())
    return lockfile["packages"][f"node_modules/{PACKAGE}"]


@pytest.mark.parametrize("image", sorted(MANIFESTS))
def test_the_nldd_version_is_pinned_with_a_lockfile(image: str) -> None:
    """A range instead of a version lets the build land on another NLDD."""
    source = MANIFESTS[image]
    version = _pinned_version(source)
    assert re.fullmatch(r"\d+\.\d+\.\d+", version), (image, version)

    locked = _locked_entry(source)
    assert locked["version"] == version, (image, locked["version"], version)
    assert locked["integrity"].startswith("sha512-"), (image, locked)


def test_both_images_pin_the_same_nldd_version() -> None:
    versions = {image: _pinned_version(source) for image, source in MANIFESTS.items()}
    assert len(set(versions.values())) == 1, versions

    locked = {image: _locked_entry(source)["resolved"] for image, source in MANIFESTS.items()}
    assert len(set(locked.values())) == 1, locked
