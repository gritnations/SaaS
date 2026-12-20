"""Tests for the staff invitation address check (migration 0040), against a real PostgreSQL database.

Skipped unless ``BOOKING_TEST_DATABASE_URL`` is set. The database must have every migration applied, including 0040.

Most of these tests run the real team service as ``app_api`` with row security applying to it. The test connects as
the database owner, opens one transaction, takes BYPASSRLS away from ``app_api``, adds sample row policies, and
switches to ``app_api`` with ``SET LOCAL ROLE``. Nothing is granted: the lookup runs on the grant the migration
makes. The transaction is always rolled back, so the role and the policies never change for anyone else.

What these tests establish: the lookup answers true for a business owner's address, an accepted invitation and a
pending one that has not run out, false otherwise, and null for an address that is not in the stored form; only
``app_api`` may run it, even where the host grants new functions to other roles by default; with row security
applying, ``app_api`` acting for one business cannot read another's rows and the invitation check still finds the
conflict; a refused invitation saves nothing and sends nothing; and only the owner of the business gets as far as
the lookup.

What they do not establish: that businesses are kept apart on a deployed database. The policies here are samples for
three tables, not the product's policies, and the role is reached with ``SET ROLE`` and not with its own password.
The last two tests record gaps that this change does not close.
"""

import hashlib
import os
import secrets
import threading
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import psycopg
import pytest
from psycopg import errors
from test_app_api_role_postgres import ROLE, owner_connection  # noqa: F401
from test_manage_postgres import URL_ENV
from test_team_postgres import SITE, Shop, shop  # noqa: F401

from booking.notify import Notifier
from booking.owner import ConflictError, InvalidChangeError, PermissionDeniedError
from booking.service import NotFoundError
from booking.team import LINK_TAKEN, TeamService
from mail import Message
from postgres import Database, set_business

pytestmark = pytest.mark.skipif(not os.environ.get(URL_ENV), reason=f"{URL_ENV} is not set")

Connection = psycopg.Connection[Any]

LOOKUP = "app_private.staff_email_in_use"
MIGRATION = Path(__file__).resolve().parents[1] / "migrations" / "0040_staff_email_lookup.sql"
OTHER_ROLES = ("anon", "authenticated", "service_role")
NAMED = "NULLIF(current_setting('app.business_id', true), '')::uuid"
"""The business the transaction acts for, as a row policy reads it: null when it is not set or blank."""

POLICIES = {"businesses": "id", "business_members": "business_id", "team_invitations": "business_id"}
"""The tables the team service uses, with the column that says whose row it is."""


def run(connection: Any, statement: str) -> Any:
    """Run a statement built from this file's own constants, with no values from outside.

    Args:
        connection: A connection.
        statement: The statement.

    Returns:
        The cursor.
    """
    return connection.execute(statement.encode())


def address_of(label: str) -> str:
    """Make an address nothing else uses.

    Args:
        label: The start of it.

    Returns:
        The address, in lower case.
    """
    return f"{label}-{secrets.token_hex(5)}@example.com"


def answer(connection: Any, email: str | None) -> bool | None:
    """Ask the lookup.

    Args:
        connection: A connection inside its transaction.
        email: The address.

    Returns:
        Its answer.
    """
    rows: list[tuple[bool | None]] = connection.execute(f"SELECT {LOOKUP}(%s)", (email,)).fetchall()
    assert len(rows) == 1 and len(rows[0]) == 1
    return rows[0][0]


def add_invitation(
    connection: Any, business_id: str, email: str, status: str = "pending", expires: str = "1 day"
) -> None:
    """Save an invitation directly, in any state.

    Args:
        connection: A connection.
        business_id: The business.
        email: The address.
        status: Its status.
        expires: How long from now it runs out, as an interval.
    """
    used = status in ("accepted", "removed")
    connection.execute(
        "INSERT INTO team_invitations (business_id, email, name, token_hash, status, expires_at, accepted_by, "
        "accepted_at) VALUES (%s, %s, 'Invitee', %s, %s, now() + %s::interval, %s, CASE WHEN %s THEN now() END)",
        (
            business_id,
            email,
            hashlib.sha256(secrets.token_bytes(16)).digest(),
            status,
            expires,
            str(uuid.uuid4()) if used else None,
            used,
        ),
    )


def set_owner_address(connection: Any, business_id: str, email: str) -> None:
    """Change a business owner's sign-in address.

    Args:
        connection: The database owner's connection.
        business_id: The business.
        email: The address.
    """
    connection.execute("UPDATE businesses SET account_email = %s WHERE id = %s::uuid", (email, business_id))


