"""The tables for a business's Google connection, against a real database."""

import os
import secrets
import uuid
from collections.abc import Iterator
from typing import Any

import psycopg
import pytest
from test_manage_postgres import URL_ENV, World, world  # noqa: F401

from postgres import DatabaseSettings

pytestmark = pytest.mark.skipif(not os.environ.get(URL_ENV), reason=f"{URL_ENV} is not set")

ENCRYPTED = "gAAAAA" + "x" * 94
VERIFIER = "v" * 43


@pytest.fixture
def owner(world: World) -> Iterator[tuple[psycopg.Connection[tuple[Any, ...]], str]]:  # noqa: F811
    """Open a connection as the database owner, with the test business, and roll everything back afterwards.

    Args:
        world: The test business.

    Yields:
        ``(connection, business_id)``.
    """
    settings = DatabaseSettings.from_env({"DATABASE_URL": os.environ[URL_ENV]})
    connection: psycopg.Connection[tuple[Any, ...]] = psycopg.connect(settings.conninfo)
    try:
        row = connection.execute("SELECT id FROM businesses WHERE slug = %s", (world.slug,)).fetchone()
        assert row is not None
        yield connection, str(row[0])
    finally:
        connection.rollback()
        connection.close()


def connect(connection: psycopg.Connection[tuple[Any, ...]], business: str, token: str = ENCRYPTED) -> None:
    """Store a connection for a business.

    Args:
        connection: The owner's connection.
        business: The business id.
        token: The value for the encrypted token.
    """
    connection.execute(
        "INSERT INTO google_connections (business_id, account_email, account_sub, refresh_token_encrypted, connected_by) "
        "VALUES (%s, 'owner@example.com', %s, %s, %s)",
        (business, f"sub-{secrets.token_hex(6)}", token, str(uuid.uuid4())),
    )


def start_sign_in(
    connection: psycopg.Connection[tuple[Any, ...]],
    business: str,
    lifetime: str = "10 minutes",
    verifier: str = VERIFIER,
) -> None:
    """Store a sign-in that is under way.

    Args:
        connection: The owner's connection.
        business: The business id.
        lifetime: How long it lasts, as a PostgreSQL interval.
        verifier: The PKCE verifier.
    """
    connection.execute(
        "INSERT INTO google_sign_ins (state_hash, business_id, user_id, code_verifier, expires_at) "
        "VALUES (%s, %s, %s, %s, now() + %s::interval)",
        (secrets.token_bytes(32), business, str(uuid.uuid4()), verifier, lifetime),
    )


def test_a_business_has_one_connection_which_starts_working(
    owner: tuple[psycopg.Connection[tuple[Any, ...]], str],
) -> None:
    """A second connection for the same business is refused."""
    connection, business = owner
    connect(connection, business)
    row = connection.execute("SELECT status FROM google_connections WHERE business_id = %s", (business,)).fetchone()
    assert row == ("working",)
    with pytest.raises(psycopg.errors.UniqueViolation):
        connect(connection, business)


@pytest.mark.parametrize("token", ["1//0plain-refresh-token", "gAAAAA" + "x" * 4096])
def test_a_token_that_is_not_encrypted_or_too_long_is_refused(
    owner: tuple[psycopg.Connection[tuple[Any, ...]], str], token: str
) -> None:
    """The shape check stops a token being stored as Google sends it."""
    connection, business = owner
    with pytest.raises(psycopg.errors.CheckViolation):
        connect(connection, business, token)


@pytest.mark.parametrize(
    ("lifetime", "verifier"),
    [("11 minutes", VERIFIER), ("-1 minute", VERIFIER), ("5 minutes", "short"), ("5 minutes", "v" * 129)],
)
def test_a_sign_in_must_be_short_lived_with_a_proper_verifier(
    owner: tuple[psycopg.Connection[tuple[Any, ...]], str], lifetime: str, verifier: str
) -> None:
    """A sign-in lasts at most ten minutes and its verifier follows the PKCE rules."""
    connection, business = owner
    with pytest.raises(psycopg.errors.CheckViolation):
        start_sign_in(connection, business, lifetime, verifier)


def test_a_sign_in_of_ten_minutes_is_accepted(owner: tuple[psycopg.Connection[tuple[Any, ...]], str]) -> None:
    """The longest allowed lifetime is stored."""
    connection, business = owner
    start_sign_in(connection, business)
    row = connection.execute("SELECT count(*) FROM google_sign_ins WHERE business_id = %s", (business,)).fetchone()
    assert row == (1,)


def test_both_are_removed_with_their_business(owner: tuple[psycopg.Connection[tuple[Any, ...]], str]) -> None:
    """Deleting a business leaves no token or sign-in behind."""
    connection, _ = owner
    row = connection.execute(
        "INSERT INTO businesses (slug, name, time_zone) VALUES (%s, 'Example', 'Europe/London') RETURNING id",
        (f"google-{secrets.token_hex(4)}",),
    ).fetchone()
    assert row is not None
    business = str(row[0])
    connect(connection, business)
    start_sign_in(connection, business)
    connection.execute("DELETE FROM businesses WHERE id = %s", (business,))
    left = connection.execute(
        "SELECT (SELECT count(*) FROM google_connections WHERE business_id = %s), "
        "(SELECT count(*) FROM google_sign_ins WHERE business_id = %s)",
        (business, business),
    ).fetchone()
    assert left == (0, 0)


@pytest.mark.parametrize("role", ["anon", "authenticated"])
@pytest.mark.parametrize("table", ["google_connections", "google_sign_ins"])
def test_the_public_data_roles_cannot_read_them(
    owner: tuple[psycopg.Connection[tuple[Any, ...]], str], role: str, table: str
) -> None:
    """Neither role holds any privilege, where the database has the role at all."""
    connection, _ = owner
    if connection.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)).fetchone() is None:
        pytest.skip(f"this database has no {role} role")
    for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE"):
        row = connection.execute("SELECT has_table_privilege(%s, %s, %s)", (role, table, privilege)).fetchone()
        assert row == (False,)
