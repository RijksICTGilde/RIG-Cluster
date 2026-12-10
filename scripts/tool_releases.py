"""Where the release artefact of a pinned tool lives, and where its sha256 comes from.

One table for the two scripts that need it: `renovate_checksums.py` writes the sums into the
Dockerfiles and into `.tool-checksums`, and `install_tools.py` installs a tool in CI in the
version from `.tool-versions`. A second table next to this one is a second place to forget a
renamed artefact.

Standard library only: on the Renovate runner and in the install action this runs as
`python3`.
"""

from __future__ import annotations

import hashlib
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final

REPO_ROOT: Final = Path(__file__).resolve().parents[1]

TOOL_VERSIONS: Final = REPO_ROOT / ".tool-versions"
TOOL_CHECKSUMS: Final = REPO_ROOT / ".tool-checksums"

TIMEOUT: Final = 120

GITHUB: Final = "https://github.com"


class Unknown(Exception):
    """Something names an artefact or an architecture this table does not know."""


@dataclass(frozen=True)
class Release:
    """Where the artefact of a release lives, and where the sum of it comes from.

    In the URLs `{version}` stands for the value of the pin, `{bare}` for that value without
    a leading `v`, and `{arch}` for the architecture as the filename spells it.

    `members` says what to install out of the artefact: an empty tuple is a bare binary,
    otherwise each pair is a path inside the tar.gz and the name to install it under.

    `pin_prefix` is what the artefact URL wants in front of a bare `.tool-versions` pin,
    for a project that puts the `v` in the tag as well as in the filename.
    """

    artefact: str
    arches: dict[str, str] = field(default_factory=lambda: {"AMD64": "amd64", "ARM64": "arm64"})
    checksums: str | None = None
    hash_order: str | None = None
    members: tuple[tuple[str, str], ...] = ()
    pin_prefix: str = ""


#: Keyed by the ARG prefix in a Dockerfile, which is also the tool name in `.tool-versions`
#: upper-cased. `checksums=None` means the project publishes no sum beside the release, so
#: the script computes it over the artefact and says so in its output.
RELEASES: Final[dict[str, Release]] = {
    "AGE": Release(
        artefact=f"{GITHUB}/FiloSottile/age/releases/download/v{{bare}}/age-v{{bare}}-linux-{{arch}}.tar.gz",
        members=(("age/age", "age"), ("age/age-keygen", "age-keygen")),
    ),
    "KIND": Release(
        artefact="https://kind.sigs.k8s.io/dl/v{bare}/kind-linux-{arch}",
    ),
    "KUBECTL": Release(
        artefact="https://dl.k8s.io/release/{version}/bin/linux/{arch}/kubectl",
        checksums="https://dl.k8s.io/release/{version}/bin/linux/{arch}/kubectl.sha256",
        pin_prefix="v",
    ),
    "KUSTOMIZE": Release(
        artefact=f"{GITHUB}/kubernetes-sigs/kustomize/releases/download/kustomize/v{{bare}}/kustomize_v{{bare}}_linux_{{arch}}.tar.gz",
        checksums=f"{GITHUB}/kubernetes-sigs/kustomize/releases/download/kustomize/v{{bare}}/checksums.txt",
        members=(("kustomize", "kustomize"),),
    ),
    "SOPS": Release(
        artefact=f"{GITHUB}/getsops/sops/releases/download/{{version}}/sops-{{version}}.linux.{{arch}}",
        checksums=f"{GITHUB}/getsops/sops/releases/download/{{version}}/sops-{{version}}.checksums.txt",
        pin_prefix="v",
    ),
    "TASK": Release(
        artefact=f"{GITHUB}/go-task/task/releases/download/v{{bare}}/task_linux_{{arch}}.tar.gz",
        checksums=f"{GITHUB}/go-task/task/releases/download/v{{bare}}/task_checksums.txt",
        members=(("task", "task"),),
    ),
    # yq publishes no sha256sum file but a table with 31 hash columns, with the order of
    # those columns in a file beside it.
    "YQ": Release(
        artefact=f"{GITHUB}/mikefarah/yq/releases/download/{{version}}/yq_linux_{{arch}}",
        checksums=f"{GITHUB}/mikefarah/yq/releases/download/{{version}}/checksums",
        hash_order=f"{GITHUB}/mikefarah/yq/releases/download/{{version}}/checksums_hashes_order",
    ),
    "HELM": Release(
        artefact="https://get.helm.sh/helm-{version}-linux-{arch}.tar.gz",
        checksums="https://get.helm.sh/helm-{version}-linux-{arch}.tar.gz.sha256sum",
    ),
    "HELMFILE": Release(
        artefact=f"{GITHUB}/helmfile/helmfile/releases/download/v{{bare}}/helmfile_{{bare}}_linux_{{arch}}.tar.gz",
        checksums=f"{GITHUB}/helmfile/helmfile/releases/download/v{{bare}}/helmfile_{{bare}}_checksums.txt",
    ),
    "HELM_DIFF": Release(
        artefact=f"{GITHUB}/databus23/helm-diff/releases/download/v{{bare}}/helm-diff-linux-{{arch}}.tgz",
    ),
    "KSOPS": Release(
        artefact=f"{GITHUB}/viaduct-ai/kustomize-sops/releases/download/v{{bare}}/ksops_{{bare}}_Linux_{{arch}}.tar.gz",
        arches={"AMD64": "x86_64", "ARM64": "arm64"},
        checksums=f"{GITHUB}/viaduct-ai/kustomize-sops/releases/download/v{{bare}}/checksums.txt",
    ),
    "KOPIA": Release(
        artefact=f"{GITHUB}/kopia/kopia/releases/download/v{{bare}}/kopia-{{bare}}-linux-{{arch}}.tar.gz",
        arches={"AMD64": "x64", "ARM64": "arm64", "X64": "x64"},
        checksums=f"{GITHUB}/kopia/kopia/releases/download/v{{bare}}/checksums.txt",
    ),
    "CHISEL": Release(
        artefact=f"{GITHUB}/jpillora/chisel/releases/download/v{{bare}}/chisel_{{bare}}_linux_{{arch}}.gz",
        checksums=f"{GITHUB}/jpillora/chisel/releases/download/v{{bare}}/chisel_{{bare}}_checksums.txt",
    ),
    "MC": Release(
        artefact=f"{GITHUB}/minio/mc/releases/download/{{version}}/mc.linux-{{arch}}.{{version}}",
        checksums=f"{GITHUB}/minio/mc/releases/download/{{version}}/mc.linux-{{arch}}.{{version}}.sha256sum",
    ),
    "CODE_SERVER": Release(
        artefact=f"{GITHUB}/coder/code-server/releases/download/v{{bare}}/code-server_{{bare}}_{{arch}}.deb",
    ),
    # lego puts the `v` in the name of the artefact but not in that of its checksum file.
    "LEGO": Release(
        artefact=f"{GITHUB}/go-acme/lego/releases/download/v{{bare}}/lego_v{{bare}}_linux_{{arch}}.tar.gz",
        checksums=f"{GITHUB}/go-acme/lego/releases/download/v{{bare}}/lego_{{bare}}_checksums.txt",
    ),
    # rustup publishes no amd64/arm64 but the full target triple in the path.
    "RUSTUP": Release(
        artefact="https://static.rust-lang.org/rustup/archive/{version}/{arch}/rustup-init",
        arches={"AMD64": "x86_64-unknown-linux-gnu", "ARM64": "aarch64-unknown-linux-gnu"},
        checksums="https://static.rust-lang.org/rustup/archive/{version}/{arch}/rustup-init.sha256",
    ),
}


