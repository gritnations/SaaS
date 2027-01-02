"""Tests for the private lookup functions of migrations 0038 and 0040, against a real PostgreSQL database.

Skipped unless ``BOOKING_TEST_DATABASE_URL`` is set. The database must have every migration applied, including
0041. The tests connect as the database owner, create two businesses with their rows, and call each lookup as
``app_api`` with ``SET ROLE``, after granting it the functions inside the transaction. Everything is rolled back.

What these tests establish: each lookup returns the identifier of the right business and nothing else, an unknown
value gives nothing, no role may run a lookup until a migration grants it (and ``GRANTED_TO_APP_API`` names exactly
those grants), each function runs with the owner's rights and a fixed search path, and a role that does not skip row
security can still use them while it cannot read the tables. They do not establish that the program uses the
lookups. What ``staff_email_in_use`` answers is tested in ``test_staff_email_lookup_postgres.py``. The refund functions
of 0041 share the schema: this file only names them, and ``test_refund_storage_postgres.py`` tests them.
"""

import hashlib
import os
import secrets
import uuid
from dataclasses import dataclass

import psycopg
import pytest
from psycopg import sql
from test_app_api_role_postgres import ROLE, as_limited, owner_connection  # noqa: F401
from test_manage_postgres import URL_ENV

pytestmark = pytest.mark.skipif(not os.environ.get(URL_ENV), reason=f"{URL_ENV} is not set")

SCHEMA = "app_private"
FUNCTIONS = {
    "all_business_ids",
    "business_id_for_booking",
    "business_id_for_booking_reference",
    "business_id_for_checkout",
    "business_id_for_invitation",
    "business_id_for_member",
    "business_id_for_payment",
    "business_id_for_payment_account",
    "business_id_for_slug",
    "business_ids_for_user",
    "google_account_in_use",
    "staff_email_in_use",
}

GRANTED_TO_APP_API: set[str] = {
    "business_id_for_invitation",
    "business_id_for_member",
    "business_id_for_slug",
    "business_ids_for_user",
    "staff_email_in_use",
}
"""The lookups that ``app_api`` may run. A migration that adds a caller grants its lookup and adds the name here, with
the reason in DATABASE_AUTHORITY.md. ``all_business_ids`` stays out until a login for the background jobs exists,
and ``google_account_in_use`` until the cross-business check has an agreed caller and reason."""

REFUND_FUNCTIONS = {
    "admit_refund",
    "apply_refund_notice",
    "begin_refund_request",
    "business_id_for_recorded_payment",
    "businesses_with_due_refunds",
    "check_paid_booking",
    "claim_payment_notice",
    "claim_refund",
    "guard_booking_payment",
    "reconcile_refund",
    "record_booking_payment",
    "refund_gate_state",
    "refund_progress",
    "refund_request_forms",
    "refund_verdict",
    "retain_payment_notice",
}
"""The refund functions of 0041. They are operations, not lookups, so what they return is not limited here."""

REFUNDS_GRANTED_TO_APP_API = {
    "admit_refund",
    "record_booking_payment",
    "refund_gate_state",
    "refund_progress",
    "retain_payment_notice",
}

GOOGLE_OPERATIONS = {"claim_google_account"}
"""The Google account claim operation of 0042. Runs with the owner's rights under ``app.business_id``."""

GOOGLE_GRANTED_TO_APP_API = {"claim_google_account"}
"""The refund functions that ``app_api`` may run. Nothing calls them yet."""

Connection = psycopg.Connection[tuple[object, ...]]


@dataclass
class Tenant:
    """One business with a row for each thing a lookup can start from.

    Attributes:
        id: The business identifier.
        slug: Its web address name.
        user: The signed-in account that is a member.
        booking: A booking's identifier.
        reference: That booking's reference.
        checkout: That booking's checkout identifier.
        payment: That booking's payment identifier.
        account: The business's payment account.
        token_hash: The hash of a team invitation's secret.
        google_email: The Google account connected to it.
    """

    id: str
    slug: str
    user: str
    booking: str
    reference: str
    checkout: str
    payment: str
    account: str
    token_hash: bytes
    google_email: str


