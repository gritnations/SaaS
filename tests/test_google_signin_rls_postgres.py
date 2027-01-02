"""Google sign-in cleanup scoping under BYPASSRLS and NOBYPASSRLS on a disposable PostgreSQL server.

Skipped unless ``UPGRADE_TEST_SERVER_URL`` is set: a superuser's connection to a fresh, disposable PostgreSQL server.
``scripts/upgrade_check.sh`` starts one in a container, runs this file and fails if anything is skipped.

Temporary test policies:
    The migrations do not yet define ``app_api`` row-level security policies or drop ``BYPASSRLS`` from ``app_api``.
    This suite creates a dedicated non-owner, ``NOBYPASSRLS``, ``NOINHERIT`` login (``google_rls_app_api``) on its own
    disposable database, mirrors ``app_api`` table/column/function privileges, and installs **temporary, non-deployed**
    canonical RLS policies for that login.
"""

from __future__ import annotations

import os
import secrets
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import psycopg
import pytest
from cryptography.fernet import Fernet, MultiFernet
from psycopg import sql
from psycopg.conninfo import make_conninfo

from booking.google import GoogleConnectionService, GoogleGrant, GoogleSetup
from booking.owner import ConflictError, InvalidChangeError
from postgres import Database, DatabaseSettings
from scripts import migrate

URL_ENV = "UPGRADE_TEST_SERVER_URL"

pytestmark = pytest.mark.skipif(not os.environ.get(URL_ENV), reason=f"{URL_ENV} is not set")

DATABASE = "google_rls_check"
MIGRATOR = "upgrade_migrator"
LIMITED = "google_rls_app_api"
TENANT_TABLES = ("businesses", "business_members", "google_sign_ins", "google_connections", "google_account_claims")
TENANT_EXPR = "NULLIF(current_setting('app.business_id', true), '')::uuid"


@dataclass(frozen=True)
class GoogleEnv:
    """Connections and seeded two-tenant fixtures for the disposable Google sign-in RLS database."""

    owner_url: str
    limited_db: Database
    biz_a: str
    biz_b: str
    slug_a: str
    slug_b: str
    user_a: str
    user_b: str


class _StubOAuth:
    """Minimal Google OAuth stub supporting start, finish, and deterministic revoke hooks."""

    def __init__(
        self,
        email: str = "Owner@Example.com",
        on_revoke: Callable[[str], None] | None = None,
        revoke_result: bool = True,
        sub: str | None = None,
    ) -> None:
        """Configure the email/sub returned on exchange, optional hook during revoke, and revoke outcome."""
        self.email = email
        self.sub = sub
        self.revoked: list[str] = []
        self._on_revoke = on_revoke
        self.revoke_result = revoke_result

    def authorisation_page(self, return_to: str, state: str, challenge: str) -> str:
        """Return a deterministic consent URL carrying ``state``."""
        return f"https://accounts.example.com/auth?state={state}"

    def exchange(self, code: str, verifier: str, return_to: str) -> GoogleGrant:
        """Return a deterministic calendar-enabled grant."""
        subject = self.sub if self.sub is not None else f"sub-{self.email.strip().lower()}"
        return GoogleGrant(email=self.email, sub=subject, refresh_token=f"refresh-{code}", calendar=True)

    def revoke(self, refresh_token: str) -> bool:
        """Run optional race hook and record the revoked token."""
        if self._on_revoke is not None:
            self._on_revoke(refresh_token)
        self.revoked.append(refresh_token)
        return self.revoke_result


def _url(base: str, user: str, password: str, dbname: str) -> str:
    """Build a PostgreSQL connection string for ``user`` and ``dbname`` from ``base``."""
    return make_conninfo(base, user=user, password=password, dbname=dbname)


