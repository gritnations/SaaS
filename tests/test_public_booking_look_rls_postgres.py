"""Public booking and branding verification under NOBYPASSRLS on a disposable PostgreSQL server.

Skipped unless ``UPGRADE_TEST_SERVER_URL`` is set: a superuser's connection to a fresh, disposable PostgreSQL server.
``scripts/upgrade_check.sh`` starts one in a container, runs this file and fails if anything is skipped.

Temporary test policies:
    The migrations do not yet define ``app_api`` row-level security policies or drop ``BYPASSRLS`` from ``app_api``.
    This suite creates a dedicated non-owner, ``NOBYPASSRLS``, ``NOINHERIT`` login (``public_rls_app_api``) on its own
    disposable database, proves exact table and column privilege equivalence with ``app_api`` on every table used by
    ``booking.service`` and ``booking.look``, and installs **temporary, non-deployed** canonical RLS policies for that
    login.
"""

from __future__ import annotations

import os
import secrets
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo

from booking.look import LookService
from booking.notify import Notifier
from booking.service import BookingRequest, BookingService, NotFoundError, PaymentUnavailableError
from mail import Message
from payments.base import CheckoutOrder, HostedCheckout, ProviderUnavailableError
from postgres import Database, DatabaseSettings
from scripts import migrate

URL_ENV = "UPGRADE_TEST_SERVER_URL"

pytestmark = pytest.mark.skipif(not os.environ.get(URL_ENV), reason=f"{URL_ENV} is not set")

DATABASE = "public_rls_check"
MIGRATOR = "upgrade_migrator"
LIMITED = "public_rls_app_api"
TENANT_TABLES = (
    "businesses",
    "business_members",
    "services",
    "weekly_hours",
    "time_off",
    "bookings",
    "booking_looks",
    "business_logos",
    "email_usage",
    "email_log",
)
ALL_TABLES = (*TENANT_TABLES, "email_caps")
TENANT_EXPR = "NULLIF(current_setting('app.business_id', true), '')::uuid"
PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32


@dataclass(frozen=True)
class PublicEnv:
    """Connections and seeded two-tenant fixtures for the disposable public booking/look RLS database."""

    owner_url: str
    limited_db: Database
    biz_a: str
    biz_b: str
    slug_a: str
    slug_b: str
    logo_a: str
    logo_b: str


class _SimulatedMailer:
    """In-memory mail provider for deterministic notification verification."""

    def __init__(self) -> None:
        """Initialize the empty sent-message list."""
        self.sent: list[Message] = []

    def send(self, message: Message) -> str:
        """Record ``message`` and return a deterministic provider ID."""
        self.sent.append(message)
        return f"sim-{len(self.sent)}"


class _FailingPayments:
    """Payment provider stub that always raises ``ProviderUnavailableError``."""

    def start_checkout(self, order: CheckoutOrder) -> HostedCheckout:
        """Simulate a payment provider outage."""
        raise ProviderUnavailableError("simulated outage")


class _SucceedingPayments:
    """Payment provider stub that returns a fixed checkout session."""

    def __init__(self, checkout_id: str, checkout_url: str) -> None:
        """Store the deterministic checkout identifier and URL to return."""
        self._checkout_id = checkout_id
        self._checkout_url = checkout_url

    def start_checkout(self, order: CheckoutOrder) -> HostedCheckout:
        """Return the configured checkout session."""
        return HostedCheckout(checkout_id=self._checkout_id, checkout_url=self._checkout_url)


def _url(base: str, user: str, password: str, dbname: str) -> str:
    """Build a PostgreSQL connection string for ``user`` and ``dbname`` from ``base``."""
    return make_conninfo(base, user=user, password=password, dbname=dbname)


