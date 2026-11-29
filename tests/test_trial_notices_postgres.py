"""Tests for sending the trial emails against a real PostgreSQL database.

Skipped unless ``BOOKING_TEST_DATABASE_URL`` is set. The database must have every migration applied. Each test creates
its own businesses and deletes them. A recording mailer stands in for the email provider, so no email leaves the
machine. A run claims due emails across every business, so the checks look only at this test's addresses.

What these tests establish: each email is sent once, only in its window and only to a free business with a trial; it
goes to the sign-in address, else the contact email, and is skipped without either; a failed send is retried up to the
limit; two runs never claim the same email; and the run works with only the API role's privileges.
"""

import os
import secrets
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import pytest
from test_app_api_role_postgres import LimitedDatabase
from test_manage_postgres import URL_ENV, RecordingMailer

from booking.notify import Notifier
from booking.owner import NewBusiness, OwnerService
from booking.trials import _CLAIM, MAX_ATTEMPTS, TrialNoticeService
from postgres import Database, DatabaseSettings

pytestmark = pytest.mark.skipif(not os.environ.get(URL_ENV), reason=f"{URL_ENV} is not set")

HOUR = timedelta(hours=1)
DAY = timedelta(days=1)


@dataclass
class World:
    """The database, a recording mailer, the service and the businesses a test made.

    Attributes:
        database: The database boundary.
        mailer: The recording mailer.
        trials: The service.
        ids: Businesses to delete.
        addresses: Addresses used by this test.
    """

    database: Database
    mailer: RecordingMailer
    trials: TrialNoticeService
    ids: list[str] = field(default_factory=list)
    addresses: set[str] = field(default_factory=set)


@pytest.fixture
def world() -> Iterator[World]:
    """Open the database and delete this test's businesses afterwards.

    Yields:
        The test world.
    """
    database = Database(DatabaseSettings.from_env({"DATABASE_URL": os.environ[URL_ENV]}))
    mailer = RecordingMailer()
    service = TrialNoticeService(database, Notifier(database, mailer, None), "https://owners.example.com")
    made = World(database, mailer, service)
    try:
        yield made
    finally:
        with database.connection() as connection:
            for table in ("email_log", "trial_notices", "business_members", "weekly_hours", "services"):
                connection.execute(f"DELETE FROM {table} WHERE business_id = ANY(%s::uuid[])", (made.ids,))
            connection.execute("DELETE FROM businesses WHERE id = ANY(%s::uuid[])", (made.ids,))
        database.close()


def add(
    world: World,
    ends_in: timedelta | None,
    age: timedelta = 5 * DAY,
    plan: str = "free",
    trial_plan: str | None = "starter",
    account: bool = True,
    contact: bool = True,
) -> tuple[str, str, str]:
    """Insert a business.

    Args:
        world: The test world.
        ends_in: How far from now its trial ends (negative for the past), or ``None`` for no trial.
        age: How long ago it was created.
        plan: Its plan.
        trial_plan: The plan tried.
        account: Whether it has a sign-in address.
        contact: Whether it has a contact email.

    Returns:
        ``(id, sign-in address, contact address)``.
    """
    tag = secrets.token_hex(6)
    signed, public = f"owner-{tag}@example.com", f"contact-{tag}@example.com"
    now = datetime.now(UTC)
    with world.database.connection() as connection:
        row = connection.execute(
            "INSERT INTO businesses (slug, name, plan, trial_plan, trial_ends_at, created_at, account_email, "
            "contact_email) VALUES (%s, 'Trial Test', %s, %s, %s, %s, %s, %s) RETURNING id::text",
            (
                "trial-" + tag,
                plan,
                trial_plan if ends_in is not None else None,
                now + ends_in if ends_in is not None else None,
                now - age,
                signed if account else None,
                public if contact else None,
            ),
        ).fetchone()
    assert row is not None
    world.ids.append(str(row[0]))
    world.addresses.update((signed, public))
    return str(row[0]), signed, public


def sent(world: World) -> list[tuple[str, str]]:
    """List this test's emails.

    Args:
        world: The test world.

    Returns:
        ``(recipient, subject)`` in order.
    """
    return [(m.to, m.subject) for m in world.mailer.sent if m.to in world.addresses]


def notices(world: World, business: str) -> list[tuple[str, bool, int, bool]]:
    """Read a business's notice rows.

    Args:
        world: The test world.
        business: The business.

    Returns:
        ``(kind, claimed, attempts, sent)`` by kind.
    """
    with world.database.connection() as connection:
        rows = connection.execute(
            "SELECT kind, claimed_at IS NOT NULL, attempts, sent_at IS NOT NULL FROM trial_notices "
            "WHERE business_id = %s ORDER BY kind",
            (business,),
        ).fetchall()
    return [(r[0], r[1], int(r[2]), r[3]) for r in rows]


