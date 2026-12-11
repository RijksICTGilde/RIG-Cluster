"""Tests for scripts/keycloak_add_users.py against a mocked KeycloakAdmin."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import MagicMock

import pytest
from scripts.keycloak_add_users import NewUser, ensure_user, read_users

if TYPE_CHECKING:
    from pathlib import Path

ROLE = {"id": "r1", "name": "allowed-user"}
USER = NewUser("Jan", "van der Berg", "jan@example.nl")


def _admin(existing: dict | None = None, roles: list[dict] | None = None) -> MagicMock:
    admin = MagicMock()
    admin.get_users.return_value = [existing] if existing else []
    admin.get_realm_roles_of_user.return_value = roles or []
    admin.create_user.return_value = "new-id"
    return admin


def test_read_users_lowercases_email_and_keeps_name_parts(tmp_path: Path) -> None:
    csv_file = tmp_path / "users.csv"
    csv_file.write_text("first_name,last_name,email\nJan,van der Berg, Jan@Example.NL \n", encoding="utf-8")
    assert read_users(csv_file) == [USER]


def test_read_users_rejects_row_without_email(tmp_path: Path) -> None:
    csv_file = tmp_path / "users.csv"
    csv_file.write_text("first_name,last_name,email\nJan,Berg,\n", encoding="utf-8")
    with pytest.raises(ValueError, match="line 2"):
        read_users(csv_file)


def test_new_user_is_created_verified_with_role() -> None:
    admin = _admin()
    assert ensure_user(admin, USER, ROLE, dry_run=False) == "created"
    payload = admin.create_user.call_args.args[0]
    assert payload["username"] == payload["email"] == USER.email
    assert payload["emailVerified"] is True
    assert "credentials" not in payload
    assert "requiredActions" not in payload
    admin.assign_realm_roles.assert_called_once_with("new-id", [ROLE])


def test_existing_unverified_user_without_role_is_fixed() -> None:
    existing = {"id": "u1", "emailVerified": False, "requiredActions": ["VERIFY_EMAIL", "UPDATE_PASSWORD"]}
    admin = _admin(existing)
    assert ensure_user(admin, USER, ROLE, dry_run=False) == "updated: email verified, role allowed-user"
    admin.update_user.assert_called_once_with("u1", {"emailVerified": True, "requiredActions": ["UPDATE_PASSWORD"]})
    admin.assign_realm_roles.assert_called_once_with("u1", [ROLE])
    admin.create_user.assert_not_called()


def test_existing_user_in_order_is_left_alone() -> None:
    admin = _admin({"id": "u1", "emailVerified": True, "requiredActions": []}, roles=[ROLE])
    assert ensure_user(admin, USER, ROLE, dry_run=False) == "unchanged"
    admin.update_user.assert_not_called()
    admin.assign_realm_roles.assert_not_called()


def test_dry_run_writes_nothing() -> None:
    admin = _admin()
    assert ensure_user(admin, USER, ROLE, dry_run=True) == "created"
    admin.create_user.assert_not_called()
    admin.assign_realm_roles.assert_not_called()