def make_tenant(connection: Connection) -> Tenant:
    """Insert a business with a member, a booking, an invitation and a Google connection.

    Args:
        connection: The owner's connection, in a transaction that is rolled back.

    Returns:
        The identifiers to look up.
    """
    slug = "lookup-" + secrets.token_hex(5)
    user = str(uuid.uuid4())
    account = "acct_" + secrets.token_hex(6)
    reference = secrets.token_hex(5).upper()
    checkout = "cs_" + secrets.token_hex(8)
    payment = "pi_" + secrets.token_hex(8)
    token_hash = hashlib.sha256(secrets.token_bytes(16)).digest()
    google_email = f"{secrets.token_hex(4)}@example.com"
    business = str(
        connection.execute(
            "INSERT INTO businesses (slug, name, payment_account_id) VALUES (%s, 'Lookup Co', %s) RETURNING id",
            (slug, account),
        ).fetchone()[  # type: ignore[index]
            0
        ]
    )
    connection.execute(
        "INSERT INTO business_members (business_id, user_id, role) VALUES (%s, %s, 'owner')", (business, user)
    )
    service = connection.execute(
        "INSERT INTO services (business_id, slug, name, duration_minutes, price_minor) "
        "VALUES (%s, 'cut', 'Cut', 30, 0) RETURNING id",
        (business,),
    ).fetchone()[  # type: ignore[index]
        0
    ]
    booking = str(
        connection.execute(
            "INSERT INTO bookings (business_id, service_id, reference, status, starts_at, ends_at, blocked_until, "
            "price_minor, customer_name, customer_email, checkout_id, payment_id, payment_provider) "
            "VALUES (%s, %s, %s, 'confirmed', now() + interval '2 days', now() + interval '2 days 30 minutes', "
            "now() + interval '2 days 30 minutes', 0, 'Customer', 'customer@example.com', %s, %s, 'stripe') "
            "RETURNING id",
            (business, service, reference, checkout, payment),
        ).fetchone()[  # type: ignore[index]
            0
        ]
    )
    connection.execute(
        "INSERT INTO team_invitations (business_id, email, name, token_hash, expires_at) "
        "VALUES (%s, %s, 'Invitee', %s, now() + interval '1 day')",
        (business, f"invitee-{secrets.token_hex(3)}@example.com", token_hash),
    )
    connection.execute(
        "INSERT INTO google_connections (business_id, account_email, account_sub, refresh_token_encrypted, connected_by) "
        "VALUES (%s, %s, %s, 'gAAAAA-not-a-real-token', %s)",
        (business, google_email, f"sub-{secrets.token_hex(6)}", user),
    )
    return Tenant(business, slug, user, booking, reference, checkout, payment, account, token_hash, google_email)


def allow_every_lookup(connection: Connection) -> None:
    """Grant ``app_api`` every lookup, inside the test's transaction, so a lookup can be run as that role.

    Args:
        connection: The owner's connection, in a transaction that is rolled back.
    """
    for name in sorted(FUNCTIONS):
        connection.execute(f"GRANT EXECUTE ON FUNCTION {SCHEMA}.{name} TO {ROLE}".encode())


def ask(connection: Connection, call: str, *arguments: object) -> list[object]:
    """Run one lookup as the limited role and return the first column of every row.

    Args:
        connection: The owner's connection.
        call: The function name, without the schema.
        *arguments: Its arguments.

    Returns:
        The values returned.
    """
    marks = sql.SQL(", ").join([sql.Placeholder()] * len(arguments))
    statement = sql.SQL("SELECT {}.{}({})").format(sql.Identifier(SCHEMA), sql.Identifier(call), marks)
    rows = connection.execute(statement, arguments).fetchall()
    return [row[0] for row in rows]