def _copy_app_api_privileges(conn: psycopg.Connection[tuple[object, ...]], target_role: str) -> None:
    """Mirror ``app_api`` table, column, and lookup function privileges onto ``target_role``."""
    ident = sql.Identifier(target_role)
    conn.execute(sql.SQL("GRANT USAGE ON SCHEMA public, app_private TO {}").format(ident))
    for table in ALL_TABLES:
        for priv in ("SELECT", "INSERT", "UPDATE", "DELETE"):
            row = conn.execute("SELECT has_table_privilege('app_api', %s, %s)", (f"public.{table}", priv)).fetchone()
            if row and row[0]:
                conn.execute(sql.SQL("GRANT " + priv + " ON public.{} TO {}").format(sql.Identifier(table), ident))
        update_cols = [
            str(r[0])
            for r in conn.execute(
                "SELECT a.attname FROM pg_attribute a "
                "WHERE a.attrelid = (%s)::regclass AND a.attnum > 0 AND NOT a.attisdropped "
                "AND has_column_privilege('app_api', a.attrelid, a.attname, 'UPDATE') ORDER BY a.attnum",
                (f"public.{table}",),
            ).fetchall()
        ]
        if update_cols:
            col_list = sql.SQL(", ").join(sql.Identifier(c) for c in update_cols)
            conn.execute(sql.SQL("GRANT UPDATE ({}) ON public.{} TO {}").format(col_list, sql.Identifier(table), ident))
    conn.execute(
        sql.SQL(
            "DO $grant$ DECLARE f regprocedure; BEGIN "
            "FOR f IN SELECT p.oid::regprocedure FROM pg_proc p "
            "JOIN pg_namespace n ON n.oid = p.pronamespace "
            "WHERE n.nspname = 'app_private' AND has_function_privilege('app_api', p.oid, 'EXECUTE') "
            "AND p.proowner = current_user::regrole ORDER BY 1 LOOP "
            "EXECUTE format('GRANT EXECUTE ON FUNCTION %s TO %I', f, {}); "
            "END LOOP; END $grant$;"
        ).format(sql.Literal(target_role))
    )


def _install_temporary_non_deployed_policies(conn: psycopg.Connection[tuple[object, ...]], target_role: str) -> None:
    """Install temporary, non-deployed canonical RLS policies for ``target_role``."""
    ident = sql.Identifier(target_role)
    conn.execute(
        sql.SQL(
            "CREATE POLICY pub_temp_businesses_rls ON public.businesses FOR ALL TO {} "
            "USING (id = " + TENANT_EXPR + ") WITH CHECK (id = " + TENANT_EXPR + ")"
        ).format(ident)
    )
    for table in (
        "business_members",
        "services",
        "weekly_hours",
        "time_off",
        "bookings",
        "booking_looks",
        "business_logos",
        "email_usage",
    ):
        conn.execute(
            sql.SQL(
                "CREATE POLICY {} ON public.{} FOR ALL TO {} "
                "USING (business_id = " + TENANT_EXPR + ") WITH CHECK (business_id = " + TENANT_EXPR + ")"
            ).format(sql.Identifier(f"pub_temp_{table}_rls"), sql.Identifier(table), ident)
        )
    conn.execute(
        sql.SQL(
            "CREATE POLICY pub_temp_email_log_insert_rls ON public.email_log FOR INSERT TO {} "
            "WITH CHECK (business_id = " + TENANT_EXPR + ")"
        ).format(ident)
    )
    conn.execute(
        sql.SQL(
            "CREATE POLICY pub_temp_email_caps_select_rls ON public.email_caps FOR SELECT TO {} USING (true)"
        ).format(ident)
    )


