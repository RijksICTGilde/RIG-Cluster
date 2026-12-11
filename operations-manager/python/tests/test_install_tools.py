"""Tests for scripts/install_tools.py: the one way CI installs a pinned tool.

The property that matters: a download that does not match `.tool-checksums` must never
be installed, and nothing is fetched without a recorded sum to check it against. These
tests fake the network through `fetch` and use a throwaway tool entry in `RELEASES` /
`.tool-versions`, so no real download happens.
"""

from __future__ import annotations

import hashlib
import io
import platform
import sys
import tarfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import install_tools as tool  # noqa: E402
import tool_releases as releases  # noqa: E402


def _checksums_file(tmp_path: Path, entries: list[tuple[str, str, str, str]]) -> Path:
    path = tmp_path / ".tool-checksums"
    path.write_text("\n".join(f"{t} {v} {a} {d}" for t, v, a, d in entries) + "\n" if entries else "")
    return path


def _tarball(members: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name, content in members.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(content)
            archive.addfile(info, io.BytesIO(content))
    return buffer.getvalue()


@pytest.fixture
def pinned(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A throwaway `mytool 1.0.0` entry, as a bare-binary release."""
    versions = tmp_path / ".tool-versions"
    versions.write_text("mytool 1.0.0\n")
    monkeypatch.setattr(releases, "TOOL_VERSIONS", versions)
    monkeypatch.setitem(
        releases.RELEASES,
        "MYTOOL",
        releases.Release(artefact="https://example.invalid/mytool-{version}-{arch}"),
    )
    monkeypatch.setattr(platform, "machine", lambda: "x86_64")


class TestCurrentArch:
    @pytest.mark.parametrize("machine", ["x86_64", "amd64"])
    def test_amd64_machines(self, machine: str, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(platform, "machine", lambda: machine)

        assert tool.current_arch() == "amd64"

    @pytest.mark.parametrize("machine", ["aarch64", "arm64"])
    def test_arm64_machines(self, machine: str, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(platform, "machine", lambda: machine)

        assert tool.current_arch() == "arm64"

    def test_an_unsupported_machine_is_unknown(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(platform, "machine", lambda: "riscv64")

        with pytest.raises(releases.Unknown, match="riscv64"):
            tool.current_arch()


class TestRecordedChecksums:
    def test_reads_tool_version_arch_sha(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        digest = "a" * 64
        path = _checksums_file(tmp_path, [("mytool", "1.0.0", "amd64", digest)])
        monkeypatch.setattr(tool, "TOOL_CHECKSUMS", path)

        assert tool.recorded_checksums() == {("mytool", "1.0.0", "amd64"): digest}

    def test_a_line_without_four_fields_is_unknown(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        path = tmp_path / ".tool-checksums"
        path.write_text("mytool 1.0.0 amd64\n")
        monkeypatch.setattr(tool, "TOOL_CHECKSUMS", path)

        with pytest.raises(releases.Unknown):
            tool.recorded_checksums()

    def test_a_comment_line_is_skipped(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        path = tmp_path / ".tool-checksums"
        path.write_text("# a header comment\nmytool 1.0.0 amd64 " + "a" * 64 + "\n")
        monkeypatch.setattr(tool, "TOOL_CHECKSUMS", path)

        assert tool.recorded_checksums() == {("mytool", "1.0.0", "amd64"): "a" * 64}


class TestInstall:
    def test_a_matching_download_is_installed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pinned: None
    ) -> None:
        payload = b"the binary bytes"
        digest = hashlib.sha256(payload).hexdigest()
        checksums = _checksums_file(tmp_path, [("mytool", "1.0.0", "amd64", digest)])
        monkeypatch.setattr(tool, "TOOL_CHECKSUMS", checksums)
        monkeypatch.setattr(tool, "fetch", lambda url: payload)
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        work = tmp_path / "work"
        work.mkdir()

        installed = tool.install("mytool", bin_dir, work)

        assert installed == [bin_dir / "mytool"]
        assert (bin_dir / "mytool").read_bytes() == payload
        assert (bin_dir / "mytool").stat().st_mode & 0o100

    def test_a_mismatched_download_is_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pinned: None
    ) -> None:
        checksums = _checksums_file(tmp_path, [("mytool", "1.0.0", "amd64", "f" * 64)])
        monkeypatch.setattr(tool, "TOOL_CHECKSUMS", checksums)
        monkeypatch.setattr(tool, "fetch", lambda url: b"something else entirely")
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        work = tmp_path / "work"
        work.mkdir()

        with pytest.raises(ValueError, match="sha256"):
            tool.install("mytool", bin_dir, work)

        assert list(bin_dir.iterdir()) == []

    def test_a_missing_sum_refuses_before_any_download(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pinned: None
    ) -> None:
        checksums = _checksums_file(tmp_path, [])
        monkeypatch.setattr(tool, "TOOL_CHECKSUMS", checksums)

        def _must_not_fetch(url: str) -> bytes:
            raise AssertionError("install() must not download without a recorded sum")

        monkeypatch.setattr(tool, "fetch", _must_not_fetch)
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        work = tmp_path / "work"
        work.mkdir()

        with pytest.raises(releases.Unknown):
            tool.install("mytool", bin_dir, work)

    def test_unpacks_the_named_members_from_a_tarball(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        versions = tmp_path / ".tool-versions"
        versions.write_text("mytool 1.0.0\n")
        monkeypatch.setattr(releases, "TOOL_VERSIONS", versions)
        monkeypatch.setitem(
            releases.RELEASES,
            "MYTOOL",
            releases.Release(
                artefact="https://example.invalid/mytool-{version}-{arch}.tar.gz",
                members=(("mytool/bin/mytool", "mytool"), ("mytool/bin/mytool-helper", "mytool-helper")),
            ),
        )
        monkeypatch.setattr(platform, "machine", lambda: "x86_64")
        payload = _tarball({"mytool/bin/mytool": b"main binary", "mytool/bin/mytool-helper": b"helper binary"})
        digest = hashlib.sha256(payload).hexdigest()
        checksums = _checksums_file(tmp_path, [("mytool", "1.0.0", "amd64", digest)])
        monkeypatch.setattr(tool, "TOOL_CHECKSUMS", checksums)
        monkeypatch.setattr(tool, "fetch", lambda url: payload)
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        work = tmp_path / "work"
        work.mkdir()

        installed = tool.install("mytool", bin_dir, work)

        assert sorted(p.name for p in installed) == ["mytool", "mytool-helper"]
        assert (bin_dir / "mytool").read_bytes() == b"main binary"
        assert (bin_dir / "mytool-helper").read_bytes() == b"helper binary"


class TestMain:
    def test_writes_the_bin_dir_to_github_path(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pinned: None
    ) -> None:
        payload = b"the binary bytes"
        digest = hashlib.sha256(payload).hexdigest()
        checksums = _checksums_file(tmp_path, [("mytool", "1.0.0", "amd64", digest)])
        monkeypatch.setattr(tool, "TOOL_CHECKSUMS", checksums)
        monkeypatch.setattr(tool, "fetch", lambda url: payload)
        github_path = tmp_path / "github_path"
        github_path.write_text("")
        monkeypatch.setenv("GITHUB_PATH", str(github_path))
        bin_dir = tmp_path / "bin"

        exit_code = tool.main(["mytool", "--bin", str(bin_dir)])

        assert exit_code == 0
        assert str(bin_dir) in github_path.read_text()
        assert (bin_dir / "mytool").read_bytes() == payload

    def test_without_github_path_still_installs(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pinned: None
    ) -> None:
        payload = b"the binary bytes"
        digest = hashlib.sha256(payload).hexdigest()
        checksums = _checksums_file(tmp_path, [("mytool", "1.0.0", "amd64", digest)])
        monkeypatch.setattr(tool, "TOOL_CHECKSUMS", checksums)
        monkeypatch.setattr(tool, "fetch", lambda url: payload)
        monkeypatch.delenv("GITHUB_PATH", raising=False)
        bin_dir = tmp_path / "bin"

        assert tool.main(["mytool", "--bin", str(bin_dir)]) == 0
        assert (bin_dir / "mytool").read_bytes() == payload
