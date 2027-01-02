"""Tests for the limited database role the API is meant to connect as, against a real PostgreSQL database.

Skipped unless ``BOOKING_TEST_DATABASE_URL`` is set. The database must have every migration applied,
including 0041. The tests connect as the database owner and switch to ``app_api`` with ``SET ROLE``, so no
password for the limited role is needed, and everything the permission checks do is rolled back.

What these tests establish: ``app_api`` holds exactly the table and column privileges the code uses and nothing
more; it is a member of no role and owns nothing; the public roles reach no table; it cannot create or drop
anything, create roles, delete bookings, or read or change the email log beyond adding to
it; and the real service code (free booking, manage link, owner screens, days off, hours, sign-up, emails)
works end to end when every statement runs as ``app_api``. They do not establish that the live API works with
the new connection string: that is checked by hand on staging after the switch.
"""

import os
import secrets
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date, time, timedelta
from pathlib import Path

import psycopg
import pytest
from psycopg import errors
from test_manage_postgres import URL_ENV, World, world  # noqa: F401
from test_signup_postgres import new

from booking.manage import ManageService
from booking.notify import Notifier
from booking.owner import (
    _REMINDER_COLUMNS,
    _SETUP_STEPS,
    HoursBlock,
    OwnerService,
    OwnerServiceRecord,
    ServiceChanges,
    SettingsChanges,
)
from booking.service import BookingRequest, BookingService
from postgres import Database, DatabaseSettings, PgConnection

pytestmark = pytest.mark.skipif(not os.environ.get(URL_ENV), reason=f"{URL_ENV} is not set")

ROLE = "app_api"
REPORT = Path(__file__).resolve().parents[1] / "scripts" / "check_database_authority.sql"
EXPECTED = {
    "bookings": {"SELECT", "INSERT", "UPDATE"},
    "businesses": {"SELECT", "INSERT"},
    "services": {"SELECT", "INSERT", "UPDATE"},
    "business_members": {"SELECT", "INSERT", "DELETE"},
    "team_invitations": {"SELECT", "INSERT", "UPDATE"},
    "email_log": {"INSERT"},
    "payment_events": {"INSERT"},
    "time_off": {"SELECT", "INSERT", "DELETE"},
    "weekly_hours": {"SELECT", "INSERT", "DELETE"},
    "booking_looks": {"SELECT", "INSERT", "UPDATE", "DELETE"},
    "business_logos": {"SELECT", "INSERT", "DELETE"},
    "trial_notices": {"SELECT", "INSERT", "UPDATE"},
    "reminder_tests": {"SELECT", "INSERT"},
    "email_caps": {"SELECT", "UPDATE"},
    "email_usage": {"SELECT", "INSERT", "UPDATE"},
    "google_connections": {"SELECT", "INSERT", "UPDATE", "DELETE"},
    "google_sign_ins": {"SELECT", "INSERT", "DELETE"},
    "google_account_claims": {"SELECT", "INSERT", "UPDATE", "DELETE"},
}
REFUND_TABLES = {
    "booking_payments",
    "refund_obligations",
    "refund_history",
    "retained_payment_notices",
    "refund_gate",
}
"""The tables of 0041. The role holds nothing on them; it reaches them only through the operations it may run."""
# UPDATE on businesses is granted column by column (0037), so it does not show as a table privilege above.
PAYMENT_COLUMNS = {"payments_enabled", "pay_online", "pay_at_venue", "payment_account_id"}
PLAN_COLUMNS = {"plan", "plan_status", "plan_ends_at", "billing_subscription_id", "billing_customer_id"}
BUSINESS_UPDATE_COLUMNS = (
    set(SettingsChanges.model_fields)
    | set(_REMINDER_COLUMNS.values())
    | set(_SETUP_STEPS.values())
    | {"setup_hidden"}
    | PAYMENT_COLUMNS
    | PLAN_COLUMNS
)
ALL_PRIVILEGES = ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER")