def test_each_lookup_finds_its_own_business_and_not_the_other(owner_connection: Connection) -> None:  # noqa: F811
    """Starting from a value of business A gives A, and a value of business B gives B."""
    a = make_tenant(owner_connection)
    b = make_tenant(owner_connection)
    allow_every_lookup(owner_connection)
    as_limited(owner_connection)
    for tenant in (a, b):
        wanted = uuid.UUID(tenant.id)
        assert ask(owner_connection, "business_id_for_slug", tenant.slug) == [wanted]
        assert ask(owner_connection, "business_id_for_member", tenant.slug, tenant.user) == [wanted]
        assert ask(owner_connection, "business_ids_for_user", tenant.user) == [wanted]
        assert ask(owner_connection, "business_id_for_invitation", tenant.token_hash) == [wanted]
        assert ask(owner_connection, "business_id_for_payment_account", tenant.account) == [wanted]
        assert ask(owner_connection, "business_id_for_booking", tenant.booking) == [wanted]
        assert ask(owner_connection, "business_id_for_booking_reference", tenant.reference) == [wanted]
        assert ask(owner_connection, "business_id_for_checkout", tenant.checkout) == [wanted]
        assert ask(owner_connection, "business_id_for_payment", tenant.payment, tenant.account) == [wanted]
        assert ask(owner_connection, "google_account_in_use", tenant.google_email.upper()) == [True]
    assert {uuid.UUID(a.id), uuid.UUID(b.id)} <= set(ask(owner_connection, "all_business_ids"))


def test_a_value_of_one_business_does_not_reach_another(owner_connection: Connection) -> None:  # noqa: F811
    """A member of A is not found as a member of B, and a payment is found only with its own account."""
    a = make_tenant(owner_connection)
    b = make_tenant(owner_connection)
    allow_every_lookup(owner_connection)
    as_limited(owner_connection)
    assert ask(owner_connection, "business_id_for_member", b.slug, a.user) == [None]
    assert ask(owner_connection, "business_id_for_payment", a.payment, b.account) == [None]


def test_an_unknown_value_gives_nothing(owner_connection: Connection) -> None:  # noqa: F811
    """Every lookup answers with no row, a null or false for a value nothing has."""
    allow_every_lookup(owner_connection)
    as_limited(owner_connection)
    nothing = str(uuid.uuid4())
    assert ask(owner_connection, "business_id_for_slug", "no-such-business") == [None]
    assert ask(owner_connection, "business_id_for_member", "no-such-business", nothing) == [None]
    assert ask(owner_connection, "business_ids_for_user", nothing) == []
    assert ask(owner_connection, "business_id_for_invitation", b"\x00" * 32) == [None]
    assert ask(owner_connection, "business_id_for_payment_account", "acct_none") == [None]
    assert ask(owner_connection, "business_id_for_booking", nothing) == [None]
    assert ask(owner_connection, "business_id_for_booking_reference", "ZZZZZZZZZZ") == [None]
    assert ask(owner_connection, "business_id_for_checkout", "cs_none") == [None]
    assert ask(owner_connection, "business_id_for_payment", "pi_none", "acct_none") == [None]
    assert ask(owner_connection, "google_account_in_use", "nobody@example.com") == [False]
    assert ask(owner_connection, "staff_email_in_use", "nobody@example.com") == [False]


def test_the_schema_holds_exactly_these_functions_and_returns_identifiers_only(
    owner_connection: Connection,  # noqa: F811
) -> None:
    """A new function in the private schema must be added here on purpose; none returns more than an identifier."""
    rows = owner_connection.execute(
        "SELECT p.proname, p.prorettype::regtype::text, p.prosecdef, p.proconfig "
        "FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace WHERE n.nspname = %s",
        (SCHEMA,),
    ).fetchall()
    assert {row[0] for row in rows} == FUNCTIONS | REFUND_FUNCTIONS | GOOGLE_OPERATIONS
    rows = [row for row in rows if row[0] in FUNCTIONS]
    assert {row[1] for row in rows} == {"uuid", "boolean"}
    assert all(row[2] for row in rows), "every lookup runs with the owner's rights"
    assert all(row[3] == ['search_path=""'] for row in rows), "every lookup has a fixed, empty search path"


