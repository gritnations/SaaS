"""The upgrade from 0039 with two businesses already present, then the checks under real, limited logins.

Skipped unless ``UPGRADE_TEST_SERVER_URL`` is set: a superuser's connection to a fresh, disposable PostgreSQL server.
``scripts/upgrade_check.sh`` starts one in a container, runs this file and fails if anything is skipped. A server that
already has ``app_api`` is refused, so this can never run against a database in use.

Four logins, each with its own password and its own connections. No test uses ``SET ROLE``.

    * The server's superuser creates the migration login and the hosting provider's roles, and does nothing else.
    * ``upgrade_migrator`` applies the migrations, adds the records and the sample policies. Like the owner on the
      hosting provider it is not a superuser. It is used for setup, to count rows, and as a control.
    * ``app_api``, the API's login, runs the application checks. It still skips row security.
    * ``isolation_check`` runs the paired checks. It has the rights of ``app_api``, owns nothing, does not skip row
      security, and may not switch to ``app_api``.

What these tests establish: 0040 and what follows it apply to a database at 0039 that holds two businesses, and
change none of their rows; the team service works as ``app_api``; and with row security applying, each business reads
and changes its own rows and none of the other's, while the lookup still reports that the other business holds an
address.

What they do not establish: that businesses are kept apart on a deployed database. The migrations hold no row policy
for ``app_api`` yet, so the policies here are samples for three tables, and ``app_api`` itself still skips row security.
"""

import os
import secrets
import shutil
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import psycopg
import pytest
from psycopg import errors, sql
from psycopg.conninfo import make_conninfo
from test_staff_email_lookup_postgres import POLICIES, Outbox, add_invitation, address_of, answer, run
from test_team_postgres import SITE

from booking.owner import ConflictError
from booking.service import NotFoundError
from booking.team import LINK_TAKEN, TeamService
from postgres import Database, DatabaseSettings, set_business
from scripts import migrate

URL_ENV = "UPGRADE_TEST_SERVER_URL"

pytestmark = pytest.mark.skipif(not os.environ.get(URL_ENV), reason=f"{URL_ENV} is not set")

FIRST_NEW = 40
"""The migration under test. Everything before it is applied first, then the records are added."""

DATABASE = "upgrade_check"
MIGRATOR = "upgrade_migrator"
API = "app_api"
ISOLATED = "isolation_check"
HOST_ROLES = ("anon", "authenticated", "service_role")
CLOSED = ("bookings", "services", "weekly_hours")
"""Tables with records and no policy for this login: when row security applies to it, it sees nothing in them."""
ADDED: dict[str, list[str]] = {
    "booking_payments": [],
    "refund_obligations": [],
    "refund_history": [],
    "retained_payment_notices": [],
    "refund_gate": ["(t,legacy)"],
    "google_account_claims": [],
}
"""The tables that migrations after 0040 add, and what they hold right after the upgrade."""


@dataclass(frozen=True)
class Business:
    """One of the two businesses that exist before the upgrade.

    Attributes:
        id: Its identifier.
        slug: Its public identifier.
        account: Its owner's account.
        held: The addresses it holds, by how it holds them.
        free: Addresses it no longer holds, by why.
    """

    id: str
    slug: str
    account: str
    held: dict[str, str]
    free: dict[str, str]


@dataclass(frozen=True)
class Upgraded:
    """The upgraded database and the logins to it.

    Attributes:
        urls: A connection string for each login. They hold passwords, so they are left out of ``repr()``.
        a: The first business.
        b: The second business.
        before: Every table's rows at 0039.
        after: Every table's rows right after the upgrade.
        ledger: The ledger at 0039 and after the upgrade.
        lookup_before: Whether the lookup existed at 0039.
    """

    urls: dict[str, str] = field(repr=False)
    a: Business
    b: Business
    before: dict[str, list[str]]
    after: dict[str, list[str]]
    ledger: tuple[list[str], list[str]]
    lookup_before: bool

    def connect(self, login: str) -> psycopg.Connection[Any]:
        """Open a connection with a login's own password.

        Args:
            login: The login.

        Returns:
            The connection.
        """
        return psycopg.connect(self.urls[login])

    def both_ways(self) -> tuple[tuple[Business, Business], tuple[Business, Business]]:
        """Pair the businesses.

        Returns:
            Each business with the other one.
        """
        return (self.a, self.b), (self.b, self.a)


