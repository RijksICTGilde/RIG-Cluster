"""The surface measurement itself: what counts as a destination, and what does not.

The toolbar navigates with ``onclick="location.href='...'"`` instead of an href, so without
this the whole appearance menu is behaviour the gate no longer sees.
"""

from __future__ import annotations

from tests.oppervlak import meet


def test_location_href_in_a_js_attribute_is_a_destination() -> None:
    html = """<nldd-menu-item onclick="location.href='/weergave?scheme=dark&amp;terug=/projects'"></nldd-menu-item>"""

    assert meet(html).bestemmingen == {"/weergave?scheme=dark&terug=/projects"}


def test_window_location_href_counts_too() -> None:
    html = """<c-button onclick="window.location.href='/projects/new'"/>"""

    assert meet(html).bestemmingen == {"/projects/new"}


def test_an_anchor_or_javascript_url_is_no_destination() -> None:
    html = """<a onclick="location.href='#top'"></a><a onclick='location.href="javascript:void(0)"'></a>"""

    assert meet(html).bestemmingen == set()


def test_a_plain_call_gives_a_function_and_no_destination() -> None:
    surface = meet("""<button onclick="openEditModal('identity')"></button>""")

    assert surface.functies == {"openEditModal"}
    assert surface.bestemmingen == set()