def _copy_app_api_privileges(conn: psycopg.Connection[tuple[object, ...]], target_role: str) -> None:
    """Mirror ``app_api`` table, column, and lookup function privileges onto ``target_role``."""
    ident = sql.Identifier(target_role)
    conn.execute(sql.SQL("GRANT USAGE ON SCHEMA public, app_private TO {}").format(ident))
    for table in TENANT_TABLES:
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
            "CREATE POLICY ggl_temp_businesses_rls ON public.businesses FOR ALL TO {} "
            "USING (id = " + TENANT_EXPR + ") WITH CHECK (id = " + TENANT_EXPR + ")"
        ).format(ident)
    )
    for table in ("business_members", "google_sign_ins", "google_connections", "google_account_claims"):
        conn.execute(
            sql.SQL(
                "CREATE POLICY {} ON public.{} FOR ALL TO {} "
                "USING (business_id = " + TENANT_EXPR + ") WITH CHECK (business_id = " + TENANT_EXPR + ")"
            ).format(sql.Identifier(f"ggl_temp_{table}_rls"), sql.Identifier(table), ident)
        )


def _seed_tenant(conn: psycopg.Connection[tuple[object, ...]], slug: str, name: str) -> tuple[str, str]:
    """Insert one business and its owner membership."""
    biz_id = str(uuid.uuid4())
    user_id = str(uuid.uuid4())
    conn.execute(
        "INSERT INTO businesses (id, slug, name, plan, time_zone, currency) "
        "VALUES (%s, %s, %s, 'free', 'Europe/London', 'GBP')",
        (biz_id, slug, name),
    )
    conn.execute(
        "INSERT INTO business_members (business_id, user_id, role, display_name) VALUES (%s, %s, 'owner', 'Owner')",
        (biz_id, user_id),
    )
    return biz_id, user_id


