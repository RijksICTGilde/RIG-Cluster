#!/usr/bin/env python3
"""Write the vendored frontend libraries from the versions in the static package-lock.

The files in `operations-manager/python/static/` come from npm and live here in our own
hands, so `script-src` and `style-src` need no external host. Their versions used to sit
only in a markdown table, where no manager reads them. They now sit in
`static/js/package.json`, and this fetches each file out of the npm tarball of the version
the lockfile resolved, checked against the lockfile's own `integrity`.

Renovate runs this as a postUpgradeTask, so an npm bump and the new bytes land in the same
PR. By hand it is the same command. `.vendored-checksums` records what was written;
`tests/test_vendored_static.py` refuses a file that drifted from it.

A file whose locked version is already the recorded one is left alone and not downloaded,
so a branch that touches none of these packages costs nothing. `--alles` fetches
everything, for checking by hand.

Standard library only: on the Renovate runner this runs as `python3`.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import sys
import tarfile
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Final

REPO_ROOT: Final = Path(__file__).resolve().parents[1]
STATIC: Final = REPO_ROOT / "operations-manager" / "python" / "static"
PACKAGE_JSON: Final = STATIC / "js" / "package.json"
LOCKFILE: Final = STATIC / "js" / "package-lock.json"
RECORD: Final = REPO_ROOT / ".vendored-checksums"

TIMEOUT: Final = 300


@dataclass(frozen=True)
class Vendored:
    """One file taken out of a package, and where it lands under `static/`."""

    package: str
    member: str
    destination: str


#: Every vendored file, in the order `.vendored-checksums` records them. A file that is served
#: to a browser and not built here belongs in this table; a build of our own (zad-map,
#: codemirror-bundle) does not, because no npm tarball carries it.
VENDORED: Final = (
    Vendored("chart.js", "dist/chart.umd.min.js", "js/chart.min.js"),
    Vendored("chartjs-plugin-annotation", "dist/chartjs-plugin-annotation.min.js", "js/chartjs-plugin-annotation.min.js"),
    Vendored("htmx.org", "dist/htmx.min.js", "js/htmx.min.js"),
    Vendored("idiomorph", "dist/idiomorph-ext.min.js", "js/idiomorph-ext.min.js"),
    Vendored("mermaid", "dist/mermaid.min.js", "js/mermaid.min.js"),
    Vendored("redoc", "bundles/redoc.standalone.js", "redoc/redoc.standalone.js"),
    Vendored("redoc", "bundles/redoc.standalone.js.LICENSE.txt", "redoc/redoc.standalone.js.LICENSE.txt"),
    Vendored("swagger-ui-dist", "swagger-ui-bundle.js", "swagger-ui/swagger-ui-bundle.js"),
    Vendored("swagger-ui-dist", "swagger-ui-bundle.js.LICENSE.txt", "swagger-ui/swagger-ui-bundle.js.LICENSE.txt"),
    Vendored("swagger-ui-dist", "swagger-ui.css", "swagger-ui/swagger-ui.css"),
)


class Unknown(Exception):
    """The lockfile or the tarball does not hold what this table asks for."""


def _locked() -> dict[str, tuple[str, str, str]]:
    """Per package name: its version, its tarball URL and its integrity string."""
    packages = json.loads(LOCKFILE.read_text(encoding="utf-8"))["packages"]
    locked: dict[str, tuple[str, str, str]] = {}
    for path, entry in packages.items():
        name = path.rpartition("node_modules/")[2]
        if name and "version" in entry and "resolved" in entry:
            locked[name] = (entry["version"], entry["resolved"], entry.get("integrity", ""))
    return locked


def _fetch_tarball(package: str, url: str, integrity: str) -> bytes:
    """The tarball, checked against the lockfile's integrity string.

    Raises:
        Unknown: When the lockfile records no usable integrity.
        ValueError: When the download does not match it.
    """
    algorithm, _, expected = integrity.partition("-")
    if algorithm not in ("sha512", "sha256") or not expected:
        raise Unknown(f"{package}: the lockfile records no sha256/sha512 integrity")
    with urllib.request.urlopen(url, timeout=TIMEOUT) as answer:  # noqa: S310
        payload = answer.read()
    digest = base64.b64encode(hashlib.new(algorithm, payload).digest()).decode()
    if digest != expected:
        raise ValueError(f"{package}: {url} is {algorithm}-{digest}, the lockfile says {integrity}")
    return payload


def _recorded() -> dict[str, tuple[str, str]]:
    """Per destination: the version and the sha256 the record holds."""
    if not RECORD.exists():
        return {}
    recorded: dict[str, tuple[str, str]] = {}
    for raw in RECORD.read_text(encoding="utf-8").splitlines():
        fields = raw.split("#", 1)[0].split()
        if len(fields) == 4:
            recorded[fields[2]] = (fields[1], fields[3])
    return recorded


def write_all(everything: bool = False) -> list[str]:
    """Write every vendored file and the record beside it. Returns the lines of the record."""
    locked = _locked()
    recorded = _recorded()
    tarballs: dict[str, bytes] = {}
    lines = [
        "# GEGENEREERD door python3 scripts/vendor_static.py. Wat er uit welk pakket in",
        "# static/ staat, bij de versie uit static/js/package-lock.json.",
        "# Vorm: <pakket> <versie> <pad onder static/> <sha256>.",
    ]
    for item in VENDORED:
        if item.package not in locked:
            raise Unknown(f"{item.package} is not in {LOCKFILE.name}; is it in package.json?")
        version, url, integrity = locked[item.package]
        target = STATIC / item.destination
        known = recorded.get(item.destination)
        if not everything and known is not None and known[0] == version and target.is_file():
            if hashlib.sha256(target.read_bytes()).hexdigest() == known[1]:
                lines.append(f"{item.package} {version} {item.destination} {known[1]}")
                continue
        if item.package not in tarballs:
            tarballs[item.package] = _fetch_tarball(item.package, url, integrity)
        with tarfile.open(fileobj=io.BytesIO(tarballs[item.package])) as tar:
            member = tar.extractfile(f"package/{item.member}")
            if member is None:
                raise Unknown(f"{item.package} {version} carries no {item.member}")
            payload = member.read()
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(payload)
        digest = hashlib.sha256(payload).hexdigest()
        print(f"  {item.destination}: {item.package} {version} ({digest})")
        lines.append(f"{item.package} {version} {item.destination} {digest}")
    return lines


def main(arguments: list[str]) -> int:
    print(f"{PACKAGE_JSON}:")
    lines = write_all("--alles" in arguments)
    RECORD.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"geschreven: {len(VENDORED)} bestanden en {RECORD}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
