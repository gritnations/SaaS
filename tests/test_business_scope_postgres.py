"""Tests that signed-in code names the business it acts for, against a real PostgreSQL database.

Skipped unless ``BOOKING_TEST_DATABASE_URL`` is set. The database must have every migration applied, including
0038. Row policies do not exist yet, so these tests read the setting that later policies will use.

What these tests establish: each place that resolves a business from a signed-in account sets
``app.business_id`` to that business and no other; an account that is not on the team gets "not found" and no
setting; the setting does not outlive its transaction, so a pooled connection never carries it to another request;
and sign-up creates a business under its own identifier. They do not establish that every statement of the program
runs under the right setting: that is checked by the lock rules in a later part.
"""

import os
import uuid

import pytest
from test_manage_postgres import URL_ENV, World, world  # noqa: F401
from test_signup_postgres import new

from booking.billing import BillingService
from booking.owner import ConflictError, OwnerService
from booking.payments import PaymentService
from booking.service import NotFoundError
from postgres import BUSINESS_SETTING, Database, DatabaseSettings, PgConnection, set_business

pytestmark = pytest.mark.skipif(not os.environ.get(URL_ENV), reason=f"{URL_ENV} is not set")


def current(connection: PgConnection) -> str | None:
    """Read the business the open transaction acts for.

    Args:
        connection: A connection inside its transaction.

    Returns:
        The setting, or ``None`` when it was never set in this session.
    """
    row = connection.execute("SELECT current_setting(%s, true)", (BUSINESS_SETTING,)).fetchone()
    assert row is not None
    return str(row[0]) if row[0] is not None else None


def business_id(world: World) -> str:  # noqa: F811
    """Find the test business's identifier.

    Args:
        world: The test business.

    Returns:
        Its identifier.
    """
    with world.database.connection() as connection:
        row = connection.execute("SELECT id::text FROM businesses WHERE slug = %s", (world.slug,)).fetchone()
    assert row is not None
    return str(row[0])


def test_every_owner_side_resolver_sets_the_business(world: World) -> None:  # noqa: F811
    """The owner, billing and payment resolvers each leave the transaction acting for the one business."""
    wanted = business_id(world)
    for resolve in (
        lambda c: OwnerService._access(c, world.owner, world.slug),
        lambda c: OwnerService._member_business(c, world.owner, world.slug),
        lambda c: BillingService._member(c, world.owner, world.slug),
        lambda c: PaymentService._member_business(c, world.owner, world.slug),
    ):
        with world.database.connection() as connection:
            resolve(connection)
            assert current(connection) == wanted


def test_an_account_off_the_team_gets_not_found_and_no_setting(world: World) -> None:  # noqa: F811
    """A stranger, or the right account with the wrong web address name, is refused and nothing is set."""
    for account, slug in ((str(uuid.uuid4()), world.slug), (world.owner, "no-such-business")):
        for resolve in (
            lambda c: OwnerService._access(c, account, slug),
            lambda c: BillingService._member(c, account, slug),
            lambda c: PaymentService._member_business(c, account, slug),
        ):
            with world.database.connection() as connection:
                with pytest.raises(NotFoundError):
                    resolve(connection)
                assert current(connection) in (None, "")


def test_the_setting_does_not_outlive_its_transaction(world: World) -> None:  # noqa: F811
    """With one connection in the pool, the next request starts with nothing set."""
    database = Database(DatabaseSettings.from_env({"DATABASE_URL": os.environ[URL_ENV]}), timeout_seconds=3.0)
    try:
        with database.connection() as connection:
            set_business(connection, business_id(world))
            assert current(connection) == business_id(world)
        with database.connection() as connection:
            assert current(connection) in (None, "")
        with database.connection() as connection:
            set_business(connection, business_id(world))
            connection.rollback()
            assert current(connection) in (None, "")
    finally:
        database.close()


def test_memberships_list_the_account_s_business_under_its_own_setting(world: World) -> None:  # noqa: F811
    """The membership list still finds the business, whichever way it is looked up."""
    memberships = world.owners.memberships(world.owner)
    assert [m.slug for m in memberships] == [world.slug]
    assert world.owners.memberships(str(uuid.uuid4())) == []


def test_sign_up_creates_the_business_under_its_own_identifier(world: World) -> None:  # noqa: F811
    """
    A new business is saved with its row, owner, service and hours, 
    and a second sign-up by the account is refused.
    """
    account = str(uuid.uuid4())
    created = world.owners.create_business(account, new("Scope Probe " + account[:8]))
    with world.database.connection() as connection:
        row = connection.execute(
            "SELECT b.id::text, (SELECT count(*) FROM services s WHERE s.business_id = b.id), "
            "(SELECT count(*) FROM weekly_hours h WHERE h.business_id = b.id), m.user_id::text "
            "FROM businesses b JOIN business_members m ON m.business_id = b.id WHERE b.slug = %s",
            (created.slug,),
        ).fetchone()
    assert row is not None
    assert uuid.UUID(row[0]) and row[1] == 1 and row[2] > 0 and row[3] == account
    with pytest.raises(ConflictError):
        world.owners.create_business(account, new("Scope Probe Again"))
    with world.database.connection() as connection:
        connection.execute("DELETE FROM weekly_hours WHERE business_id = %s", (row[0],))
        connection.execute("DELETE FROM services WHERE business_id = %s", (row[0],))
        connection.execute("DELETE FROM business_members WHERE business_id = %s", (row[0],))
        connection.execute("DELETE FROM businesses WHERE id = %s", (row[0],))
