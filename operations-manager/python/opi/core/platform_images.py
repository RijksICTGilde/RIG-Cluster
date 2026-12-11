"""Container images the platform runs, declared per service in its own ``images.yaml``."""

from __future__ import annotations

import functools
from pathlib import Path
from typing import Final

#: The catalog, found from this file so it does not depend on the cwd.
CATALOG_DIR: Final = Path(__file__).resolve().parents[1] / "services" / "catalog"

IMAGES_FILENAME: Final = "images.yaml"


def _parse(text: str, source: Path) -> dict[str, str]:
    """A flat ``name: reference`` map, with blank lines and ``#`` comments skipped."""
    entries: dict[str, str] = {}
    for number, raw in enumerate(text.splitlines(), start=1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        name, separator, reference = line.partition(":")
        if not separator or not reference.strip():
            raise ValueError(f"{source}:{number}: expected 'name: image-reference', got {raw!r}")
        entries[name.strip()] = reference.strip()
    return entries


@functools.cache
def platform_images() -> dict[str, str]:
    """Every declared image by its short name, over all service packages.

    Raises:
        ValueError: When two packages declare the same name, or a file is malformed.
    """
    images: dict[str, str] = {}
    owners: dict[str, Path] = {}
    for path in sorted(CATALOG_DIR.glob(f"*/{IMAGES_FILENAME}")):
        for name, reference in _parse(path.read_text(encoding="utf-8"), path).items():
            if name in images:
                raise ValueError(f"{path} declares '{name}', which {owners[name]} already declares")
            images[name] = reference
            owners[name] = path
    return images


def platform_image(name: str) -> str:
    """The image reference declared under ``name``.

    Raises:
        KeyError: When no package declares it.
    """
    images = platform_images()
    if name not in images:
        raise KeyError(f"no images.yaml declares '{name}'; known: {sorted(images)}")
    return images[name]