class Counting:
    """A connection that counts the calls to the lookup and passes everything on."""

    def __init__(self, connection: Connection, database: "LockedDatabase") -> None:
        """Wrap a connection.

        Args:
            connection: The real connection.
            database: Where the count is kept.
        """
        self._connection = connection
        self._database = database

    def execute(self, query: Any, *arguments: Any, **keywords: Any) -> Any:
        """Count the statement if it calls the lookup, then run it.

        Args:
            query: The statement.
            *arguments: Passed on.
            **keywords: Passed on.

        Returns:
            What the real connection returns.
        """
        if LOOKUP in str(query):
            self._database.asked += 1
        return self._connection.execute(query, *arguments, **keywords)

    def __getattr__(self, name: str) -> Any:
        """Pass everything else to the real connection.

        Args:
            name: The attribute.

        Returns:
            The real connection's attribute.
        """
        return getattr(self._connection, name)


class LockedDatabase(Database):
    """A database boundary that runs as ``app_api`` with row security applying, inside one rolled-back transaction.

    Each ``connection()`` block is a savepoint that starts with no business named, as a new transaction would.

    Attributes:
        asked: How many times the lookup was called.
    """

    def __init__(self, owner: Connection) -> None:
        """Prepare the open transaction: no bypass for the role, and sample policies.

        Args:
            owner: The database owner's connection. The caller rolls it back.
        """
        self._owner = owner
        self.asked = 0
        run(owner, f"ALTER ROLE {ROLE} NOBYPASSRLS")
        for table, column in POLICIES.items():
            own_row = f"({column} = {NAMED})"
            run(owner, f"CREATE POLICY sample ON {table} FOR ALL TO {ROLE} USING {own_row} WITH CHECK {own_row}")

    @contextmanager
    def connection(self) -> Iterator[Any]:
        """Run a block as the limited role.

        Yields:
            The connection, counting calls to the lookup.
        """
        try:
            with self._owner.transaction():
                self._owner.execute("SELECT set_config('app.business_id', '', true)")
                run(self._owner, f"SET LOCAL ROLE {ROLE}")
                yield Counting(self._owner, self)
        finally:
            self._owner.execute("RESET ROLE")


class Outbox(Notifier):
    """Keeps the emails instead of sending them. Recording them is left out: it has no row policy in these tests.

    Attributes:
        sent: The emails.
    """

    def __init__(self) -> None:
        """Create the outbox."""
        self.sent: list[Message] = []

    def owner_notice(self, business_id: str, kind: str, message: Message, role: str = "owner") -> Any:
        """Keep an email.

        Args:
            business_id: The business.
            kind: The email's kind.
            message: The email.
            role: Who it goes to.

        Returns:
            ``sent``.
        """
        self.sent.append(message)
        return "sent"


class Locked:
    """The shop's two businesses, with row security applying to the team service.

    Attributes:
        shop: The businesses and accounts.
        owner: The database owner's connection, which sees everything.
        database: The boundary the service uses.
        team: The team service.
        outbox: What it emailed.
    """

    def __init__(self, shop: Shop, owner: Connection) -> None:  # noqa: F811
        """Build the service on the locked boundary. Both businesses get the Pro plan.

        Args:
            shop: The businesses.
            owner: The database owner's connection.
        """
        self.shop = shop
        self.owner = owner
        owner.execute("UPDATE businesses SET plan = 'pro' WHERE id = ANY(%s::uuid[])", (shop.ids,))
        self.database = LockedDatabase(owner)
        self.outbox = Outbox()
        self.team = TeamService(self.database, self.outbox, SITE)

    def counts(self) -> tuple[int, int, int]:
        """Count what an invitation could leave behind.

        Returns:
            The invitations and the members of both businesses, and the emails.
        """
        row: Any = self.owner.execute(
            "SELECT (SELECT count(*) FROM team_invitations WHERE business_id = ANY(%s::uuid[])), "
            "(SELECT count(*) FROM business_members WHERE business_id = ANY(%s::uuid[]))",
            (self.shop.ids, self.shop.ids),
        ).fetchone()
        return int(row[0]), int(row[1]), len(self.outbox.sent)


@pytest.fixture
def locked(shop: Shop, owner_connection: Connection) -> Locked:  # noqa: F811
    """Give the team service a role that row security applies to.

    Args:
        shop: The businesses. They are deleted after the transaction here is rolled back.
        owner_connection: The database owner's connection, rolled back afterwards.

    Returns:
        The locked service.
    """
    return Locked(shop, owner_connection)


