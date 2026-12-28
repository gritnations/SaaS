"""Tests that signed-in code names the business it acts for, against a real PostgreSQL database.

Skipped unless ``BOOKING_TEST_DATABASE_URL`` is set. The database must have every migration applied, including
0038. Row policies do not exist yet, so these tests read the setting that later policies will use.

What these tests establish: each place that resolves a business from a signed-in account sets
``app.business_id`` to that business and no other; an account that is not on the team gets "not found" and no
setting; the setting does not outlive its transaction, so a pooled connection never carries it to another request;
and sign-up creates a business under its own identifier. The membership, sign-up and invitation tests also record the
setting at the moment the business query, the business lock and each insert are sent, so they show the business is
named before the statement runs, not only that the result is right.

What they do not establish: that the setting is enforced. No row policy reads it yet and ``app_api`` still skips row
security, so a statement that ignored the setting would still succeed. They do not establish that every statement of
the program runs under the right setting either: the lock rules of a later part, run with a login that does not skip
row security, check that.
"""

import os
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest
from test_manage_postgres import URL_ENV, World, world  # noqa: F401
from test_signup_postgres import new
from test_team_postgres import Shop, link_secret, shop  # noqa: F401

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


class Tap:
    """A connection that records the business setting at the moment each watched statement is sent.

    Every other call goes straight to the real connection. The setting is read on the real connection, so reading
    it is not itself recorded.
    """

    def __init__(self, connection: PgConnection, seen: list[tuple[str, str | None]]) -> None:
        """Wrap a connection.

        Args:
            connection: The real connection, inside its transaction.
            seen: Where to record ``(statement label, setting)`` for each watched statement.
        """
        self._connection = connection
        self._seen = seen

    def execute(self, query: Any, *arguments: Any, **keywords: Any) -> Any:
        """Record the setting if the statement is watched, then run it.

        Args:
            query: The statement.
            *arguments: Passed on.
            **keywords: Passed on.

        Returns:
            What the real connection returns.
        """
        if isinstance(query, str):
            text = " ".join(query.split())
            if text.startswith("INSERT INTO "):
                self._seen.append(("insert " + text.split()[2], current(self._connection)))
            elif "FROM business_members m JOIN businesses b" in text:
                self._seen.append(("memberships select", current(self._connection)))
            elif "FROM team_invitations i JOIN businesses b" in text:
                self._seen.append(("invitation select", current(self._connection)))
            elif "FROM businesses WHERE id = %s FOR UPDATE" in text:
                self._seen.append(("business lock", current(self._connection)))
            elif text.startswith("UPDATE businesses SET plan = 'free'"):
                self._seen.append(("plan update", current(self._connection)))
            elif "FROM businesses WHERE payment_account_id = %s FOR UPDATE" in text:
                self._seen.append(("readiness lock", current(self._connection)))
        return self._connection.execute(query, *arguments, **keywords)

    def __getattr__(self, name: str) -> Any:
        """Pass everything else, such as ``transaction``, to the real connection.

        Args:
            name: The attribute.

        Returns:
            The real connection's attribute.
        """
        return getattr(self._connection, name)


@contextmanager
def tapped(database: Database, monkeypatch: pytest.MonkeyPatch) -> Iterator[list[tuple[str, str | None]]]:
    """Make every connection the database hands out record the setting at watched statements.

    Args:
        database: The database the service under test uses.
        monkeypatch: The test's patcher, so the change is undone afterwards.

    Yields:
        The list the records are added to, as ``(statement label, setting)``.
    """
    seen: list[tuple[str, str | None]] = []
    original = database.connection

    @contextmanager
    def connection() -> Iterator[Any]:
        """Open a real connection and wrap it.

        Yields:
            The wrapped connection.
        """
        with original() as real:
            yield Tap(real, seen)

    with monkeypatch.context() as patch:
        patch.setattr(database, "connection", connection)
        yield seen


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
            lambda c: OwnerService._member_business(c, account, slug),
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


def test_a_business_connection_names_its_business_and_leaves_nothing_behind(world: World) -> None:  # noqa: F811
    """With one pooled connection: named from the start, and not after a commit, an error or another business."""
    first, second = business_id(world), str(uuid.uuid4())
    database = Database(
        DatabaseSettings.from_env({"DATABASE_URL": os.environ[URL_ENV], "DATABASE_POOL_MAX_SIZE": "1"}),
        timeout_seconds=3.0,
    )
    try:
        with database.business_connection(first.upper()) as connection:
            assert current(connection) == first
            process = connection.info.backend_pid
        with database.connection() as connection:
            assert connection.info.backend_pid == process, "the same pooled connection"
            assert current(connection) in (None, "")
        with pytest.raises(LookupError):
            with database.business_connection(first) as connection:
                connection.execute("UPDATE businesses SET name = 'not kept' WHERE id = %s", (first,))
                raise LookupError
        with database.connection() as connection:
            assert connection.info.backend_pid == process
            assert current(connection) in (None, ""), "the error itself ended the name, not the next business"
        with database.business_connection(second) as connection:
            assert connection.info.backend_pid == process
            assert current(connection) == second
            assert connection.execute("SELECT 1 FROM businesses WHERE name = 'not kept'").fetchone() is None
            connection.rollback()
            assert current(connection) in (None, ""), "ending the transaction also ends the name"
    finally:
        database.close()


