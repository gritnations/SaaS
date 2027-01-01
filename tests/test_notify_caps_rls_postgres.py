"""Notifications and email usage/caps verification under NOBYPASSRLS on a disposable PostgreSQL server.

Skipped unless ``UPGRADE_TEST_SERVER_URL`` is set: a superuser's connection to a fresh, disposable PostgreSQL server.
``scripts/upgrade_check.sh`` starts one in a container, runs this file and fails if anything is skipped.

Temporary test policies:
    The migrations do not yet define ``app_api`` row-level security policies or drop ``BYPASSRLS`` from ``app_api``.
    This suite creates a dedicated non-owner, ``NOBYPASSRLS``, ``NOINHERIT`` login (``notify_rls_app_api``) on its own
    disposable database, verifies exact table and column privilege equivalence with ``app_api`` on every table used by
    ``booking.notify`` and ``booking.caps``, and installs **temporary, non-deployed** canonical RLS policies for that
    login (tenant-scoped on ``businesses``, ``services``, ``bookings``, ``email_usage``, ``email_log``; global
    ``SELECT``/``UPDATE`` on ``email_caps`` matching the ratified admin-write exception).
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
from psycopg import errors, sql
from psycopg.conninfo import make_conninfo

from booking.caps import CapService, count_sent, read_usage
from booking.notify import Notifier
from mail import Message
from postgres import Database, DatabaseSettings, set_business
from scripts import migrate

URL_ENV = "UPGRADE_TEST_SERVER_URL"

pytestmark = pytest.mark.skipif(not os.environ.get(URL_ENV), reason=f"{URL_ENV} is not set")

DATABASE = "notify_rls_check"
MIGRATOR = "upgrade_migrator"
LIMITED = "notify_rls_app_api"
TENANT_TABLES = ("businesses", "business_members", "services", "bookings", "email_usage", "email_log")
ALL_TABLES = (*TENANT_TABLES, "email_caps")
TENANT_EXPR = "NULLIF(current_setting('app.business_id', true), '')::uuid"


@dataclass(frozen=True)
class NotifyEnv:
    """Connections and seeded two-tenant fixtures for the disposable notify/caps RLS database."""

    owner_url: str
    limited_db: Database
    biz_a: str
    biz_b: str
    booking_a: str
    booking_b: str


class _SimulatedMailer:
    """In-memory mail provider for deterministic notification verification."""

    def __init__(self) -> None:
        """Initialize the empty sent-message log."""
        self.sent: list[Message] = []

    def send(self, message: Message) -> str:
        """Record ``message`` and return a deterministic provider message ID."""
        self.sent.append(message)
        return f"sim-{len(self.sent)}"


def _url(base: str, user: str, password: str, dbname: str) -> str:
    """Build a PostgreSQL connection string for ``user`` and ``dbname`` from ``base``."""
    return make_conninfo(base, user=user, password=password, dbname=dbname)


def _copy_app_api_privileges(conn: psycopg.Connection[tuple[object, ...]], target_role: str) -> None:
    """Mirror ``app_api`` table and column privileges on notify/caps tables onto ``target_role``."""
    ident = sql.Identifier(target_role)
    conn.execute(sql.SQL("GRANT USAGE ON SCHEMA public TO {}").format(ident))
    for table in ALL_TABLES:
        for priv in ("SELECT", "INSERT", "UPDATE", "DELETE"):
            row = conn.execute("SELECT has_table_privilege('app_api', %s, %s)", (f"public.{table}", priv)).fetchone()
            if row and row[0]:
                conn.execute(sql.SQL("GRANT " + priv + " ON public.{} TO {}").format(sql.Identifier(table), ident))
        # Mirror column-level UPDATE grants (e.g. businesses from 0037).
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


def _install_temporary_non_deployed_policies(conn: psycopg.Connection[tuple[object, ...]], target_role: str) -> None:
    """Install temporary, non-deployed canonical RLS policies for ``target_role``."""
    ident = sql.Identifier(target_role)
    conn.execute(
        sql.SQL(
            "CREATE POLICY notify_temp_businesses_rls ON public.businesses FOR ALL TO {} "
            "USING (id = " + TENANT_EXPR + ") WITH CHECK (id = " + TENANT_EXPR + ")"
        ).format(ident)
    )
    for table in ("business_members", "services", "bookings", "email_usage"):
        conn.execute(
            sql.SQL(
                "CREATE POLICY {} ON public.{} FOR ALL TO {} "
                "USING (business_id = " + TENANT_EXPR + ") WITH CHECK (business_id = " + TENANT_EXPR + ")"
            ).format(sql.Identifier(f"notify_temp_{table}_rls"), sql.Identifier(table), ident)
        )
    conn.execute(
        sql.SQL(
            "CREATE POLICY notify_temp_email_log_insert_rls ON public.email_log FOR INSERT TO {} "
            "WITH CHECK (business_id = " + TENANT_EXPR + ")"
        ).format(ident)
    )
    # Global email_caps: SELECT for all, plus ratified admin-write UPDATE exception.
    conn.execute(
        sql.SQL(
            "CREATE POLICY notify_temp_email_caps_select_rls ON public.email_caps FOR SELECT TO {} USING (true)"
        ).format(ident)
    )
    conn.execute(
        sql.SQL(
            "CREATE POLICY notify_temp_email_caps_update_rls ON public.email_caps FOR UPDATE TO {} "
            "USING (true) WITH CHECK (true)"
        ).format(ident)
    )


def _seed_tenant(conn: psycopg.Connection[tuple[object, ...]], slug: str, name: str, email: str) -> tuple[str, str]:
    """Insert one business, one active service, and one confirmed booking as owner."""
    biz_id = str(uuid.uuid4())
    svc_id = str(uuid.uuid4())
    booking_id = str(uuid.uuid4())
    start = datetime.now(UTC).replace(minute=0, second=0, microsecond=0) + timedelta(days=2)
    end = start + timedelta(minutes=30)
    conn.execute(
        "INSERT INTO businesses (id, slug, name, plan, contact_email, account_email, time_zone, currency) "
        "VALUES (%s, %s, %s, 'free', %s, %s, 'Europe/London', 'GBP')",
        (biz_id, slug, name, email, email),
    )
    conn.execute(
        "INSERT INTO services (id, business_id, slug, name, duration_minutes, price_minor, sort_order, active) "
        "VALUES (%s, %s, 'cut', 'Haircut', 30, 0, 1, true)",
        (svc_id, biz_id),
    )
    conn.execute(
        "INSERT INTO bookings (id, business_id, service_id, reference, status, starts_at, ends_at, blocked_until, "
        "customer_name, customer_email, manage_token_hash, price_minor) "
        "VALUES (%s, %s, %s, %s, 'confirmed', %s, %s, %s, 'Sam Customer', 'customer@example.com', %s, 0)",
        (booking_id, biz_id, svc_id, f"RF{secrets.token_hex(4).upper()}", start, end, end, secrets.token_bytes(32)),
    )
    return biz_id, booking_id


@pytest.fixture(scope="module")
def notify_env() -> Iterator[NotifyEnv]:
    """Create a fresh disposable database with two tenants and a NOBYPASSRLS notify/caps login."""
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
            biz_a, booking_a = _seed_tenant(conn, "notify-tenant-a", "Tenant A Salon", "owner-a@example.com")
            biz_b, booking_b = _seed_tenant(conn, "notify-tenant-b", "Tenant B Barbers", "owner-b@example.com")
            conn.commit()

        limited_db = Database(DatabaseSettings.from_env({"DATABASE_URL": limited_url, "DATABASE_POOL_MAX_SIZE": "4"}))
        yield NotifyEnv(
            owner_url=owner_url,
            limited_db=limited_db,
            biz_a=biz_a,
            biz_b=biz_b,
            booking_a=booking_a,
            booking_b=booking_b,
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


def _email_log_rows(owner_url: str, business_id: str) -> list[tuple[str, str, str]]:
    """Read ``(kind, recipient_role, status)`` from ``email_log`` for one business as owner."""
    with psycopg.connect(owner_url) as conn:
        rows = conn.execute(
            "SELECT kind, recipient_role, status FROM email_log WHERE business_id = %s "
            "ORDER BY created_at, kind, recipient_role",
            (business_id,),
        ).fetchall()
    return [(str(r[0]), str(r[1]), str(r[2])) for r in rows]


def test_role_attributes_and_privilege_equivalence(notify_env: NotifyEnv) -> None:
    """Verify NOBYPASSRLS role attributes and exact table/column privilege parity with app_api."""
    with psycopg.connect(notify_env.owner_url) as conn:
        attrs = conn.execute(
            "SELECT rolsuper, rolbypassrls, rolinherit, rolcreatedb, rolcreaterole, "
            "(SELECT count(*) FROM pg_class c WHERE c.relowner = r.oid AND c.relkind = 'r') "
            "FROM pg_roles r WHERE rolname = %s",
            (LIMITED,),
        ).fetchone()
        assert attrs == (False, False, False, False, False, 0)

        for table in ALL_TABLES:
            for priv in ("SELECT", "INSERT", "UPDATE", "DELETE"):
                app_has = conn.execute(
                    "SELECT has_table_privilege('app_api', %s, %s)", (f"public.{table}", priv)
                ).fetchone()
                lim_has = conn.execute(
                    "SELECT has_table_privilege(%s, %s, %s)", (LIMITED, f"public.{table}", priv)
                ).fetchone()
                assert lim_has == app_has, f"Table privilege mismatch on {table} {priv}"
            cols = [
                str(r[0])
                for r in conn.execute(
                    "SELECT a.attname FROM pg_attribute a "
                    "WHERE a.attrelid = (%s)::regclass AND a.attnum > 0 AND NOT a.attisdropped ORDER BY a.attnum",
                    (f"public.{table}",),
                ).fetchall()
            ]
            for col in cols:
                for priv in ("SELECT", "INSERT", "UPDATE"):
                    app_col = conn.execute(
                        "SELECT has_column_privilege('app_api', %s, %s, %s)", (f"public.{table}", col, priv)
                    ).fetchone()
                    lim_col = conn.execute(
                        "SELECT has_column_privilege(%s, %s, %s, %s)", (LIMITED, f"public.{table}", col, priv)
                    ).fetchone()
                    assert lim_col == app_col, f"Column privilege mismatch on {table}.{col} {priv}"


def test_global_email_caps_read_and_ratified_admin_write_exception(notify_env: NotifyEnv) -> None:
    """Global email_caps SELECT and ratified UPDATE work without tenant context; INSERT/DELETE are grant-denied."""
    caps = CapService(notify_env.limited_db)
    before = caps.limits()
    assert [c.plan for c in before] == ["free", "starter", "pro"]

    updated = caps.set_limit("free", 2)
    assert updated.monthly_limit == 2
    assert {c.plan: c.monthly_limit for c in caps.limits()}["free"] == 2

    with notify_env.limited_db.connection() as conn:
        with pytest.raises(errors.InsufficientPrivilege):
            conn.execute("DELETE FROM email_caps WHERE plan = 'free'")


def test_notifications_usage_and_logs_for_both_tenants_under_nobypassrls(notify_env: NotifyEnv) -> None:
    """Both tenants' notifications, usage counts, cap warnings, and log writes succeed and stay isolated."""
    with psycopg.connect(notify_env.owner_url) as conn:
        conn.execute("DELETE FROM email_log WHERE business_id IN (%s, %s)", (notify_env.biz_a, notify_env.biz_b))
        conn.execute("DELETE FROM email_usage WHERE business_id IN (%s, %s)", (notify_env.biz_a, notify_env.biz_b))
    CapService(notify_env.limited_db).set_limit("free", 2)

    mailer = _SimulatedMailer()
    notifier = Notifier(notify_env.limited_db, mailer, "https://book.example.com")

    # Tenant A: first confirmed booking email -> customer + owner sent, usage = 1/2 (ok).
    notifier.booking_event("confirmed", notify_env.booking_a, "tok-a", business_id=notify_env.biz_a)
    assert len(mailer.sent) == 2
    assert _email_log_rows(notify_env.owner_url, notify_env.biz_a) == [
        ("confirmed", "customer", "sent"),
        ("confirmed", "owner", "sent"),
    ]
    assert _email_log_rows(notify_env.owner_url, notify_env.biz_b) == []

    # Tenant B: independent confirmed booking email -> usage = 1/2, Tenant A untouched.
    notifier.booking_event("confirmed", notify_env.booking_b, "tok-b", business_id=notify_env.biz_b)
    assert len(mailer.sent) == 4
    assert _email_log_rows(notify_env.owner_url, notify_env.biz_b) == [
        ("confirmed", "customer", "sent"),
        ("confirmed", "owner", "sent"),
    ]

    # Tenant A: second customer email crosses the cap of 2 -> triggers near + reached owner warnings.
    notifier.booking_event("moved", notify_env.booking_a, "tok-a", business_id=notify_env.biz_a)
    a_logs = _email_log_rows(notify_env.owner_url, notify_env.biz_a)
    assert ("email_cap_warning", "owner", "sent") in a_logs
    assert ("email_cap_reached", "owner", "sent") in a_logs

    # Secondary tenant-scoped Notifier methods: send_reminder_test and payments_changed.
    assert notifier.send_reminder_test(notify_env.biz_a, "owner-a@example.com", "Bring ID") == "sent"
    notifier.payments_changed(notify_env.biz_b, True, "https://book.example.com/app/payments/")
    assert ("reminder_test", "owner", "sent") in _email_log_rows(notify_env.owner_url, notify_env.biz_a)
    assert ("payments_started", "owner", "sent") in _email_log_rows(notify_env.owner_url, notify_env.biz_b)

    # read_usage under each tenant's own context sees only its own count.
    with notify_env.limited_db.connection() as conn:
        set_business(conn, notify_env.biz_a)
        usage_a = read_usage(conn, notify_env.biz_a)
    with notify_env.limited_db.connection() as conn:
        set_business(conn, notify_env.biz_b)
        usage_b = read_usage(conn, notify_env.biz_b)
    assert (usage_a.sent, usage_a.limit, usage_a.state) == (2, 2, "reached")
    assert (usage_b.sent, usage_b.limit, usage_b.state) == (1, 2, "ok")