def seed(connection: psycopg.Connection[Any], label: str) -> Business:
    """Add one business with an owner, a service, opening hours, a booking and invitations in every state.

    Args:
        connection: The migration login's connection.
        label: Which business.

    Returns:
        The business.
    """
    held = {state: address_of(f"{label}-{state}") for state in ("owner", "pending", "accepted")}
    free = {state: address_of(f"{label}-{state}") for state in ("expired", "cancelled", "removed")}
    slug, account = f"upgrade-{label}", str(uuid.uuid4())
    row: Any = connection.execute(
        "INSERT INTO businesses (slug, name, notice_minutes, plan, account_email, contact_email) "
        "VALUES (%s, 'Upgrade Test', 0, 'pro', %s, 'desk@example.com') RETURNING id::text",
        (slug, held["owner"]),
    ).fetchone()
    business_id = str(row[0])
    connection.execute(
        "INSERT INTO business_members (business_id, user_id, role, display_name) VALUES (%s, %s, 'owner', 'Owner')",
        (business_id, account),
    )
    connection.execute(
        "INSERT INTO weekly_hours (business_id, weekday, start_time, end_time) VALUES (%s, 1, '08:00', '20:00')",
        (business_id,),
    )
    connection.execute(
        "WITH s AS (INSERT INTO services (business_id, slug, name, duration_minutes, price_minor) "
        "VALUES (%(id)s, 'hour', 'Hour', 60, 0) RETURNING id) "
        "INSERT INTO bookings (business_id, service_id, reference, customer_name, customer_email, starts_at, ends_at, "
        "blocked_until, status, price_minor, manage_token_hash) "
        "SELECT %(id)s, id, %(ref)s, 'Pat Customer', 'pat@example.com', now() + interval '3 days', "
        "now() + interval '3 days 1 hour', now() + interval '3 days 1 hour', 'confirmed', 0, %(token)s FROM s",
        {"id": business_id, "ref": f"UPGRADE00{label.upper()}", "token": secrets.token_bytes(32)},
    )
    for state in ("pending", "accepted"):
        add_invitation(connection, business_id, held[state], state)
    for state, address in free.items():
        status, expires = ("pending", "-1 day") if state == "expired" else (state, "1 day")
        add_invitation(connection, business_id, address, status, expires)
    # Older than a day, so they do not count towards the daily limit on invitations.
    connection.execute(
        "UPDATE team_invitations SET created_at = now() - interval '3 days' WHERE business_id = %s::uuid",
        (business_id,),
    )
    return Business(business_id, slug, account, held, free)


def every_row(connection: psycopg.Connection[Any]) -> dict[str, list[str]]:
    """Read every row of every table except the ledger.

    Args:
        connection: The migration login's connection.

    Returns:
        Each table's rows as sorted text.
    """
    names = connection.execute("SELECT tablename FROM pg_tables WHERE schemaname = 'public'").fetchall()
    return {
        name: sorted(
            row[0] for row in connection.execute(sql.SQL("SELECT t::text FROM {} t").format(sql.Identifier(name)))
        )
        for (name,) in names
        if name != "schema_migrations"
    }


def versions(connection: psycopg.Connection[Any]) -> list[str]:
    """Read the ledger.

    Args:
        connection: The migration login's connection.

    Returns:
        The versions, in order.
    """
    return [row[0] for row in connection.execute("SELECT version FROM schema_migrations ORDER BY version")]


def add_sample_policies(connection: psycopg.Connection[Any]) -> None:
    """Add one policy to each table the team service uses: a row belongs to the business the transaction names.

    Args:
        connection: The migration login's connection.
    """
    for table, column in POLICIES.items():
        own = f"({column} = NULLIF(current_setting('app.business_id', true), '')::uuid)"
        run(connection, f"CREATE POLICY sample ON {table} FOR ALL TO {API} USING {own} WITH CHECK {own}")


