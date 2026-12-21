"""Tests for opi.core.platform_images: the catalog loader behind every images.yaml entry.

The autouse `platform_images_for_tests` fixture (tests/conftest.py) replaces
`platform_images()` with a fixed test dict for every other test in the suite, so an
upgrade in a real `images.yaml` never has to touch a golden file. That fixture is
overridden here with a no-op so these tests exercise the real catalog parser instead.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, get_args

import pytest
from opi.core import platform_images as module
from opi.core.cluster_config import PostgresVersion
from opi.services.catalog.shared.postgres import postgres_image_major

if TYPE_CHECKING:
    from collections.abc import Iterator


@pytest.fixture(autouse=True)
def platform_images_for_tests() -> None:
    """Shadow the repo-wide autouse fixture of the same name for this module."""


@pytest.fixture(autouse=True)
def _clear_cache() -> Iterator[None]:
    module.platform_images.cache_clear()
    yield
    module.platform_images.cache_clear()


class TestParse:
    def test_skips_blank_lines_and_full_line_comments(self) -> None:
        text = "\n# a comment\nfoo: bar:1.0\n   \n# another\nbaz: qux:2.0\n"

        assert module._parse(text, Path("x.yaml")) == {"foo": "bar:1.0", "baz": "qux:2.0"}

    def test_strips_a_trailing_inline_comment(self) -> None:
        text = "foo: bar:1.0  # pinned for the reason\n"

        assert module._parse(text, Path("x.yaml")) == {"foo": "bar:1.0"}

    def test_a_line_without_a_colon_is_malformed(self) -> None:
        with pytest.raises(ValueError, match="expected 'name: image-reference'"):
            module._parse("not-a-mapping\n", Path("x.yaml"))

    def test_a_name_without_a_reference_is_malformed(self) -> None:
        with pytest.raises(ValueError, match="expected 'name: image-reference'"):
            module._parse("foo:\n", Path("x.yaml"))

    def test_the_error_names_the_source_file_and_line(self) -> None:
        with pytest.raises(ValueError, match=r"nope\.yaml:2"):
            module._parse("foo: bar:1.0\nnot-a-mapping\n", Path("nope.yaml"))


class TestPlatformImages:
    def test_merges_entries_from_every_catalog_package(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        (tmp_path / "one").mkdir()
        (tmp_path / "one" / "images.yaml").write_text("foo: foo:1.0\n")
        (tmp_path / "two").mkdir()
        (tmp_path / "two" / "images.yaml").write_text("bar: bar:2.0\n")
        monkeypatch.setattr(module, "CATALOG_DIR", tmp_path)

        assert module.platform_images() == {"foo": "foo:1.0", "bar": "bar:2.0"}

    def test_the_same_name_in_two_packages_is_an_error(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        (tmp_path / "one").mkdir()
        (tmp_path / "one" / "images.yaml").write_text("foo: foo:1.0\n")
        (tmp_path / "two").mkdir()
        (tmp_path / "two" / "images.yaml").write_text("foo: foo:2.0\n")
        monkeypatch.setattr(module, "CATALOG_DIR", tmp_path)

        with pytest.raises(ValueError, match="foo"):
            module.platform_images()

    def test_a_package_without_images_yaml_contributes_nothing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        (tmp_path / "no-images").mkdir()
        monkeypatch.setattr(module, "CATALOG_DIR", tmp_path)

        assert module.platform_images() == {}

    def test_the_result_is_cached_across_calls(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        (tmp_path / "one").mkdir()
        (tmp_path / "one" / "images.yaml").write_text("foo: foo:1.0\n")
        monkeypatch.setattr(module, "CATALOG_DIR", tmp_path)

        module.platform_images()
        (tmp_path / "one" / "images.yaml").write_text("foo: foo:2.0\n")

        assert module.platform_images() == {"foo": "foo:1.0"}


class TestPlatformImage:
    def test_returns_the_declared_reference(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        (tmp_path / "one").mkdir()
        (tmp_path / "one" / "images.yaml").write_text("foo: foo:1.0\n")
        monkeypatch.setattr(module, "CATALOG_DIR", tmp_path)

        assert module.platform_image("foo") == "foo:1.0"

    def test_an_unknown_name_is_a_key_error(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        (tmp_path / "one").mkdir()
        (tmp_path / "one" / "images.yaml").write_text("foo: foo:1.0\n")
        monkeypatch.setattr(module, "CATALOG_DIR", tmp_path)

        with pytest.raises(KeyError, match="bar"):
            module.platform_image("bar")


class TestPostgresImagePins:
    """The ``postgres-<major>`` entries name the image a dedicated cluster runs per version.

    Each tag must name its own major: a mismatch would start a cluster on the wrong image.
    Each supported version needs an entry, or ``platform_image`` fails on a KeyError at the
    moment a project picks it.
    """

    def test_every_postgres_entry_tag_names_its_major(self) -> None:
        entries = {name: ref for name, ref in module.platform_images().items() if name.startswith("postgres-")}
        assert entries, "no postgres-<major> entry in the catalog"

        for name, reference in entries.items():
            assert postgres_image_major(reference) == name.removeprefix("postgres-"), (name, reference)

    def test_every_supported_version_has_an_entry(self) -> None:
        images = module.platform_images()
        missing = [version for version in get_args(PostgresVersion) if f"postgres-{version}" not in images]

        assert missing == []
