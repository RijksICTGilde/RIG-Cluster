"""Snapshot the CRS rule ids per rule file, the proof under ``PROTECTED_RULE_RANGES``.

``disabled-rules`` of the web-application-firewall service refuses the ids of the rules that
carry the blocking decision or set the CRS up. Those ranges are code; this snapshot of the
CRS release that the WAF image pins is what proves them, and
``tests/test_web_application_firewall.py`` reads it.

Usage::

    task waf-crs-rule-ids                                        # fetch the release and write
    uv run python -m opi.tools.crs_rule_ids --crs-dir DIR         # write from a CRS tree
    uv run python -m opi.tools.crs_rule_ids --crs-dir DIR --check # exit 1 on drift
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

from opi.services.catalog.web_application_firewall.config_model import CRS_RULE_RANGE

#: Repo root: four directories above this file (opi/tools -> opi -> python -> operations-manager).
REPO_ROOT = Path(__file__).resolve().parents[4]
WAF_DOCKERFILE = REPO_ROOT / "images" / "web-application-firewall" / "Dockerfile"
SNAPSHOT = (
    Path(__file__).resolve().parents[1] / "services" / "catalog" / "web_application_firewall" / "crs_rule_ids.json"
)

_RULE_ID = re.compile(r"\bid:'?(\d+)")
_WAF_VERSION = re.compile(r"^ARG WAF_VERSION=(\S+)", re.MULTILINE)


def crs_version_from_dockerfile(dockerfile: Path = WAF_DOCKERFILE) -> str:
    """The CRS version of the pinned image: the part of ``WAF_VERSION`` before the first dash."""
    match = _WAF_VERSION.search(dockerfile.read_text(encoding="utf-8"))
    if match is None:
        msg = f"{dockerfile} has no 'ARG WAF_VERSION=' line"
        raise ValueError(msg)
    return match.group(1).split("-")[0]


def rule_ids_per_file(crs_dir: Path) -> dict[str, list[int]]:
    """The CRS rule ids per rule file of a CRS tree (a release tarball or ``/opt/owasp-crs``).

    An id outside the CRS range is an example of a tenant's own rule in a comment, and the
    ``.example`` copy of a file is the same file: the image renames it.
    """
    sources = sorted(crs_dir.glob("crs-setup.conf*")) + sorted(crs_dir.glob("rules/*.conf*"))
    low, high = CRS_RULE_RANGE
    ids_per_file: dict[str, set[int]] = {}
    for source in sources:
        name = source.name.removesuffix(".example")
        if not name.endswith(".conf"):
            continue
        found = {int(rule_id) for rule_id in _RULE_ID.findall(source.read_text(encoding="utf-8"))}
        ids_per_file.setdefault(name, set()).update(rule_id for rule_id in found if low <= rule_id <= high)
    if not ids_per_file:
        msg = f"{crs_dir} holds no CRS rule files (crs-setup.conf, rules/*.conf)"
        raise ValueError(msg)
    return {name: sorted(ids) for name, ids in sorted(ids_per_file.items())}


def render_snapshot(crs_dir: Path, crs_version: str) -> str:
    """Deterministic snapshot text, so the committed file changes only with the CRS."""
    snapshot = {"crs_version": crs_version, "files": rule_ids_per_file(crs_dir)}
    return json.dumps(snapshot, indent=2) + "\n"


def load_snapshot(path: Path = SNAPSHOT) -> dict[str, object]:
    return json.loads(path.read_text(encoding="utf-8"))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--crs-dir", type=Path, required=True, help="CRS tree with crs-setup.conf and rules/")
    parser.add_argument("--crs-version", default=None, help="default: the CRS version of the pinned WAF image")
    parser.add_argument("--check", action="store_true", help="exit 1 when the snapshot differs")
    args = parser.parse_args()

    crs_version = args.crs_version or crs_version_from_dockerfile()
    rendered = render_snapshot(args.crs_dir, crs_version)

    if args.check:
        current = SNAPSHOT.read_text(encoding="utf-8") if SNAPSHOT.exists() else ""
        if current != rendered:
            sys.stderr.write(
                f"{SNAPSHOT} is niet de CRS van {args.crs_dir}.\nGenereer opnieuw: task waf-crs-rule-ids\n"
            )
            return 1
        sys.stdout.write(f"CRS {crs_version}: de momentopname klopt met {args.crs_dir}\n")
        return 0

    SNAPSHOT.write_text(rendered, encoding="utf-8")
    sys.stdout.write(f"schreef {SNAPSHOT} voor CRS {crs_version}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