@pytest.fixture(scope="module")
def upgraded(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Upgraded]:
    """Build the database at 0039, add two businesses, apply what is new, and create the logins.

    Args:
        tmp_path_factory: Where to put the copy of the older migrations.

    Yields:
        The upgraded database.
    """
    server = DatabaseSettings.from_env({"DATABASE_URL": os.environ[URL_ENV]}).conninfo
    passwords = {login: secrets.token_hex(24) for login in (MIGRATOR, API, ISOLATED)}
    urls = {
        login: make_conninfo(server, user=login, password=word, dbname=DATABASE) for login, word in passwords.items()
    }
    with psycopg.connect(server, autocommit=True) as superuser:
        found = superuser.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (API,)).fetchone()
        assert found is None, "This server has been used before. Start a fresh one."
        for role in HOST_ROLES:
            run(superuser, f"CREATE ROLE {role} NOLOGIN")
        superuser.execute(
            sql.SQL("CREATE ROLE {} LOGIN NOSUPERUSER CREATEROLE BYPASSRLS PASSWORD {}").format(
                sql.Identifier(MIGRATOR), sql.Literal(passwords[MIGRATOR])
            )
        )
        run(superuser, f"CREATE DATABASE {DATABASE} OWNER {MIGRATOR}")

    older = tmp_path_factory.mktemp("older")
    for migration in migrate.discover(migrate.DEFAULT_DIRECTORY):
        if migration.number < FIRST_NEW:
            shutil.copy(migration.path, older)
    environment = {migrate.URL_ENV: urls[MIGRATOR]}
    with psycopg.connect(urls[MIGRATOR], autocommit=True) as migrator:
        names = ", ".join(HOST_ROLES)
        run(migrator, f"GRANT USAGE ON SCHEMA public TO {names}")
        for kind in ("TABLES", "FUNCTIONS", "SEQUENCES"):
            run(migrator, f"ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT ALL ON {kind} TO {names}")
        assert migrate.main(["--dir", str(older)], environment) == 0
        a, b = seed(migrator, "a"), seed(migrator, "b")
        before, ledger_before = every_row(migrator), versions(migrator)
        row: Any = migrator.execute("SELECT to_regproc('app_private.staff_email_in_use') IS NOT NULL").fetchone()
        assert migrate.main([], environment) == 0
        after, ledger_after = every_row(migrator), versions(migrator)

        migrator.execute(sql.SQL("ALTER ROLE {} PASSWORD {}").format(sql.Identifier(API), sql.Literal(passwords[API])))
        migrator.execute(
            sql.SQL("CREATE ROLE {} LOGIN NOSUPERUSER NOBYPASSRLS PASSWORD {}").format(
                sql.Identifier(ISOLATED), sql.Literal(passwords[ISOLATED])
            )
        )
        run(migrator, f"GRANT {API} TO {ISOLATED} WITH INHERIT TRUE, SET FALSE")
        add_sample_policies(migrator)
    yield Upgraded(urls, a, b, before, after, (ledger_before, ledger_after), bool(row[0]))


@pytest.fixture(params=[API, ISOLATED])
def service(upgraded: Upgraded, request: pytest.FixtureRequest) -> Iterator[tuple[TeamService, Outbox]]:
    """Build the team service, once on each limited login.

    Args:
        upgraded: The upgraded database.
        request: Names the login.

    Yields:
        The service and what it emailed.
    """
    database = Database(DatabaseSettings.from_env({"DATABASE_URL": upgraded.urls[request.param]}))
    outbox = Outbox()
    try:
        yield TeamService(database, outbox, SITE), outbox
    finally:
        database.close()


# The upgrade, read by the migration login.


