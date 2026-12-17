"""data-scroll-key: the key static/js/htmx-formgedrag.js reads actually sits on every step fragment.

Same pitfall as tests/test_js_selectors_raken_de_markup.py: a querySelector that finds
nothing does not fail, it just skips the branch. Here that would mean every swap counts
as "the same screen" again and the scroll restore puts the old position back, even after
Next in the wizard - exactly the bug RC-590 fixed.

The browser measurement lives in tests/e2e/test_wizard_step_starts_at_top.py. That does
not run in CI (the pytest step there uses -m "not e2e"), so without this file nothing
guards the attribute name between the templates and the JavaScript before someone sees it
on a screen.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from opi.http.render.templates_lotc import templates_lotc
from opi.utils.nldd_iconen import to_nldd_icon
from tests.test_lotc_modal_fragmenten import REVIEW_CONTEXT, _request, _stap_context, _steps

JS_DIR = Path(__file__).resolve().parent.parent / "static" / "js"


def _js(name: str) -> str:
    return (JS_DIR / name).read_text()


def _page_step_context(section_id: str) -> dict[str, Any]:
    return {
        "request": _request(),
        "steps": _steps(),
        "flow_id": "f1",
        "section": type("Section", (), {"section_id": section_id, "title": "T", "description": None, "icon": None})(),
        "step_html": "<p>x</p>",
        "global_errors": [],
        "show_review": True,
        "embedded": True,
        "nldd_icon": to_nldd_icon,
    }


def _page_review_context() -> dict[str, Any]:
    return {
        "request": _request(),
        "steps": _steps(),
        "flow_id": "f1",
        "section_summaries": [{"section_id": "services", "title": "Services", "icon": None, "summary_html": "x"}],
        "nldd_icon": to_nldd_icon,
    }


#: Per template: the context and the expected value of data-scroll-key.
CASES: list[tuple[str, dict[str, Any], str]] = [
    ("bg/_wizard-step.html.j2", _page_step_context("services"), "services"),
    ("bg/_wizard-review.html.j2", _page_review_context(), "review"),
    (
        "bg/_modal-wizard-step.html.j2",
        _stap_context(eerste=True, laatste=False, basis_url="/x/"),
        "een",
    ),
    ("bg/_modal-wizard-review.html.j2", REVIEW_CONTEXT, "review"),
]


def test_the_key_reader_looks_for_the_attribute_the_templates_set() -> None:
    """scrollSleutelIn() in htmx-formgedrag.js points at the attribute below."""
    source = _js("htmx-formgedrag.js")
    assert 'hasAttribute("data-scroll-key")' in source, "scrollSleutelIn reads a different attribute"
    assert 'querySelector("[data-scroll-key]")' in source, "scrollSleutelIn looks for a different attribute in a child"


def test_the_modal_reads_the_same_decision_as_the_page() -> None:
    """edit_modal.js has no second key reader, it reads the decision from htmx-formgedrag.js."""
    page = _js("htmx-formgedrag.js")
    modal = _js("edit_modal.js")
    assert "window.laatsteScrollBesluit" in page, "the page no longer sets the decision on window"
    assert "window.laatsteScrollBesluit" in modal, "the modal no longer reads the decision, or has its own copy"


@pytest.mark.parametrize(("template", "_context", "_expected"), CASES, ids=[c[0] for c in CASES])
def test_every_step_fragment_carries_the_key(template: str, _context: dict[str, Any], _expected: str) -> None:
    """Without this attribute the JavaScript sees every swap as the same step."""
    html = templates_lotc.env.get_template(template).render(_context)

    assert f'data-scroll-key="{_expected}"' in html, (
        f"{template} does not render data-scroll-key={_expected!r}, so a swap to this step "
        "is not distinguished from a swap inside the step"
    )