@pytest.fixture
def owner_connection() -> Iterator[psycopg.Connection[tuple[object, ...]]]:
    """Open a connection as the database owner and roll everything back afterwards.

    Yields:
        The connection.
    """
    settings = DatabaseSettings.from_env({"DATABASE_URL": os.environ[URL_ENV]})
    connection: psycopg.Connection[tuple[object, ...]] = psycopg.connect(settings.conninfo)
    try:
        yield connection
    finally:
        connection.rollback()
        connection.close()


def as_limited(connection: psycopg.Connection[tuple[object, ...]]) -> None:
    """Switch the open transaction to the limited role.

    Args:
        connection: The owner's connection.
    """
    connection.execute(f"SET LOCAL ROLE {ROLE}")


def report_rows(connection: psycopg.Connection[tuple[object, ...]]) -> list[tuple[object, ...]]:
    """Run every query of the authority report in the open transaction.

    Args:
        connection: The owner's connection.

    Returns:
        The rows of all the queries together.
    """
    lines = REPORT.read_text(encoding="utf-8").splitlines()
    sql = "\n".join(line for line in lines if not line.startswith("--"))
    rows: list[tuple[object, ...]] = []
    for statement in (part.strip() for part in sql.split(";")):
        if statement and not statement.startswith(("BEGIN", "ROLLBACK")):
            rows += connection.execute(statement.encode()).fetchall()
    return rows


def test_the_migration_user_may_already_switch_to_the_role(
    owner_connection: psycopg.Connection[tuple[object, ...]],
) -> None:
    """0014 grants this, so the tests switch roles without granting anything themselves."""
    row = owner_connection.execute(
        "SELECT bool_or(set_option) FROM pg_auth_members "
        "WHERE roleid = %s::regrole AND member = current_user::regrole",
        (ROLE,),
    ).fetchone()
    assert row == (True,)


def test_the_authority_report_shows_grants_nobody_decided_on(
    owner_connection: psycopg.Connection[tuple[object, ...]],
) -> None:
    """Unexpected grants and memberships appear in the report. All of it is rolled back."""
    helper = f"probe_{secrets.token_hex(4)}"
    for statement in (
        f"CREATE ROLE {helper} NOLOGIN",
        f"GRANT DELETE ON public.bookings TO {helper}",
        f"GRANT {helper} TO {ROLE} WITH INHERIT TRUE, SET FALSE",
        "GRANT SELECT ON public.email_log TO PUBLIC",
        "GRANT UPDATE (slug) ON public.businesses TO PUBLIC",
        f"GRANT SELECT ON public.time_off TO {ROLE} WITH GRANT OPTION",
    ):
        owner_connection.execute(statement.encode())
    rows = report_rows(owner_connection)
    assert ("PUBLIC", "email_log", None, "SELECT") in rows
    assert ("PUBLIC", "businesses", "slug", "UPDATE") in rows
    assert any(row[:3] == (ROLE, "time_off", None) and "SELECT (may grant it on)" in str(row[3]) for row in rows)
    assert any(row[:2] == (helper, ROLE) and row[3:] == (False, True, False) for row in rows)
    writes = {(row[0], row[1]): row[2:] for row in rows if len(row) == 5 and row[0] == ROLE}
    assert "DELETE" in str(writes[(ROLE, "bookings")][0])
    assert "slug" in str(writes[(ROLE, "businesses")][2])


