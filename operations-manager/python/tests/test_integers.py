"""integers_in: every digit run in whatever a person typed or a client sent."""

from __future__ import annotations

import pytest
from opi.utils.integers import integers_in


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("920440, 911100", [920440, 911100]),
        ("920440 911100", [920440, 911100]),
        (" 920440 ,, 911100 ;\n", [920440, 911100]),
        ('"920440","911100"', [920440, 911100]),
        (["920440", 911100], [920440, 911100]),
        ("920440, 920440, 911100", [920440, 911100]),
        ("", []),
        ("geen getal", []),
        (None, []),
        ([], []),
        ([None, "8000", None], [8000]),
        ("-1", [1]),
        (8000, [8000]),
        ([8000, "8080"], [8000, 8080]),
    ],
    ids=[
        "commas",
        "spaces",
        "messy-separators",
        "quoted",
        "mixed-list",
        "duplicate",
        "empty-string",
        "no-digits",
        "none",
        "empty-list",
        "none-entries-in-list",
        "negative-sign-is-stripped-not-a-minus",
        "bare-int",
        "list-of-int-and-str",
    ],
)
def test_integers_in(value: object, expected: list[int]) -> None:
    assert integers_in(value) == expected