def test_cross_tenant_and_unset_context_fail_closed(notify_env: NotifyEnv) -> None:
    """Wrong-tenant notification sends nothing; email_log refuses SELECT and unset/mismatched INSERT."""
    mailer = _SimulatedMailer()
    notifier = Notifier(notify_env.limited_db, mailer, None)

    before_a = len(_email_log_rows(notify_env.owner_url, notify_env.biz_a))
    before_b = len(_email_log_rows(notify_env.owner_url, notify_env.biz_b))

    # Wrong tenant context: Tenant A cannot load or notify Tenant B's booking.
    notifier.booking_event("confirmed", notify_env.booking_b, None, business_id=notify_env.biz_a)
    assert mailer.sent == []
    assert len(_email_log_rows(notify_env.owner_url, notify_env.biz_a)) == before_a
    assert len(_email_log_rows(notify_env.owner_url, notify_env.biz_b)) == before_b

    # Direct email_log SELECT is grant-denied.
    with notify_env.limited_db.connection() as conn:
        set_business(conn, notify_env.biz_a)
        with pytest.raises(errors.InsufficientPrivilege):
            conn.execute("SELECT id FROM email_log")

    # Direct email_log INSERT with unset context or mismatched business_id fails RLS.
    with notify_env.limited_db.connection() as conn:
        with pytest.raises(errors.InsufficientPrivilege):
            conn.execute(
                "INSERT INTO email_log (business_id, kind, recipient_role, status) "
                "VALUES (%s, 'confirmed', 'owner', 'sent')",
                (notify_env.biz_a,),
            )
    with notify_env.limited_db.connection() as conn:
        set_business(conn, notify_env.biz_a)
        with pytest.raises(errors.InsufficientPrivilege):
            conn.execute(
                "INSERT INTO email_log (business_id, kind, recipient_role, status) "
                "VALUES (%s, 'confirmed', 'owner', 'sent')",
                (notify_env.biz_b,),
            )

    # Independently initialize Tenant B's cap and usage, then verify count_sent under NOBYPASSRLS.
    CapService(notify_env.limited_db).set_limit("free", 2)
    with psycopg.connect(notify_env.owner_url) as conn:
        conn.execute("DELETE FROM email_usage WHERE business_id = %s", (notify_env.biz_b,))
        conn.execute(
            "INSERT INTO email_usage (business_id, month, sent, warned_near, warned_reached) "
            "VALUES (%s, date_trunc('month', now() AT TIME ZONE 'UTC')::date, 1, false, false)",
            (notify_env.biz_b,),
        )
    due = count_sent(notify_env.limited_db, notify_env.biz_b)
    assert [w for w, _, _ in due] == ["near", "reached"]
    with notify_env.limited_db.connection() as conn:
        set_business(conn, notify_env.biz_b)
        assert read_usage(conn, notify_env.biz_b).sent == 2


