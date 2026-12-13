"""Read the scroll position the way the portal's own scripts see it.

The page scrolls in one of two areas, and which one depends on the shell: that is exactly
what ``scrollgebied()`` in static/js/htmx-formgedrag.js decides, and a measurement that
picks differently measures the wrong element. The edit modal scrolls inside itself
(static/js/edit_modal.js), hence a second pair of functions.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from playwright.sync_api import Page

#: Smaller than the shortest wizard step, so there is always something to scroll.
VIEWPORT = {"width": 1280, "height": 600}

#: The page's scroll area, picked the way scrollgebied() picks it.
_AREA = """
    const pagina = document.getElementById('hoofdpagina');
    const gebied = pagina && pagina.dataset.scroll !== 'root' ? pagina : null;
"""

_MODAL = "document.querySelector('.edit-section-modal.is-open')"


def scroll_area(page: Page) -> str:
    """Which of the two modes the page uses: "hoofdpagina" or "window"."""
    return page.evaluate(f"() => {{{_AREA} return gebied ? 'hoofdpagina' : 'window'; }}")


def scroll_position(page: Page) -> int:
    return page.evaluate(f"() => {{{_AREA} return Math.round(gebied ? gebied.scrollTop : window.scrollY); }}")


def scroll_to_bottom(page: Page) -> int:
    """Scroll to the bottom and return the position reached.

    Fails when there is nothing to scroll: a measurement about the scroll position would
    then measure nothing.
    """
    page.evaluate(
        f"() => {{{_AREA}"
        " if (gebied) gebied.scrollTop = gebied.scrollHeight;"
        " else window.scrollTo(0, document.documentElement.scrollHeight); }"
    )
    position = scroll_position(page)
    assert position > 0, "the step is not longer than the viewport, so this measurement measures nothing"
    return position


def modal_scroll_position(page: Page) -> int:
    return page.evaluate(f"() => Math.round({_MODAL}.scrollTop)")


def scroll_modal_to_bottom(page: Page) -> int:
    page.evaluate(f"() => {{ const m = {_MODAL}; m.scrollTop = m.scrollHeight; }}")
    position = modal_scroll_position(page)
    assert position > 0, "the step is not longer than the modal, so this measurement measures nothing"
    return position
