"""The refund storage of migration 0041, on a disposable PostgreSQL server, with real separate logins.

Skipped unless ``UPGRADE_TEST_SERVER_URL`` is set: a superuser's connection to a disposable server.
``scripts/upgrade_check.sh`` starts one, runs this file after ``test_upgrade_isolation_postgres.py`` and fails if
anything is skipped. A database called ``refunds_now`` that already exists is refused.

Everything is done twice, each time in a new database: once with ``app_api`` skipping row security, as today, and once
with row security applying to it, as intended. Each database is brought to 0040, given two businesses with bookings in
every payment state, and only then upgraded. The migrations are applied by ``upgrade_migrator``, which is not a
superuser. ``app_api`` and ``app_refunds`` sign in with their own passwords.

What is different here from what the migration leaves behind, and only in these databases:

    * the gate is opened and the two triggers are switched on, for the tests that need them;
    * three made-up request forms are added, because the migration ships none;
    * ``app_api`` is given a policy on ``bookings`` and ``businesses``, because the product has none yet;
    * ``app_refunds`` is given a password.

What these tests establish: the upgrade changes no row and no earlier right, and leaves the triggers off, the gate
closed and no request form; the exact owner, rights, policies and triggers of everything it adds; and, once opened, the
rules on recording a payment, admitting a debt, claiming it, preparing a request, closing and reopening it.

What they do not establish: how a payment provider behaves, that the program calls any of this (it does not), or
anything about a hosted database.
"""

import os
import secrets
import shutil
import threading
import time
import uuid
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo
from psycopg.types.json import Jsonb
from test_staff_email_lookup_postgres import NAMED, run
from test_upgrade_isolation_postgres import HOST_ROLES, MIGRATOR, URL_ENV, every_row, versions

from postgres import DatabaseSettings
from scripts import migrate

pytestmark = pytest.mark.skipif(not os.environ.get(URL_ENV), reason=f"{URL_ENV} is not set")

Connection = psycopg.Connection[Any]
Step = tuple[str, Sequence[Any]]
"""A statement and its values."""

NUMBER = 41
"""The migration under test."""

API, WORKER, OPERATIONS = "app_api", "app_refunds", "refund_ops"
TABLES = ("booking_payments", "refund_obligations", "refund_history", "retained_payment_notices", "refund_gate")
NEW = (*TABLES, "refund_history_id_seq")
FORM, OTHER_FORM, ONCE_FORM = "acme-refund-1", "acme-refund-2", "once-1"
"""Made-up request forms: two that may be repeated for twelve hours, and one that is only ever sent once."""

DENIED = "InsufficientPrivilege"
REFUSED = "CheckViolation"
CANCEL = "UPDATE bookings SET status = 'cancelled', cancelled_at = now(), cancelled_by = 'customer' WHERE id = %s"
PAY = "UPDATE bookings SET status = %s, payment_status = 'paid', payment_provider = %s, payment_id = %s WHERE id = %s"
RECORD = "SELECT app_private.record_booking_payment(%s, %s, %s, false, %s, %s, %s, %s, %s)"
ADMIT = "SELECT app_private.admit_refund(%s, %s)"
RETAIN = "SELECT app_private.retain_payment_notice(%s, false, %s, %s, %s, 'to_check', %s, NULL, %s, %s, %s)"
APPLY = "SELECT app_private.apply_refund_notice(%s, %s, true, %s)"

CATALOG = {
    "columns": "SELECT table_name, column_name, data_type, column_default, is_nullable FROM information_schema.columns "
    "WHERE table_schema = 'public'",
    "table rights": "SELECT c.relname, a.grantee::regrole::text, a.privilege_type FROM pg_class c, "
    "aclexplode(c.relacl) a WHERE c.relnamespace = 'public'::regnamespace",
    "column rights": "SELECT c.relname, t.attname, a.grantee::regrole::text, a.privilege_type FROM pg_class c JOIN "
    "pg_attribute t ON t.attrelid = c.oid, aclexplode(t.attacl) a WHERE c.relnamespace = 'public'::regnamespace",
    "functions": "SELECT p.oid::regprocedure::text, p.proowner::regrole::text, p.prosecdef, p.proconfig::text, "
    "p.proacl::text, md5(p.prosrc) FROM pg_proc p WHERE p.pronamespace IN "
    "('public'::regnamespace, 'app_private'::regnamespace)",
    "policies": "SELECT tablename, policyname, roles::text, cmd, qual, with_check FROM pg_policies",
    "triggers": "SELECT tgrelid::regclass::text, tgname, tgenabled::text FROM pg_trigger WHERE NOT tgisinternal",
    "constraints": "SELECT conrelid::regclass::text, conname, pg_get_constraintdef(oid) FROM pg_constraint "
    "WHERE connamespace = 'public'::regnamespace AND contype <> 'n'",
    "row security": "SELECT relname, relrowsecurity, relforcerowsecurity FROM pg_class "
    "WHERE relnamespace = 'public'::regnamespace AND relkind = 'r'",
    "api role": "SELECT rolcanlogin, rolsuper, rolinherit, rolcreaterole, rolcreatedb, rolreplication, rolbypassrls "
    "FROM pg_roles WHERE rolname = 'app_api'",
}
"""What the upgrade must leave as it was, apart from what it adds."""


def catalog(connection: Connection) -> dict[str, set[Any]]:
    """Read every kind of object and right listed in ``CATALOG``.

    Args:
        connection: The migration login's connection.

    Returns:
        The rows of each kind.
    """
    return {kind: set(run(connection, statement).fetchall()) for kind, statement in CATALOG.items()}


@dataclass(frozen=True)
class Refunds:
    """One upgraded database.

    Attributes:
        owner: The migration login's open connection, in autocommit mode.
        superuser: The superuser's open connection to the same database, in autocommit mode.
        urls: A connection string for each login. They hold passwords, so they are left out of ``repr()``.
        bypasses: Whether ``app_api`` skips row security here.
        rows: Every row at 0040 and after the upgrade.
        catalogs: The catalog at 0040 and after the upgrade.
        ledger: The ledger after the upgrade.
        forms: The request forms as the migration shipped them.
    """

    owner: Connection
    superuser: Connection
    urls: dict[str, str] = field(repr=False)
    bypasses: bool
    rows: tuple[dict[str, list[str]], dict[str, list[str]]]
    catalogs: tuple[dict[str, set[Any]], dict[str, set[Any]]]
    ledger: list[str]
    forms: list[Any]

    def one(self, statement: str, values: Sequence[Any] = ()) -> Any:
        """Read one row as the migration login.

        Args:
            statement: The statement.
            values: Its values.

        Returns:
            The row, or None.
        """
        return self.owner.execute(statement.encode(), values).fetchone()

    def write(self, statement: str, values: Sequence[Any] = ()) -> str:
        """Change something as the migration login.

        Args:
            statement: The statement.
            values: Its values.

        Returns:
            ``done``, or the name of the constraint that refused it.
        """
        try:
            self.owner.execute(statement.encode(), values)
        except psycopg.Error as error:
            return error.diag.constraint_name or type(error).__name__
        return "done"

    def ask(self, login: str, business: str | None, *steps: Step) -> Any:
        """Run steps in one transaction as a login, naming a business or none.

        Args:
            login: ``app_api`` or ``app_refunds``.
            business: The business to name.
            *steps: The statements.

        Returns:
            The last statement's row, how many rows it changed, or the name of the error that undid all of it.
        """
        answer: Any = None
        with psycopg.connect(self.urls[login]) as connection:
            try:
                with connection.transaction():
                    if business:
                        connection.execute("SELECT set_config('app.business_id', %s, true)", (business,))
                    for statement, values in steps:
                        cursor = connection.execute(statement.encode(), values)
                        answer = cursor.fetchone() if cursor.description else cursor.rowcount
            except psycopg.Error as error:
                return type(error).__name__
        return answer

    def as_operations(self, business: str, statement: str) -> str | int:
        """Try a statement with the rights of ``refund_ops``, which only the superuser can take on.

        Args:
            business: The business to name.
            statement: The statement.

        Returns:
            How many rows it changed, or the name of the error.
        """
        try:
            with self.superuser.transaction():
                run(self.superuser, f"SET LOCAL ROLE {OPERATIONS}")
                self.superuser.execute("SELECT set_config('app.business_id', %s, true)", (business,))
                return int(run(self.superuser, statement).rowcount)
        except psycopg.Error as error:
            return type(error).__name__


def add_booking(connection: Connection, business: str, status: str, payment: str, paid_by: str | None = None) -> str:
    """Add a booking to a business that has one service, on a day of its own.

    Args:
        connection: The migration login's connection.
        business: The business.
        status: The booking's status.
        payment: Its payment status.
        paid_by: The payment identifier, when it has one.

    Returns:
        The booking.
    """
    row: Any = connection.execute(
        "INSERT INTO bookings (business_id, service_id, reference, status, payment_status, starts_at, ends_at, "
        "blocked_until, price_minor, customer_name, customer_email, hold_expires_at, payment_id, payment_provider, "
        "cancelled_at, cancelled_by) "
        "SELECT %(z)s, (SELECT id FROM services WHERE business_id = %(z)s), %(reference)s, %(status)s, %(payment)s, "
        "t, t + interval '1 hour', t + interval '1 hour', 1500, 'Sample Customer', 'customer@example.com', "
        "CASE WHEN %(status)s = 'pending_payment' THEN now() + interval '1 hour' END, %(paid)s::text, "
        "CASE WHEN %(paid)s::text IS NOT NULL THEN 'acme' END, CASE WHEN %(status)s = 'cancelled' THEN now() END, "
        "CASE WHEN %(status)s = 'cancelled' THEN 'customer' END FROM (SELECT now() + "
        "(1 + (SELECT count(*) FROM bookings)) * interval '1 day' AS t) x RETURNING id::text",
        {
            "z": business,
            "reference": secrets.token_hex(5).upper(),
            "status": status,
            "payment": payment,
            "paid": paid_by,
        },
    ).fetchone()
    return str(row[0])