@pytest.fixture(scope="module")
def google_env() -> Iterator[GoogleEnv]:
    """Create a fresh disposable database with two tenants and a NOBYPASSRLS Google sign-in login."""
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
            slug_a, slug_b = "ggl-tenant-a", "ggl-tenant-b"
            biz_a, user_a = _seed_tenant(conn, slug_a, "Google A Salon")
            biz_b, user_b = _seed_tenant(conn, slug_b, "Google B Barbers")
            conn.commit()

        limited_db = Database(DatabaseSettings.from_env({"DATABASE_URL": limited_url, "DATABASE_POOL_MAX_SIZE": "4"}))
        yield GoogleEnv(
            owner_url=owner_url,
            limited_db=limited_db,
            biz_a=biz_a,
            biz_b=biz_b,
            slug_a=slug_a,
            slug_b=slug_b,
            user_a=user_a,
            user_b=user_b,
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


def _make_service(db: Database, oauth: _StubOAuth | None = None) -> GoogleConnectionService:
    """Build a ``GoogleConnectionService`` with a stubbed OAuth client and ephemeral token cipher."""
    cipher = MultiFernet([Fernet(Fernet.generate_key())])
    setup = GoogleSetup(oauth=oauth or _StubOAuth(), cipher=cipher)
    return GoogleConnectionService(db, setup, "https://app.example.com/google/return")


def _connect(svc: GoogleConnectionService, user_id: str, slug: str, code: str) -> None:
    """Run start() + finish() through ``svc`` using the stubbed OAuth state."""
    url = svc.start(user_id, slug)
    state = parse_qs(urlparse(url).query)["state"][0]
    svc.finish(user_id, slug, code, state)


@pytest.mark.parametrize("use_bypass", [False, True])
def test_start_cleanup_is_scoped_to_authorised_business(google_env: GoogleEnv, use_bypass: bool) -> None:
    """start() deletes only the authorised business's expired sign-ins, even under BYPASSRLS."""
    expired_a = secrets.token_bytes(32)
    expired_b = secrets.token_bytes(32)
    active_b = secrets.token_bytes(32)

    verifier = secrets.token_urlsafe(64)
    with psycopg.connect(google_env.owner_url) as conn:
        conn.execute("DELETE FROM google_sign_ins WHERE business_id IN (%s, %s)", (google_env.biz_a, google_env.biz_b))
        conn.execute(
            "INSERT INTO google_sign_ins (state_hash, business_id, user_id, code_verifier, created_at, expires_at) "
            "VALUES (%s, %s, %s, %s, now() - interval '20 minutes', now() - interval '10 minutes'), "
            "(%s, %s, %s, %s, now() - interval '20 minutes', now() - interval '10 minutes'), "
            "(%s, %s, %s, %s, now(), now() + interval '10 minutes')",
            (
                expired_a,
                google_env.biz_a,
                google_env.user_a,
                verifier,
                expired_b,
                google_env.biz_b,
                google_env.user_b,
                verifier,
                active_b,
                google_env.biz_b,
                google_env.user_b,
                verifier,
            ),
        )

    db = (
        Database(DatabaseSettings.from_env({"DATABASE_URL": google_env.owner_url, "DATABASE_POOL_MAX_SIZE": "2"}))
        if use_bypass
        else google_env.limited_db
    )
    try:
        url = _make_service(db).start(google_env.user_a, google_env.slug_a)
        assert url.startswith("https://accounts.example.com/auth?state=")
    finally:
        if use_bypass:
            db.close()

    with psycopg.connect(google_env.owner_url) as conn:
        a_hashes = {
            bytes(r[0])
            for r in conn.execute(
                "SELECT state_hash FROM google_sign_ins WHERE business_id = %s", (google_env.biz_a,)
            ).fetchall()
        }
        b_hashes = {
            bytes(r[0])
            for r in conn.execute(
                "SELECT state_hash FROM google_sign_ins WHERE business_id = %s", (google_env.biz_b,)
            ).fetchall()
        }
    assert expired_a not in a_hashes and len(a_hashes) == 1
    assert b_hashes == {expired_b, active_b}


def _reset_google_state(owner_url: str, biz_a: str, biz_b: str) -> None:
    """Clear connections, claims, and sign-ins for both test businesses as owner."""
    with psycopg.connect(owner_url) as conn:
        for table in ("google_connections", "google_account_claims", "google_sign_ins"):
            conn.execute(
                sql.SQL("DELETE FROM {} WHERE business_id IN (%s, %s)").format(sql.Identifier(table)),
                (biz_a, biz_b),
            )


def test_unique_google_account_and_disconnect_revoke_order_under_nobypassrls(google_env: GoogleEnv) -> None:
    """Under NOBYPASSRLS, one Google account binds to one business and disconnect blocks duplicates and reconnects."""
    _reset_google_state(google_env.owner_url, google_env.biz_a, google_env.biz_b)

    oauth_a = _StubOAuth(email="Owner@Example.com")
    oauth_b = _StubOAuth(email="owner@example.com")
    svc_a = _make_service(google_env.limited_db, oauth_a)
    svc_b = _make_service(google_env.limited_db, oauth_b)

    # 1. Tenant A connects; Tenant B with different casing is refused and Tenant A is not revoked.
    _connect(svc_a, google_env.user_a, google_env.slug_a, "code-a1")
    with pytest.raises(ConflictError):
        _connect(svc_b, google_env.user_b, google_env.slug_b, "code-b1")
    assert oauth_a.revoked == [] and oauth_b.revoked == []

    # 2. During Tenant A's in-flight /revoke:
    #    - Tenant B cannot claim the account (ConflictError).
    #    - A duplicate disconnect on Tenant A is refused (ConflictError).
    #    - A same-business reconnect on Tenant A is refused (ConflictError).
    in_flight_refusals: list[str] = []

    def probe_during_disconnect_revoke(_token: str) -> None:
        """Exercise competing operations while Tenant A's disconnect revocation is in flight."""
        for label, action in (
            ("tenant_b_claim", lambda: _connect(svc_b, google_env.user_b, google_env.slug_b, "code-b-race")),
            ("dup_disconnect", lambda: svc_a.disconnect(google_env.user_a, google_env.slug_a)),
            ("same_biz_reconnect", lambda: _connect(svc_a, google_env.user_a, google_env.slug_a, "code-a-race")),
        ):
            try:
                action()
            except ConflictError:
                in_flight_refusals.append(label)

    oauth_a._on_revoke = probe_during_disconnect_revoke
    svc_a.disconnect(google_env.user_a, google_env.slug_a)
    assert in_flight_refusals == ["tenant_b_claim", "dup_disconnect", "same_biz_reconnect"]
    assert oauth_a.revoked == ["refresh-code-a1"]

    # 3. After disconnect finalises, Tenant B can connect the released account cleanly.
    _connect(svc_b, google_env.user_b, google_env.slug_b, "code-b2")
    assert svc_b.connection(google_env.user_b, google_env.slug_b).connected is True


def test_account_replacement_reserves_old_account_until_revoked(google_env: GoogleEnv) -> None:
    """Switching X -> Y keeps X reserved until /revoke confirms, blocking Tenant B from claiming X early."""
    _reset_google_state(google_env.owner_url, google_env.biz_a, google_env.biz_b)

    oauth_a = _StubOAuth(email="x@example.com")
    oauth_b = _StubOAuth(email="x@example.com")
    svc_a = _make_service(google_env.limited_db, oauth_a)
    svc_b = _make_service(google_env.limited_db, oauth_b)

    _connect(svc_a, google_env.user_a, google_env.slug_a, "code-x")
    oauth_a.email = "y@example.com"
    blocked_during_replace: list[bool] = []

    def try_claim_x_during_replace(_token: str) -> None:
        """Attempt to claim old account X from Tenant B while Tenant A's X -> Y revoke is in flight."""
        try:
            _connect(svc_b, google_env.user_b, google_env.slug_b, "code-bx-race")
        except ConflictError:
            blocked_during_replace.append(True)

    oauth_a._on_revoke = try_claim_x_during_replace
    _connect(svc_a, google_env.user_a, google_env.slug_a, "code-y")
    assert blocked_during_replace == [True]
    assert oauth_a.revoked == ["refresh-code-x"]

    # Once X's revocation finalises, Tenant B can connect X cleanly.
    _connect(svc_b, google_env.user_b, google_env.slug_b, "code-bx-ok")
    assert svc_b.connection(google_env.user_b, google_env.slug_b).account_email == "x@example.com"


def test_failed_revoke_and_interrupted_finalisation_retain_reservation(
    google_env: GoogleEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Provider refusal/timeout or interrupted finalisation retains the revoking reservation."""
    _reset_google_state(google_env.owner_url, google_env.biz_a, google_env.biz_b)

    # 1. Provider refuses / times out (revoke returns False) -> reservation stays persisted.
    oauth_a = _StubOAuth(email="stuck@example.com", revoke_result=False)
    oauth_b = _StubOAuth(email="stuck@example.com")
    svc_a = _make_service(google_env.limited_db, oauth_a)
    svc_b = _make_service(google_env.limited_db, oauth_b)

    _connect(svc_a, google_env.user_a, google_env.slug_a, "code-stuck")
    view = svc_a.disconnect(google_env.user_a, google_env.slug_a)
    assert view.connected is False
    with pytest.raises(ConflictError):
        _connect(svc_b, google_env.user_b, google_env.slug_b, "code-b-blocked")
    with pytest.raises(ConflictError):
        _connect(svc_a, google_env.user_a, google_env.slug_a, "code-a-blocked")

    # Elapsed time alone must NOT authorize a second disconnect to take over the revoking reservation.
    with psycopg.connect(google_env.owner_url) as conn:
        conn.execute(
            "UPDATE google_account_claims SET updated_at = now() - interval '10 minutes' "
            "WHERE business_id = %s AND state = 'revoking'",
            (google_env.biz_a,),
        )
    oauth_a.revoke_result = True
    with pytest.raises(ConflictError):
        svc_a.disconnect(google_env.user_a, google_env.slug_a)
    with pytest.raises(ConflictError):
        _connect(svc_b, google_env.user_b, google_env.slug_b, "code-b-still-blocked")

    # 2. Interrupted finalisation (DB failure after revoke succeeds) -> reservation stays persisted.
    _reset_google_state(google_env.owner_url, google_env.biz_a, google_env.biz_b)
    oauth_a2 = _StubOAuth(email="interrupted@example.com", revoke_result=True)
    oauth_b2 = _StubOAuth(email="interrupted@example.com")
    svc_a2 = _make_service(google_env.limited_db, oauth_a2)
    svc_b2 = _make_service(google_env.limited_db, oauth_b2)

    _connect(svc_a2, google_env.user_a, google_env.slug_a, "code-int")
    monkeypatch.setattr(svc_a2, "_finalise_revocation", lambda *_args: None)
    svc_a2.disconnect(google_env.user_a, google_env.slug_a)
    with pytest.raises(ConflictError):
        _connect(svc_b2, google_env.user_b, google_env.slug_b, "code-b-int-blocked")


def test_delayed_oauth_exchange_rejected_by_durable_revocation_boundary(google_env: GoogleEnv) -> None:
    """A sign-in started before revocation completes is rejected even after revocation finalises."""
    _reset_google_state(google_env.owner_url, google_env.biz_a, google_env.biz_b)
    oauth_a = _StubOAuth(email="delayed@example.com", sub="google-sub-delayed")
    oauth_b = _StubOAuth(email="delayed@example.com", sub="google-sub-delayed")
    svc_a = _make_service(google_env.limited_db, oauth_a)
    svc_b = _make_service(google_env.limited_db, oauth_b)

    _connect(svc_a, google_env.user_a, google_env.slug_a, "code-initial")
    # Tenant B starts its OAuth sign-in before Tenant A's revocation completes.
    url_b = svc_b.start(google_env.user_b, google_env.slug_b)
    state_b = parse_qs(urlparse(url_b).query)["state"][0]

    # Tenant A disconnects and completes revocation, writing a durable state='revoked' boundary.
    svc_a.disconnect(google_env.user_a, google_env.slug_a)

    # Tenant B's overlapping sign-in must be rejected rather than storing a potentially revoked grant.
    with pytest.raises(InvalidChangeError):
        svc_b.finish(google_env.user_b, google_env.slug_b, "code-stale", state_b)
    assert svc_b.connection(google_env.user_b, google_env.slug_b).connected is False

    # A fresh sign-in started strictly after revocation completes succeeds.
    _connect(svc_b, google_env.user_b, google_env.slug_b, "code-fresh")
    assert svc_b.connection(google_env.user_b, google_env.slug_b).account_email == "delayed@example.com"


def test_account_identity_enforced_by_sub_across_email_changes(google_env: GoogleEnv) -> None:
    """Uniqueness and same-account reconnect follow the verified Google sub even if the email changes."""
    _reset_google_state(google_env.owner_url, google_env.biz_a, google_env.biz_b)
    oauth_a = _StubOAuth(email="first@example.com", sub="google-sub-stable")
    oauth_b = _StubOAuth(email="renamed@example.com", sub="google-sub-stable")
    svc_a = _make_service(google_env.limited_db, oauth_a)
    svc_b = _make_service(google_env.limited_db, oauth_b)

    _connect(svc_a, google_env.user_a, google_env.slug_a, "code-first")
    with pytest.raises(ConflictError):
        _connect(svc_b, google_env.user_b, google_env.slug_b, "code-other-biz")

    oauth_a.email = "renamed@example.com"
    _connect(svc_a, google_env.user_a, google_env.slug_a, "code-renamed")
    assert oauth_a.revoked == []
    assert svc_a.connection(google_env.user_a, google_env.slug_a).account_email == "renamed@example.com"
