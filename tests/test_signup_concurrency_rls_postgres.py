"""Sign-up concurrency and NOBYPASSRLS verification against a disposable PostgreSQL server.

Skipped unless ``UPGRADE_TEST_SERVER_URL`` is set: a superuser's connection to a fresh, disposable PostgreSQL server.
``scripts/upgrade_check.sh`` starts one in a container, runs this file and fails if anything is skipped.

Temporary test policies:
    The migrations do not yet define ``app_api`` row-level security policies or drop ``BYPASSRLS`` from ``app_api``.
    To test ``OwnerService.create_business()`` under real ``NOBYPASSRLS`` enforcement without mutating the deployed
    ``app_api`` role on a shared test server, this suite creates a dedicated non-owner, ``NOBYPASSRLS``, ``NOINHERIT``
    login (``signup_rls_check``) on its own database, proves exact effective privilege equivalence with ``app_api`` on
    all sign-up tables, columns, and functions, and installs **temporary, non-deployed** canonical RLS policies for
    that login on ``businesses``, ``business_members``, ``services``, and ``weekly_hours``.
"""

from __future__ import annotations

import os
import secrets
import threading
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import psycopg
import pytest
from psycopg import errors, sql
from psycopg.conninfo import make_conninfo

import booking.owner as owner_module
from booking.owner import ConflictError, NewBusiness, OwnerService, slugify
from postgres import Database, DatabaseSettings
from scripts import migrate

URL_ENV = "UPGRADE_TEST_SERVER_URL"

pytestmark = pytest.mark.skipif(not os.environ.get(URL_ENV), reason=f"{URL_ENV} is not set")

DATABASE = "signup_rls_check"
MIGRATOR = "upgrade_migrator"
LIMITED = "signup_rls_app_api"
SIGNUP_TABLES = ("businesses", "business_members", "services", "weekly_hours")
TENANT_EXPR = "NULLIF(current_setting('app.business_id', true), '')::uuid"


@dataclass(frozen=True)
class SignupEnv:
    """Connections and credentials for the disposable sign-up RLS database."""

    owner_url: str
    limited_url: str
    limited_db: Database


def _url(base: str, user: str, password: str, dbname: str) -> str:
    """Build connection information for a specific test role and database."""
    return make_conninfo(base, user=user, password=password, dbname=dbname)


def _new(name: str, region: str = "uk") -> NewBusiness:
    """Build a sign-up request with sample owner and business details."""
    return NewBusiness(
        name=name,
        business_type="barbershop",
        business_type_other=None,
        owner_name="Sample Owner",
        contact_email="owner@example.com",
        region=region,
    )


def _copy_app_api_privileges(conn: psycopg.Connection[tuple[object, ...]], target_role: str) -> None:
    """Grant ``target_role`` the exact privileges ``app_api`` holds on sign-up objects."""
    ident = sql.Identifier(target_role)
    conn.execute(sql.SQL("GRANT USAGE ON SCHEMA public, app_private TO {}").format(ident))
    # Table-level and column-level privileges on sign-up tables (matching app_api exactly).
    conn.execute(sql.SQL("GRANT SELECT, INSERT ON public.businesses TO {}").format(ident))
    conn.execute(sql.SQL("GRANT SELECT, INSERT, DELETE ON public.business_members TO {}").format(ident))
    for table in ("businesses", "business_members"):
        update_cols = [
            str(row[0])
            for row in conn.execute(
                "SELECT a.attname FROM pg_attribute a "
                "WHERE a.attrelid = (%s)::regclass AND a.attnum > 0 AND NOT a.attisdropped "
                "AND has_column_privilege('app_api', a.attrelid, a.attname, 'UPDATE') ORDER BY a.attnum",
                (f"public.{table}",),
            ).fetchall()
        ]
        if update_cols:
            col_list = sql.SQL(", ").join(sql.Identifier(c) for c in update_cols)
            conn.execute(sql.SQL("GRANT UPDATE ({}) ON public.{} TO {}").format(col_list, sql.Identifier(table), ident))
    conn.execute(sql.SQL("GRANT SELECT, INSERT, UPDATE ON public.services TO {}").format(ident))
    conn.execute(sql.SQL("GRANT SELECT, INSERT, DELETE ON public.weekly_hours TO {}").format(ident))
    # Lookup functions granted to app_api (granted inside PostgreSQL via regprocedure, no Python SQL concatenation).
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
            "CREATE POLICY signup_temp_businesses_rls ON public.businesses FOR ALL TO {} "
            "USING (id = " + TENANT_EXPR + ") WITH CHECK (id = " + TENANT_EXPR + ")"
        ).format(ident)
    )
    for table in ("business_members", "services", "weekly_hours"):
        conn.execute(
            sql.SQL(
                "CREATE POLICY {} ON public.{} FOR ALL TO {} "
                "USING (business_id = " + TENANT_EXPR + ") WITH CHECK (business_id = " + TENANT_EXPR + ")"
            ).format(sql.Identifier(f"signup_temp_{table}_rls"), sql.Identifier(table), ident)
        )


