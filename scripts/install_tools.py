#!/usr/bin/env python3
"""Install a pinned tool in the version from `.tool-versions`, checked against its sha256.

The one installer the GitHub workflows use, through `.github/actions/install-tools`. A curl
with a version in its URL is invisible to Renovate, and that let kind and kubectl in CI
drift two minors away from `.tool-versions`.

The sums live in `.tool-checksums`; `renovate_checksums.py` writes them for a version that
changes in the work tree. A tool without a sum for this architecture is refused, so a
missing line can never silently turn into an unverified download.

Standard library only: in the action this runs as `python3`.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import platform
import stat
import sys
import tarfile
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from tool_releases import (  # noqa: E402
    TOOL_CHECKSUMS,
    Release,
    Unknown,
    artefact_url,
    fetch,
    release_of,
    tool_versions,
)

#: uname -m as the release filenames spell it, and as `.tool-checksums` keys it.
ARCHES = {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64"}


def current_arch() -> str:
    machine = platform.machine().lower()
    if machine not in ARCHES:
        raise Unknown(f"unsupported architecture {machine}")
    return ARCHES[machine]


def recorded_checksums() -> dict[tuple[str, str, str], str]:
    """`.tool-checksums` as (tool, version, arch) -> sha256."""
    sums: dict[tuple[str, str, str], str] = {}
    for raw in TOOL_CHECKSUMS.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        fields = line.split()
        if len(fields) != 4:
            raise Unknown(f"{TOOL_CHECKSUMS.name}: expected 'tool version arch sha256', got {raw!r}")
        tool, version, arch, digest = fields
        sums[(tool, version, arch)] = digest
    return sums


def _install(source: Path, destination: Path) -> None:
    destination.write_bytes(source.read_bytes())
    destination.chmod(destination.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)


def install(tool: str, bin_dir: Path, work: Path) -> list[Path]:
    """Download, verify and unpack one tool. Returns the installed paths.

    Raises:
        Unknown: When no sum is recorded for this tool, version and architecture.
        ValueError: When the downloaded artefact does not match the recorded sum.
    """
    release, version = release_of(tool)
    arch = current_arch()
    key = (tool, tool_versions()[tool], arch)
    sums = recorded_checksums()
    if key not in sums:
        raise Unknown(
            f"{TOOL_CHECKSUMS.name} has no sum for {tool} {version} {arch}; "
            f"run `python3 scripts/renovate_checksums.py --alles` and commit the result"
        )
    url = artefact_url(release, version, _filename_arch(release, arch))
    payload = fetch(url)
    digest = hashlib.sha256(payload).hexdigest()
    if digest != sums[key]:
        raise ValueError(f"{url}: sha256 is {digest}, {TOOL_CHECKSUMS.name} says {sums[key]}")
    archive = work / url.rsplit("/", 1)[-1]
    archive.write_bytes(payload)
    print(f"{tool} {version} {arch}: {digest} verified ({url})")
    return _unpack(release, tool, archive, bin_dir, work)


def _filename_arch(release: Release, arch: str) -> str:
    """The architecture as this release's filenames spell it."""
    return release.arches["AMD64" if arch == "amd64" else "ARM64"]


def _unpack(release: Release, tool: str, archive: Path, bin_dir: Path, work: Path) -> list[Path]:
    if not release.members:
        destination = bin_dir / tool
        _install(archive, destination)
        return [destination]
    with tarfile.open(archive) as tar:
        tar.extractall(work / "unpacked", filter="data")
    installed: list[Path] = []
    for member, name in release.members:
        destination = bin_dir / name
        _install(work / "unpacked" / member, destination)
        installed.append(destination)
    return installed


def main(arguments: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tools", nargs="+", help="names as `.tool-versions` spells them")
    parser.add_argument("--bin", default=str(Path.home() / ".local" / "bin"), help="where to install")
    parsed = parser.parse_args(arguments)

    bin_dir = Path(parsed.bin)
    bin_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as temporary:
        for tool in parsed.tools:
            for path in install(tool, bin_dir, Path(temporary)):
                print(f"  installed {path}")

    # So the next step of the job finds them, without the action having to know the path.
    github_path = os.environ.get("GITHUB_PATH")
    if github_path:
        with Path(github_path).open("a", encoding="utf-8") as handle:
            handle.write(f"{bin_dir}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