def test_no_role_may_run_a_lookup_except_the_named_grants(
    owner_connection: Connection,  # noqa: F811
) -> None:
    """PUBLIC and the browser-facing roles cannot see the schema or run a lookup; the limited role runs only the
    functions named in the two lists above, and may use the schema but not create in it."""
    for role in ("anon", "authenticated", "public"):
        schema_usage = owner_connection.execute(
            "SELECT has_schema_privilege(%s, %s, 'USAGE')", (role, SCHEMA)
        ).fetchone()
        assert schema_usage == (False,), role
    allowed = {
        role: owner_connection.execute(
            "SELECT p.proname FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
            "WHERE n.nspname = %s AND has_function_privilege(%s, p.oid, 'EXECUTE') ORDER BY 1",
            (SCHEMA, role),
        ).fetchall()
        for role in ("anon", "authenticated", "public", ROLE)
    }
    assert allowed["anon"] == allowed["authenticated"] == allowed["public"] == []
    assert {row[0] for row in allowed[ROLE]} == (
        GRANTED_TO_APP_API | REFUNDS_GRANTED_TO_APP_API | GOOGLE_GRANTED_TO_APP_API
    )
    assert owner_connection.execute("SELECT has_schema_privilege(%s, %s, 'USAGE')", (ROLE, SCHEMA)).fetchone() == (
        True,
    )
    assert owner_connection.execute("SELECT has_schema_privilege(%s, %s, 'CREATE')", (ROLE, SCHEMA)).fetchone() == (
        False,
    )


def test_the_two_lookups_that_cross_every_business_are_not_granted_to_the_web_role(
    owner_connection: Connection,  # noqa: F811
) -> None:
    """The list of every business and the Google account check stay ungranted until their callers are agreed.

    The list of every business is for background jobs and needs a login of their own; the Google account check
    needs an agreed caller and reason. This fails if either is granted to the web role before then.
    """
    for call in ("all_business_ids()", "google_account_in_use(text)"):
        granted = owner_connection.execute(
            "SELECT has_function_privilege(%s, %s, 'EXECUTE')", (ROLE, f"{SCHEMA}.{call}")
        ).fetchone()
        assert granted == (False,), call
    assert not {"all_business_ids", "google_account_in_use"} & GRANTED_TO_APP_API


def test_the_lookups_work_for_a_role_that_does_not_skip_row_security(
    owner_connection: Connection,  # noqa: F811
) -> None:
    """A role without the skip sees no row in the table, yet the lookup still finds the business.

    This is what the lock needs: once the limited role stops skipping row security, it can still start from a
    web address name or an invitation, and it still reads nothing it has not named.
    """
    tenant = make_tenant(owner_connection)
    owner_connection.execute("CREATE ROLE probe_lookup NOLOGIN NOBYPASSRLS")
    owner_connection.execute("GRANT USAGE ON SCHEMA public TO probe_lookup")
    owner_connection.execute("GRANT SELECT ON public.businesses TO probe_lookup")
    owner_connection.execute(f"GRANT USAGE ON SCHEMA {SCHEMA} TO probe_lookup")
    owner_connection.execute(f"GRANT EXECUTE ON FUNCTION {SCHEMA}.business_id_for_slug(text) TO probe_lookup")
    owner_connection.execute("SET LOCAL ROLE probe_lookup")
    assert owner_connection.execute("SELECT count(*) FROM public.businesses").fetchone() == (0,)
    assert ask(owner_connection, "business_id_for_slug", tenant.slug) == [uuid.UUID(tenant.id)]