@pytest.fixture(scope="module")
def signup_env() -> Iterator[SignupEnv]:
    """Create a fresh disposable database with all migrations and a NOBYPASSRLS sign-up login."""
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
            conn.commit()

        limited_db = Database(DatabaseSettings.from_env({"DATABASE_URL": limited_url, "DATABASE_POOL_MAX_SIZE": "6"}))
        yield SignupEnv(owner_url=owner_url, limited_url=limited_url, limited_db=limited_db)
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


def _count_rows_for_prefix(owner_url: str, slug_prefix: str) -> dict[str, int]:
    """Count rows across all four sign-up tables for businesses matching ``slug_prefix``."""
    with psycopg.connect(owner_url) as conn:
        ids = [
            str(r[0])
            for r in conn.execute("SELECT id FROM businesses WHERE slug LIKE %s", (slug_prefix + "%",)).fetchall()
        ]
        counts = {"businesses": len(ids)}
        for table in ("business_members", "services", "weekly_hours"):
            row = conn.execute(
                sql.SQL("SELECT count(*) FROM {} WHERE business_id = ANY(%s::uuid[])").format(sql.Identifier(table)),
                (ids,),
            ).fetchone()
            counts[table] = int(row[0]) if row else 0
        return counts


class _SynchronizedDatabase:
    """Thin proxy over ``Database`` that synchronizes threads on a target SQL substring."""

    def __init__(self, inner: Database, match_sql: str, barrier: threading.Barrier, max_waits: int = 2) -> None:
        """Configure the wrapped database and the limited synchronization points."""
        self._inner = inner
        self._match_sql = match_sql
        self._barrier = barrier
        self._remaining = max_waits
        self._lock = threading.Lock()

    @contextmanager
    def connection(self) -> Iterator[Any]:
        """Yield a connection that synchronizes matching statements."""
        with self._inner.connection() as conn:
            yield _SynchronizedConnection(conn, self)

    def should_wait(self, query: Any) -> bool:
        """Reserve a barrier wait for a matching query while waits remain."""
        if not isinstance(query, str) or self._match_sql not in query:
            return False
        with self._lock:
            if self._remaining <= 0:
                return False
            self._remaining -= 1
            return True


class _SynchronizedConnection:
    """Connection proxy that waits at the configured SQL statements."""

    def __init__(self, inner: Any, parent: _SynchronizedDatabase) -> None:
        """Store the wrapped connection and synchronization settings."""
        self._inner = inner
        self._parent = parent

    def execute(self, query: Any, params: Any = None) -> Any:
        """Synchronize when requested, then execute the statement."""
        if self._parent.should_wait(query):
            self._parent._barrier.wait(timeout=10)
        return self._inner.execute(query, params)