def test_the_upgrade_runs_from_0039_and_changes_no_row(upgraded: Upgraded) -> None:
    """The lookup is absent at 0039; the upgrade records the new files only and leaves every record as it was."""
    before, after = upgraded.ledger
    assert (len(before), before[-1]) == (FIRST_NEW - 1, "0039_grant_signed_in_lookups")
    assert after[: len(before)] == before
    assert after[FIRST_NEW - 1] == "0040_staff_email_lookup"
    assert upgraded.lookup_before is False
    for table in (*POLICIES, *CLOSED):
        for business in (upgraded.a, upgraded.b):
            assert any(business.id in row for row in upgraded.before[table]), f"{table} held {business.slug}"
    assert upgraded.after == upgraded.before | ADDED


# Who the checks run as.


@pytest.mark.parametrize(("login", "bypasses"), [(API, True), (ISOLATED, False)])
def test_the_checks_run_under_a_login_that_is_not_the_owner(upgraded: Upgraded, login: str, bypasses: bool) -> None:
    """Each login signed in as itself, is no superuser and owns nothing. Row security applies to one of them only."""
    with upgraded.connect(login) as connection:
        row = connection.execute(
            "SELECT session_user::text, current_user::text, rolsuper, rolcreaterole, rolbypassrls, "
            "(SELECT count(*) FROM pg_class WHERE relowner = r.oid), "
            "(SELECT count(*) FROM pg_proc WHERE proowner = r.oid) FROM pg_roles r WHERE rolname = session_user"
        ).fetchone()
        assert row == (login, login, False, False, bypasses, 0, 0)
        for table in (*POLICIES, *CLOSED):
            active = connection.execute("SELECT row_security_active(%s::regclass)", (table,)).fetchone()
            assert active == (not bypasses,), table


def test_the_isolation_login_cannot_switch_to_a_role_that_skips_row_security(upgraded: Upgraded) -> None:
    """It has the API's rights but may not become ``app_api`` or the migration login."""
    for role in (API, MIGRATOR):
        with upgraded.connect(ISOLATED) as connection, pytest.raises(errors.InsufficientPrivilege):
            run(connection, f"SET ROLE {role}")


@pytest.mark.parametrize("login", [MIGRATOR, API])
def test_control_a_login_that_skips_row_security_sees_both_businesses(upgraded: Upgraded, login: str) -> None:
    """CONTROL: the rows are there to be leaked. These logins see them, so they cannot prove that rows are kept apart."""
    with upgraded.connect(login) as connection:
        set_business(connection, upgraded.a.id)
        for table, column in POLICIES.items():
            rows = run(connection, f"SELECT DISTINCT {column}::text FROM {table}").fetchall()
            assert {row[0] for row in rows} >= {upgraded.a.id, upgraded.b.id}, table


# The paired checks, with row security applying.


def test_each_business_reads_its_own_rows_and_none_of_the_other_s(upgraded: Upgraded) -> None:
    """A sees A and not B, B sees B and not A, in each table, also when it asks for the other by name."""
    with upgraded.connect(ISOLATED) as connection:
        for mine, theirs in upgraded.both_ways():
            set_business(connection, mine.id)
            for table, column in POLICIES.items():
                rows = run(connection, f"SELECT DISTINCT {column}::text FROM {table}").fetchall()
                assert rows == [(mine.id,)], table
                statement = f"SELECT count(*) FROM {table} WHERE {column} = %s::uuid"
                assert connection.execute(statement.encode(), (theirs.id,)).fetchone() == (0,), table


def test_each_business_changes_its_own_rows_and_none_of_the_other_s(upgraded: Upgraded) -> None:
    """The same update reaches a business's own invitations and none of the other's; planting or moving one fails."""
    rename = "UPDATE team_invitations SET name = 'Changed' WHERE business_id = %s::uuid"
    for mine, theirs in upgraded.both_ways():
        with upgraded.connect(ISOLATED) as connection:
            set_business(connection, mine.id)
            assert connection.execute(rename, (mine.id,)).rowcount >= 5, "control: the update reaches its own rows"
            assert connection.execute(rename, (theirs.id,)).rowcount == 0
            add_invitation(connection, mine.id, address_of("own"))
            with pytest.raises(errors.InsufficientPrivilege, match="row-level security"), connection.transaction():
                add_invitation(connection, theirs.id, address_of("planted"))
            removed = connection.execute("DELETE FROM business_members WHERE business_id = %s::uuid", (theirs.id,))
            assert removed.rowcount == 0
            connection.rollback()


