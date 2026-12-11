"""Guard: no route puts free text in a querystring to show, and no page shows query parameters as messages.

Querystring text can be forged and stays in the address bar and logs. Confirmations go
through ``opi.http.flash`` instead: the session holds the code, the text belongs to the
``Notice`` member. Exception: ``error`` in the OAuth callback (the protocol, not ours).
"""

from __future__ import annotations

from pathlib import Path

import opi

FORBIDDEN = (
    'query_params.get("success"',
    'query_params.get("error"',
    "?success=",
    "?error=",
)

EXEMPT = ("api/invite_routes.py",)


def test_no_message_travels_through_a_querystring() -> None:
    root = Path(opi.__file__).parent
    offenders = [
        f"{relative}: {pattern}"
        for source in sorted(root.rglob("*.py"))
        if (relative := source.relative_to(root).as_posix()) not in EXEMPT
        for pattern in FORBIDDEN
        if pattern in source.read_text(encoding="utf-8")
    ]

    assert not offenders, "use opi.http.flash for a confirmation: " + ", ".join(offenders)