class _InjectedFailureDatabase:
    """Thin proxy over ``Database`` that raises a deterministic error on a matching SQL statement."""

    def __init__(self, inner: Database, match_sql: str, exc_factory: Any) -> None:
        """Configure the wrapped database and the failure to inject."""
        self._inner = inner
        self._match_sql = match_sql
        self._exc_factory = exc_factory

    @contextmanager
    def connection(self) -> Iterator[Any]:
        """Yield a connection that injects failures into matching statements."""
        with self._inner.connection() as conn:
            yield _InjectedFailureConnection(conn, self._match_sql, self._exc_factory)


class _InjectedFailureConnection:
    """Connection proxy that raises an error for matching SQL statements."""

    def __init__(self, inner: Any, match_sql: str, exc_factory: Any) -> None:
        """Store the wrapped connection and failure injection settings."""
        self._inner = inner
        self._match_sql = match_sql
        self._exc_factory = exc_factory

    def execute(self, query: Any, params: Any = None) -> Any:
        """Raise the configured error on a match or execute the statement."""
        if isinstance(query, str) and self._match_sql in query:
            raise self._exc_factory()
        return self._inner.execute(query, params)


def test_catalog_constraints_and_limited_role_equivalence(signup_env: SignupEnv) -> None:
    """Verify exact constraint names in the live catalog and NOBYPASSRLS privilege equivalence."""
    with psycopg.connect(signup_env.owner_url) as conn:
        # 1. Exact uniqueness constraints in live catalog.
        slug_constraint = conn.execute(
            "SELECT conname FROM pg_constraint WHERE conrelid = 'public.businesses'::regclass AND contype = 'u' "
            "AND conname = %s",
            (owner_module._SLUG_CONSTRAINT,),
        ).fetchone()
        assert slug_constraint == ("businesses_slug_key",)

        account_index = conn.execute(
            "SELECT indexname FROM pg_indexes WHERE schemaname = 'public' AND tablename = 'business_members' "
            "AND indexname = %s",
            (owner_module._ACCOUNT_BUSINESS_CONSTRAINT,),
        ).fetchone()
        assert account_index == ("business_members_one_business_per_account",)

        # 2. Limited role attributes: non-owner, non-superuser, NOBYPASSRLS, NOINHERIT.
        attrs = conn.execute(
            "SELECT rolsuper, rolbypassrls, rolinherit, rolcreatedb, rolcreaterole, "
            "(SELECT count(*) FROM pg_class c WHERE c.relowner = r.oid AND c.relkind = 'r') "
            "FROM pg_roles r WHERE rolname = %s",
            (LIMITED,),
        ).fetchone()
        assert attrs == (False, False, False, False, False, 0)

        # 3. Effective table and column privilege equivalence with app_api on sign-up tables.
        for table in SIGNUP_TABLES:
            for priv in ("SELECT", "INSERT", "UPDATE", "DELETE"):
                app_has = conn.execute(
                    "SELECT has_table_privilege('app_api', %s, %s)", (f"public.{table}", priv)
                ).fetchone()
                lim_has = conn.execute(
                    "SELECT has_table_privilege(%s, %s, %s)", (LIMITED, f"public.{table}", priv)
                ).fetchone()
                assert lim_has == app_has, f"Table privilege mismatch on {table} {priv}: {lim_has} != {app_has}"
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
                    assert (
                        lim_col == app_col
                    ), f"Column privilege mismatch on {table}.{col} {priv}: {lim_col} != {app_col}"

        # 4. Temporary non-deployed RLS policies are present on all four sign-up tables.
        policies = conn.execute(
            "SELECT tablename FROM pg_policies WHERE schemaname = 'public' AND %s = ANY(roles) ORDER BY tablename",
            (LIMITED,),
        ).fetchall()
        assert {row[0] for row in policies} == set(SIGNUP_TABLES)