def test_two_open_business_connections_keep_their_own_business(world: World) -> None:  # noqa: F811
    """Requests that run at the same time do not see each other's business."""
    first, second = business_id(world), str(uuid.uuid4())
    with world.database.business_connection(first) as one, world.database.business_connection(second) as two:
        assert (current(one), current(two)) == (first, second)


def test_memberships_list_the_account_s_business_under_its_own_setting(
    world: World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The business query is sent while the transaction acts for that business, and not at all for a stranger."""
    with tapped(world.database, monkeypatch) as seen:
        memberships = world.owners.memberships(world.owner)
        assert [m.slug for m in memberships] == [world.slug]
        assert seen == [("memberships select", business_id(world))]
        seen.clear()
        assert world.owners.memberships(str(uuid.uuid4())) == []
        assert seen == []


def test_sign_up_creates_the_business_under_its_own_identifier(
    world: World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Sign-up names the new business before each insert, and a second sign-up by the account is refused.

    The business is saved with its row, owner, service and hours. Each insert is sent while the transaction acts
    for the new business.
    """
    account = str(uuid.uuid4())
    try:
        with tapped(world.database, monkeypatch) as seen:
            created = world.owners.create_business(account, new("Scope Probe " + account[:8]))
            recorded = list(seen)
            seen.clear()
            with pytest.raises(ConflictError):
                world.owners.create_business(account, new("Scope Probe Again"))
            assert seen == [], "a refused sign-up inserts nothing"
        with world.database.connection() as connection:
            row = connection.execute(
                "SELECT b.id::text, (SELECT count(*) FROM services s WHERE s.business_id = b.id), "
                "(SELECT count(*) FROM weekly_hours h WHERE h.business_id = b.id), m.user_id::text "
                "FROM businesses b JOIN business_members m ON m.business_id = b.id WHERE b.slug = %s",
                (created.slug,),
            ).fetchone()
        assert row is not None
        assert uuid.UUID(row[0]) and row[1] == 1 and row[2] > 0 and row[3] == account
        assert {label for label, _ in recorded} == {
            "insert businesses",
            "insert business_members",
            "insert services",
            "insert weekly_hours",
        }
        assert recorded[0][0] == "insert businesses", "the business is the first thing saved"
        assert {setting for _, setting in recorded} == {row[0]}, "every insert acts for the new business"
    finally:
        # Found by the account, not by the assertions above, so a failed assertion still leaves nothing behind.
        with world.database.connection() as connection:
            owned = [
                str(r[0])
                for r in connection.execute(
                    "SELECT business_id FROM business_members WHERE user_id = %s", (account,)
                ).fetchall()
            ]
            connection.execute("DELETE FROM weekly_hours WHERE business_id = ANY(%s::uuid[])", (owned,))
            connection.execute("DELETE FROM services WHERE business_id = ANY(%s::uuid[])", (owned,))
            connection.execute("DELETE FROM business_members WHERE business_id = ANY(%s::uuid[])", (owned,))
            connection.execute("DELETE FROM businesses WHERE id = ANY(%s::uuid[])", (owned,))


def test_invitation_preview_and_accept_name_the_business_before_reading_it(
    shop: Shop,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Preview and accept name the invitation's business before the invitation query, the lock and each insert.

    An unknown secret is refused before any of those statements is sent.
    """
    with shop.database.connection() as connection:
        row = connection.execute("SELECT id::text FROM businesses WHERE slug = %s", (shop.slug,)).fetchone()
    assert row is not None
    wanted = str(row[0])
    address = f"scope-{uuid.uuid4().hex[:6]}@example.com"
    shop.team.invite(shop.owner, shop.slug, "Scope Staff", address)
    secret = link_secret(shop.mailer)
    with tapped(shop.database, monkeypatch) as seen:
        shop.team.preview(secret)
        assert seen == [("invitation select", wanted)]
        seen.clear()
        assert shop.team.accept(str(uuid.uuid4()), address, secret) == shop.slug
        labels = [label for label, _ in seen]
        assert labels[:2] == ["business lock", "invitation select"], "the business is locked first"
        assert "insert business_members" in labels
        assert {setting for _, setting in seen} == {wanted}, "every statement acts for the invitation's business"
        seen.clear()
        with pytest.raises(NotFoundError):
            shop.team.preview("not-a-real-secret")
        with pytest.raises(NotFoundError):
            shop.team.accept(str(uuid.uuid4()), address, "not-a-real-secret")
        assert seen == []