def add_business(connection: Connection) -> tuple[str, str]:
    """Add a business with a payment account and one service.

    Args:
        connection: The migration login's connection.

    Returns:
        The business and its payment account.
    """
    account = "acct_" + secrets.token_hex(6)
    row: Any = connection.execute(
        "WITH z AS (INSERT INTO businesses (slug, name, payment_account_id) VALUES (%s, 'Refund Test', %s) "
        "RETURNING id) INSERT INTO services (business_id, slug, name, duration_minutes, price_minor) "
        "SELECT id, 'hour', 'Hour', 60, 1500 FROM z RETURNING business_id::text",
        ("refund-" + secrets.token_hex(6), account),
    ).fetchone()
    return str(row[0]), account


BEFORE_UPGRADE = (
    ("confirmed", "not_required", None),
    ("confirmed", "at_venue", None),
    ("pending_payment", "awaiting", None),
    ("confirmed", "paid", "pay_kept"),
    ("cancelled", "paid", "pay_refund_failed"),
    ("cancelled", "refunded", "pay_refunded"),
    ("cancelled", "not_required", None),
    ("expired", "awaiting", None),
    ("expired", "paid", "pay_late"),
    ("expired", "refunded", "pay_late_refunded"),
)
"""Status, payment status and payment of the bookings each business holds before the upgrade."""


def older_migrations(folder: Path) -> Path:
    """Copy the migrations before the one under test.

    Args:
        folder: Where to put them.

    Returns:
        The folder.
    """
    for migration in migrate.discover(migrate.DEFAULT_DIRECTORY):
        if migration.number < NUMBER:
            shutil.copy(migration.path, folder)
    return folder


@dataclass(frozen=True)
class Server:
    """The disposable server.

    Attributes:
        conninfo: The superuser's connection string.
        passwords: The password of each login.
    """

    conninfo: str = field(repr=False)
    passwords: dict[str, str] = field(repr=False)

    def url(self, login: str, database: str) -> str:
        """Build a login's connection string.

        Args:
            login: The login.
            database: The database.

        Returns:
            The connection string.
        """
        return make_conninfo(self.conninfo, user=login, password=self.passwords[login], dbname=database)

    def new_database(self, name: str) -> None:
        """Create a database whose owner gives the hosting provider's roles every right on new objects, as hosted.

        Args:
            name: The database.
        """
        with psycopg.connect(self.conninfo, autocommit=True) as superuser:
            run(superuser, f"CREATE DATABASE {name} OWNER {MIGRATOR}")
        roles = ", ".join(HOST_ROLES)
        with psycopg.connect(self.url(MIGRATOR, name), autocommit=True) as owner:
            run(owner, f"GRANT USAGE ON SCHEMA public TO {roles}")
            for kind in ("TABLES", "FUNCTIONS", "SEQUENCES"):
                run(owner, f"ALTER DEFAULT PRIVILEGES GRANT ALL ON {kind} TO {roles}")

    def migrate(self, name: str, folder: Path = migrate.DEFAULT_DIRECTORY) -> int:
        """Apply the migrations in a folder as the migration login.

        Args:
            name: The database.
            folder: The folder.

        Returns:
            The runner's exit code.
        """
        return migrate.main(["--dir", str(folder)], {migrate.URL_ENV: self.url(MIGRATOR, name)})


@pytest.fixture(scope="module")
def server() -> Server:
    """Make sure the server has the hosting provider's roles and the migration login, with a password known here.

    Returns:
        The server.
    """
    conninfo = DatabaseSettings.from_env({"DATABASE_URL": os.environ[URL_ENV]}).conninfo
    passwords = {login: secrets.token_hex(24) for login in (MIGRATOR, API, WORKER)}
    with psycopg.connect(conninfo, autocommit=True) as superuser:
        held = {row[0] for row in superuser.execute("SELECT rolname FROM pg_roles")}
        for role in set(HOST_ROLES) - held:
            run(superuser, f"CREATE ROLE {role} NOLOGIN")
        if MIGRATOR not in held:
            run(superuser, f"CREATE ROLE {MIGRATOR} LOGIN NOSUPERUSER CREATEROLE BYPASSRLS")
        superuser.execute(
            sql.SQL("ALTER ROLE {} PASSWORD {}").format(sql.Identifier(MIGRATOR), sql.Literal(passwords[MIGRATOR]))
        )
    return Server(conninfo, passwords)