@pytest.mark.parametrize(
    ("ends_in", "age", "kinds"),
    [
        (14 * DAY - HOUR, HOUR, ["started"]),
        (10 * DAY, 4 * DAY, []),
        (3 * DAY - HOUR, 11 * DAY, ["ending"]),
        (3 * DAY + HOUR, 11 * DAY, []),
        (-HOUR, 14 * DAY, ["ended"]),
        (-3 * DAY - HOUR, 17 * DAY, []),
    ],
)
def test_each_email_is_sent_once_and_only_in_its_window(
    world: World, ends_in: timedelta, age: timedelta, kinds: list[str]
) -> None:
    """Two runs send exactly what is due, once."""
    business, signed, _ = add(world, ends_in, age=age)
    world.trials.run()
    world.trials.run()
    assert [to for to, _ in sent(world)] == [signed] * len(kinds)
    assert notices(world, business) == [(kind, True, 1, True) for kind in kinds]


def test_paid_businesses_and_businesses_without_a_trial_hear_nothing(world: World) -> None:
    """A paid plan ends the trial emails; a free start gets none."""
    add(world, 2 * DAY, plan="starter")
    add(world, -HOUR, plan="pro")
    add(world, None, age=HOUR)
    world.trials.run()
    assert sent(world) == []


def test_the_contact_email_is_used_without_a_sign_in_address(world: World) -> None:
    """Older businesses have no sign-in address recorded; with neither address the email is skipped."""
    _, _, public = add(world, -HOUR, account=False)
    silent, _, _ = add(world, -HOUR, account=False, contact=False)
    world.trials.run()
    world.trials.run()
    assert [to for to, _ in sent(world)] == [public]
    assert notices(world, silent) == [("ended", True, 1, False)]


def test_a_failed_send_is_retried_up_to_the_limit(world: World) -> None:
    """Each failure clears the claim; after the limit the email is left alone."""
    business, _, _ = add(world, -HOUR)
    world.mailer.fail = True
    for attempt in range(1, MAX_ATTEMPTS + 1):
        world.trials.run()
        assert notices(world, business) == [("ended", False, attempt, False)]
    world.mailer.fail = False
    world.trials.run()
    assert sent(world) == []


def test_a_retry_after_one_failure_sends_it(world: World) -> None:
    """One failed send, then a working provider."""
    business, _, _ = add(world, -HOUR)
    world.mailer.fail = True
    world.trials.run()
    world.mailer.fail = False
    world.trials.run()
    assert len(sent(world)) == 1
    assert notices(world, business) == [("ended", True, 2, True)]


def test_an_email_another_run_holds_is_not_claimed_twice(world: World) -> None:
    """While one run holds its claim uncommitted another waits, then finds it taken."""
    business, _, _ = add(world, -HOUR)
    values = {"ended": 3 * DAY, "ending": 3 * DAY, "started": DAY, "attempts": MAX_ATTEMPTS, "limit": 50}
    holder = Database(DatabaseSettings.from_env({"DATABASE_URL": os.environ[URL_ENV]}))
    try:
        with holder.connection() as connection:
            held = connection.execute(_CLAIM["ended"], values).fetchall()
            assert business in {row[0] for row in held}
        world.trials.run()
        assert sent(world) == []
        assert notices(world, business) == [("ended", True, 1, False)]
    finally:
        holder.close()


def test_sign_up_stores_the_address_and_the_limited_role_can_send(world: World) -> None:
    """A real sign-up records the address; claiming, sending and recording work with only the API role's privileges."""
    limited = LimitedDatabase(DatabaseSettings.from_env({"DATABASE_URL": os.environ[URL_ENV]}))
    try:
        address = f"signed-{secrets.token_hex(6)}@example.com"
        world.addresses.add(address)
        account = str(uuid.uuid4())
        made = OwnerService(limited).create_business(
            account,
            NewBusiness(
                name=f"Trial Mail {secrets.token_hex(4)}",
                business_type="salon",
                owner_name="Sample Owner",
                account_email=address,
                trial_plan="pro",
            ),
        )
        with world.database.connection() as connection:
            row = connection.execute("SELECT id::text FROM businesses WHERE slug = %s", (made.slug,)).fetchone()
        assert row is not None
        world.ids.append(row[0])
        service = TrialNoticeService(limited, Notifier(limited, world.mailer, None), None)
        service.run()
        assert [(to, subject) for to, subject in sent(world)] == [(address, "Your Pro trial has started")]
        assert notices(world, row[0]) == [("started", True, 1, True)]
        with world.database.connection() as connection:
            logged = connection.execute(
                "SELECT kind, recipient_role, status, booking_id FROM email_log WHERE business_id = %s", (row[0],)
            ).fetchall()
        assert [tuple(r) for r in logged] == [("trial_started", "owner", "sent", None)]
    finally:
        limited.close()
