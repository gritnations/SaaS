"""Customer manage links (view, move, cancel) verification under NOBYPASSRLS on a disposable PostgreSQL server.

Skipped unless ``UPGRADE_TEST_SERVER_URL`` is set: a superuser's connection to a fresh, disposable PostgreSQL server.
``scripts/upgrade_check.sh`` starts one in a container, runs this file and fails if anything is skipped.

Temporary test policies:
    The migrations do not yet define ``app_api`` row-level security policies or drop ``BYPASSRLS`` from ``app_api``.
    This suite creates a dedicated non-owner, ``NOBYPASSRLS``, ``NOINHERIT`` login (``manage_rls_app_api``) on its own
    disposable database, mirrors ``app_api`` table/column/function privileges, and installs **temporary, non-deployed**
    canonical RLS policies for that login.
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

from booking.manage import ManageService
from booking.notify import Notifier
from booking.service import NotFoundError, hash_token
from mail import Message
from postgres import Database, DatabaseSettings
from scripts import migrate

URL_ENV = "UPGRADE_TEST_SERVER_URL"

pytestmark = pytest.mark.skipif(not os.environ.get(URL_ENV), reason=f"{URL_ENV} is not set")

DATABASE = "manage_rls_check"
MIGRATOR = "upgrade_migrator"
LIMITED = "manage_rls_app_api"
TENANT_TABLES = (
    "businesses",
    "business_members",
    "services",
    "weekly_hours",
    "time_off",
    "bookings",
    "email_usage",
    "email_log",
)
ALL_TABLES = (*TENANT_TABLES, "email_caps")
TENANT_EXPR = "NULLIF(current_setting('app.business_id', true), '')::uuid"


@dataclass(frozen=True)
class ManageEnv:
    """Connections and seeded two-tenant fixtures for the disposable manage-links RLS database."""

    owner_url: str
    limited_db: Database
    biz_a: str
    biz_b: str
    slug_a: str
    slug_b: str
    ref_a: str
    ref_b: str
    token_a: str
    token_b: str


class _SimulatedMailer:
    """In-memory mail provider for deterministic notification verification."""

    def __init__(self) -> None:
        """Initialize the empty sent-message list."""
        self.sent: list[Message] = []

    def send(self, message: Message) -> str:
        """Record ``message`` and return a deterministic provider ID."""
        self.sent.append(message)
        return f"sim-{len(self.sent)}"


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
            "CREATE POLICY mng_temp_businesses_rls ON public.businesses FOR ALL TO {} "
            "USING (id = " + TENANT_EXPR + ") WITH CHECK (id = " + TENANT_EXPR + ")"
        ).format(ident)
    )
    for table in ("business_members", "services", "weekly_hours", "time_off", "bookings", "email_usage"):
        conn.execute(
            sql.SQL(
                "CREATE POLICY {} ON public.{} FOR ALL TO {} "
                "USING (business_id = " + TENANT_EXPR + ") WITH CHECK (business_id = " + TENANT_EXPR + ")"
            ).format(sql.Identifier(f"mng_temp_{table}_rls"), sql.Identifier(table), ident)
        )
    conn.execute(
        sql.SQL(
            "CREATE POLICY mng_temp_email_log_insert_rls ON public.email_log FOR INSERT TO {} "
            "WITH CHECK (business_id = " + TENANT_EXPR + ")"
        ).format(ident)
    )
    conn.execute(
        sql.SQL(
            "CREATE POLICY mng_temp_email_caps_select_rls ON public.email_caps FOR SELECT TO {} USING (true)"
        ).format(ident)
    )


def _seed_tenant(
    conn: psycopg.Connection[tuple[object, ...]], slug: str, name: str, email: str
) -> tuple[str, str, str]:
    """Insert one business, active service, daily hours, and a confirmed future booking with a manage token."""
    biz_id = str(uuid.uuid4())
    svc_id = str(uuid.uuid4())
    ref = f"MG{secrets.token_hex(4).upper()}"
    token = secrets.token_urlsafe(24)
    start = (datetime.now(UTC) + timedelta(days=4)).replace(hour=10, minute=0, second=0, microsecond=0)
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
    for weekday in (0, 1, 2, 3, 4, 5, 6):
        conn.execute(
            "INSERT INTO weekly_hours (business_id, weekday, start_time, end_time) VALUES (%s, %s, '09:00', '17:00')",
            (biz_id, weekday),
        )
    conn.execute(
        "INSERT INTO bookings (business_id, service_id, reference, status, starts_at, ends_at, blocked_until, "
        "customer_name, customer_email, manage_token_hash, price_minor) "
        "VALUES (%s, %s, %s, 'confirmed', %s, %s, %s, 'Customer', 'customer@example.com', %s, 0)",
        (biz_id, svc_id, ref, start, end, end, hash_token(token)),
    )
    return biz_id, ref, token


@pytest.fixture(scope="module")
def manage_env() -> Iterator[ManageEnv]:
    """Create a fresh disposable database with two tenants and a NOBYPASSRLS manage-links login."""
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
            slug_a, slug_b = "mng-tenant-a", "mng-tenant-b"
            biz_a, ref_a, token_a = _seed_tenant(conn, slug_a, "Manage A Salon", "owner-a@example.com")
            biz_b, ref_b, token_b = _seed_tenant(conn, slug_b, "Manage B Barbers", "owner-b@example.com")
            conn.commit()

        limited_db = Database(DatabaseSettings.from_env({"DATABASE_URL": limited_url, "DATABASE_POOL_MAX_SIZE": "4"}))
        yield ManageEnv(
            owner_url=owner_url,
            limited_db=limited_db,
            biz_a=biz_a,
            biz_b=biz_b,
            slug_a=slug_a,
            slug_b=slug_b,
            ref_a=ref_a,
            ref_b=ref_b,
            token_a=token_a,
            token_b=token_b,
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


def test_manage_view_move_cancel_and_isolation_under_nobypassrls(manage_env: ManageEnv) -> None:
    """view, move, and cancel succeed under NOBYPASSRLS with notifications; cross-tenant access fails closed."""
    mailer = _SimulatedMailer()
    notifier = Notifier(manage_env.limited_db, mailer, "https://book.example.com")
    manage = ManageService(manage_env.limited_db, notifier=notifier)

    # 1. View own booking succeeds; wrong token or cross-tenant slug fails closed.
    viewed = manage.view(manage_env.slug_a, manage_env.ref_a, manage_env.token_a)
    assert viewed.reference == manage_env.ref_a and viewed.status == "confirmed"
    with pytest.raises(NotFoundError):
        manage.view(manage_env.slug_a, manage_env.ref_a, "wrong-token")
    with pytest.raises(NotFoundError):
        manage.view(manage_env.slug_b, manage_env.ref_a, manage_env.token_a)

    # 2. Move Tenant A's booking to a new slot -> succeeds + sends customer & owner emails.
    new_day = (datetime.now(UTC) + timedelta(days=5)).date()
    moved = manage.move(manage_env.slug_a, manage_env.ref_a, manage_env.token_a, new_day, "11:00")
    local_start = moved.starts_at.astimezone(moved.business.zone)
    assert local_start.date() == new_day and local_start.strftime("%H:%M") == "11:00"
    assert len(mailer.sent) == 2

    # 3. Cancel Tenant A's booking -> succeeds + sends customer & owner emails.
    cancelled = manage.cancel(manage_env.slug_a, manage_env.ref_a, manage_env.token_a)
    assert cancelled.status == "cancelled"
    assert len(mailer.sent) == 4

    # 4. Verify Tenant A logs/status and that Tenant B is completely untouched.
    with psycopg.connect(manage_env.owner_url) as conn:
        assert conn.execute(
            "SELECT status FROM bookings WHERE business_id = %s AND reference = %s",
            (manage_env.biz_a, manage_env.ref_a),
        ).fetchone() == ("cancelled",)
        assert conn.execute(
            "SELECT status FROM bookings WHERE business_id = %s AND reference = %s",
            (manage_env.biz_b, manage_env.ref_b),
        ).fetchone() == ("confirmed",)
        assert conn.execute(
            "SELECT count(*) FROM email_log WHERE business_id = %s", (manage_env.biz_a,)
        ).fetchone() == (4,)
        assert conn.execute(
            "SELECT count(*) FROM email_log WHERE business_id = %s", (manage_env.biz_b,)
        ).fetchone() == (0,)