#: The tools `scripts/install_tools.py` installs in CI, and therefore the tools whose sums
#: `.tool-checksums` carries. Adding one here and running `renovate_checksums.py --alles`
#: writes its sums.
INSTALLABLE: Final = ("age", "kind", "kubectl", "kustomize", "sops", "task")

#: The architectures `.tool-checksums` records, keyed as `install_tools.py` detects them.
CHECKSUM_ARCHES: Final = {"amd64": "AMD64", "arm64": "ARM64"}


def fetch(url: str) -> bytes:
    with urllib.request.urlopen(url, timeout=TIMEOUT) as answer:  # noqa: S310
        return answer.read()


def artefact_url(release: Release, version: str, arch: str) -> str:
    return release.artefact.format(version=version, bare=version.lstrip("v"), arch=arch)


def checksum_from_sha256sum_file(text: str, filename: str) -> str:
    """The sum out of a `<sum>  <name>` file, or out of a file holding only the sum.

    Covers a goreleaser `checksums.txt` with every artefact as well as a `.sha256sum` beside
    a single artefact. With only one line the name does not count: minio spells the artefact
    there differently from the URL.
    """
    lines = [line.split() for line in text.splitlines() if line.strip()]
    if len(lines) == 1:
        return lines[0][0]
    for fields in lines:
        if len(fields) >= 2 and fields[1].lstrip("*") == filename:
            return fields[0]
    raise Unknown(f"no line for {filename} in the checksum file")


def checksum_from_hash_table(text: str, order: str, filename: str) -> str:
    """The SHA-256 column out of yq's hash table, whose column order sits beside it."""
    columns = order.split()
    if "SHA-256" not in columns:
        raise Unknown("the column order names no SHA-256")
    column = columns.index("SHA-256") + 1
    for line in text.splitlines():
        fields = line.split()
        if fields and fields[0] == filename and len(fields) > column:
            return fields[column]
    raise Unknown(f"no line for {filename} in the hash table")


def checksum_for(release: Release, version: str, arch: str) -> tuple[str, str]:
    """The sha256 for one architecture, with where it came from."""
    keys = {"version": version, "bare": version.lstrip("v"), "arch": arch}
    artefact = artefact_url(release, version, arch)
    filename = artefact.rsplit("/", 1)[-1]
    if release.checksums is None:
        return hashlib.sha256(fetch(artefact)).hexdigest(), f"computed over {artefact}"
    checksums = release.checksums.format(**keys)
    text = fetch(checksums).decode()
    if release.hash_order is not None:
        order = fetch(release.hash_order.format(**keys)).decode()
        return checksum_from_hash_table(text, order, filename), checksums
    return checksum_from_sha256sum_file(text, filename), checksums


def release_of(tool: str) -> tuple[Release, str]:
    """The release table entry for a `.tool-versions` name, with the version its URLs want.

    Raises:
        Unknown: When the tool has no pin or no entry in the table.
    """
    pins = tool_versions()
    if tool not in pins:
        raise Unknown(f"{TOOL_VERSIONS.name} has no pin for {tool}")
    key = tool.upper().replace("-", "_")
    if key not in RELEASES:
        raise Unknown(f"no release known for {tool}")
    release = RELEASES[key]
    return release, f"{release.pin_prefix}{pins[tool]}"


def tool_versions() -> dict[str, str]:
    """The pins in `.tool-versions`, by tool name."""
    pins: dict[str, str] = {}
    for raw in TOOL_VERSIONS.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        name, _, version = line.partition(" ")
        if version.strip():
            pins[name] = version.strip()
    return pins