def test_bypassrls_role_blocks_cross_tenant_booking_context(notify_env: NotifyEnv) -> None:
    """Even under a BYPASSRLS role, supplying business A with booking B sends nothing and writes no log or usage."""
    bypass_db = Database(
        DatabaseSettings.from_env({"DATABASE_URL": notify_env.owner_url, "DATABASE_POOL_MAX_SIZE": "2"})
    )
    try:
        with bypass_db.connection() as conn:
            row = conn.execute("SELECT rolbypassrls FROM pg_roles WHERE rolname = current_user").fetchone()
            assert row == (True,)

        before_a_logs = len(_email_log_rows(notify_env.owner_url, notify_env.biz_a))
        before_b_logs = len(_email_log_rows(notify_env.owner_url, notify_env.biz_b))
        with bypass_db.connection() as conn:
            before_a_sent = read_usage(conn, notify_env.biz_a).sent
            before_b_sent = read_usage(conn, notify_env.biz_b).sent

        mailer = _SimulatedMailer()
        notifier = Notifier(bypass_db, mailer, None)
        notifier.booking_event("confirmed", notify_env.booking_b, None, business_id=notify_env.biz_a)

        assert mailer.sent == []
        assert len(_email_log_rows(notify_env.owner_url, notify_env.biz_a)) == before_a_logs
        assert len(_email_log_rows(notify_env.owner_url, notify_env.biz_b)) == before_b_logs
        with bypass_db.connection() as conn:
            assert read_usage(conn, notify_env.biz_a).sent == before_a_sent
            assert read_usage(conn, notify_env.biz_b).sent == before_b_sent
    finally:
        bypass_db.close()
