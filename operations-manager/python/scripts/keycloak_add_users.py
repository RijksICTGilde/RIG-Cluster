#!/usr/bin/env python3
"""Pre-create users in a Keycloak realm from a CSV and grant them a realm role.

Each user gets username = email, a verified address, no password and no required actions, so
their first SSO login auto-links to this account and passes the authorization wall
(features/keycloak-auto-link.md). An existing user is brought to the same state; names are left
as they are.

CSV columns: first_name,last_name,email

Usage (run from operations-manager/python):
    export KEYCLOAK_URL=https://...  KEYCLOAK_ADMIN_PASSWORD=...   # optional: KEYCLOAK_ADMIN_USER
    uv run python scripts/keycloak_add_users.py <realm> <users.csv> [--role allowed-user] [--dry-run]
"""

from __future__ import annotations

import argparse
import csv
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from keycloak.exceptions import KeycloakGetError

if TYPE_CHECKING:
    from keycloak import KeycloakAdmin

# Run by filename, Python puts the script's folder on sys.path, not the project root.
PYTHON_ROOT = Path(__file__).resolve().parents[1]
if str(PYTHON_ROOT) not in sys.path:
    sys.path.insert(0, str(PYTHON_ROOT))

from scripts.keycloak_flow_tool import connect  # noqa: E402

VERIFY_EMAIL = "VERIFY_EMAIL"


@dataclass(frozen=True)
class NewUser:
    first_name: str
    last_name: str
    email: str


def read_users(path: Path) -> list[NewUser]:
    with path.open(newline="", encoding="utf-8-sig") as handle:
        rows = list(csv.DictReader(handle))
    users = []
    for line, row in enumerate(rows, start=2):
        email = (row.get("email") or "").strip().lower()
        if "@" not in email:
            raise ValueError(f"line {line}: missing or invalid email")
        users.append(NewUser((row.get("first_name") or "").strip(), (row.get("last_name") or "").strip(), email))
    return users


def ensure_user(admin: KeycloakAdmin, user: NewUser, role: dict, dry_run: bool) -> str:
    """Create or fix one user; returns what happened."""
    found = admin.get_users({"username": user.email, "exact": True})
    if not found:
        if not dry_run:
            user_id = admin.create_user(
                {
                    "username": user.email,
                    "email": user.email,
                    "firstName": user.first_name,
                    "lastName": user.last_name,
                    "enabled": True,
                    "emailVerified": True,
                }
            )
            admin.assign_realm_roles(user_id, [role])
        return "created"

    existing = found[0]
    changes = []
    actions = existing.get("requiredActions") or []
    if not existing.get("emailVerified") or VERIFY_EMAIL in actions:
        changes.append("email verified")
    if not any(r["name"] == role["name"] for r in admin.get_realm_roles_of_user(existing["id"])):
        changes.append(f"role {role['name']}")
    if not changes:
        return "unchanged"
    if not dry_run:
        if "email verified" in changes:
            payload = {"emailVerified": True, "requiredActions": [a for a in actions if a != VERIFY_EMAIL]}
            admin.update_user(existing["id"], payload)
        if f"role {role['name']}" in changes:
            admin.assign_realm_roles(existing["id"], [role])
    return "updated: " + ", ".join(changes)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("realm")
    parser.add_argument("csv_file", type=Path)
    parser.add_argument("--role", default="allowed-user", help="realm role to grant (default: allowed-user)")
    parser.add_argument("--dry-run", action="store_true", help="report what would change, write nothing")
    args = parser.parse_args()

    if not os.environ.get("KEYCLOAK_URL"):
        sys.exit("KEYCLOAK_URL not set")
    users = read_users(args.csv_file)

    admin = connect()
    admin.change_current_realm(args.realm)
    try:
        role = admin.get_realm_role(args.role)
    except KeycloakGetError:
        sys.exit(f"realm role '{args.role}' does not exist in realm '{args.realm}'")

    prefix = "[dry-run] " if args.dry_run else ""
    for user in users:
        print(f"{prefix}{user.email}: {ensure_user(admin, user, role, args.dry_run)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