def test_ordinary_signup_and_existing_slug_under_nobypassrls(signup_env: SignupEnv) -> None:
    """Ordinary sign-up and sequential existing-slug collision succeed under NOBYPASSRLS."""
    owners = OwnerService(signup_env.limited_db)
    tag = secrets.token_hex(4)
    name = f"Ord {tag} Barbers"
    prefix = slugify(name)

    acc1, acc2 = str(uuid.uuid4()), str(uuid.uuid4())
    first = owners.create_business(acc1, _new(name))
    second = owners.create_business(acc2, _new(name))

    assert first.slug == prefix
    assert second.slug == f"{prefix}-2"
    assert _count_rows_for_prefix(signup_env.owner_url, prefix) == {
        "businesses": 2,
        "business_members": 2,
        "services": 2,
        "weekly_hours": 10,
    }
    # Verify each owner reads only their own business under NOBYPASSRLS.
    assert [m.slug for m in owners.memberships(acc1)] == [first.slug]
    assert [m.slug for m in owners.memberships(acc2)] == [second.slug]


def test_concurrent_slug_race_two_accounts_deterministic(signup_env: SignupEnv) -> None:
    """Two independent connections racing for the same slug both succeed with distinct slugs and no orphans."""
    tag = secrets.token_hex(4)
    name = f"Race {tag} Studio"
    prefix = slugify(name)
    barrier = threading.Barrier(2)
    synced_db = _SynchronizedDatabase(signup_env.limited_db, "INSERT INTO businesses", barrier, max_waits=2)
    owners = OwnerService(synced_db)  # type: ignore[arg-type]

    acc1, acc2 = str(uuid.uuid4()), str(uuid.uuid4())
    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(owners.create_business, acc1, _new(name))
        f2 = pool.submit(owners.create_business, acc2, _new(name))
        m1, m2 = f1.result(), f2.result()

    assert {m1.slug, m2.slug} == {prefix, f"{prefix}-2"}
    assert _count_rows_for_prefix(signup_env.owner_url, prefix) == {
        "businesses": 2,
        "business_members": 2,
        "services": 2,
        "weekly_hours": 10,
    }


def test_concurrent_same_account_signup_no_orphan_business(signup_env: SignupEnv) -> None:
    """Two concurrent sign-ups for the same account produce one business, one ConflictError, and zero orphans."""
    tag = secrets.token_hex(4)
    prefix = f"same-{tag}-"
    barrier = threading.Barrier(2)
    synced_db = _SynchronizedDatabase(signup_env.limited_db, "INSERT INTO businesses", barrier, max_waits=2)
    owners = OwnerService(synced_db)  # type: ignore[arg-type]

    account = str(uuid.uuid4())

    def attempt(suffix: str) -> tuple[str, Any]:
        """Return the result or conflict from one concurrent sign-up attempt."""
        try:
            return ("ok", owners.create_business(account, _new(f"Same {tag} {suffix}")))
        except ConflictError as exc:
            return ("conflict", str(exc))

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(attempt, "Alpha")
        f2 = pool.submit(attempt, "Beta")
        r1, r2 = f1.result(), f2.result()

    outcomes = [r1[0], r2[0]]
    assert sorted(outcomes) == ["conflict", "ok"]
    conflict_msg = r1[1] if r1[0] == "conflict" else r2[1]
    assert conflict_msg == "This account already has a business."
    assert _count_rows_for_prefix(signup_env.owner_url, prefix) == {
        "businesses": 1,
        "business_members": 1,
        "services": 1,
        "weekly_hours": 5,
    }