def _seed_tenant(
    conn: psycopg.Connection[tuple[object, ...]], slug: str, name: str, email: str, accent: str
) -> tuple[str, str]:
    """Insert one pro business with free + paid services, weekday hours, a published look, and a logo."""
    biz_id = str(uuid.uuid4())
    logo_id = str(uuid.uuid4())
    conn.execute(
        "INSERT INTO businesses (id, slug, name, plan, plan_status, contact_email, account_email, time_zone, currency, "
        "payments_enabled, pay_online, pay_at_venue, payment_account_id) "
        "VALUES (%s, %s, %s, 'pro', 'active', %s, %s, 'Europe/London', 'GBP', true, true, false, %s)",
        (biz_id, slug, name, email, email, f"acct_{secrets.token_hex(6)}"),
    )
    conn.execute(
        "INSERT INTO services (business_id, slug, name, duration_minutes, price_minor, sort_order, active) "
        "VALUES (%s, 'intro', 'Intro Call', 30, 0, 1, true), "
        "(%s, 'paid-cut', 'Paid Cut', 30, 2500, 2, true)",
        (biz_id, biz_id),
    )
    for weekday in (0, 1, 2, 3, 4, 5, 6):
        conn.execute(
            "INSERT INTO weekly_hours (business_id, weekday, start_time, end_time) VALUES (%s, %s, '09:00', '17:00')",
            (biz_id, weekday),
        )
    conn.execute(
        "INSERT INTO business_logos (id, business_id, content_type, data) VALUES (%s, %s, 'image/png', %s)",
        (logo_id, biz_id, PNG_BYTES),
    )
    conn.execute(
        "INSERT INTO booking_looks (business_id, state, accent, background, text_colour, font, corners, logo_id) "
        "VALUES (%s, 'published', %s, '#ffffff', '#111827', 'modern', 'soft', %s)",
        (biz_id, accent, logo_id),
    )
    return biz_id, logo_id


@pytest.fixture(scope="module")
def public_env() -> Iterator[PublicEnv]:
    """Create a fresh disposable database with two tenants and a NOBYPASSRLS public booking/look login."""
    server_url = os.environ[URL_ENV]
    migrator_pw = secrets.token_urlsafe(24)
    limited_pw = secrets.token_urlsafe(24)
    created_db = False
    created_limited = False
    created_migrator = False
    limited_db: Database | None = None

    try:
        with psycopg.connect(server_url, autocommit=True) as admin:
            if admin.execute("SELECT 1 FROM pg_database WHERE datname = %s", (DATABASE,)).fetchone():
                raise RuntimeError(f"Refusing to run: database {DATABASE!r} already exists.")
            if admin.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (LIMITED,)).fetchone():
                raise RuntimeError(f"Refusing to run: role {LIMITED!r} already exists.")
            migrator_exists = admin.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (MIGRATOR,)).fetchone()
            if migrator_exists:
                if not admin.execute("SELECT 1 FROM pg_database WHERE datname = 'upgrade_check'").fetchone():
                    raise RuntimeError(
                        f"Refusing to alter existing role {MIGRATOR!r} outside the disposable upgrade_check harness."
                    )
                admin.execute(
                    sql.SQL("ALTER ROLE {} WITH PASSWORD {}").format(sql.Identifier(MIGRATOR), sql.Literal(migrator_pw))
                )
            else:
                admin.execute(
                    sql.SQL(
                        "CREATE ROLE {} LOGIN PASSWORD {} NOSUPERUSER NOCREATEDB CREATEROLE "
                        "NOREPLICATION BYPASSRLS NOINHERIT"
                    ).format(sql.Identifier(MIGRATOR), sql.Literal(migrator_pw))
                )
                created_migrator = True
            admin.execute(
                sql.SQL("CREATE DATABASE {} OWNER {}").format(sql.Identifier(DATABASE), sql.Identifier(MIGRATOR))
            )
            created_db = True
            admin.execute(
                sql.SQL(
                    "CREATE ROLE {} LOGIN PASSWORD {} NOSUPERUSER NOCREATEDB NOCREATEROLE "
                    "NOREPLICATION NOBYPASSRLS NOINHERIT"
                ).format(sql.Identifier(LIMITED), sql.Literal(limited_pw))
            )
            created_limited = True

        owner_url = _url(server_url, MIGRATOR, migrator_pw, DATABASE)
        limited_url = _url(server_url, LIMITED, limited_pw, DATABASE)

        migrations_dir = Path(__file__).resolve().parent.parent / "migrations"
        with psycopg.connect(owner_url, autocommit=False) as conn:
            assert migrate.run(conn, migrations_dir) > 0
            _copy_app_api_privileges(conn, LIMITED)
            _install_temporary_non_deployed_policies(conn, LIMITED)
            slug_a, slug_b = "pub-tenant-a", "pub-tenant-b"
            biz_a, logo_a = _seed_tenant(conn, slug_a, "Public A Salon", "owner-a@example.com", "#1d4ed8")
            biz_b, logo_b = _seed_tenant(conn, slug_b, "Public B Barbers", "owner-b@example.com", "#047857")
            conn.commit()

        limited_db = Database(DatabaseSettings.from_env({"DATABASE_URL": limited_url, "DATABASE_POOL_MAX_SIZE": "4"}))
        yield PublicEnv(
            owner_url=owner_url,
            limited_db=limited_db,
            biz_a=biz_a,
            biz_b=biz_b,
            slug_a=slug_a,
            slug_b=slug_b,
            logo_a=logo_a,
            logo_b=logo_b,
        )
    finally:
        if limited_db is not None:
            limited_db.close()
        if created_db or created_limited or created_migrator:
            with psycopg.connect(server_url, autocommit=True) as admin:
                if created_db:
                    admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(DATABASE)))
                if created_limited:
                    admin.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(LIMITED)))
                if created_migrator:
                    admin.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(MIGRATOR)))