def test_the_lookup_reports_a_conflict_the_login_cannot_read(upgraded: Upgraded) -> None:
    """For each address the other business holds: no row can be read, before or after, and the answer is true."""
    read = "SELECT count(*) FROM team_invitations WHERE email = %s"
    read_owner = "SELECT count(*) FROM businesses WHERE lower(account_email) = %s"
    with upgraded.connect(ISOLATED) as connection:
        for mine, theirs in upgraded.both_ways():
            set_business(connection, mine.id)
            for how, address in theirs.held.items():
                statement = read_owner if how == "owner" else read
                assert connection.execute(statement, (mine.held[how],)).fetchone() == (1,), f"control: own {how}"
                assert connection.execute(statement, (address,)).fetchone() == (0,), how
                assert answer(connection, address) is True, how
                assert connection.execute(statement, (address,)).fetchone() == (0,), f"{how}, after asking"
            for why, address in theirs.free.items():
                assert answer(connection, address) is False, why
            assert answer(connection, address_of("unused")) is False


def test_no_business_named_or_no_policy_means_no_rows(upgraded: Upgraded) -> None:
    """Row security closes a table by default: nothing named, or a table without a policy, shows nothing."""
    with upgraded.connect(ISOLATED) as connection:
        for table in POLICIES:
            assert run(connection, f"SELECT count(*) FROM {table}").fetchone() == (0,), table
        set_business(connection, upgraded.a.id)
        for table in CLOSED:
            assert run(connection, f"SELECT count(*) FROM {table}").fetchone() == (0,), table


# The application, as app_api and again with row security applying.


def test_the_service_refuses_each_address_the_other_business_holds(
    upgraded: Upgraded, service: tuple[TeamService, Outbox]
) -> None:
    """Both ways round, the owner's, an invited and a staff address are refused with nothing saved and nothing sent."""
    team, outbox = service
    count = "SELECT count(*) FROM team_invitations"
    with upgraded.connect(MIGRATOR) as migrator:
        saved = migrator.execute(count).fetchone()
        migrator.rollback()
        for mine, theirs in upgraded.both_ways():
            for address in theirs.held.values():
                with pytest.raises(ConflictError) as refused:
                    team.invite(mine.account, mine.slug, "Sam Staff", address)
                assert str(refused.value) == LINK_TAKEN
        assert migrator.execute(count).fetchone() == saved
    assert outbox.sent == []


def test_the_service_invites_adds_and_removes_staff(upgraded: Upgraded, service: tuple[TeamService, Outbox]) -> None:
    """An address the other business no longer holds is invited, joins and is removed, at each business."""
    team, outbox = service
    for mine, theirs in upgraded.both_ways():
        address = theirs.free["cancelled"]
        assert team.invite(mine.account, mine.slug, "Sam Staff", address)[1] is True
        secret = outbox.sent[-1].text.split("/join/#", 1)[1].split()[0]
        assert team.accept(str(uuid.uuid4()), address, secret) == mine.slug
        team.remove_member(mine.account, mine.slug, team.team(mine.account, mine.slug).staff[0].member_id)
        assert team.team(mine.account, mine.slug).staff == ()


def test_the_service_hides_one_business_from_the_other_s_owner(
    upgraded: Upgraded, service: tuple[TeamService, Outbox]
) -> None:
    """Each owner sees their own open invitation, and gets "not found" for the other business."""
    team, _ = service
    for mine, theirs in upgraded.both_ways():
        assert mine.held["pending"] in {item.email for item in team.team(mine.account, mine.slug).invitations}
        with pytest.raises(NotFoundError):
            team.team(mine.account, theirs.slug)
