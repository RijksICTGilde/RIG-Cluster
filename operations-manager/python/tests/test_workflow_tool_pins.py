"""The GitHub workflows install their tools from `.tool-versions`, not from a curl URL.

A download URL with a version in it is invisible to Renovate: no manager reads it. That let
kind and kubectl in CI sit on 0.24.0 and 1.32.0 while `.tool-versions` had moved to 0.27.0
and 1.32.3, two minors apart, for months. The install action
(`.github/actions/install-tools`) is the one way in, and `.tool-checksums` gives every
artefact a sha256 so a moved tag cannot slip through.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
WORKFLOW_DIRS = (REPO_ROOT / ".github" / "workflows", REPO_ROOT / ".github" / "actions")
INSTALL_ACTION = REPO_ROOT / ".github" / "actions" / "install-tools" / "action.yml"

sys.path.insert(0, str(REPO_ROOT / "scripts"))

from install_tools import recorded_checksums  # noqa: E402
from tool_releases import CHECKSUM_ARCHES, INSTALLABLE, tool_versions  # noqa: E402

#: A URL carrying a literal version. `${VAR}` is fine: the pin then sits in an annotated env
#: entry, which Renovate does read.
VERSIONED_URL = re.compile(r"https?://[^\s\"'`)]*?/v?\d+\.\d+(?:\.\d+)?(?:[/-][^\s\"'`)]*)?")

#: URLs that name a version but are not a download: a schema, a docs link, an API version.
ALLOWED_HOSTS = ("docs.renovatebot.com", "json.schemastore.org", "127.0.0.1", "localhost")


def _workflow_files() -> list[Path]:
    return sorted(path for directory in WORKFLOW_DIRS for path in directory.rglob("*.y*ml"))


def _versioned_urls(path: Path) -> list[str]:
    return [
        url
        for url in VERSIONED_URL.findall(path.read_text(encoding="utf-8"))
        if not any(host in url for host in ALLOWED_HOSTS)
    ]


class TestNoVersionedDownloads:
    def test_no_workflow_downloads_a_literal_version(self) -> None:
        files = _workflow_files()
        assert files, "no workflow files found; does the guard still look in the right place?"

        found = {str(path.relative_to(REPO_ROOT)): urls for path in files if (urls := _versioned_urls(path))}

        assert found == {}

    def test_the_guard_sees_a_reinstated_curl(self, tmp_path: Path) -> None:
        """Without this test the one above says nothing once a workflow changes shape."""
        copy = tmp_path / "ci.yml"
        copy.write_text(
            "      - run: curl -fsSLo kind https://kind.sigs.k8s.io/dl/v0.24.0/kind-linux-amd64\n",
        )

        assert _versioned_urls(copy) == ["https://kind.sigs.k8s.io/dl/v0.24.0/kind-linux-amd64"]

    def test_a_url_with_a_variable_version_stays_outside_the_guard(self, tmp_path: Path) -> None:
        """That pin sits in an annotated env entry, which Renovate reads."""
        copy = tmp_path / "security.yml"
        copy.write_text(
            "      - run: curl -fsSLo gitleaks.tar.gz "
            "https://github.com/gitleaks/gitleaks/releases/download/v${GITLEAKS_VERSION}/x.tar.gz\n",
        )

        assert _versioned_urls(copy) == []


class TestInstallActionCoverage:
    """Every tool the install action can install has a pin and a sum for it."""

    @pytest.mark.parametrize("tool", INSTALLABLE)
    def test_every_installable_tool_has_a_pin(self, tool: str) -> None:
        assert tool in tool_versions()

    @pytest.mark.parametrize("tool", INSTALLABLE)
    def test_every_installable_tool_has_a_sum_for_its_pinned_version(self, tool: str) -> None:
        sums = recorded_checksums()

        missing = [arch for arch in CHECKSUM_ARCHES if (tool, tool_versions()[tool], arch) not in sums]
        assert missing == []

    def test_every_tool_the_workflows_ask_for_is_installable(self) -> None:
        """A name the action cannot install fails the job, and only when that job runs."""
        asked: set[str] = set()
        for path in _workflow_files():
            text = path.read_text(encoding="utf-8")
            for match in re.finditer(r"install-tools\s*\n\s*with:\s*\n\s*tools:\s*'([^']+)'", text):
                asked.update(match.group(1).split())

        assert asked, "no workflow uses the install action; has it been replaced?"
        assert sorted(asked - set(INSTALLABLE)) == []