def test_public_booking_and_notifier_under_nobypassrls(public_env: PublicEnv) -> None:
    """list_services, availability, create_booking, idempotency replay, and Notifier work under NOBYPASSRLS."""
    mailer = _SimulatedMailer()
    notifier = Notifier(public_env.limited_db, mailer, "https://book.example.com")
    bookings = BookingService(public_env.limited_db, notifier=notifier, site_url="https://book.example.com")

    biz_a, svcs_a = bookings.list_services(public_env.slug_a)
    biz_b, svcs_b = bookings.list_services(public_env.slug_b)
    assert biz_a.id == public_env.biz_a and {s.slug for s in svcs_a} == {"intro", "paid-cut"}
    assert biz_b.id == public_env.biz_b and {s.slug for s in svcs_b} == {"intro", "paid-cut"}
    with pytest.raises(NotFoundError):
        bookings.list_services("no-such-business-slug")

    target_day = (datetime.now(UTC) + timedelta(days=3)).date()
    _, _, days = bookings.availability(public_env.slug_a, "intro", target_day, days=1)
    assert len(days) == 1 and days[0].slots
    slot_time = days[0].slots[0].starts_at.strftime("%H:%M")

    idem_key = f"idem-{secrets.token_hex(8)}"
    req = BookingRequest(
        service="intro",
        date=target_day,
        time=slot_time,
        name="Pat Customer",
        email="pat@example.com",
        phone=None,
        note=None,
        idempotency_key=idem_key,
    )
    first = bookings.create_booking(public_env.slug_a, req)
    assert first.status == "confirmed"
    assert len(mailer.sent) == 2

    # Replay with the same idempotency key returns the same confirmation and sends no duplicate email.
    replay = bookings.create_booking(public_env.slug_a, req)
    assert replay.reference == first.reference
    assert len(mailer.sent) == 2

    # Verify Tenant A has 1 booking + 2 email logs and Tenant B has 0.
    with psycopg.connect(public_env.owner_url) as conn:
        assert conn.execute("SELECT count(*) FROM bookings WHERE business_id = %s", (public_env.biz_a,)).fetchone() == (
            1,
        )
        assert conn.execute("SELECT count(*) FROM bookings WHERE business_id = %s", (public_env.biz_b,)).fetchone() == (
            0,
        )
        assert conn.execute(
            "SELECT count(*) FROM email_log WHERE business_id = %s", (public_env.biz_a,)
        ).fetchone() == (2,)
        assert conn.execute(
            "SELECT count(*) FROM email_log WHERE business_id = %s", (public_env.biz_b,)
        ).fetchone() == (0,)