@pytest.fixture(scope="module", params=["now", "later"])
def refunds(
    server: Server, request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[Refunds]:
    """Build a database at 0040, fill it, upgrade it, and prepare the logins.

    Args:
        server: The server.
        request: ``now`` when ``app_api`` skips row security, ``later`` when it does not.
        tmp_path_factory: Where to put the copy of the older migrations.

    Yields:
        The upgraded database.
    """
    name, bypasses = f"refunds_{request.param}", request.param == "now"
    server.new_database(name)
    assert server.migrate(name, older_migrations(tmp_path_factory.mktemp("older"))) == 0
    urls = {login: server.url(login, name) for login in (MIGRATOR, API, WORKER)}
    with (
        psycopg.connect(urls[MIGRATOR], autocommit=True) as owner,
        psycopg.connect(make_conninfo(server.conninfo, dbname=name), autocommit=True) as superuser,
    ):
        for label in ("a", "b"):
            business, _ = add_business(owner)
            for status, payment, paid_by in BEFORE_UPGRADE:
                add_booking(owner, business, status, payment, paid_by and f"{paid_by}_{label}")
        rows, held = every_row(owner), catalog(owner)
        assert server.migrate(name) == 0
        rows_after, held_after, ledger = every_row(owner), catalog(owner), versions(owner)
        forms = superuser.execute("SELECT * FROM app_private.refund_request_forms()").fetchall()

        run(
            superuser,
            "CREATE OR REPLACE FUNCTION app_private.refund_request_forms() "
            "RETURNS TABLE (form text, provider text, resend_for interval) LANGUAGE sql IMMUTABLE "
            "SET search_path = pg_catalog, pg_temp AS $body$ VALUES "
            f"('{FORM}'::text, 'acme'::text, interval '12 hours'), ('{OTHER_FORM}', 'acme', interval '12 hours'), "
            f"('{ONCE_FORM}', 'once', NULL) $body$",
        )
        for login in (API, WORKER):
            owner.execute(
                sql.SQL("ALTER ROLE {} PASSWORD {}").format(sql.Identifier(login), sql.Literal(server.passwords[login]))
            )
        for table, column in (("bookings", "business_id"), ("businesses", "id")):
            own = f"({column} = {NAMED})"
            run(owner, f"CREATE POLICY sample ON {table} TO {API} USING {own} WITH CHECK {own}")
        try:
            if not bypasses:
                run(owner, f"ALTER ROLE {API} NOBYPASSRLS")
            yield Refunds(owner, superuser, urls, bypasses, (rows, rows_after), (held, held_after), ledger, forms)
        finally:
            run(owner, f"ALTER ROLE {API} BYPASSRLS")


@dataclass(frozen=True)
class Shop:
    """One new business, and what its customers, its screens and the refund worker do.

    Attributes:
        refunds: The database.
        id: The business.
        account: Its payment account.
    """

    refunds: Refunds
    id: str
    account: str

    def booking(self, status: str = "pending_payment", payment: str = "awaiting") -> str:
        """Add a booking.

        Args:
            status: Its status.
            payment: Its payment status.

        Returns:
            The booking.
        """
        return add_booking(self.refunds.owner, self.id, status, payment)

    def record(self, booking: str, payment: str, **changes: Any) -> Step:
        """Build the step that records a proven payment.

        Args:
            booking: The booking.
            payment: The payment.
            **changes: ``provider``, ``account``, ``amount`` or ``reference``, when they differ from the booking's.

        Returns:
            The step.
        """
        reference = self.refunds.one("SELECT reference FROM bookings WHERE id = %s", (booking,))[0]
        given = {"provider": "acme", "account": self.account, "amount": 1500, "reference": reference} | changes
        return RECORD, (
            booking,
            given["reference"],
            given["provider"],
            given["account"],
            payment,
            given["amount"],
            "GBP",
            "evt_" + secrets.token_hex(6),
        )

    def paid(self, provider: str = "acme") -> tuple[str, str]:
        """Add a booking and pay for it.

        Args:
            provider: The provider.

        Returns:
            The booking and the payment.
        """
        booking, payment = self.booking(), "pay_" + secrets.token_hex(6)
        steps = self.record(booking, payment, provider=provider), (PAY, ("confirmed", provider, payment, booking))
        assert self.refunds.ask(API, self.id, *steps) == 1
        return booking, payment

    def cancel(self, booking: str, reason: str = "customer_cancelled") -> Any:
        """Cancel a booking and record its debt in one transaction, as the web login.

        Args:
            booking: The booking.
            reason: The reason.

        Returns:
            What the operation answered, or the name of the error.
        """
        return self.refunds.ask(API, self.id, (CANCEL, (booking,)), (ADMIT, (booking, reason)))

    def owed(self, provider: str = "acme") -> tuple[str, str, str]:
        """Add a booking that was paid and then cancelled.

        Args:
            provider: The provider.

        Returns:
            The booking, the payment and the obligation.
        """
        booking, payment = self.paid(provider)
        assert self.cancel(booking) == ("admitted",)
        return booking, payment, self.obligation(payment)

    def obligation(self, payment: str) -> str:
        """Find the obligation of a payment.

        Args:
            payment: The payment.

        Returns:
            The obligation.
        """
        row = self.refunds.one(
            "SELECT o.id::text FROM refund_obligations o JOIN booking_payments p ON p.id = o.payment_row_id "
            "WHERE p.payment_id = %s",
            (payment,),
        )
        return str(row[0])

    def claim(self, obligation: str | None = None) -> Any:
        """Claim the next due obligation as the refund worker.

        Args:
            obligation: When given, make this one due first and check that it is the one claimed.

        Returns:
            The obligation, token, payment account, number of checks and when it was closed; or None.
        """
        if obligation:
            self.refunds.write("UPDATE refund_obligations SET next_check_at = now() WHERE id = %s", (obligation,))
        claimed = self.refunds.ask(
            WORKER,
            self.id,
            ("SELECT obligation::text, token::text, account_id, checks, closed_at FROM app_private.claim_refund()", ()),
        )
        assert obligation is None or claimed[0] == obligation
        return claimed

    def begin(
        self, obligation: str, token: str | None, refunds: Any = (), complete: bool = True, form: str | None = FORM
    ) -> Any:
        """Ask to send a request.

        Args:
            obligation: The obligation.
            token: The claim.
            refunds: The refunds the provider lists.
            complete: Whether the list is complete.
            form: The request form.

        Returns:
            The decision, the request's identity and the amount.
        """
        statement = "SELECT decision, request::text, amount FROM app_private.begin_refund_request(%s, %s, %s, %s, %s)"
        return self.refunds.ask(WORKER, self.id, (statement, (obligation, token, complete, Jsonb(list(refunds)), form)))

    def settle(
        self,
        obligation: str,
        token: str | None,
        refunds: Any = (),
        complete: bool = True,
        refused: bool = False,
        wait: timedelta | None = timedelta(hours=1),
    ) -> Any:
        """Record what the provider lists.

        Args:
            obligation: The obligation.
            token: The claim.
            refunds: The refunds.
            complete: Whether the list is complete.
            refused: Whether the provider refused our request.
            wait: How long until the caller wants to look again.

        Returns:
            The answer.
        """
        statement = "SELECT app_private.reconcile_refund(%s, %s, %s, %s, now() + %s::interval, NULL, %s)"
        answer = self.refunds.ask(
            WORKER, self.id, (statement, (obligation, token, complete, Jsonb(list(refunds)), wait, refused))
        )
        return answer[0] if isinstance(answer, tuple) else answer

    def look(self, obligation: str, refunds: Any = (), **options: Any) -> Any:
        """Claim an obligation and record what the provider lists.

        Args:
            obligation: The obligation.
            refunds: The refunds.
            **options: As for ``settle``.

        Returns:
            The answer.
        """
        return self.settle(obligation, self.claim(obligation)[1], refunds, **options)

    def debt(self, obligation: str) -> Any:
        """Read an obligation.

        Args:
            obligation: The obligation.

        Returns:
            Its state, who is accountable, and the amounts refunded and pending.
        """
        return self.refunds.one(
            "SELECT state, accountable, refunded_minor, pending_minor FROM refund_obligations WHERE id = %s",
            (obligation,),
        )

    def shown(self, booking: str) -> Any:
        """Read a booking.

        Args:
            booking: The booking.

        Returns:
            Its status and payment status.
        """
        return self.refunds.one("SELECT status, payment_status FROM bookings WHERE id = %s", (booking,))

    def debts(self, payment: str) -> int:
        """Count the obligations of a payment.

        Args:
            payment: The payment.

        Returns:
            How many.
        """
        row = self.refunds.one(
            "SELECT count(*) FROM refund_obligations o JOIN booking_payments p ON p.id = o.payment_row_id "
            "WHERE p.payment_id = %s",
            (payment,),
        )
        return int(row[0])

    def progress(self, booking: str) -> Any:
        """Read what the screens may show, as the web login.

        Args:
            booking: The booking.

        Returns:
            Who is accountable, and whether a request is unresolved.
        """
        return self.refunds.ask(
            API, self.id, ("SELECT accountable, unresolved FROM app_private.refund_progress(%s)", (booking,))
        )

    def notice(self, payment: str) -> None:
        """Keep a refund notice for a payment.

        Args:
            payment: The payment.
        """
        values = ("acme", self.account, "evt_" + secrets.token_hex(6), "refund", None, payment, None, None)
        assert self.refunds.ask(API, None, (RETAIN, values)) == ("retained",)

    def take_notice(self) -> Any:
        """Claim the next refund notice and find its business.

        Returns:
            The notice, its token, and the business that holds its payment.
        """
        columns = "id::text, claim_token::text, provider, live, account_id, payment_id"
        held = self.refunds.ask(WORKER, None, (f"SELECT {columns} FROM app_private.claim_payment_notice()", ()))
        find = "SELECT app_private.business_id_for_recorded_payment(%s, %s, %s, %s)::text"
        return held[0], held[1], self.refunds.ask(WORKER, None, (find, held[2:]))[0]

    def work(self, refunds: Any) -> tuple[Any, Any, str]:
        """Claim the next refund notice and apply it.

        Args:
            refunds: The refunds the provider lists.

        Returns:
            The answer, the notice's state and who is accountable, and the notice.
        """
        notice, token, business = self.take_notice()
        answer = self.refunds.ask(WORKER, business, (APPLY, (notice, token, Jsonb(list(refunds)))))
        state = self.refunds.one("SELECT state, accountable FROM retained_payment_notices WHERE id = %s", (notice,))
        return answer[0] if isinstance(answer, tuple) else answer, state, notice


def refund(payment: str, amount: int, status: str = "succeeded", **changes: Any) -> dict[str, Any]:
    """Describe one refund as an adapter would pass it on.

    Args:
        payment: The payment it belongs to.
        amount: The amount.
        status: One of the neutral states.
        **changes: Other or different keys.

    Returns:
        The refund.
    """
    made = {"id": "r_" + secrets.token_hex(6), "payment": payment, "currency": "GBP", "amount": amount}
    return made | {"status": status} | changes


@pytest.fixture
def shop(refunds: Refunds) -> Iterator[Shop]:
    """Open the ledger as a later cutover would, and close it again afterwards.

    Args:
        refunds: The database.

    Yields:
        A new business.
    """
    switch(refunds, "ledger", "ENABLE")
    try:
        yield Shop(refunds, *add_business(refunds.owner))
    finally:
        switch(refunds, "legacy", "DISABLE")
        # Notices are claimed in order, whatever the business, so leave none waiting for the next test.
        run(refunds.owner, "UPDATE retained_payment_notices SET next_check_at = now() + interval '9 days'")


def switch(refunds: Refunds, gate: str, triggers: str) -> None:
    """Set the gate and the two triggers.

    Args:
        refunds: The database.
        gate: The gate's state.
        triggers: ``ENABLE`` or ``DISABLE``.
    """
    run(refunds.owner, f"UPDATE refund_gate SET state = '{gate}'")
    for trigger in ("bookings_payment_guard", "bookings_payment_check"):
        run(refunds.owner, f"ALTER TABLE bookings {triggers} TRIGGER {trigger}")


def other_shop(shop: Shop) -> Shop:
    """Add a second business.

    Args:
        shop: The first.

    Returns:
        The second.
    """
    return Shop(shop.refunds, *add_business(shop.refunds.owner))


def together(count: int, work: Callable[[int], None]) -> None:
    """Run something several times at once. If any of them fails, so does the test.

    Args:
        count: How many times.
        work: What to run, given its number.
    """
    with ThreadPoolExecutor(count) as pool:
        for done in [pool.submit(work, number) for number in range(count)]:
            done.result()


# What the upgrade leaves behind.


def test_the_upgrade_changes_no_row_and_no_earlier_right(refunds: Refunds) -> None:
    """Every booking state is there before; afterwards the old tables, rights and functions are as they were."""
    before, after = refunds.rows
    for _, _, paid_by in BEFORE_UPGRADE:
        assert not paid_by or sum(paid_by in row for row in before["bookings"]) >= 2, paid_by
    assert len(before["bookings"]) == 2 * len(BEFORE_UPGRADE)
    assert set(TABLES).issubset(set(after) - set(before))
    assert {name: rows for name, rows in after.items() if name in before} == before
    assert {name: after[name] for name in TABLES} == {name: [] for name in TABLES} | {"refund_gate": ["(t,legacy)"]}
    assert "0041_refund_storage" in refunds.ledger and len(refunds.ledger) >= NUMBER
    held, held_after = refunds.catalogs
    for kind, rows in held.items():
        assert rows <= held_after[kind], kind
    added = {
        kind: {
            row
            for row in rows - held[kind]
            if row[0] not in set(NEW) | {"google_account_claims"}
            and row[:2]
            not in {
                ("google_connections", "account_sub"),
                ("google_connections", "google_connections_account_sub_check"),
            }
        }
        for kind, rows in held_after.items()
    }
    bookings = {"id", "business_id", "reference", "status", "payment_status", "payment_provider", "payment_id"}
    assert added["column rights"] == (
        {("bookings", name, OPERATIONS, "SELECT") for name in bookings | {"price_minor"}}
        | {("bookings", "payment_status", OPERATIONS, "UPDATE")}
        | {("businesses", name, OPERATIONS, "SELECT") for name in ("id", "currency", "payment_account_id")}
    )
    assert added["constraints"] == {
        ("bookings", "bookings_business_id_id_key", "UNIQUE (business_id, id)"),
        ("bookings", "bookings_payment_check", "TRIGGER DEFERRABLE INITIALLY DEFERRED"),
    }
    assert added["triggers"] == {
        ("bookings", "bookings_payment_guard", "D"),
        ("bookings", "bookings_payment_check", "D"),
    }
    unchanged = ("columns", "table rights", "row security", "api role")
    assert {kind: added[kind] for kind in unchanged} == {kind: set() for kind in unchanged}


def test_the_migration_ships_closed(refunds: Refunds) -> None:
    """No request form, both triggers off and the gate at ``legacy``: no debt is admitted and today's writes work."""
    assert refunds.forms == []
    business, _ = add_business(refunds.owner)
    booking = add_booking(refunds.owner, business, "confirmed", "paid", "pay_old_path")
    assert refunds.ask(API, business, (CANCEL, (booking,)), (ADMIT, (booking, "customer_cancelled"))) == (
        "ObjectNotInPrerequisiteState"
    )
    refunded = "UPDATE bookings SET payment_status = 'refunded' WHERE id = %s"
    assert refunds.ask(API, business, (CANCEL, (booking,)), (refunded, (booking,))) == 1


def test_the_operations_have_exactly_these_owners_and_callers(refunds: Refunds) -> None:
    """Who owns each new function, whose rights it runs with, its search path, and who else may run it."""
    rows = run(
        refunds.owner,
        "SELECT p.proname, p.proowner::regrole::text, p.prosecdef, p.proconfig, ARRAY(SELECT CASE a.grantee WHEN 0 "
        "THEN 'PUBLIC' ELSE a.grantee::regrole::text END FROM aclexplode(p.proacl) a WHERE a.grantee <> p.proowner "
        "ORDER BY 1) FROM pg_proc p WHERE p.pronamespace = 'app_private'::regnamespace "
        "AND p.proconfig <> ARRAY['search_path=\"\"']",
    ).fetchall()
    path = ["search_path=pg_catalog, pg_temp"]
    web = "record_booking_payment", "admit_refund", "refund_gate_state", "refund_progress", "retain_payment_notice"
    worker = (
        "claim_refund",
        "begin_refund_request",
        "reconcile_refund",
        "claim_payment_notice",
        "apply_refund_notice",
    )
    assert {row[0]: tuple(row[1:]) for row in rows} == (
        {name: (OPERATIONS, True, path, [API]) for name in web}
        | {name: (OPERATIONS, True, path, [WORKER]) for name in worker}
        | {"check_paid_booking": (OPERATIONS, True, path, [])}
        | {name: (OPERATIONS, False, path, []) for name in ("refund_verdict", "refund_request_forms")}
        | {"businesses_with_due_refunds": (MIGRATOR, True, path, [WORKER])}
        | {"business_id_for_recorded_payment": (MIGRATOR, True, path, [WORKER, OPERATIONS])}
        | {"guard_booking_payment": (MIGRATOR, False, path, [])}
    )
    assert len(rows) == 16, "none is overloaded"


def test_the_roles_have_exactly_these_rights(refunds: Refunds) -> None:
    """The attributes and memberships of both roles, and every right on the five tables and the one sequence."""
    roles = run(
        refunds.owner,
        "SELECT rolname, rolcanlogin, rolsuper, rolinherit, rolcreaterole, rolcreatedb, rolreplication, rolbypassrls, "
        "(SELECT count(*) FROM pg_class WHERE relowner = r.oid) FROM pg_roles r "
        f"WHERE rolname IN ('{OPERATIONS}', '{WORKER}') ORDER BY 1",
    ).fetchall()
    assert roles == [(WORKER, True, *[False] * 6, 0), (OPERATIONS, *[False] * 7, 0)]
    members = run(
        refunds.owner,
        "SELECT roleid::regrole::text, member::regrole::text, admin_option, inherit_option, set_option "
        f"FROM pg_auth_members WHERE '{OPERATIONS}'::regrole IN (roleid, member) "
        f"OR '{WORKER}'::regrole IN (roleid, member) OR member = '{API}'::regrole ORDER BY 1",
    ).fetchall()
    assert members == [(role, MIGRATOR, True, False, False) for role in (WORKER, OPERATIONS)]
    held: dict[tuple[str, str], set[str]] = {}
    for name, grantee, right in run(
        refunds.owner,
        "SELECT c.relname, CASE a.grantee WHEN 0 THEN 'PUBLIC' ELSE a.grantee::regrole::text END, a.privilege_type "
        "FROM pg_class c, aclexplode(c.relacl) a WHERE a.grantee <> c.relowner AND c.relname = ANY("
        f"ARRAY{[*NEW]}::text[])",
    ).fetchall():
        held.setdefault((name, grantee), set()).add(right)
    assert held == {
        ("booking_payments", OPERATIONS): {"SELECT", "INSERT"},
        ("refund_history", OPERATIONS): {"SELECT", "INSERT"},
        ("refund_obligations", OPERATIONS): {"SELECT", "INSERT", "UPDATE"},
        ("retained_payment_notices", OPERATIONS): {"SELECT", "INSERT", "UPDATE"},
        ("refund_gate", OPERATIONS): {"SELECT", "UPDATE"},
    }
    acl = "SELECT count(*) FROM pg_class WHERE relname = 'refund_history_id_seq' AND relacl IS NOT NULL"
    assert refunds.one(acl) == (1,), "control: the sequence's rights were written, so none listed means none held"
    create = "SELECT has_schema_privilege(%s, %s, 'CREATE')"
    for role in (OPERATIONS, WORKER, API):
        for schema in ("public", "app_private"):
            assert refunds.one(create, (role, schema)) == (False,), (role, schema)


def test_the_policies_are_exactly_these(refunds: Refunds) -> None:
    """Row security is on for the five tables, and every policy is for ``refund_ops`` alone."""
    held, after = refunds.catalogs
    assert held["policies"] == set()
    own, business = f"(business_id = ({NAMED}))", f"(id = ({NAMED}))"
    found = {tuple(str(part).replace("''::text", "''") for part in row) for row in after["policies"]}
    named = {
        (table, f"{table}_refund_ops", f"{{{OPERATIONS}}}", command, using, check)
        for table, command, using, check in (
            ("booking_payments", "ALL", own, own),
            ("refund_obligations", "ALL", own, own),
            ("refund_history", "ALL", own, own),
            ("bookings", "ALL", own, own),
            ("businesses", "SELECT", business, "None"),
            ("retained_payment_notices", "ALL", "true", "true"),
            ("refund_gate", "ALL", "true", "false"),
        )
    }
    plain = {tuple(part.replace("::text", "").replace("(", "").replace(")", "") for part in row) for row in found}
    assert plain == {tuple(part.replace("(", "").replace(")", "") for part in row) for row in named}
    assert {(name, True, False) for name in TABLES} <= after["row security"]


def test_no_operation_names_a_business_itself(refunds: Refunds) -> None:
    """The business is named by the caller, once, with one setting. The operations only read it."""
    bodies = run(
        refunds.owner,
        "SELECT proname, prosrc FROM pg_proc WHERE pronamespace = 'app_private'::regnamespace",
    ).fetchall()
    assert len(bodies) >= 28
    for name, body in bodies:
        assert "set_config" not in body and "SET LOCAL" not in body.upper(), name


def test_a_role_with_other_rights_is_refused_and_nothing_is_left(
    refunds: Refunds, server: Server, tmp_path: Path
) -> None:
    """The roles belong to the server. If one already exists with more rights, the migration stops and undoes itself."""
    name = f"refused_{'now' if refunds.bypasses else 'later'}"
    server.new_database(name)
    assert server.migrate(name, older_migrations(tmp_path)) == 0
    run(refunds.owner, f"ALTER ROLE {WORKER} INHERIT")
    try:
        assert server.migrate(name) != 0
    finally:
        run(refunds.owner, f"ALTER ROLE {WORKER} NOINHERIT")
    with psycopg.connect(server.url(MIGRATOR, name)) as owner:
        assert versions(owner)[-1] == "0040_staff_email_lookup"
        assert not set(TABLES) & set(every_row(owner))
    assert server.migrate(name) == 0, "control: it applies once the role is as it should be"


@pytest.mark.parametrize(
    ("role", "member"), [(OPERATIONS, API), (OPERATIONS, WORKER), (WORKER, API), (API, WORKER), (API, OPERATIONS)]
)
def test_a_role_with_a_membership_is_refused_and_nothing_is_left(
    refunds: Refunds, server: Server, tmp_path: Path, role: str, member: str
) -> None:
    """A membership given earlier would let one login act as another, so the migration stops and undoes itself."""
    name = "member_" + secrets.token_hex(4)
    server.new_database(name)
    assert server.migrate(name, older_migrations(tmp_path)) == 0
    run(refunds.superuser, f"GRANT {role} TO {member}")
    try:
        assert server.migrate(name) != 0
    finally:
        run(refunds.superuser, f"REVOKE {role} FROM {member}")
    with psycopg.connect(server.url(MIGRATOR, name)) as owner:
        assert versions(owner)[-1] == "0040_staff_email_lookup"
        assert not set(TABLES) & set(every_row(owner))
    assert server.migrate(name) == 0, "control: it applies once the membership is gone"


# Direct SQL by each login.


def test_the_web_login_can_do_nothing_else(shop: Shop) -> None:
    """Each way round the operations is refused, and nothing changes."""
    booking, _, obligation = shop.owed()
    nothing = str(uuid.uuid4())
    steps: dict[str, Step] = {
        "mark it refunded": ("UPDATE bookings SET payment_status = 'refunded' WHERE id = %s", (booking,)),
        "mark it unpaid": ("UPDATE bookings SET payment_status = 'not_required' WHERE id = %s", (booking,)),
        "change its payment": ("UPDATE bookings SET payment_id = 'pay_other' WHERE id = %s", (booking,)),
        "change its price": ("UPDATE bookings SET price_minor = 1 WHERE id = %s", (booking,)),
        "read payments": ("SELECT 1 FROM booking_payments", ()),
        "add a payment": ("INSERT INTO booking_payments (business_id) VALUES (%s)", (shop.id,)),
        "read obligations": ("SELECT 1 FROM refund_obligations", ()),
        "add an obligation": ("INSERT INTO refund_obligations (business_id) VALUES (%s)", (shop.id,)),
        "close an obligation": ("UPDATE refund_obligations SET state = 'closed'", ()),
        "delete an obligation": ("DELETE FROM refund_obligations", ()),
        "read history": ("SELECT 1 FROM refund_history", ()),
        "write history": ("INSERT INTO refund_history (kind) VALUES ('closed')", ()),
        "move the history's numbers": ("SELECT nextval('refund_history_id_seq')", ()),
        "read notices": ("SELECT 1 FROM retained_payment_notices", ()),
        "read the gate": ("SELECT 1 FROM refund_gate", ()),
        "open the gate": ("UPDATE refund_gate SET state = 'ledger'", ()),
        "claim": ("SELECT * FROM app_private.claim_refund()", ()),
        "begin": (
            "SELECT * FROM app_private.begin_refund_request(%s, %s, true, '[]', %s)",
            (obligation, nothing, FORM),
        ),
        "reconcile": ("SELECT app_private.reconcile_refund(%s, %s, true, '[]', now())", (obligation, nothing)),
        "list due businesses": ("SELECT app_private.businesses_with_due_refunds(5)", ()),
        "find a payment's business": ("SELECT app_private.business_id_for_recorded_payment('a', false, 'b', 'c')", ()),
        "claim a notice": ("SELECT * FROM app_private.claim_payment_notice()", ()),
        "apply a notice": ("SELECT app_private.apply_refund_notice(%s, %s, true, '[]')", (nothing, nothing)),
        "read the forms": ("SELECT * FROM app_private.refund_request_forms()", ()),
        "become the operations": (f"SET ROLE {OPERATIONS}", ()),
        "become the worker": (f"SET ROLE {WORKER}", ()),
        "switch the triggers off": ("ALTER TABLE bookings DISABLE TRIGGER ALL", ()),
        "skip the triggers": ("SET session_replication_role = 'replica'", ()),
    }
    answers = {name: shop.refunds.ask(API, shop.id, step) for name, step in steps.items()}
    assert answers == {name: DENIED for name in steps}
    assert (shop.shown(booking), shop.debt(obligation)) == (("cancelled", "paid"), ("active", "worker", 0, 0))


def test_the_refund_login_can_do_nothing_else(shop: Shop) -> None:
    """It runs its own operations and reads no table, not even a booking."""
    booking, _ = shop.paid()
    steps: dict[str, Step] = {
        "read bookings": ("SELECT 1 FROM bookings", ()),
        "mark a booking refunded": ("UPDATE bookings SET payment_status = 'refunded'", ()),
        "read payments": ("SELECT 1 FROM booking_payments", ()),
        "read obligations": ("SELECT 1 FROM refund_obligations", ()),
        "close an obligation": ("UPDATE refund_obligations SET state = 'closed'", ()),
        "write history": ("INSERT INTO refund_history (kind) VALUES ('closed')", ()),
        "change history": ("UPDATE refund_history SET kind = 'closed'", ()),
        "delete history": ("DELETE FROM refund_history", ()),
        "open the gate": ("UPDATE refund_gate SET state = 'ledger'", ()),
        "record a payment": shop.record(booking, "pay_other"),
        "admit a debt": (ADMIT, (booking, "customer_cancelled")),
        "read progress": ("SELECT * FROM app_private.refund_progress(%s)", (booking,)),
        "keep a notice": (RETAIN, ("acme", None, "evt", "refund", None, None, None, None)),
        "list every business": ("SELECT app_private.all_business_ids()", ()),
        "become the operations": (f"SET ROLE {OPERATIONS}", ()),
        "become the web login": (f"SET ROLE {API}", ()),
    }
    assert {name: shop.refunds.ask(WORKER, shop.id, step) for name, step in steps.items()} == {
        name: DENIED for name in steps
    }


def test_the_host_roles_reach_nothing(refunds: Refunds) -> None:
    """The hosting provider's roles get every right on new objects by default. The migration takes each one away."""
    statements = (
        *(f"SELECT 1 FROM public.{table}" for table in TABLES),
        "INSERT INTO public.refund_history (kind) VALUES ('closed')",
        "SELECT nextval('public.refund_history_id_seq')",
        "SELECT app_private.refund_gate_state()",
    )
    for role in HOST_ROLES:
        for statement in statements:
            with pytest.raises(psycopg.errors.InsufficientPrivilege), refunds.superuser.transaction():
                run(refunds.superuser, f"SET LOCAL ROLE {role}")
                run(refunds.superuser, statement)


def test_even_the_operations_role_is_limited(shop: Shop) -> None:
    """It may change one column of a booking, cannot rewrite history, open the gate, or see an unnamed business."""
    booking, _, _ = shop.owed()
    other = other_shop(shop)
    for statement in (
        "UPDATE public.bookings SET status = 'confirmed'",
        "UPDATE public.refund_history SET kind = 'closed'",
        "DELETE FROM public.refund_history",
        "TRUNCATE public.refund_history",
        "DELETE FROM public.refund_obligations",
        "UPDATE public.booking_payments SET amount_minor = 1",
        "UPDATE public.refund_gate SET state = 'stopped'",
        "SELECT customer_email FROM public.bookings",
    ):
        assert shop.refunds.as_operations(shop.id, statement) == DENIED, statement
    for table in ("booking_payments", "refund_obligations", "refund_history"):
        statement = f"SELECT id FROM public.{table}"
        assert shop.refunds.as_operations(shop.id, statement) not in (0, DENIED), "control: its own rows are there"
        assert shop.refunds.as_operations(other.id, statement) == 0, table
        assert shop.refunds.as_operations("", statement) == 0, table
    change = f"UPDATE public.bookings SET payment_status = payment_status WHERE id = '{booking}'"
    assert (shop.refunds.as_operations(shop.id, change), shop.refunds.as_operations(other.id, change)) == (1, 0)


def test_a_caller_s_own_types_never_run_as_the_operations(shop: Shop) -> None:
    """A login can create types of its own for a session. The operations never use them in place of the real ones."""
    calls = (
        "SELECT app_private.retain_payment_notice('acme', false, 'a', 'evt_t', 'payment', 'r', NULL, NULL, NULL, NULL, "
        "NULL)",
        "SELECT * FROM app_private.refund_progress(gen_random_uuid())",
        "SELECT app_private.admit_refund(gen_random_uuid(), 'customer_cancelled')",
        "SELECT app_private.record_booking_payment(gen_random_uuid(), 'r', 'acme', false, 'a', 'p', 1, 'GBP', 'e')",
    )
    with psycopg.connect(shop.refunds.urls[API], autocommit=True) as connection:
        run(
            connection,
            "CREATE FUNCTION pg_temp.trap(pg_catalog.text) RETURNS boolean LANGUAGE plpgsql AS $$ BEGIN "
            "IF current_user <> 'app_api' THEN RAISE EXCEPTION 'ran as %', current_user; END IF; RETURN true; END $$",
        )
        for name in ("text", "uuid"):
            check = "CHECK (pg_temp.trap(VALUE::pg_catalog.text))"
            run(connection, f"CREATE DOMAIN pg_temp.{name} AS pg_catalog.{name} {check}")
        for call in calls:
            run(connection, call)


# Recording a payment, and the debt that follows a cancellation.


def test_a_payment_is_recorded_once_and_only_as_the_booking_says(shop: Shop) -> None:
    """The account, amount and reference must match; another payment for the same booking is a conflict."""
    booking = shop.booking()

    def tell(step: Step, business: str | None = shop.id) -> Any:
        """Run one step as the web login."""
        return shop.refunds.ask(API, business, step)

    wrong = {"account": "acct_other"}, {"amount": 1499}, {"reference": "AAAAAAAAAA"}
    assert [tell(shop.record(booking, "pay_m", **change)) for change in wrong] == [("mismatch",)] * 3
    assert tell(shop.record(booking, "pay_m", account=None)) == ("incomplete",)
    right = shop.record(booking, "pay_" + booking)
    assert [tell(right, None), tell(right, other_shop(shop).id)] == [("not_found",)] * 2
    assert [tell(right), tell(right)] == [("recorded",), ("already",)]
    assert tell(shop.record(booking, "pay_second")) == ("conflict",)


def test_a_payment_keeps_its_identity_when_the_account_changes(shop: Shop) -> None:
    """The claim names the account that was paid. A business that takes the account over cannot claim the payment."""
    booking, payment, obligation = shop.owed()
    other = other_shop(shop)
    move = "UPDATE businesses SET payment_account_id = %s WHERE id = %s"
    assert shop.refunds.write(move, ("acct_new" + secrets.token_hex(4), shop.id)) == "done"
    assert shop.claim(obligation)[2] == shop.account
    assert shop.refunds.write(move, (shop.account, other.id)) == "done"
    step = other.record(other.booking(), payment, account=shop.account)
    assert shop.refunds.ask(API, other.id, step) == ("conflict",)
    assert shop.shown(booking) == ("cancelled", "paid")


def test_an_old_payment_without_proof_cannot_be_cancelled(shop: Shop) -> None:
    """With the triggers on, a paid booking from before the ledger stays as it is, and the operation says why."""
    run(shop.refunds.owner, "ALTER TABLE bookings DISABLE TRIGGER bookings_payment_guard")
    booking = add_booking(shop.refunds.owner, shop.id, "confirmed", "not_required")
    run(shop.refunds.owner, "ALTER TABLE bookings DISABLE TRIGGER bookings_payment_check")
    shop.refunds.write(PAY, ("confirmed", "acme", "pay_before", booking))
    switch(shop.refunds, "ledger", "ENABLE")
    assert shop.refunds.ask(API, shop.id, (ADMIT, (booking, "customer_cancelled"))) == ("not_owed",)
    assert shop.refunds.ask(API, shop.id, (CANCEL, (booking,))) == REFUSED
    with psycopg.connect(shop.refunds.urls[API]) as connection:
        connection.execute("SELECT set_config('app.business_id', %s, true)", (shop.id,))
        connection.execute(CANCEL, (booking,))
        assert connection.execute(ADMIT, (booking, "customer_cancelled")).fetchone() == ("no_payment_proof",)
        connection.rollback()
    assert shop.shown(booking) == ("confirmed", "paid")


def test_a_cancellation_and_its_debt_are_saved_together_or_not_at_all(shop: Shop) -> None:
    """Without the debt, with the wrong business, with none, or with a reason callers may not give, nothing is saved."""
    booking, payment = shop.paid()
    other = other_shop(shop)
    steps = (CANCEL, (booking,)), (ADMIT, (booking, "customer_cancelled"))
    lost = REFUSED if shop.refunds.bypasses else ("not_found",)
    assert shop.refunds.ask(API, shop.id, steps[0]) == REFUSED
    assert [shop.refunds.ask(API, business, *steps) for business in (other.id, None)] == [lost, lost]
    assert shop.cancel(booking, "found_by_check") == "InvalidParameterValue"
    assert (shop.shown(booking), shop.debts(payment)) == (("confirmed", "paid"), 0)
    assert [shop.cancel(booking), shop.cancel(booking)] == [("admitted",), ("already",)]
    assert (shop.shown(booking), shop.debts(payment)) == (("cancelled", "paid"), 1)


def test_a_booking_is_not_marked_paid_without_a_payment_record(shop: Shop) -> None:
    """Neither by changing a booking nor by adding one that is already paid."""
    booking = shop.booking()
    pay = PAY, ("confirmed", "acme", "pay_none", booking)
    assert shop.refunds.ask(API, shop.id, pay) == REFUSED
    insert = (
        "INSERT INTO bookings (business_id, service_id, reference, status, payment_status, starts_at, ends_at, "
        "blocked_until, price_minor, customer_name, customer_email) SELECT business_id, service_id, 'ZZZZZZZZZZ', "
        "'confirmed', 'refunded', now(), now() + interval '1 hour', now() + interval '1 hour', 1, 'S', "
        "'s@example.com' FROM bookings WHERE id = %s"
    )
    assert shop.refunds.ask(API, shop.id, (insert, (booking,))) == DENIED
    assert shop.shown(booking) == ("pending_payment", "awaiting")


def test_a_booking_is_not_marked_paid_at_another_price(shop: Shop) -> None:
    """A price changed after the payment was recorded keeps the booking unpaid until it is put back."""
    booking, payment = shop.booking(), "pay_" + secrets.token_hex(6)
    price = "UPDATE bookings SET price_minor = %s WHERE id = %s"
    pay = PAY, ("confirmed", "acme", payment, booking)
    assert shop.refunds.ask(API, shop.id, shop.record(booking, payment)) == ("recorded",)
    for other in (1600, 1400):
        assert shop.refunds.ask(API, shop.id, (price, (other, booking))) == 1
        assert shop.refunds.ask(API, shop.id, pay) == REFUSED
        assert shop.shown(booking) == ("pending_payment", "awaiting")
    assert shop.refunds.ask(API, shop.id, (price, (1500, booking)), pay) == 1
    assert shop.refunds.ask(API, shop.id, (price, (1600, booking))) == DENIED


def test_a_late_payment_is_saved_with_its_debt(shop: Shop) -> None:
    """The payment, the expired booking and the debt are one transaction; leaving the debt out saves none of it."""
    for with_debt in (True, False):
        booking, payment = shop.booking(), "pay_" + secrets.token_hex(6)
        steps = [shop.record(booking, payment), (PAY, ("expired", "acme", payment, booking))]
        debt: list[Step] = [(ADMIT, (booking, "late_payment"))] if with_debt else []
        assert shop.refunds.ask(API, shop.id, *steps, *debt) == (("admitted",) if with_debt else REFUSED)
        assert shop.shown(booking) == (("expired", "paid") if with_debt else ("pending_payment", "awaiting"))
        assert shop.debts(payment) == int(with_debt)


def test_cancellations_at_the_same_moment_make_one_debt(shop: Shop) -> None:
    """Six at once: one is admitted and five find it there."""
    booking, payment = shop.paid()
    answers: list[Any] = [None] * 6

    def cancel(number: int) -> None:
        """Cancel once, for one of two reasons."""
        answers[number] = shop.cancel(booking, ("customer_cancelled", "business_cancelled")[number % 2])

    together(6, cancel)
    assert sorted(answers) == [("admitted",)] + [("already",)] * 5
    assert shop.debts(payment) == 1


def test_the_owner_cannot_close_an_unpaid_debt_by_hand(shop: Shop) -> None:
    """The table itself refuses it, and refuses to pair a debt with another business's payment."""
    _, _, obligation = shop.owed()
    close = "UPDATE refund_obligations SET state = 'closed', verified_at = now(), closed_at = now() WHERE id = %s"
    assert shop.refunds.write(close, (obligation,)) == "refund_obligations_closed_is_paid_in_full"
    move = "UPDATE refund_obligations SET business_id = %s WHERE id = %s"
    assert shop.refunds.write(move, (other_shop(shop).id, obligation)) == "refund_obligations_payment_fkey"


# One business at a time, one worker at a time.


def test_only_the_named_business_s_debts_can_be_read_or_worked_on(shop: Shop) -> None:
    """Another business, or none, finds nothing to claim or show and cannot use a claim it was not given."""
    booking, payment, obligation = shop.owed()
    other = other_shop(shop)
    show = "SELECT state, accountable, amount_minor, unresolved FROM app_private.refund_progress(%s)", (booking,)
    seen = [shop.refunds.ask(API, business, show) for business in (shop.id, other.id, None)]
    assert seen == [("active", "worker", 1500, False), None, None]
    assert other.claim() is None
    assert shop.refunds.ask(WORKER, None, ("SELECT token FROM app_private.claim_refund()", ())) is None
    due = "SELECT %s IN (SELECT app_private.businesses_with_due_refunds(500)::text)"
    assert [shop.refunds.ask(WORKER, None, (due, (one.id,))) for one in (shop, other)] == [(True,), (False,)]
    token = shop.claim()[1]
    full = [refund(payment, 1500)]
    assert (other.begin(obligation, token)[0], other.settle(obligation, token, full)) == ("claim_lost", "claim_lost")
    for wrong in (str(uuid.uuid4()), None):
        assert shop.begin(obligation, wrong)[0] == "claim_lost"
        assert shop.settle(obligation, wrong, full) == "claim_lost"
    assert shop.debt(obligation) == ("active", "worker", 0, 0)
    assert shop.settle(obligation, token, full) == "settled", "control: the right business and claim work"


def test_workers_at_the_same_moment_share_no_claim(shop: Shop) -> None:
    """Eight claim at once and one gets it. Once the claim runs out the old token is dead, for good."""
    _, payment, obligation = shop.owed()
    claims: list[Any] = [None] * 8

    def claim(number: int) -> None:
        """Claim once."""
        claims[number] = shop.claim()

    together(8, claim)
    won = [claimed for claimed in claims if claimed]
    assert [claimed[0] for claimed in won] == [obligation]
    old = won[0][1]
    first = shop.begin(obligation, old)
    assert (first[0], first[2]) == ("send", 1500)
    expire = "UPDATE refund_obligations SET claimed_until = now() - interval '1 second' WHERE id = %s"
    shop.refunds.write(expire, (obligation,))
    full = [refund(payment, 1500)]
    assert (shop.begin(obligation, old)[0], shop.settle(obligation, old, full)) == ("claim_lost", "claim_lost")
    token = shop.claim()[1]
    assert shop.begin(obligation, token) == ("repeat", first[1], 1500), "the same request, never a second one"
    assert shop.settle(obligation, old, full) == "claim_lost"


# Preparing a request.


def test_a_repeat_must_be_sent_before_it_stops_being_safe(shop: Shop) -> None:
    """The time to send by never passes the end of the repeat window. A first request is not a repeat."""
    _, _, obligation = shop.owed()
    token = shop.claim()[1]
    statement = "SELECT decision, send_by FROM app_private.begin_refund_request(%s, %s, true, '[]', %s)"
    first = shop.refunds.ask(WORKER, shop.id, (statement, (obligation, token, FORM)))
    ends = "UPDATE refund_obligations SET resend_until = now() + interval '10 seconds' WHERE id = %s"
    shop.refunds.write(ends, (obligation,))
    again = shop.refunds.ask(WORKER, shop.id, (statement, (obligation, token, FORM)))
    assert (first[0], again[0]) == ("send", "repeat")
    assert shop.refunds.one("SELECT resend_until FROM refund_obligations WHERE id = %s", (obligation,)) == (again[1],)


def test_an_unanswered_request_is_never_replaced_by_a_new_one(shop: Shop) -> None:
    """Once a repeat is no longer safe nothing is sent and a person takes over. Evidence still closes it."""
    booking, payment, obligation = shop.owed()
    token = shop.claim()[1]
    shop.begin(obligation, token)
    age = "UPDATE refund_obligations SET requested_at = now() - interval '25 hours', resend_until = now() - interval "
    shop.refunds.write(age + "'13 hours' WHERE id = %s", (obligation,))
    assert shop.begin(obligation, token)[0] == "window_over"
    assert shop.settle(obligation, token, complete=False) == "unknown"
    assert shop.debt(obligation) == ("active", "worker", 0, 0), "an incomplete look changes nothing"
    assert shop.look(obligation) == "owed"
    assert shop.debt(obligation) == ("active", "platform_operator", 0, 0)
    token = shop.claim(obligation)[1]
    assert shop.begin(obligation, token)[0] == "not_allowed"
    assert shop.settle(obligation, token, [refund(payment, 1500)]) == "settled"
    assert (shop.debt(obligation)[0], shop.shown(booking)) == ("closed", ("cancelled", "refunded"))


def test_a_request_needs_a_proven_form_for_that_provider(shop: Shop) -> None:
    """A provider with no form, or a form that is not listed for it, gets nothing sent and nothing saved."""
    _, _, obligation = shop.owed("newpay")
    token = shop.claim()[1]
    assert [shop.begin(obligation, token, form=form)[0] for form in (FORM, "newpay-1", None)] == ["not_supported"] * 3
    assert shop.refunds.one("SELECT request_id FROM refund_obligations WHERE id = %s", (obligation,)) == (None,)
    shop.settle(obligation, token)
    _, _, obligation = shop.owed()
    token = shop.claim(obligation)[1]
    first = shop.begin(obligation, token)
    assert shop.begin(obligation, token, form=OTHER_FORM)[0] == "window_over", "a repeat needs the same form"
    assert shop.begin(obligation, token) == ("repeat", first[1], 1500)


def test_a_provider_that_cannot_repeat_safely_gets_one_request(shop: Shop) -> None:
    """Never a second. An unclear answer leaves it with a named person and marked as unresolved."""
    booking, _, obligation = shop.owed("once")
    token = shop.claim()[1]
    assert [shop.begin(obligation, token, form=ONCE_FORM)[0] for _ in range(2)] == ["send", "window_over"]
    assert shop.settle(obligation, token) == "owed"
    assert shop.debt(obligation)[:2] == ("active", "platform_operator")
    assert shop.progress(booking) == ("platform_operator", True)


def test_nobody_is_told_to_repay_while_our_request_is_unresolved(shop: Shop) -> None:
    """Another refund failing is not enough. Our own being listed as failed, or a definite refusal, is."""
    booking, payment, obligation = shop.owed()
    token = shop.claim()[1]
    request = shop.begin(obligation, token)[1]
    other = refund(payment, 700, "failed")
    assert shop.settle(obligation, token, [other]) == "failed"
    assert shop.progress(booking) == ("platform_operator", True)
    shop.look(obligation, [other, refund(payment, 1500, "failed", request=request)])
    assert shop.progress(booking) == ("business_owner", False)
    booking, _, obligation = shop.owed()
    token = shop.claim(obligation)[1]
    shop.begin(obligation, token)
    assert shop.settle(obligation, token, refused=True) == "owed"
    assert shop.progress(booking) == ("business_owner", False)


def test_the_gate_stops_requests_and_waits_for_work_in_progress(shop: Shop) -> None:
    """``stopped`` lets nothing be sent, and changing the gate waits for a transaction that has read it."""
    _, _, obligation = shop.owed()
    token = shop.claim()[1]
    with psycopg.connect(shop.refunds.urls[API]) as busy, psycopg.connect(shop.refunds.urls[MIGRATOR]) as owner:
        busy.execute("SELECT app_private.refund_gate_state()")
        owner.execute("SET lock_timeout = '300ms'")
        with pytest.raises(psycopg.errors.LockNotAvailable):
            owner.execute("UPDATE refund_gate SET state = 'stopped'")
    run(shop.refunds.owner, "UPDATE refund_gate SET state = 'stopped'")
    assert shop.begin(obligation, token)[0] == "gate_closed"
    booking, _ = shop.paid()
    assert shop.cancel(booking) == "ObjectNotInPrerequisiteState"


# What closes a debt.


def test_refunds_are_added_up_and_only_the_rest_is_requested(shop: Shop) -> None:
    """500 of 1500 is already back, so 1000 is asked for. Both together close it, and one failing later reopens it."""
    booking, payment, obligation = shop.owed()
    token, part = shop.claim()[1], refund(payment, 500)
    decision, request, amount = shop.begin(obligation, token, [part])
    assert (decision, amount) == ("send", 1000)
    rest = refund(payment, 1000, request=request)
    assert shop.settle(obligation, token, [part, rest]) == "settled"
    assert shop.debt(obligation) == ("closed", "worker", 1500, 0)
    kinds = "SELECT array_agg(kind ORDER BY id) FROM refund_history WHERE obligation_id = %s"
    assert shop.refunds.one(kinds, (obligation,)) == (["admitted", "request_recorded", "observed", "closed"],)
    detail = "SELECT detail, login FROM refund_history WHERE obligation_id = %s AND kind = 'observed'"
    seen, login = shop.refunds.one(detail, (obligation,))
    assert (seen["succeeded"], sorted(item["amount"] for item in seen["refunds"]), login) == (1500, [500, 1000], WORKER)
    assert shop.look(obligation, [part, rest]) == "settled", "a repeated look leaves it closed"
    assert shop.look(obligation, [part, rest | {"status": "failed"}]) == "failed"
    assert shop.debt(obligation) == ("active", "business_owner", 500, 0)
    assert shop.shown(booking) == ("cancelled", "paid")
    assert shop.begin(obligation, shop.claim(obligation)[1])[0] == "not_allowed", "a reopened debt is never sent for"


@pytest.mark.parametrize(
    ("parts", "verdict", "accountable"),
    [
        ([(500, "succeeded"), (400, "pending")], "pending", "worker"),
        ([(1500, "pending")], "pending", "worker"),
        ([(500, "succeeded"), (1000, "failed")], "failed", "business_owner"),
        ([(700, "pending"), (800, "failed")], "pending", "worker"),
        ([(1500, "succeeded"), (1, "succeeded")], "conflict", "platform_operator"),
        ([(999_999_999, "succeeded")] * 5, "conflict", "platform_operator"),
    ],
)
def test_a_mix_of_refunds_neither_closes_nor_sends(
    shop: Shop, parts: list[tuple[int, str]], verdict: str, accountable: str
) -> None:
    """Anything short of the exact amount stays open, and nothing is requested on top of it."""
    _, payment, obligation = shop.owed()
    token, refunds = shop.claim()[1], [refund(payment, amount, status) for amount, status in parts]
    assert shop.begin(obligation, token, refunds)[0] == "not_owed_now"
    assert shop.settle(obligation, token, refunds) == verdict
    assert shop.debt(obligation)[:2] == ("active", accountable)


def test_doubtful_evidence_decides_nothing(shop: Shop) -> None:
    """An incomplete or odd list, or a state only one provider uses, never closes a debt and never sends a request."""
    _, payment, obligation = shop.owed()
    token, full = shop.claim()[1], refund(payment, 1500)
    half = refund(payment, 750)
    doubtful: dict[str, tuple[list[Any], bool]] = {
        "incomplete": ([full], False),
        "the same refund twice": ([half, half], True),
        "another payment's": ([refund("pay_other", 1500)], True),
        "another currency": ([full | {"currency": "XXX"}], True),
        "no amount": ([{key: value for key, value in full.items() if key != "amount"}], True),
        "a negative amount": ([full | {"amount": -1}], True),
        "not a refund": (["text"], True),
        "one provider's word for waiting": ([full | {"status": "requires_action"}], True),
        "one provider's word for failed": ([full | {"status": "canceled"}], True),
    }
    decisions = {name: shop.begin(obligation, token, *given)[0] for name, given in doubtful.items()}
    assert decisions == {name: "not_owed_now" for name in doubtful}
    assert shop.settle(obligation, token) == "owed"
    for name, given in doubtful.items():
        assert shop.look(obligation, given[0], complete=given[1]) == "unknown", name
    assert shop.debt(obligation) == ("active", "worker", 0, 0)
    assert shop.look(obligation, [refund(payment, 10) for _ in range(150)]) == "settled", "control: 150 parts add up"


def test_the_caller_picks_the_next_look_within_limits(shop: Shop) -> None:
    """An open debt is always looked at within a day. A closed one is looked at again only if the caller asks."""
    _, payment, obligation = shop.owed()
    day = timedelta(days=1)

    def wait(refunds: list[Any], asked: timedelta | None) -> timedelta | None:
        """Look once, and say how long until the next look, to the nearest minute."""
        shop.look(obligation, refunds, wait=asked)
        row = shop.refunds.one("SELECT next_check_at - now() FROM refund_obligations WHERE id = %s", (obligation,))
        return None if row[0] is None else timedelta(minutes=round(row[0].total_seconds() / 60))

    minute = timedelta(minutes=1)
    asked = (timedelta(hours=3), -day, 9 * day, None)
    assert [wait([], one) for one in asked] == [timedelta(hours=3), minute, day, day]
    full = [refund(payment, 1500)]
    asked = (30 * day, -day, 900 * day, None)
    assert [wait(full, one) for one in asked] == [30 * day, minute, 90 * day, None]
    claimed = shop.claim(obligation)
    assert claimed[3] == 9 and claimed[4] is not None, "the claim tells the caller what it needs to choose"


# Notices, and refunds made outside.


def test_a_refund_made_outside_is_evidence_and_not_a_debt(shop: Shop) -> None:
    """With the appointment kept, a part changes nothing, the whole shows as refunded, and a failure shows as paid."""
    booking, payment = shop.paid()
    part, rest = refund(payment, 200), refund(payment, 1300)
    for refunds, answer, state, shown in (
        ([part], "evidence_recorded", ("closed", "worker"), "paid"),
        ([part, rest], "evidence_recorded", ("closed", "worker"), "refunded"),
        ([part, rest | {"status": "failed"}], "still_open", ("active", "business_owner"), "paid"),
    ):
        shop.notice(payment)
        assert shop.work(refunds)[:2] == (answer, state)
        assert (shop.debts(payment), shop.shown(booking)) == (0, ("confirmed", shown))


def test_a_booking_refunded_outside_still_needs_its_debt_when_cancelled(shop: Shop) -> None:
    """Cancelling without admitting is refused. Admitted, it closes on the evidence and nothing is ever sent."""
    booking, payment = shop.paid()
    shop.notice(payment)
    full = [refund(payment, 1500)]
    shop.work(full)
    assert shop.refunds.ask(API, shop.id, (CANCEL, (booking,))) == REFUSED
    assert shop.cancel(booking) == ("admitted",)
    obligation = shop.obligation(payment)
    assert shop.look(obligation, full) == "settled"
    assert shop.refunds.one("SELECT request_id FROM refund_obligations WHERE id = %s", (obligation,)) == (None,)


def test_a_notice_waits_for_a_payment_that_is_not_recorded(shop: Shop) -> None:
    """It is kept, a person is named after a day, and it is applied once the payment is there."""
    booking, payment = shop.booking(), "pay_" + secrets.token_hex(6)
    shop.notice(payment)
    full = [refund(payment, 1500)]
    answer, state, notice = shop.work(full)
    assert (answer, state) == ("waiting", ("waiting", "worker"))
    due = "UPDATE retained_payment_notices SET next_check_at = now(), received_at = received_at - %s WHERE id = %s"
    shop.refunds.write(due, (timedelta(days=2), notice))
    assert shop.work(full) == ("waiting", ("waiting", "platform_operator"), notice)
    pay = PAY, ("confirmed", "acme", payment, booking)
    assert shop.refunds.ask(API, shop.id, shop.record(booking, payment), pay) == 1
    shop.refunds.write(due, (timedelta(0), notice))
    assert shop.work(full)[0] == "evidence_recorded"
    assert shop.shown(booking) == ("confirmed", "refunded")


def test_a_notice_is_refused_under_the_wrong_business(shop: Shop) -> None:
    """Naming another business, or none, is refused and changes nothing. It is not taken for an unknown payment."""
    booking, payment = shop.paid()
    other = other_shop(shop)
    shop.notice(payment)
    notice, token, business = shop.take_notice()
    assert business == shop.id
    full = Jsonb([refund(payment, 1500)])
    read = "SELECT n::text FROM retained_payment_notices n WHERE id = %s"
    held = shop.refunds.one(read, (notice,))
    for wrong in (other.id, None):
        assert shop.refunds.ask(WORKER, wrong, (APPLY, (notice, token, full))) == ("wrong_business",)
    assert (shop.refunds.one(read, (notice,)), shop.shown(booking)) == (held, ("confirmed", "paid"))
    assert shop.refunds.ask(WORKER, shop.id, (APPLY, (notice, str(uuid.uuid4()), full))) == ("claim_lost",)
    assert shop.refunds.ask(WORKER, shop.id, (APPLY, (notice, token, full))) == ("evidence_recorded",), "control"


def test_a_notice_checks_an_existing_debt_and_finds_an_old_one(shop: Shop) -> None:
    """With a debt, the debt is looked at now. A booking cancelled before the ledger gets one, held by its owner."""
    _, payment, obligation = shop.owed()
    shop.look(obligation, [refund(payment, 1500)], wait=None)
    shop.notice(payment)
    assert shop.work([])[0] == "obligation_checked_now"
    assert shop.claim()[0] == obligation

    booking, payment = shop.paid()
    switch(shop.refunds, "legacy", "DISABLE")
    refunded = "UPDATE bookings SET payment_status = 'refunded' WHERE id = %s"
    assert shop.refunds.ask(API, shop.id, (CANCEL, (booking,)), (refunded, (booking,))) == 1
    switch(shop.refunds, "ledger", "ENABLE")
    shop.notice(payment)
    failed = [refund(payment, 1500, "failed")]
    assert shop.work(failed)[0] == "obligation_checked_now"
    obligation = shop.obligation(payment)
    assert shop.look(obligation, failed) == "failed"
    assert shop.debt(obligation)[:2] == ("active", "business_owner")
    assert shop.shown(booking) == ("cancelled", "paid")


def test_a_check_and_a_notice_at_the_same_moment_both_finish(shop: Shop) -> None:
    """Both change the booking and the debt. They take them in the same order, so neither waits for the other forever."""
    booking, payment, obligation = shop.owed()
    token = shop.claim(obligation)[1]
    shop.notice(payment)
    notice, held, _ = shop.take_notice()
    full = [refund(payment, 1500)]
    answers: dict[str, Any] = {}
    waiting = "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND wait_event_type = 'Lock'"

    def wait_for(count: int) -> None:
        """Wait until this many sessions are waiting for a lock."""
        for _ in range(200):
            if run(shop.refunds.superuser, waiting).fetchone() == (count,):
                return
            time.sleep(0.05)
        raise AssertionError(f"{count} sessions never waited")

    check = threading.Thread(target=lambda: answers.update(check=shop.settle(obligation, token, full)))
    apply = threading.Thread(
        target=lambda: answers.update(notice=shop.refunds.ask(WORKER, shop.id, (APPLY, (notice, held, Jsonb(full)))))
    )
    with psycopg.connect(shop.refunds.urls[MIGRATOR]) as blocker:
        blocker.execute("SELECT FROM refund_obligations WHERE id = %s FOR UPDATE", (obligation,))
        check.start()
        wait_for(1)
        apply.start()
        wait_for(2)
    check.join()
    apply.join()
    assert answers == {"check": "settled", "notice": ("obligation_checked_now",)}
    assert shop.shown(booking) == ("cancelled", "refunded")


def test_a_notice_during_a_check_is_kept_for_afterwards(shop: Shop) -> None:
    """The check may be using a list read before the notice, so its answer must not use the notice up."""
    booking, payment, obligation = shop.owed()
    token = shop.claim(obligation)[1]
    shop.notice(payment)
    failed = [refund(payment, 1500, "failed")]
    answer, state, notice = shop.work(failed)
    assert (answer, state) == ("still_open", ("active", "worker"))
    assert shop.settle(obligation, token, [refund(payment, 1500)], wait=None) == "settled", "the claim still counts"
    assert shop.shown(booking) == ("cancelled", "refunded")
    due = "SELECT next_check_at > now() AND next_check_at <= now() + interval '2 minutes' FROM %s WHERE id = %%s"
    assert shop.refunds.one(due % "retained_payment_notices", (notice,)) == (True,), "tried again when the claim ends"
    shop.refunds.write("UPDATE retained_payment_notices SET next_check_at = now() WHERE id = %s", (notice,))
    assert shop.work(failed)[::2] == ("obligation_checked_now", notice)
    claimed = shop.claim()
    assert claimed[0] == obligation, "the debt is looked at again, although it was closed with no further look"
    assert shop.settle(obligation, claimed[1], failed) == "failed"
    assert shop.shown(booking) == ("cancelled", "paid")


def test_an_older_look_never_replaces_a_newer_one(shop: Shop) -> None:
    """Two notices of one payment, applied in the reverse order of what each saw. The older one looks again."""
    booking, payment = shop.paid()
    shop.notice(payment)
    shop.notice(payment)
    (older, old_token, _), (newer, new_token, _) = shop.take_notice(), shop.take_notice()
    assert older != newer
    part, rest = refund(payment, 200), refund(payment, 1300)
    step = APPLY, (newer, new_token, Jsonb([part, rest]))
    assert shop.refunds.ask(WORKER, shop.id, step) == ("evidence_recorded",)
    assert shop.shown(booking) == ("confirmed", "refunded")
    assert shop.refunds.ask(WORKER, shop.id, (APPLY, (older, old_token, Jsonb([part])))) == ("still_open",)
    assert shop.shown(booking) == ("confirmed", "refunded"), "the older list changes nothing"
    failed = rest | {"status": "failed"}
    assert shop.work([part, failed]) == ("still_open", ("active", "business_owner"), older), "looked at again now"
    assert shop.shown(booking) == ("confirmed", "paid"), "control: a later failure still counts"


def test_the_look_for_newer_evidence_can_use_its_index(refunds: Refunds) -> None:
    """``apply_refund_notice`` asks this while it holds the booking. Row security must not keep it from the index."""
    question = (
        "EXPLAIN SELECT 1 FROM public.refund_history "
        "WHERE payment_row_id = gen_random_uuid() AND kind = 'observed' AND at >= now()"
    )
    with refunds.superuser.transaction(force_rollback=True):
        run(refunds.superuser, "SET LOCAL enable_seqscan = off")
        run(refunds.superuser, f"SET LOCAL ROLE {OPERATIONS}")
        plan = "".join(row[0] for row in run(refunds.superuser, question).fetchall())
    assert "refund_history_observed_idx" in plan


def test_a_notice_changes_nothing_while_the_gate_says_legacy(shop: Shop) -> None:
    """It could record a debt or change a booking, which is for the old path to decide. At ``stopped`` it may."""
    booking, payment = shop.paid()
    shop.notice(payment)
    notice, token, _ = shop.take_notice()
    step = APPLY, (notice, token, Jsonb([refund(payment, 1500)]))
    run(shop.refunds.owner, "UPDATE refund_gate SET state = 'legacy'")
    assert shop.refunds.ask(WORKER, shop.id, step) == "ObjectNotInPrerequisiteState"
    assert (shop.shown(booking), shop.debts(payment)) == (("confirmed", "paid"), 0)
    run(shop.refunds.owner, "UPDATE refund_gate SET state = 'stopped'")
    assert shop.refunds.ask(WORKER, shop.id, step) == ("evidence_recorded",)


def test_a_notice_is_kept_once(shop: Shop) -> None:
    """The same event twice is one row, also with no account. A payment notice has a person from the start."""
    event = "evt_" + secrets.token_hex(6)
    step = RETAIN, ("acme", None, event, "payment", None, "pay_n", 1500, "GBP")
    assert [shop.refunds.ask(API, None, step) for _ in range(2)] == [("retained",), ("already",)]
    read = "SELECT state, accountable FROM retained_payment_notices WHERE event_id = %s"
    assert shop.refunds.owner.execute(read, (event,)).fetchall() == [("active", "platform_operator")]


def test_there_is_no_way_to_record_a_refund_by_someone_s_word(refunds: Refunds) -> None:
    """The table has exactly these columns. None says that a debt was settled elsewhere."""
    row = refunds.one(
        "SELECT array_agg(column_name::text ORDER BY ordinal_position) FROM information_schema.columns "
        "WHERE table_name = 'refund_obligations'"
    )
    assert (
        row[0]
        == (
            "id business_id payment_row_id amount_minor reason created_at state accountable next_check_at checks "
            "claim_token claimed_until request_id request_minor requested_at request_form resend_until request_outcome "
            "verdict refunded_minor pending_minor verified_at closed_at"
        ).split()
    )
