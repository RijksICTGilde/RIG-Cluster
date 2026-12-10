"""The vendored frontend libraries match the versions in `static/js/package.json`.

Their versions used to live only in `static/HERKOMST.md`, where no manager reads them, so
chart.js, mermaid, htmx and the rest were never offered an update. They now sit in
`package.json` with the lockfile, and `scripts/vendor_static.py` writes the files out of
the npm tarball and records what it wrote in `.vendored-checksums`. This refuses a file
that drifted from that record, and a record that drifted from the lockfile.
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
STATIC = REPO_ROOT / "operations-manager" / "python" / "static"
LOCKFILE = STATIC / "js" / "package-lock.json"
PACKAGE_JSON = STATIC / "js" / "package.json"
RECORD = REPO_ROOT / ".vendored-checksums"

sys.path.insert(0, str(REPO_ROOT / "scripts"))

from vendor_static import VENDORED  # noqa: E402


def _record() -> list[tuple[str, str, str, str]]:
    rows: list[tuple[str, str, str, str]] = []
    for raw in RECORD.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        package, version, destination, digest = line.split()
        rows.append((package, version, destination, digest))
    return rows


def _locked_versions() -> dict[str, str]:
    packages = json.loads(LOCKFILE.read_text(encoding="utf-8"))["packages"]
    return {
        path.rpartition("node_modules/")[2]: entry["version"]
        for path, entry in packages.items()
        if path.rpartition("node_modules/")[2] and "version" in entry
    }


ROWS = _record()


def test_the_record_covers_every_vendored_file() -> None:
    assert [(row[0], row[2]) for row in ROWS] == [(item.package, item.destination) for item in VENDORED]


@pytest.mark.parametrize(("package", "version", "destination", "digest"), ROWS, ids=[row[2] for row in ROWS])
def test_the_file_on_disk_is_the_one_that_was_recorded(
    package: str, version: str, destination: str, digest: str
) -> None:
    """A hand edit or a forgotten re-vendor after a bump lands here."""
    assert hashlib.sha256((STATIC / destination).read_bytes()).hexdigest() == digest, (
        f"{destination} differs from {RECORD.name}; run `python3 scripts/vendor_static.py`"
    )


@pytest.mark.parametrize(("package", "version"), [(row[0], row[1]) for row in ROWS], ids=[row[2] for row in ROWS])
def test_the_recorded_version_is_the_locked_version(package: str, version: str) -> None:
    """Otherwise an npm bump lands without the bytes that belong to it."""
    assert _locked_versions()[package] == version, (
        f"{package} is locked at {_locked_versions()[package]} and vendored at {version}; "
        "run `python3 scripts/vendor_static.py`"
    )


def test_every_vendored_package_is_an_exact_pin() -> None:
    """A range would let the lockfile move without the vendored bytes moving."""
    declared = json.loads(PACKAGE_JSON.read_text(encoding="utf-8"))["dependencies"]
    packages = {item.package for item in VENDORED}

    loose = {name: declared[name] for name in packages if not declared[name][0].isdigit()}
    assert loose == {}

    missing = sorted(packages - set(declared))
    assert missing == []