# What the lookup answers.


@pytest.mark.parametrize(
    ("status", "expires", "expected"),
    [
        ("pending", "1 day", True),
        ("pending", "1 microsecond", True),
        ("pending", "0", False),
        ("pending", "-1 day", False),
        ("accepted", "1 day", True),
        ("accepted", "-1 day", True),
        ("cancelled", "1 day", False),
        ("removed", "1 day", False),
    ],
)
def test_the_answer_for_each_state_of_an_invitation(
    shop: Shop,  # noqa: F811
    owner_connection: Connection,  # noqa: F811
    status: str,
    expires: str,
    expected: bool,
) -> None:
    """Accepted counts whatever its date; pending counts until the very moment it runs out; the rest never count.

    The clock stands still inside a transaction, so the moment itself is tested exactly.
    """
    address = address_of("state")
    add_invitation(owner_connection, shop.ids[1], address, status, expires)
    run(owner_connection, f"SET LOCAL ROLE {ROLE}")
    assert answer(owner_connection, address) is expected


def test_an_owner_address_counts_and_an_unused_one_does_not(
    shop: Shop,  # noqa: F811
    owner_connection: Connection,  # noqa: F811
) -> None:
    """A business owner's sign-in address counts however it was saved; an address nothing holds does not."""
    address = address_of("owner")
    set_owner_address(owner_connection, shop.ids[1], address.upper())
    run(owner_connection, f"SET LOCAL ROLE {ROLE}")
    assert answer(owner_connection, address) is True
    assert answer(owner_connection, address_of("unused")) is False


def test_an_old_invitation_does_not_hide_one_that_counts(
    shop: Shop,  # noqa: F811
    owner_connection: Connection,  # noqa: F811
) -> None:
    """An address withdrawn, removed and expired at one business but accepted at another is in use."""
    address = address_of("mixed")
    add_invitation(owner_connection, shop.ids[0], address, "cancelled")
    add_invitation(owner_connection, shop.ids[0], address, "removed")
    add_invitation(owner_connection, shop.ids[0], address, "pending", "-1 day")
    assert answer(owner_connection, address) is False
    add_invitation(owner_connection, shop.ids[1], address, "accepted")
    assert answer(owner_connection, address) is True


def test_an_address_not_in_the_stored_form_gets_no_decision(
    shop: Shop,  # noqa: F811
    owner_connection: Connection,  # noqa: F811
) -> None:
    """No address, a blank, white space, capitals or a wrong length answer null, for an address in use or not."""
    address = address_of("form")
    add_invitation(owner_connection, shop.ids[1], address)
    run(owner_connection, f"SET LOCAL ROLE {ROLE}")
    assert answer(owner_connection, address) is True
    for bad in (None, "", "   ", "a@", f" {address}", f"{address} ", address.upper(), "a" * 243 + "@example.com"):
        assert answer(owner_connection, bad) is None, repr(bad)
    unused = address_of("form-unused")
    assert answer(owner_connection, unused) is False
    for space in " \t\n\r\v\f":
        for held in (address, unused):
            for bad in (space + held, held + space, held.replace("@", space + "@")):
                assert answer(owner_connection, bad) is None, repr(bad)
    assert answer(owner_connection, "a" * 242 + "@example.com") is False, "254 characters is allowed"


# Who may run it.


def test_the_function_is_the_one_intended(owner_connection: Connection) -> None:  # noqa: F811
    """One version, one text argument, one boolean back, read only, the table owner's rights, an empty search path."""
    rows = owner_connection.execute(
        "SELECT pg_get_function_identity_arguments(p.oid), p.prorettype::regtype::text, p.proretset, "
        "p.provolatile::text, p.prosecdef, p.proconfig, "
        "p.proowner = (SELECT relowner FROM pg_class WHERE oid = 'public.businesses'::regclass) "
        "FROM pg_proc p WHERE p.proname = 'staff_email_in_use'"
    ).fetchall()
    assert rows == [("p_email text", "boolean", False, "s", True, ['search_path=""'], True)]


def create_missing_roles(connection: Connection) -> None:
    """Create the hosting provider's roles that this database lacks, inside the test's transaction.

    Args:
        connection: The owner's connection.
    """
    for role in OTHER_ROLES:
        if connection.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)).fetchone() is None:
            run(connection, f"CREATE ROLE {role} NOLOGIN")


