"""Managed platform roles lack the CREATEDB privilege.

``keycloak`` and ``forgejo`` own an existing database that CNPG creates with the superuser,
so neither needs ``CREATEDB``; a leaked password could otherwise create databases.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

_REPO_ROOT = Path(__file__).resolve().parents[3]
_CLUSTER_YAML = _REPO_ROOT / "infrastructure/bootstrap/infrastructure/postgresql/database/base/cluster.yaml"


def _managed_roles() -> list[dict[str, Any]]:
    cluster = yaml.safe_load(_CLUSTER_YAML.read_text())
    return cluster["spec"]["managed"]["roles"]


def test_every_managed_role_lacks_createdb() -> None:
    roles = _managed_roles()
    assert roles, "cluster.yaml defines no managed roles"

    for role in roles:
        assert role.get("createdb", False) is False, f"role {role['name']!r} may create databases"


def test_roles_that_once_had_createdb_revoke_it_explicitly() -> None:
    # An omitted ``createdb`` leaves an existing grant in place; only an explicit false revokes it.
    by_name = {role["name"]: role for role in _managed_roles()}

    for name in ("keycloak", "forgejo"):
        assert name in by_name, f"role {name!r} is missing from managed.roles"
        assert "createdb" in by_name[name], f"role {name!r} must state createdb: false explicitly"
        assert by_name[name]["createdb"] is False, f"role {name!r} may create databases"
