"""Markdown files from the root of the repo as HTML: ``SECURITY.md`` for ``/security`` and
``PRIVACY.md`` for ``/privacy``.

One source: the file GitHub shows is the file the page shows. It is converted once, on the
first request, and served from memory after that.
"""

import re
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING

from markdown_it import MarkdownIt

from opi.core.config import REPO_BLOB_URL

if TYPE_CHECKING:
    from markdown_it.token import Token

_OPI_DIR = Path(__file__).resolve().parent.parent

#: In the image the files sit next to ``opi/`` (the Dockerfile copies them into ``/app``); in a
#: checkout they sit two directories up, in the root of the repo.
_SEARCH_DIRS = (_OPI_DIR.parent, _OPI_DIR.parent.parent.parent)

_ABSOLUTE = re.compile(r"^(?:[a-z][a-z0-9+.-]*:|#|/)", re.IGNORECASE)


def _slug(text: str) -> str:
    """The anchor GitHub makes for a heading, so a link to one works here as well."""
    text = re.sub(r"[^\w\- ]", "", text.strip().lower())
    return text.replace(" ", "-")


def _rewrite(tokens: list[Token]) -> None:
    for index, token in enumerate(tokens):
        if token.type == "heading_open":
            token.attrSet("id", _slug(tokens[index + 1].content))
        elif token.type == "inline" and token.children:
            for child in token.children:
                href = child.attrGet("href") if child.type == "link_open" else None
                if isinstance(href, str) and not _ABSOLUTE.match(href):
                    child.attrSet("href", REPO_BLOB_URL + href)


def render_repo_markdown(markdown: str) -> str:
    """Convert the markdown to HTML, letting no raw HTML from the source through."""
    md = MarkdownIt("commonmark", {"html": False}).enable("table")
    tokens = md.parse(markdown)
    _rewrite(tokens)
    return md.renderer.render(tokens, md.options, {})


@cache
def repo_markdown_html(filename: str) -> str:
    """``filename`` from the root of the repo as HTML.

    Raises:
        FileNotFoundError: when the file sits in neither place.
    """
    for directory in _SEARCH_DIRS:
        path = directory / filename
        if path.is_file():
            return render_repo_markdown(path.read_text(encoding="utf-8"))
    raise FileNotFoundError(f"{filename} is neither next to opi/ nor in the root of the repo")