def may_run(connection: Connection, role: str, function: str = f"{LOOKUP}(text)") -> bool:
    """Say whether a role may run a function, directly, by inheritance or through PUBLIC.

    Args:
        connection: The owner's connection.
        role: The role.
        function: The function.

    Returns:
        The answer.
    """
    row: Any = connection.execute("SELECT has_function_privilege(%s, %s, 'EXECUTE')", (role, function)).fetchone()
    return bool(row[0])


def assert_only_the_web_role_may_run_it(connection: Connection) -> None:
    """Check the right to run the lookup, by asking and by trying.

    Args:
        connection: The owner's connection.
    """
    assert may_run(connection, ROLE)
    for role in (*OTHER_ROLES, "public"):
        assert not may_run(connection, role), role
    for role in OTHER_ROLES:
        with pytest.raises(errors.InsufficientPrivilege), connection.transaction():
            run(connection, f"SET LOCAL ROLE {role}")
            answer(connection, "someone@example.com")


def test_only_the_web_role_may_run_it(owner_connection: Connection) -> None:  # noqa: F811
    """PUBLIC and the hosting provider's roles are refused; ``app_api`` runs it on the migration's grant alone."""
    create_missing_roles(owner_connection)
    assert_only_the_web_role_may_run_it(owner_connection)


def test_default_grants_of_the_host_do_not_open_it(owner_connection: Connection) -> None:  # noqa: F811
    """Where every new function is granted to the provider's roles, the migration still leaves only ``app_api``.

    The roles may also use the schema here, so it is the function's own rights that refuse them.
    """
    create_missing_roles(owner_connection)
    names = ", ".join(OTHER_ROLES)
    run(owner_connection, f"DROP FUNCTION {LOOKUP}(text)")
    run(owner_connection, "DELETE FROM schema_migrations WHERE version = '0040_staff_email_lookup'")
    run(owner_connection, f"GRANT USAGE ON SCHEMA app_private TO {names}")
    run(owner_connection, f"ALTER DEFAULT PRIVILEGES GRANT EXECUTE ON FUNCTIONS TO {names}")
    run(owner_connection, "CREATE FUNCTION app_private.control() RETURNS int LANGUAGE sql AS 'SELECT 1'")
    for role in OTHER_ROLES:
        assert may_run(owner_connection, role, "app_private.control()"), "the default grant is in force"
    owner_connection.execute(MIGRATION.read_bytes())
    assert_only_the_web_role_may_run_it(owner_connection)


# With row security applying.


def test_the_role_under_test_is_the_web_role_without_the_bypass(locked: Locked) -> None:
    """The statements run as ``app_api``, which here neither skips row security nor is a superuser or an owner."""
    with locked.database.connection() as connection:
        row = connection.execute(
            "SELECT current_user::text, rolbypassrls, rolsuper, "
            "(SELECT count(*) FROM pg_class WHERE relowner = r.oid) FROM pg_roles r WHERE rolname = current_user"
        ).fetchone()
    assert row == (ROLE, False, False, 0)


def test_the_lookup_finds_what_the_role_cannot_read(locked: Locked) -> None:
    """Acting for A, the role reads A's rows, none of B's, and still learns that B's addresses are in use."""
    a, b = locked.shop.ids
    mine, theirs, their_owner = address_of("mine"), address_of("theirs"), address_of("their-owner")
    add_invitation(locked.owner, a, mine)
    add_invitation(locked.owner, b, theirs)
    set_owner_address(locked.owner, b, their_owner)
    by_address = "SELECT count(*) FROM team_invitations WHERE email = %s"
    with locked.database.connection() as connection:
        set_business(connection, a)
        for table, column in POLICIES.items():
            assert run(connection, f"SELECT DISTINCT {column}::text FROM {table}").fetchall() == [(a,)], table
        assert connection.execute(by_address, (mine,)).fetchone() == (1,)
        assert connection.execute(by_address, (theirs,)).fetchone() == (0,)
        assert answer(connection, theirs) is True
        assert answer(connection, their_owner) is True
        assert answer(connection, address_of("unused")) is False
        assert connection.execute(by_address, (theirs,)).fetchone() == (0,), "asking opens nothing"
        with pytest.raises(errors.InsufficientPrivilege), connection.transaction():
            add_invitation(connection, b, address_of("planted"))