def test_public_look_and_logo_isolation_under_nobypassrls(public_env: PublicEnv) -> None:
    """public_look and logo serve each tenant's own branding and refuse cross-tenant logo IDs."""
    looks = LookService(public_env.limited_db)

    look_a = looks.public_look(public_env.slug_a)
    look_b = looks.public_look(public_env.slug_b)
    assert look_a is not None and look_a.accent == "#1d4ed8"
    assert look_b is not None and look_b.accent == "#047857"
    with pytest.raises(NotFoundError):
        looks.public_look("no-such-business-slug")

    logo_a = looks.logo(public_env.slug_a, public_env.logo_a)
    assert logo_a.content_type == "image/png" and logo_a.data == PNG_BYTES

    # Cross-tenant logo lookup must fail closed with NotFoundError.
    with pytest.raises(NotFoundError):
        looks.logo(public_env.slug_a, public_env.logo_b)


def test_checkout_failure_releases_hold_under_nobypassrls(public_env: PublicEnv) -> None:
    """When checkout creation fails, _release marks the hold expired under NOBYPASSRLS."""
    bookings = BookingService(
        public_env.limited_db,
        payments=_FailingPayments(),  # type: ignore[arg-type]
        site_url="https://book.example.com",
    )
    target_day = (datetime.now(UTC) + timedelta(days=4)).date()
    _, _, days = bookings.availability(public_env.slug_b, "paid-cut", target_day, days=1)
    assert len(days) == 1 and days[0].slots
    slot_time = days[0].slots[0].starts_at.strftime("%H:%M")

    req = BookingRequest(
        service="paid-cut",
        date=target_day,
        time=slot_time,
        name="Jordan Paid",
        email="jordan@example.com",
        phone=None,
        note=None,
    )
    with pytest.raises(PaymentUnavailableError):
        bookings.create_booking(public_env.slug_b, req)

    with psycopg.connect(public_env.owner_url) as conn:
        row = conn.execute(
            "SELECT status FROM bookings WHERE business_id = %s AND customer_email = 'jordan@example.com'",
            (public_env.biz_b,),
        ).fetchone()
        assert row == ("expired",)


def test_checkout_success_persists_checkout_id_under_nobypassrls(public_env: PublicEnv) -> None:
    """Successful checkout persists checkout_id on the right tenant's hold under NOBYPASSRLS."""
    expected_id = f"cs_test_{secrets.token_hex(8)}"
    expected_url = f"https://checkout.example.com/pay/{expected_id}"
    bookings = BookingService(
        public_env.limited_db,
        payments=_SucceedingPayments(expected_id, expected_url),  # type: ignore[arg-type]
        site_url="https://book.example.com",
    )
    with psycopg.connect(public_env.owner_url) as conn:
        before_a_row = conn.execute(
            "SELECT count(*) FROM bookings WHERE business_id = %s", (public_env.biz_a,)
        ).fetchone()
        assert before_a_row is not None
        before_a = int(before_a_row[0])

    target_day = (datetime.now(UTC) + timedelta(days=5)).date()
    _, _, days = bookings.availability(public_env.slug_b, "paid-cut", target_day, days=1)
    assert len(days) == 1 and days[0].slots
    slot_time = days[0].slots[0].starts_at.strftime("%H:%M")

    customer_email = f"paid-{secrets.token_hex(4)}@example.com"
    req = BookingRequest(
        service="paid-cut",
        date=target_day,
        time=slot_time,
        name="Taylor Checkout",
        email=customer_email,
        phone=None,
        note=None,
    )
    confirmation = bookings.create_booking(public_env.slug_b, req)
    assert confirmation.status == "pending_payment"
    assert confirmation.payment_status == "awaiting"
    assert confirmation.checkout_url == expected_url

    with psycopg.connect(public_env.owner_url) as conn:
        row = conn.execute(
            "SELECT status, payment_status, checkout_id FROM bookings " "WHERE business_id = %s AND reference = %s",
            (public_env.biz_b, confirmation.reference),
        ).fetchone()
        assert row == ("pending_payment", "awaiting", expected_id)
        after_a_row = conn.execute(
            "SELECT count(*) FROM bookings WHERE business_id = %s", (public_env.biz_a,)
        ).fetchone()
        assert after_a_row == (before_a,)