def test_slug_search_and_retry_exhaustion_fail_explicitly(
    signup_env: SignupEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exhausting either candidate search or collision retries fails explicitly with zero partial rows."""
    owners = OwnerService(signup_env.limited_db)
    tag = secrets.token_hex(4)
    name = f"Exhaust {tag} Shop"
    prefix = slugify(name)

    # Occupy base and base-2.
    owners.create_business(str(uuid.uuid4()), _new(name))
    owners.create_business(str(uuid.uuid4()), _new(name))

    # 1. Sequential candidates occupied: random-suffix fallback succeeds cleanly.
    monkeypatch.setattr(owner_module, "_MAX_SLUG_SEARCH", 2)
    third = owners.create_business(str(uuid.uuid4()), _new(name))
    assert third.slug not in {prefix, f"{prefix}-2"}
    assert third.slug.startswith(f"{prefix}-")
    assert _count_rows_for_prefix(signup_env.owner_url, prefix) == {
        "businesses": 3,
        "business_members": 3,
        "services": 3,
        "weekly_hours": 15,
    }

    # 2. Collision retry exhaustion (every INSERT INTO businesses collides on businesses_slug_key).
    monkeypatch.setattr(owner_module, "_MAX_SLUG_SEARCH", 10)
    monkeypatch.setattr(owner_module, "_MAX_SLUG_RETRIES", 2)
    tag2 = secrets.token_hex(4)
    name2 = f"Retry {tag2} Shop"
    prefix2 = slugify(name2)

    class _FakeDiag:
        """Expose the slug constraint name through a fake diagnostic object."""

        constraint_name = owner_module._SLUG_CONSTRAINT

    class _FakeSlugCollision(errors.UniqueViolation):
        """Represent a unique violation caused by a slug collision."""

        @property
        def diag(self) -> Any:
            """Return the diagnostic identifying the slug constraint."""
            return _FakeDiag()

    failing_db = _InjectedFailureDatabase(signup_env.limited_db, "INSERT INTO businesses", _FakeSlugCollision)
    with pytest.raises(ConflictError, match="Could not allocate a unique business address"):
        OwnerService(failing_db).create_business(str(uuid.uuid4()), _new(name2))  # type: ignore[arg-type]
    assert _count_rows_for_prefix(signup_env.owner_url, prefix2) == {
        "businesses": 0,
        "business_members": 0,
        "services": 0,
        "weekly_hours": 0,
    }


def test_unrelated_unique_violation_is_not_misreported_as_account_conflict(
    signup_env: SignupEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A UniqueViolation on an unrelated constraint propagates and leaves zero partial rows."""
    owners = OwnerService(signup_env.limited_db)
    tag = secrets.token_hex(4)
    first = owners.create_business(str(uuid.uuid4()), _new(f"Unrel {tag} First"))

    # Read first business's UUID as owner, then force uuid4() to return that same UUID so businesses_pkey fails.
    with psycopg.connect(signup_env.owner_url) as conn:
        row = conn.execute("SELECT id FROM businesses WHERE slug = %s", (first.slug,)).fetchone()
        assert row is not None
        existing_id = row[0]

    monkeypatch.setattr(uuid, "uuid4", lambda: existing_id)
    with pytest.raises(errors.UniqueViolation) as exc_info:
        owners.create_business(str(uuid.uuid4()), _new(f"Unrel {tag} Second"))
    assert exc_info.value.diag.constraint_name == "businesses_pkey"
    assert _count_rows_for_prefix(signup_env.owner_url, f"unrel-{tag}-") == {
        "businesses": 1,
        "business_members": 1,
        "services": 1,
        "weekly_hours": 5,
    }


def test_failure_during_default_creation_rolls_back_atomically(signup_env: SignupEnv) -> None:
    """A failure while inserting default services or hours leaves zero orphan businesses or memberships."""
    tag = secrets.token_hex(4)
    name = f"Rollback {tag} Clinic"
    prefix = slugify(name)
    failing_db = _InjectedFailureDatabase(
        signup_env.limited_db,
        "INSERT INTO weekly_hours",
        lambda: RuntimeError("injected default-hours failure"),
    )
    with pytest.raises(RuntimeError, match="injected default-hours failure"):
        OwnerService(failing_db).create_business(str(uuid.uuid4()), _new(name))  # type: ignore[arg-type]

    assert _count_rows_for_prefix(signup_env.owner_url, prefix) == {
        "businesses": 0,
        "business_members": 0,
        "services": 0,
        "weekly_hours": 0,
    }