def test_the_role_has_exactly_the_privileges_the_code_uses(
    owner_connection: psycopg.Connection[tuple[object, ...]],
) -> None:
    """Every public table is checked for every table privilege, so a table added later without a decision shows up."""
    tables = [
        row[0]
        for row in owner_connection.execute(
            "SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = 'public' AND c.relkind = 'r' ORDER BY c.relname"
        ).fetchall()
    ]
    held = {
        table: {
            privilege
            for privilege in ALL_PRIVILEGES
            if owner_connection.execute(
                "SELECT has_table_privilege(%s, format('public.%%I', %s::text), %s)", (ROLE, table, privilege)
            ).fetchone()[
                0
            ]  # type: ignore[index]
        }
        for table in tables
    }
    assert {table: privileges for table, privileges in held.items() if privileges} == EXPECTED
    # The migration ledger (0015) is owner-only: it may exist, and the loop above already shows it holds nothing.
    assert (
        set(held) - {"schema_migrations"} == set(EXPECTED) | REFUND_TABLES
    ), "a table exists that this test and migration 0014 do not know about"


def test_the_role_has_no_powers_beyond_its_tables(owner_connection: psycopg.Connection[tuple[object, ...]]) -> None:
    """It is not a superuser, cannot create roles or databases, and cannot create objects in the public schema."""
    row = owner_connection.execute(
        "SELECT rolsuper, rolcreaterole, rolcreatedb, rolreplication, rolbypassrls, rolcanlogin, rolinherit "
        "FROM pg_roles WHERE rolname = %s",
        (ROLE,),
    ).fetchone()
    assert row == (False, False, False, False, True, True, False)
    usage, create = owner_connection.execute(
        "SELECT has_schema_privilege(%s, 'public', 'USAGE'), has_schema_privilege(%s, 'public', 'CREATE')",
        (ROLE, ROLE),
    ).fetchone()  # type: ignore[misc]
    assert (usage, create) == (True, False)


@pytest.mark.parametrize(
    "statement",
    [
        "DROP TABLE public.email_log",
        "TRUNCATE public.bookings",
        "DELETE FROM public.bookings WHERE false",
        "DELETE FROM public.businesses WHERE false",
        "UPDATE public.email_log SET status = status WHERE false",
        "SELECT count(*) FROM public.email_log",
        "DELETE FROM public.team_invitations WHERE false",
        "UPDATE public.business_members SET role = role WHERE false",
        "UPDATE public.business_members SET user_id = user_id WHERE false",
        "UPDATE public.business_members SET business_id = business_id WHERE false",
        "UPDATE public.businesses SET id = id WHERE false",
        "UPDATE public.businesses SET slug = slug WHERE false",
        "UPDATE public.businesses SET time_zone = time_zone WHERE false",
        "UPDATE public.businesses SET currency = currency WHERE false",
        "ALTER TABLE public.bookings ADD COLUMN probe text",
        "CREATE TABLE public.probe (id int)",
        "CREATE ROLE probe_role",
        "CREATE DATABASE probe_db",
    ],
)
def test_the_role_is_refused_what_the_api_never_does(
    owner_connection: psycopg.Connection[tuple[object, ...]], statement: str
) -> None:
    """Each statement the API never runs is refused for the limited role."""
    as_limited(owner_connection)
    with pytest.raises((errors.InsufficientPrivilege, errors.ActiveSqlTransaction)):
        owner_connection.execute(statement)


def test_the_role_may_change_only_the_four_staff_switches(
    owner_connection: psycopg.Connection[tuple[object, ...]],
) -> None:
    """Updating a member is limited to the switches; the member's role, account and business cannot change."""
    allowed = {
        row[0]
        for row in owner_connection.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_schema = 'public' "
            "AND table_name = 'business_members' AND has_column_privilege(%s, 'public.business_members', "
            "column_name, 'UPDATE')",
            (ROLE,),
        ).fetchall()
    }
    assert allowed == {"can_add_bookings", "can_cancel_refund", "can_request_payment", "can_manage_days_off"}
    as_limited(owner_connection)
    owner_connection.execute("UPDATE public.business_members SET can_add_bookings = can_add_bookings WHERE false")


