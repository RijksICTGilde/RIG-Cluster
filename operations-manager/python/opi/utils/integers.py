"""Reading a list of whole numbers from whatever a person typed or a client sent."""

from __future__ import annotations

import re
from typing import Any

_DIGITS = re.compile(r"\d+")


def integers_in(value: Any) -> list[int]:  # noqa: ANN401  # typed text or a JSON list
    """Every run of digits in *value*, in order and without duplicates.

    Anything that is not a digit separates: ``"920440, 911100"``, ``"920440 911100"``,
    ``"920440;\\n911100"`` and ``["920440", 911100]`` all give ``[920440, 911100]``.
    """
    parts = value if isinstance(value, list) else [value]
    found = [int(digits) for part in parts if part is not None for digits in _DIGITS.findall(str(part))]
    return list(dict.fromkeys(found))
