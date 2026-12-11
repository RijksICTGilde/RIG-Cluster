"""The database round of the platform key: the three encrypted columns come along.

Until RC-540 the rotation walked past the database entirely, so this round is new. What is
held here: every column comes along, a dry run writes nothing, and the storage form survives
(an armored block stays a block, ``base64+age:`` stays ``base64+age:``).
"""

import sys
from pathlib import Path
from unittest.mock import patch

import pytest
from opi.core.db import session_scope
from opi.utils.age import encrypt_age_content_sync, encrypt_to_base64_age_sync, generate_age_key_pair
from sqlalchemy import text

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))
import database_rotation
from database_rotation import PLATFORM_COLUMNS, database_still_on_old_key, rotate_database


@pytest.mark.asyncio
async def test_the_round_converts_every_column_and_keeps_the_form(orm_db) -> None:
    old_private, old_public = generate_age_key_pair()
    new_private, new_public = generate_age_key_pair()

    async with session_scope() as session:
        await session.execute(
            text("INSERT INTO users (email, full_name, otp_secret) VALUES (:e, :n, :s)"),
            {"e": "meet@example.org", "n": "Meet", "s": encrypt_age_content_sync("TOTPSEED", old_public)},
        )
        await session.execute(
            text(
                "INSERT INTO fundament_registrations (team, cluster_id, ip, state, private_key,"
                " created_at, updated_at) VALUES (:t, :c, :i, :s, :k, now(), now())"
            ),
            {
                "t": "meetteam",
                "c": "sandboxed-local",
                "i": "10.0.0.1",
                "s": "done",
                "k": encrypt_to_base64_age_sync("CERTKEY", old_public),
            },
        )
        await session.execute(
            text("INSERT INTO fundament_acme_accounts (directory, files, updated_at) VALUES (:d, :f, now())"),
            {"d": "https://acme.example/dir", "f": encrypt_to_base64_age_sync('{"a":"b"}', old_public)},
        )

    assert len(PLATFORM_COLUMNS) == 3
    assert len(await database_still_on_old_key(old_private)) == 3

    dry = await rotate_database(old_private, new_private, new_public, dry_run=True)
    assert dry.total == 3
    assert dry.clean, dry
    assert len(await database_still_on_old_key(old_private)) == 3, "a dry run writes nothing"

    done = await rotate_database(old_private, new_private, new_public, dry_run=False)
    assert done.total == 3
    assert done.clean, done
    assert await database_still_on_old_key(old_private) == [], "nothing is left on the old key"
    assert len(await database_still_on_old_key(new_private)) == 3, "everything opens with the new key"

    async with session_scope() as session:
        otp = (await session.execute(text("SELECT otp_secret FROM users"))).scalar_one()
        certificate_key = (await session.execute(text("SELECT private_key FROM fundament_registrations"))).scalar_one()
    assert otp.startswith("-----BEGIN AGE ENCRYPTED FILE-----")
    assert certificate_key.startswith("base64+age:")


@pytest.mark.asyncio
async def test_a_value_that_opens_with_neither_key_is_reported_and_left_alone(orm_db) -> None:
    """The same refusal the file rounds make: nothing is written for a value this key does
    not open, rather than guessing or dropping it.
    """
    old_private, _old_public = generate_age_key_pair()
    new_private, new_public = generate_age_key_pair()
    _other_private, other_public = generate_age_key_pair()
    original = encrypt_age_content_sync("TOTPSEED", other_public)

    async with session_scope() as session:
        await session.execute(
            text("INSERT INTO users (email, full_name, otp_secret) VALUES (:e, :n, :s)"),
            {"e": "meet@example.org", "n": "Meet", "s": original},
        )

    done = await rotate_database(old_private, new_private, new_public, dry_run=False)

    assert done.total == 0
    assert not done.clean
    assert len(done.unreadable) == 1
    assert "users.otp_secret" in done.unreadable[0]

    async with session_scope() as session:
        otp = (await session.execute(text("SELECT otp_secret FROM users"))).scalar_one()
    assert otp == original, "a value neither key opens is left exactly as it was"


@pytest.mark.asyncio
async def test_a_table_missing_on_this_cluster_is_noted_and_skipped(orm_db) -> None:
    """``fundament_registrations``/``fundament_acme_accounts`` are not on every cluster; the
    round must walk past an absent table instead of failing the whole run on it.
    """
    old_private, old_public = generate_age_key_pair()
    new_private, new_public = generate_age_key_pair()

    async with session_scope() as session:
        await session.execute(
            text("INSERT INTO users (email, full_name, otp_secret) VALUES (:e, :n, :s)"),
            {"e": "meet@example.org", "n": "Meet", "s": encrypt_age_content_sync("TOTPSEED", old_public)},
        )

    async def _table_exists(session, table: str) -> bool:
        return table == "users"

    with patch.object(database_rotation, "_table_exists", _table_exists):
        done = await rotate_database(old_private, new_private, new_public, dry_run=False)

    assert done.total == 1
    assert done.clean
    assert done.missing_tables == ["fundament_registrations", "fundament_acme_accounts"]
    assert await database_still_on_old_key(old_private) == []


@pytest.mark.asyncio
async def test_a_second_round_on_a_finished_database_comes_out_clean(orm_db) -> None:
    """Step 2 of the playbook has to be repeatable: a value already on the new key is reported
    as such and does not make the round fail.
    """
    old_private, old_public = generate_age_key_pair()
    new_private, new_public = generate_age_key_pair()

    async with session_scope() as session:
        await session.execute(
            text("INSERT INTO users (email, full_name, otp_secret) VALUES (:e, :n, :s)"),
            {"e": "meet@example.org", "n": "Meet", "s": encrypt_age_content_sync("TOTPSEED", old_public)},
        )

    first = await rotate_database(old_private, new_private, new_public, dry_run=False)
    assert first.total == 1
    assert first.clean, first

    second = await rotate_database(old_private, new_private, new_public, dry_run=False)
    assert second.total == 0
    assert len(second.already) == 1, second
    assert second.already[0].startswith("users.otp_secret["), second
    assert second.clean, second