def test_the_role_may_change_only_the_business_columns_the_code_changes(
    owner_connection: psycopg.Connection[tuple[object, ...]],
) -> None:
    """A settings field added in the code without a grant, or a grant nothing uses, shows up here."""
    allowed = {
        str(row[0])
        for row in owner_connection.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_schema = 'public' "
            "AND table_name = 'businesses' AND has_column_privilege(%s, 'public.businesses', column_name, 'UPDATE')",
            (ROLE,),
        ).fetchall()
    }
    assert allowed == BUSINESS_UPDATE_COLUMNS
    as_limited(owner_connection)
    for column in sorted(allowed):
        owner_connection.execute(f"UPDATE public.businesses SET {column} = {column} WHERE false")


def test_the_role_is_a_member_of_no_role_and_owns_nothing(
    owner_connection: psycopg.Connection[tuple[object, ...]],
) -> None:
    """It cannot switch to another role, and no database object belongs to it."""
    memberships = owner_connection.execute(
        "SELECT r.rolname FROM pg_auth_members m JOIN pg_roles r ON r.oid = m.roleid WHERE m.member = %s::regrole",
        (ROLE,),
    ).fetchall()
    assert memberships == []
    can_become = owner_connection.execute(
        "SELECT rolname FROM pg_roles WHERE rolname <> %s AND pg_has_role(%s, oid, 'SET')", (ROLE, ROLE)
    ).fetchall()
    assert can_become == []
    owned = owner_connection.execute(
        "SELECT count(*) FROM pg_shdepend WHERE refclassid = 'pg_authid'::regclass "
        "AND refobjid = %s::regrole AND deptype = 'o'",
        (ROLE,),
    ).fetchone()
    assert owned == (0,)