@pytest.mark.parametrize("named", [None, ""])
def test_no_business_named_means_no_rows(locked: Locked, named: str | None) -> None:
    """With nothing or a blank named, the tables show nothing, before and after asking the lookup."""
    theirs = address_of("theirs")
    add_invitation(locked.owner, locked.shop.ids[1], theirs)
    with locked.database.connection() as connection:
        if named is None:
            connection.execute("RESET app.business_id")
        for _ in range(2):
            for table in POLICIES:
                assert run(connection, f"SELECT count(*) FROM {table}").fetchone() == (0,), table
            assert answer(connection, theirs) is True
        with pytest.raises(errors.InsufficientPrivilege), connection.transaction():
            add_invitation(connection, locked.shop.ids[0], address_of("planted"))


def test_an_unused_address_is_invited_joins_and_is_removed(locked: Locked) -> None:
    """The whole path works with row security applying, and a removed person can then be invited elsewhere."""
    a, team = locked.shop, locked.team
    address = address_of("sam")
    pending, sent = team.invite(a.owner, a.slug, "Sam Staff", f"  {address.upper()} ")
    assert (pending.email, sent, [m.to for m in locked.outbox.sent]) == (address, True, [address])
    secret = locked.outbox.sent[0].text.split("/join/#", 1)[1].split()[0]
    assert team.preview(secret).email == address
    assert team.accept(str(uuid.uuid4()), address, secret) == a.slug
    with pytest.raises(ConflictError, match=LINK_TAKEN):
        team.invite(a.other_owner, a.other_slug, "Sam Elsewhere", address)
    team.remove_member(a.owner, a.slug, team.team(a.owner, a.slug).staff[0].member_id)
    team.invite(a.other_owner, a.other_slug, "Sam Elsewhere", address)


@pytest.mark.parametrize("held_as", ["owner", "pending", "accepted"])
def test_an_address_of_another_business_is_refused_and_leaves_nothing(locked: Locked, held_as: str) -> None:
    """B's owner, B's open invitation and B's staff are each refused to A, with nothing saved and nothing sent."""
    address = address_of(held_as)
    if held_as == "owner":
        set_owner_address(locked.owner, locked.shop.ids[1], address)
    else:
        add_invitation(locked.owner, locked.shop.ids[1], address, held_as)
    before = locked.counts()
    with pytest.raises(ConflictError) as refused:
        locked.team.invite(locked.shop.owner, locked.shop.slug, "Sam Staff", address)
    assert str(refused.value) == LINK_TAKEN
    assert locked.counts() == before
    assert locked.database.asked == 1


@pytest.mark.parametrize("ended", ["expired", "cancelled", "removed"])
def test_an_address_another_business_no_longer_holds_is_invited(locked: Locked, ended: str) -> None:
    """An invitation at B that ran out, was withdrawn or whose person was removed does not stop A."""
    address = address_of(ended)
    if ended == "expired":
        add_invitation(locked.owner, locked.shop.ids[1], address, "pending", "-1 second")
    else:
        add_invitation(locked.owner, locked.shop.ids[1], address, ended)
    assert locked.team.invite(locked.shop.owner, locked.shop.slug, "Sam Staff", address)[1] is True


def test_the_messages_for_the_owner_s_own_business_are_unchanged(locked: Locked) -> None:
    """The owner's own address and a repeat at the same business keep their own messages, without the lookup."""
    a, team = locked.shop, locked.team
    mine = address_of("mine")
    set_owner_address(locked.owner, a.ids[0], mine)
    with pytest.raises(ConflictError) as own:
        team.invite(a.owner, a.slug, "Myself", mine)
    assert str(own.value) == "That is your own address. Invite your staff member's address."
    address = address_of("sam")
    team.invite(a.owner, a.slug, "Sam Staff", address)
    assert locked.database.asked == 1
    with pytest.raises(ConflictError) as again:
        team.invite(a.owner, a.slug, "Sam Again", address)
    assert str(again.value) == "That address has already been invited. Send the invitation again instead."
    assert locked.database.asked == 1


