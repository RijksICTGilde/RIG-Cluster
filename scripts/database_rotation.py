"""The fifth place of the platform key: the encrypted columns in OPI's own database.

The other four places are files (SOPS files, loose values, project files, ArgoCD repository
secrets). These three columns are not, and a rotation that skips them leaves a second factor
and a certificate key that no key opens any more.

Measured on 03-12-2026: the rotation did not walk them at all, so this gap predates the
post-quantum move and applies to every rotation. It is closed here rather than beside it.

The connection is OPI's own (``opi.core.db``), so the operator points this at a cluster the
way the application does: ``DATABASE_HOST``, ``DATABASE_PORT``, ``DATABASE_NAME``,
``DATABASE_APP_USER`` and ``DATABASE_APP_PASSWORD``, usually over a port-forward.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass, field
from pathlib import Path

from sqlalchemy import text

sys.path.insert(0, str(Path(__file__).resolve().parent))

_OPI_ROOT = Path(__file__).resolve().parents[1] / "operations-manager" / "python"
if str(_OPI_ROOT) not in sys.path:
    sys.path.insert(0, str(_OPI_ROOT))

from opi.core.db import session_scope  # type: ignore[reportMissingImports]
from opi.utils.key_rotation import ConversionError, convert_value, opens_with  # type: ignore[reportMissingImports]


@dataclass(frozen=True)
class Column:
    """One column holding a value on the platform key, and how to address a row in it."""

    table: str
    key: str
    value: str

    def __str__(self) -> str:
        return f"{self.table}.{self.value}"


#: Every column that holds a value encrypted with the PLATFORM key. Measured by walking the
#: writers: ``settings.SOPS_AGE_PUBLIC_KEY`` reaches the database in exactly these three.
#: ``users.otp_secret`` is an armored block, the other two are ``base64+age:``; the round keeps
#: whichever form a value carries.
PLATFORM_COLUMNS: tuple[Column, ...] = (
    Column("users", "id", "otp_secret"),
    Column("fundament_registrations", "team", "private_key"),
    Column("fundament_acme_accounts", "directory", "files"),
)


@dataclass
class DatabaseRound:
    """What the round found and did, per column. Row keys, never plaintext."""

    converted: list[str] = field(default_factory=list)
    #: Values that already sit on the NEW key. Named apart from ``unreadable``, so step 2 of the
    #: playbook can be run again on a database that is already done.
    already: list[str] = field(default_factory=list)
    unreadable: list[str] = field(default_factory=list)
    changed_content: list[str] = field(default_factory=list)
    missing_tables: list[str] = field(default_factory=list)

    @property
    def clean(self) -> bool:
        return not self.unreadable and not self.changed_content

    @property
    def total(self) -> int:
        return len(self.converted)


async def _table_exists(session, table: str) -> bool:  # noqa: ANN001  # an AsyncSession
    found = await session.execute(text("SELECT to_regclass(:name)"), {"name": table})
    return found.scalar() is not None


async def _values_in(session, column: Column) -> list[tuple[Column, str, str]]:  # noqa: ANN001  # an AsyncSession
    """Every non-empty value in one column, with the key of its row."""
    rows = await session.execute(
        text(
            f"SELECT {column.key} AS row_key, {column.value} AS value "  # noqa: S608  # fixed identifiers above
            f"FROM {column.table} WHERE {column.value} IS NOT NULL AND {column.value} <> ''"
        )
    )
    return [(column, str(row_key), str(value)) for row_key, value in rows.all()]


async def _encrypted_values(session) -> list[tuple[Column, str, str]]:  # noqa: ANN001  # an AsyncSession
    """Every encrypted value in the database, over all columns that exist on this cluster."""
    found: list[tuple[Column, str, str]] = []
    for column in PLATFORM_COLUMNS:
        if await _table_exists(session, column.table):
            found.extend(await _values_in(session, column))
    return found


async def rotate_database(
    old_private_key: str, new_private_key: str, new_public_key: str, *, dry_run: bool
) -> DatabaseRound:
    """Re-encrypt every encrypted column from the old key to the new one.

    A value that does not open with the old key is reported and nothing is written for it: the
    same refusal the file rounds make, for the same reason. The new PRIVATE key comes in for the
    same reason ``sops_rotation.build_plan`` takes it: without it "already converted" cannot be
    told apart from "broken", and a repeated round would strand on a database that is done.
    """
    result = DatabaseRound()
    async with session_scope() as session:
        for column in PLATFORM_COLUMNS:
            if not await _table_exists(session, column.table):
                result.missing_tables.append(column.table)
                continue
            for _column, row_key, value in await _values_in(session, column):
                where = f"{column}[{row_key}]"
                try:
                    conversion = await convert_value(str(value), old_private_key, new_public_key)
                except (ConversionError, ValueError) as error:
                    if await opens_with(value, new_private_key):
                        result.already.append(where)
                    else:
                        result.unreadable.append(f"{where}: {error}")
                    continue
                if not conversion.content_unchanged:
                    result.changed_content.append(where)
                    continue
                if not dry_run:
                    await session.execute(
                        text(
                            f"UPDATE {column.table} SET {column.value} = :value "  # noqa: S608  # fixed identifiers above
                            f"WHERE {column.key} = :row_key"
                        ),
                        {"value": conversion.new_value, "row_key": row_key},
                    )
                result.converted.append(where)
    return result


async def database_still_on_old_key(old_private_key: str) -> list[str]:
    """Which encrypted values still open with the OLD key: the final check for this place."""
    still: list[str] = []
    async with session_scope() as session:
        for column, row_key, value in await _encrypted_values(session):
            if await opens_with(str(value), old_private_key):
                still.append(f"{column}[{row_key}]")
    return still


def report(result: DatabaseRound, *, dry_run: bool) -> None:
    """The round in the words the other rounds use."""
    verb = "would convert" if dry_run else "converted"
    print(f"\nDatabase ({len(PLATFORM_COLUMNS)} columns): {verb} {result.total} value(s)")
    for where in result.converted:
        print(f"  {where}")
    for where in result.already:
        print(f"  already on the new key: {where}")
    for table in result.missing_tables:
        print(f"  NOTE no table {table} on this cluster, nothing to walk there")
    for line in result.unreadable:
        print(f"  FAIL opens with neither key: {line}", file=sys.stderr)
    for where in result.changed_content:
        print(f"  FAIL plaintext changed, which a rotation must not do: {where}", file=sys.stderr)
