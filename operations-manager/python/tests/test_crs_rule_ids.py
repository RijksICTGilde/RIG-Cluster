"""RC-582: the generator behind the CRS rule-id snapshot that backs ``PROTECTED_RULE_RANGES``.

``tests/test_web_application_firewall.py`` tests the committed snapshot against the
protected ranges; these tests exercise the generator that produces that snapshot
(``rule_ids_per_file``, ``render_snapshot``, ``crs_version_from_dockerfile``) and the CLI's
write/``--check`` paths, none of which the snapshot-only tests reach.
"""

from __future__ import annotations

import json
import sys
from typing import TYPE_CHECKING

import pytest
from opi.tools.crs_rule_ids import crs_version_from_dockerfile, main, render_snapshot, rule_ids_per_file

if TYPE_CHECKING:
    from pathlib import Path


def _write(path: Path, name: str, text: str) -> Path:
    file_path = path / name
    file_path.write_text(text, encoding="utf-8")
    return file_path


# ---------------------------------------------------------------------------
# rule_ids_per_file
# ---------------------------------------------------------------------------


def test_rule_ids_are_read_from_setup_and_rule_files(tmp_path: Path) -> None:
    _write(tmp_path, "crs-setup.conf.example", "SecAction \\\n id:900990,\\\n phase:1")
    rules_dir = tmp_path / "rules"
    rules_dir.mkdir()
    _write(rules_dir, "REQUEST-949-BLOCKING-EVALUATION.conf", 'SecRule &TX:ANOMALY_SCORE "..." "id:949110"')

    result = rule_ids_per_file(tmp_path)

    assert result == {
        "crs-setup.conf": [900990],
        "REQUEST-949-BLOCKING-EVALUATION.conf": [949110],
    }


def test_the_example_suffix_is_stripped_so_it_shares_the_image_file_name(tmp_path: Path) -> None:
    """The image renames crs-setup.conf.example to crs-setup.conf; the key has to match."""
    _write(tmp_path, "crs-setup.conf.example", "id:900000")

    assert list(rule_ids_per_file(tmp_path)) == ["crs-setup.conf"]


def test_an_id_outside_the_crs_range_is_a_tenants_own_example_and_is_dropped(tmp_path: Path) -> None:
    """crs-setup.conf.example documents a tenant's own id (e.g. 1234) in a comment; that is
    not a CRS rule id and would otherwise poison the snapshot with a number nothing protects."""
    _write(tmp_path, "crs-setup.conf.example", "# exclude your own rule, e.g. id:1234\nid:900000")

    assert rule_ids_per_file(tmp_path) == {"crs-setup.conf": [900000]}


def test_ids_from_the_same_file_are_deduplicated_and_sorted(tmp_path: Path) -> None:
    _write(tmp_path, "crs-setup.conf.example", "id:900200\nid:900100\nid:900200")

    assert rule_ids_per_file(tmp_path) == {"crs-setup.conf": [900100, 900200]}


def test_a_non_conf_file_next_to_the_rules_is_ignored(tmp_path: Path) -> None:
    rules_dir = tmp_path / "rules"
    rules_dir.mkdir()
    _write(tmp_path, "crs-setup.conf.example", "id:900000")
    _write(rules_dir, "README.md", "id:999999")

    assert rule_ids_per_file(tmp_path) == {"crs-setup.conf": [900000]}


def test_an_empty_crs_tree_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="holds no CRS rule files"):
        rule_ids_per_file(tmp_path)


# ---------------------------------------------------------------------------
# render_snapshot
# ---------------------------------------------------------------------------


def test_render_snapshot_is_deterministic_json(tmp_path: Path) -> None:
    _write(tmp_path, "crs-setup.conf.example", "id:900000")

    rendered = render_snapshot(tmp_path, "4.31.0")

    assert rendered == render_snapshot(tmp_path, "4.31.0")
    assert json.loads(rendered) == {"crs_version": "4.31.0", "files": {"crs-setup.conf": [900000]}}


# ---------------------------------------------------------------------------
# crs_version_from_dockerfile
# ---------------------------------------------------------------------------


def test_crs_version_is_the_part_before_the_first_dash(tmp_path: Path) -> None:
    dockerfile = _write(
        tmp_path, "Dockerfile", "FROM scratch\nARG WAF_VERSION=4.31.0-nginx-alpine-202611300311\nRUN true\n"
    )

    assert crs_version_from_dockerfile(dockerfile) == "4.31.0"


def test_a_dockerfile_without_the_arg_is_refused(tmp_path: Path) -> None:
    dockerfile = _write(tmp_path, "Dockerfile", "FROM scratch\n")

    with pytest.raises(ValueError, match="WAF_VERSION"):
        crs_version_from_dockerfile(dockerfile)


# ---------------------------------------------------------------------------
# main: the --check and write CLI paths
# ---------------------------------------------------------------------------


def _crs_tree(tmp_path: Path) -> Path:
    crs_dir = tmp_path / "crs"
    crs_dir.mkdir()
    _write(crs_dir, "crs-setup.conf.example", "id:900000")
    return crs_dir


def test_check_passes_when_the_snapshot_matches(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    crs_dir = _crs_tree(tmp_path)
    snapshot = tmp_path / "crs_rule_ids.json"
    snapshot.write_text(render_snapshot(crs_dir, "4.31.0"), encoding="utf-8")
    monkeypatch.setattr("opi.tools.crs_rule_ids.SNAPSHOT", snapshot)
    monkeypatch.setattr(sys, "argv", ["crs_rule_ids", "--crs-dir", str(crs_dir), "--crs-version", "4.31.0"])

    assert main() == 0
    assert snapshot.read_text(encoding="utf-8") == render_snapshot(crs_dir, "4.31.0")


def test_check_fails_when_the_snapshot_is_outdated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    crs_dir = _crs_tree(tmp_path)
    snapshot = tmp_path / "crs_rule_ids.json"
    snapshot.write_text(render_snapshot(crs_dir, "4.30.0"), encoding="utf-8")
    monkeypatch.setattr("opi.tools.crs_rule_ids.SNAPSHOT", snapshot)
    monkeypatch.setattr(sys, "argv", ["crs_rule_ids", "--crs-dir", str(crs_dir), "--crs-version", "4.31.0", "--check"])

    assert main() == 1
    assert snapshot.read_text(encoding="utf-8") == render_snapshot(crs_dir, "4.30.0"), "--check wrote to the snapshot"


def test_without_check_main_writes_the_snapshot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    crs_dir = _crs_tree(tmp_path)
    snapshot = tmp_path / "crs_rule_ids.json"
    monkeypatch.setattr("opi.tools.crs_rule_ids.SNAPSHOT", snapshot)
    monkeypatch.setattr(sys, "argv", ["crs_rule_ids", "--crs-dir", str(crs_dir), "--crs-version", "4.31.0"])

    assert main() == 0
    assert json.loads(snapshot.read_text(encoding="utf-8")) == {
        "crs_version": "4.31.0",
        "files": {"crs-setup.conf": [900000]},
    }