def test_only_the_owner_gets_as_far_as_the_lookup(locked: Locked) -> None:
    """Staff, another business's owner and a stranger get one answer for a used and an unused address, and the
    lookup is never asked. Nor is it asked for a business whose plan has no staff."""
    a, team = locked.shop, locked.team
    staff = str(uuid.uuid4())
    locked.owner.execute(
        "INSERT INTO business_members (business_id, user_id, role, display_name) VALUES (%s, %s, 'staff', 'Sam')",
        (a.ids[0], staff),
    )
    used = address_of("used")
    add_invitation(locked.owner, a.ids[1], used)
    before = locked.counts()
    for account, refusal in (
        (staff, PermissionDeniedError),
        (a.other_owner, NotFoundError),
        (str(uuid.uuid4()), NotFoundError),
    ):
        messages = set()
        for address in (used, address_of("unused")):
            with pytest.raises(refusal) as refused:
                team.invite(account, a.slug, "Probe", address)
            messages.add(str(refused.value))
        assert len(messages) == 1
    locked.owner.execute("UPDATE businesses SET plan = 'free' WHERE id = %s::uuid", (a.ids[0],))
    with pytest.raises(InvalidChangeError):
        team.invite(a.owner, a.slug, "Probe", used)
    assert locked.database.asked == 0
    assert locked.counts() == before


@pytest.mark.parametrize("bad", ["", "  ", "a@", "a" * 250 + "@example.com"])
def test_an_address_the_lookup_cannot_check_is_refused(locked: Locked, bad: str) -> None:
    """No decision is never taken as "not in use": the service refuses and leaves nothing."""
    before = locked.counts()
    with pytest.raises(InvalidChangeError, match="valid email"):
        locked.team.invite(locked.shop.owner, locked.shop.slug, "Sam Staff", bad)
    assert locked.counts() == before


# Gaps this change does not close.


def open_invitations(shop: Shop, address: str) -> int:  # noqa: F811
    """Count the invitations for an address that can still be accepted, across every business.

    Args:
        shop: The shop.
        address: The address.

    Returns:
        The number.
    """
    with shop.database.connection() as connection:
        row: Any = connection.execute(
            "SELECT count(*) FROM team_invitations WHERE email = %s AND status = 'pending' AND expires_at > now()",
            (address,),
        ).fetchone()
    return int(row[0])


def test_known_gap_sending_an_expired_invitation_again_does_not_check_the_address(shop: Shop) -> None:  # noqa: F811
    """RECORDED GAP, not wanted behaviour: both businesses end up with an open invitation for one address.

    A's invitation runs out, B then invites the address, and A sends its own again. Sending again does not repeat
    the check. The change that closes this must turn this test round.
    """
    with shop.database.connection() as connection:
        connection.execute("UPDATE businesses SET plan = 'pro' WHERE slug = %s", (shop.other_slug,))
    address = address_of("resend")
    pending, _ = shop.team.invite(shop.owner, shop.slug, "Sam Staff", address)
    with shop.database.connection() as connection:
        connection.execute(
            "UPDATE team_invitations SET expires_at = now() - interval '1 hour', sent_at = now() - interval '2 hours' "
            "WHERE id::text = %s",
            (pending.invitation_id,),
        )
    shop.team.invite(shop.other_owner, shop.other_slug, "Sam Elsewhere", address)
    shop.team.resend(shop.owner, shop.slug, pending.invitation_id)
    assert open_invitations(shop, address) == 2


def test_known_gap_two_businesses_inviting_at_once_both_succeed(
    shop: Shop,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """RECORDED GAP, not wanted behaviour: both businesses pass the check before either has saved.

    Each locks only its own business. The two are held just after the check until both have passed it. The change
    that closes this must turn this test round.
    """
    with shop.database.connection() as connection:
        connection.execute("UPDATE businesses SET plan = 'pro' WHERE slug = %s", (shop.other_slug,))
    address = address_of("race")
    gate = threading.Barrier(2, timeout=20)
    places = TeamService._open_places

    def wait_then_count(connection: Connection, business_id: str, besides: str | None = None) -> int:
        """Wait for the other business to pass the check too.

        Args:
            connection: Passed on.
            business_id: Passed on.
            besides: Passed on.

        Returns:
            The places taken.
        """
        gate.wait()
        return places(connection, business_id, besides)

    monkeypatch.setattr(TeamService, "_open_places", staticmethod(wait_then_count))
    results: list[str] = []

    def invite(account: str, slug: str) -> None:
        """Invite the address and note what happened.

        Args:
            account: The owner.
            slug: The business.
        """
        try:
            shop.team.invite(account, slug, "Sam Staff", address)
            results.append("invited")
        except Exception as exc:  # noqa: BLE001 (reported by the assertion below)
            results.append(type(exc).__name__)

    pairs = ((shop.owner, shop.slug), (shop.other_owner, shop.other_slug))
    threads = [threading.Thread(target=invite, args=pair) for pair in pairs]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert results == ["invited", "invited"]
    assert open_invitations(shop, address) == 2