def test_the_public_roles_reach_no_table(owner_connection: psycopg.Connection[tuple[object, ...]]) -> None:
    """Neither PUBLIC nor the roles a browser key maps to hold any privilege on a table or a column."""
    granted = owner_connection.execute(
        "SELECT c.relname, a.privilege_type FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        "CROSS JOIN LATERAL ("
        "SELECT grantee, privilege_type FROM aclexplode(c.relacl) "
        "UNION ALL SELECT x.grantee, x.privilege_type FROM pg_attribute t CROSS JOIN LATERAL aclexplode(t.attacl) x "
        "WHERE t.attrelid = c.oid) a "
        "WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p', 'v', 'm', 'f') "
        "AND (a.grantee = 0 OR a.grantee IN "
        "(SELECT oid FROM pg_roles WHERE rolname IN ('anon', 'authenticated')))"
    ).fetchall()
    assert granted == []


def test_the_role_reads_every_row_despite_row_level_security(
    owner_connection: psycopg.Connection[tuple[object, ...]],
) -> None:
    """Row-level security stays on, with no policies; the role bypasses it on purpose, as the owner does today."""
    expected = owner_connection.execute("SELECT count(*) FROM public.bookings").fetchone()[0]  # type: ignore[index]
    as_limited(owner_connection)
    assert owner_connection.execute("SELECT count(*) FROM public.bookings").fetchone()[0] == expected  # type: ignore[index]


class LimitedDatabase(Database):
    """A database boundary whose every transaction runs as ``app_api``, for exercising the real service code."""

    @contextmanager
    def connection(self) -> Iterator[PgConnection]:
        """Borrow a connection and make its transaction run as the limited role.

        Yields:
            A typed psycopg connection.
        """
        with super().connection() as connection:
            connection.execute(f"SET LOCAL ROLE {ROLE}")
            yield connection


def test_the_service_code_works_end_to_end_as_the_limited_role(world: World) -> None:  # noqa: F811
    """A free booking, its manage link, the owner's screens and the emails all run with only app_api's privileges."""
    limited = LimitedDatabase(DatabaseSettings.from_env({"DATABASE_URL": os.environ[URL_ENV]}))
    try:
        notifier = Notifier(limited, world.mailer, "https://book.example.com")
        bookings = BookingService(limited, notifier=notifier)
        manage = ManageService(limited, notifier=notifier)
        owners = OwnerService(limited, notifier=notifier)
        slug, owner, day = world.slug, world.owner, world.day
        _, _, days = bookings.availability(slug, "hour", day, 1)  # type: ignore[arg-type]
        assert any(s.available for s in days[0].slots)
        confirmed = bookings.create_booking(
            slug, BookingRequest(service="hour", date=day, time="10:00", name="Pat Customer", email="pat@example.com", phone=None, note=None)  # type: ignore[arg-type]
        )
        assert confirmed.manage_token is not None
        assert manage.view(slug, confirmed.reference, confirmed.manage_token).status == "confirmed"
        assert manage.move(slug, confirmed.reference, confirmed.manage_token, day, "11:00").status == "confirmed"  # type: ignore[arg-type]
        assert manage.cancel(slug, confirmed.reference, confirmed.manage_token).status == "cancelled"
        second = bookings.create_booking(
            slug, BookingRequest(service="hour", date=day, time="13:00", name="Sam Customer", email="sam@example.com", phone=None, note=None)  # type: ignore[arg-type]
        )
        _, listed = owners.bookings(owner, slug, day, 1)  # type: ignore[arg-type]
        assert owners.week_figures(owner, slug).week_start.weekday() == 0
        assert owners.email_usage(owner, slug).sent >= 0
        assert owners.period_figures(owner, slug, 52).first_day.weekday() == 0
        assert {c.email for c in owners.customers(owner, slug).customers} == {"pat@example.com", "sam@example.com"}
        assert owners.customer(owner, slug, second.reference)[1].customer.email == "sam@example.com"
        assert second.reference in {b.reference for b in listed}
        owners.cancel_booking(owner, slug, second.reference)
        owners.update_settings(owner, slug, SettingsChanges(window_days=20))
        owners.replace_hours(owner, slug, [HoursBlock(weekday=1, start=time(9, 0), end=time(17, 0))])
        added = owners.create_service(
            owner,
            slug,
            OwnerServiceRecord(
                slug="extra", name="Extra", duration_minutes=30, price_minor=0, active=True, sort_order=0
            ),
        )
        owners.update_service(owner, slug, added.slug, ServiceChanges(active=False))
        entries, _ = owners.add_time_off(
            owner, slug, date.today() + timedelta(days=40), date.today() + timedelta(days=41), "probe"
        )
        owners.remove_time_off(owner, slug, entries[0].id)
        assert len(world.mailer.sent) >= 4
        with world.database.connection() as connection:
            logged = connection.execute(
                "SELECT count(*) FROM email_log l JOIN businesses b ON b.id = l.business_id WHERE b.slug = %s", (slug,)
            ).fetchone()
        assert logged is not None and logged[0] >= 4
    finally:
        limited.close()


def test_sign_up_works_as_the_limited_role() -> None:
    """Creating a business, with its owner, free service and hours, needs nothing beyond the granted privileges."""
    limited = LimitedDatabase(DatabaseSettings.from_env({"DATABASE_URL": os.environ[URL_ENV]}))
    owner_db = Database(DatabaseSettings.from_env({"DATABASE_URL": os.environ[URL_ENV]}))
    tag = secrets.token_hex(3)
    try:
        owners = OwnerService(limited)
        account = str(uuid.uuid4())
        made = owners.create_business(account, new(f"Signup Test {tag} Limited"))
        assert [m.slug for m in owners.memberships(account)] == [made.slug]
        assert [s.slug for s in owners.services(account, made.slug)] == ["intro"]
    finally:
        with owner_db.connection() as connection:
            ids = [
                str(row[0])
                for row in connection.execute("SELECT id FROM businesses WHERE slug LIKE 'signup-test-%'").fetchall()
            ]
            for table in ("email_log", "bookings", "business_members", "weekly_hours", "services"):
                connection.execute(f"DELETE FROM {table} WHERE business_id = ANY(%s::uuid[])", (ids,))
            connection.execute("DELETE FROM businesses WHERE id = ANY(%s::uuid[])", (ids,))
        owner_db.close()
        limited.close()
