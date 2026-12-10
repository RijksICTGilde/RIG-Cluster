"""The token of a person in the vault lives exactly as long as the cookie of the wall.

The UI of OpenBao does not renew a token after a page load (measured on 2.7.2, RC-562 B4),
so the only thing that keeps a member inside for a working day is the lifetime of the token
itself. A token shorter than the cookie leaves them on an expired-token banner while the
wall still lets them through, which is the state this release is removing; a longer one
would outlive the session it leans on.

Two files have to agree for that, and nothing renders one from the other: the setting OPI
writes on the login role, and the flag on the wall in front of the UI. This is the guard
that makes a half-applied change fail instead of ship.
"""

import re
from pathlib import Path

from opi.core.config import settings

REPO_ROOT = Path(__file__).resolve().parents[3]
WALL_DEPLOYMENT = REPO_ROOT / "infrastructure/bootstrap/infrastructure/openbao/controller/base/wall-deployment.yaml"


def test_human_token_ttl_equals_the_cookie_of_the_wall() -> None:
    found = re.findall(r"--cookie-expire=(\S+)", WALL_DEPLOYMENT.read_text())

    assert found == [settings.OPENBAO_HUMAN_TOKEN_TTL], (
        f"--cookie-expire op de wall is {found} en OPENBAO_HUMAN_TOKEN_TTL is "
        f"'{settings.OPENBAO_HUMAN_TOKEN_TTL}'; die twee horen gelijk te zijn"
    )
