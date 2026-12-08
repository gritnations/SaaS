"""Tests for the owner service against a real PostgreSQL database.

Skipped unless ``BOOKING_TEST_DATABASE_URL`` is set. The database must have every migration in
``migrations/`` applied. Each test creates two temporary businesses, each with its own owner account,
and deletes everything it created afterwards.

What these tests establish: an owner reaches only their own business (bookings, look-up by reference,
services, hours and settings), an owner's changes to services and hours show on the public booking side
at once, and a search finds, orders and limits bookings as typed, treating wildcard characters as
ordinary text.
"""

import os
import secrets
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from typing import Any

import pytest
from psycopg import Connection
from test_payments_postgres import FakeProvider

from booking.owner import (
    ConflictError,
    HoursBlock,
    InvalidChangeError,
    OwnerService,
    OwnerServiceRecord,
    ServiceChanges,
    SettingsChanges,
    SetupChanges,
    SetupState,
)
from booking.service import BookingRequest, BookingService, NotFoundError
from postgres import Database, DatabaseSettings

URL_ENV = "BOOKING_TEST_DATABASE_URL"

pytestmark = pytest.mark.skipif(not os.environ.get(URL_ENV), reason=f"{URL_ENV} is not set")


@dataclass
class Pair:
    """Two temporary businesses with one owner each.

    Attributes:
        owners: The owner service.
        bookings: The public booking service.
        a: Slug of business A.
        b: Slug of business B.
        owner_a: Account that owns A.
        owner_b: Account that owns B.
        ref_b: Reference of a booking at B.
    """

    owners: OwnerService
    bookings: BookingService
    a: str
    b: str
    owner_a: str
    owner_b: str
    ref_b: str


@contextmanager
def pair_database() -> Iterator[Connection[Any]]:
    """Open a connection to the test database for rows a test writes itself.

    Yields:
        The connection; its changes are kept when the block ends without an error.
    """
    database = Database(DatabaseSettings.from_env({"DATABASE_URL": os.environ[URL_ENV]}))
    try:
        with database.connection() as connection:
            yield connection
    finally:
        database.close()


@pytest.fixture
def pair() -> Iterator[Pair]:
    """Create businesses A and B, open every day 08:00-20:00, each with a free service and one owner.

    Yields:
        The two businesses, their owners and a booking at B.
    """
    database = Database(DatabaseSettings.from_env({"DATABASE_URL": os.environ[URL_ENV]}))
    slugs = ["test-" + secrets.token_hex(6), "test-" + secrets.token_hex(6)]
    accounts = [str(uuid.uuid4()), str(uuid.uuid4())]
    ids: list[str] = []
    with database.connection() as connection:
        for slug, account in zip(slugs, accounts):
            business_id = str(
                connection.execute(
                    "INSERT INTO businesses (slug, name, notice_minutes) VALUES (%s, 'Test', 0) RETURNING id",
                    (slug,),
                ).fetchone()[
                    0
                ]  # type: ignore[index]
            )
            ids.append(business_id)
            connection.execute(
                "INSERT INTO services (business_id, slug, name, duration_minutes, price_minor) "
                "VALUES (%s, 'hour', 'Hour', 60, 0)",
                (business_id,),
            )
            for weekday in range(7):
                connection.execute(
                    "INSERT INTO weekly_hours (business_id, weekday, start_time, end_time) "
                    "VALUES (%s, %s, '08:00', '20:00')",
                    (business_id, weekday),
                )
            connection.execute(
                "INSERT INTO business_members (business_id, user_id, role) VALUES (%s, %s, 'owner')",
                (business_id, account),
            )
    bookings = BookingService(database)
    day = datetime.now(UTC).date() + timedelta(days=3)
    confirmed = bookings.create_booking(
        slugs[1],
        BookingRequest(
            service="hour", date=day, time="10:00", name="B Customer", email="b@example.com", phone=None, note=None
        ),
    )
    try:
        yield Pair(OwnerService(database), bookings, slugs[0], slugs[1], accounts[0], accounts[1], confirmed.reference)
    finally:
        with database.connection() as connection:
            for table in ("bookings", "business_members", "weekly_hours", "services"):
                connection.execute(f"DELETE FROM {table} WHERE business_id = ANY(%s::uuid[])", (ids,))
            connection.execute("DELETE FROM businesses WHERE id = ANY(%s::uuid[])", (ids,))
        database.close()


def test_an_owner_sees_only_their_own_businesses(pair: Pair) -> None:
    """Each account lists exactly its own business; an unknown account lists none."""
    assert [m.slug for m in pair.owners.memberships(pair.owner_a)] == [pair.a]
    assert [m.slug for m in pair.owners.memberships(pair.owner_b)] == [pair.b]
    assert pair.owners.memberships(str(uuid.uuid4())) == []


def test_an_owner_cannot_reach_another_business(pair: Pair) -> None:
    """Every owner operation on B by A's owner answers not found, and changes nothing."""
    owner, other = pair.owner_a, pair.b
    attempts: list[Callable[[], object]] = [
        lambda: pair.owners.bookings(owner, other, datetime.now(UTC).date(), 7),
        lambda: pair.owners.booking_by_reference(owner, other, pair.ref_b),
        lambda: pair.owners.week_figures(owner, other),
        lambda: pair.owners.email_usage(owner, other),
        lambda: pair.owners.search_bookings(owner, other, pair.ref_b),
        lambda: pair.owners.services(owner, other),
        lambda: pair.owners.update_service(owner, other, "hour", ServiceChanges(active=False)),
        lambda: pair.owners.hours(owner, other),
        lambda: pair.owners.replace_hours(owner, other, []),
        lambda: pair.owners.settings(owner, other),
        lambda: pair.owners.update_settings(owner, other, SettingsChanges(window_days=2)),
        lambda: pair.owners.create_service(
            owner,
            other,
            OwnerServiceRecord(slug="xx", name="X", duration_minutes=30, price_minor=0, active=True, sort_order=0),
        ),
    ]
    for attempt in attempts:
        with pytest.raises(NotFoundError):
            attempt()
    assert len(pair.owners.hours(pair.owner_b, other)) == 7
    assert pair.owners.settings(pair.owner_b, other).window_days == 30


def test_a_reference_is_found_only_in_its_own_business(pair: Pair) -> None:
    """B's owner finds the booking with its customer details; A's owner cannot, even with the reference."""
    _, found = pair.owners.booking_by_reference(pair.owner_b, pair.b, pair.ref_b.lower())
    assert (found.reference, found.customer_email) == (pair.ref_b, "b@example.com")
    with pytest.raises(NotFoundError):
        pair.owners.booking_by_reference(pair.owner_a, pair.a, pair.ref_b)


@pytest.mark.parametrize(
    "query",
    [
        "B Customer",
        "custom",
        "b cust*",
        "B@EXAMPLE.COM",
        "@example",
        "hour",
        "list all hours",
        "confirmed upcoming",
        "show all bookings",
    ],
)
def test_a_search_finds_the_booking(pair: Pair, query: str) -> None:
    """Name, start of name, email, service, status and an empty condition each find B's booking."""
    _, result = pair.owners.search_bookings(pair.owner_b, pair.b, query)
    assert [found.reference for found in result.bookings] == [pair.ref_b]
    assert result.more is False


@pytest.mark.parametrize(
    "query",
    [
        "nobody",
        "Customer*",
        "other@example.com",
        "cancelled",
        "past",
        "yesterday",
        "B_Customer",
        "B%",
        "' OR 1=1 --",
    ],
)
def test_a_search_leaves_out_what_does_not_match(pair: Pair, query: str) -> None:
    """Wildcard characters and quotes are ordinary text, and each condition narrows."""
    _, result = pair.owners.search_bookings(pair.owner_b, pair.b, query)
    assert result.bookings == ()


def test_a_search_by_date_and_reference(pair: Pair) -> None:
    """The booking is found on its day and by its reference, and never by the other business."""
    day = datetime.now(UTC).date() + timedelta(days=3)
    for query in (f"{day.day}/{day.month}/{day.year}", pair.ref_b.lower()):
        _, result = pair.owners.search_bookings(pair.owner_b, pair.b, query)
        assert [found.reference for found in result.bookings] == [pair.ref_b]
        _, elsewhere = pair.owners.search_bookings(pair.owner_a, pair.a, query)
        assert elsewhere.bookings == ()


def test_search_results_put_upcoming_first_and_stop_at_the_limit(pair: Pair) -> None:
    """Soonest upcoming, then the latest past; beyond fifty, the answer says there are more."""
    with pair_database() as connection:
        business_id, service_id = connection.execute(
            "SELECT b.id, s.id FROM businesses b JOIN services s ON s.business_id = b.id WHERE b.slug = %s",
            (pair.a,),
        ).fetchone()  # type: ignore[misc]
        for number, offset in enumerate([-2, -1, 2, 1, *range(10, 60)]):
            start = datetime.now(UTC) + timedelta(days=offset)
            connection.execute(
                "INSERT INTO bookings (business_id, service_id, reference, status, starts_at, ends_at, blocked_until, "
                "price_minor, customer_name, customer_email) "
                "VALUES (%s, %s, %s, 'confirmed', %s, %s, %s, 0, 'Order Check', 'order@example.com')",
                (
                    business_id,
                    service_id,
                    f"ORDER{number:05d}",
                    start,
                    start + timedelta(hours=1),
                    start + timedelta(hours=1),
                ),
            )
    _, result = pair.owners.search_bookings(pair.owner_a, pair.a, "Order Check")
    assert result.more is True
    assert len(result.bookings) == 50
    assert [found.reference for found in result.bookings[:2]] == ["ORDER00003", "ORDER00002"]
    _, past = pair.owners.search_bookings(pair.owner_a, pair.a, "past order check")
    assert [found.reference for found in past.bookings] == ["ORDER00001", "ORDER00000"]


def test_owner_changes_show_on_the_public_side(pair: Pair) -> None:
    """Switching a service off hides it from customers; closing every day leaves no sessions."""
    pair.owners.update_service(pair.owner_a, pair.a, "hour", ServiceChanges(active=False))
    _, public = pair.bookings.list_services(pair.a)
    assert public == []
    pair.owners.update_service(pair.owner_a, pair.a, "hour", ServiceChanges(active=True))
    pair.owners.replace_hours(pair.owner_a, pair.a, [])
    _, _, days = pair.bookings.availability(pair.a, "hour", datetime.now(UTC).date(), 7)
    assert days == []
    pair.owners.replace_hours(
        pair.owner_a, pair.a, [HoursBlock(weekday=d, start=time(9, 0), end=time(10, 0)) for d in range(7)]
    )
    _, _, days = pair.bookings.availability(pair.a, "hour", datetime.now(UTC).date() + timedelta(days=1), 1)
    assert [slot.time for slot in days[0].slots] == ["09:00"]


def test_a_new_business_name_reaches_the_payment_account(pair: Pair) -> None:
    """A rename is passed on to the business's payment account; a business without one causes no call; a
    provider failure does not stop the rename being saved."""
    database = Database(DatabaseSettings.from_env({"DATABASE_URL": os.environ[URL_ENV]}))
    provider = FakeProvider()
    owners = OwnerService(database, payments=provider)
    try:
        owners.update_settings(pair.owner_a, pair.a, SettingsChanges(name="No Account Yet"))
        assert provider.renamed == []
        with database.connection() as connection:
            connection.execute("UPDATE businesses SET payment_account_id = 'acct_rename' WHERE slug = %s", (pair.a,))
        owners.update_settings(pair.owner_a, pair.a, SettingsChanges(window_days=30))
        assert provider.renamed == []
        assert owners.update_settings(pair.owner_a, pair.a, SettingsChanges(name="Fade & Co")).name == "Fade & Co"
        assert provider.renamed == [("acct_rename", "Fade & Co")]
        provider.fail_rename = True
        assert owners.update_settings(pair.owner_a, pair.a, SettingsChanges(name="Fade and Co")).name == "Fade and Co"
        assert provider.renamed[-1] == ("acct_rename", "Fade and Co")
        assert owners.settings(pair.owner_a, pair.a).name == "Fade and Co"
    finally:
        database.close()


def test_contact_details_saved_by_an_owner_reach_customers_in_the_same_fields(pair: Pair) -> None:
    """Address, phone and email saved in settings come back from the public side, each in its own field."""
    pair.owners.update_settings(
        pair.owner_a,
        pair.a,
        SettingsChanges(
            public_address="1 High Street, London", public_phone="020 7946 0000", public_email="hello@example.com"
        ),
    )
    business, _ = pair.bookings.list_services(pair.a)
    assert business.public_address == "1 High Street, London"
    assert business.public_phone == "020 7946 0000"
    assert business.public_email == "hello@example.com"
    assert business.payment_options == ("venue",)
    pair.owners.update_settings(
        pair.owner_a, pair.a, SettingsChanges(public_address=None, public_phone=None, public_email=None)
    )
    business, _ = pair.bookings.list_services(pair.a)
    assert (business.public_address, business.public_phone, business.public_email) == (None, None, None)


def test_duplicate_service_identifiers_are_a_conflict(pair: Pair) -> None:
    """A second service with an existing slug is refused."""
    with pytest.raises(ConflictError):
        pair.owners.create_service(
            pair.owner_a,
            pair.a,
            OwnerServiceRecord(
                slug="hour", name="Again", duration_minutes=30, price_minor=0, active=True, sort_order=0
            ),
        )


def test_set_up_steps_are_kept_for_one_business_and_a_repeat_changes_nothing(pair: Pair) -> None:
    """A confirmed step keeps its first time, the box can be hidden and shown, and the other business is untouched."""
    nothing = SetupState(services_checked=False, hours_checked=False, link_shared=False, hidden=False)
    assert pair.owners.setup_state(pair.owner_a, pair.a) == nothing

    first = pair.owners.update_setup_state(pair.owner_a, pair.a, SetupChanges(services_checked=True, hidden=True))
    assert first == nothing.model_copy(update={"services_checked": True, "hidden": True})
    with pair_database() as connection:
        query = "SELECT services_checked_at, hours_checked_at, link_shared_at FROM businesses WHERE slug = %s"
        before = connection.execute(query, (pair.a,)).fetchone()

    pair.owners.update_setup_state(pair.owner_a, pair.a, SetupChanges(services_checked=True))
    last = pair.owners.update_setup_state(
        pair.owner_a, pair.a, SetupChanges(hours_checked=True, link_shared=True, hidden=False)
    )
    assert last == SetupState(services_checked=True, hours_checked=True, link_shared=True, hidden=False)
    with pair_database() as connection:
        after = connection.execute(query, (pair.a,)).fetchone()
    assert before is not None and after is not None
    assert after[0] == before[0]
    assert pair.owners.setup_state(pair.owner_b, pair.b) == nothing


def test_set_up_steps_of_another_business_cannot_be_read_or_changed(pair: Pair) -> None:
    """An owner reaches only their own business's steps."""
    with pytest.raises(NotFoundError):
        pair.owners.setup_state(pair.owner_a, pair.b)
    with pytest.raises(NotFoundError):
        pair.owners.update_setup_state(pair.owner_a, pair.b, SetupChanges(hidden=True))
    assert pair.owners.setup_state(pair.owner_b, pair.b).hidden is False


@pytest.mark.parametrize(
    "changes", [{"services_checked": False}, {"hours_checked": None}, {"hidden": None}, {"link_shared": 1}]
)
def test_the_set_up_record_refuses_unusable_changes(changes: dict[str, Any]) -> None:
    """A step cannot be taken back, cleared or given as another type."""
    with pytest.raises(ValueError):
        SetupChanges(**changes)


def test_email_usage_reads_this_months_count_against_the_plans_cap(pair: Pair) -> None:
    """Nothing sent reads as zero; 80 percent reads as near and the cap as reached; another business is not counted."""
    first = pair.owners.email_usage(pair.owner_a, pair.a)
    assert first.limit is not None and first.limit >= 5
    for sent, state in ((0, "ok"), (first.limit * 4 // 5, "near"), (first.limit, "reached")):
        with pair_database() as connection:
            connection.execute(
                "INSERT INTO email_usage (business_id, month, sent) "
                "SELECT id, date_trunc('month', now() AT TIME ZONE 'UTC')::date, %s FROM businesses WHERE slug = %s "
                "ON CONFLICT (business_id, month) DO UPDATE SET sent = excluded.sent",
                (sent, pair.a),
            )
        found = pair.owners.email_usage(pair.owner_a, pair.a)
        assert (found.sent, found.state) == (sent, state)
    assert pair.owners.email_usage(pair.owner_b, pair.b).state == "ok"
    with pair_database() as connection:
        connection.execute(
            "DELETE FROM email_usage WHERE business_id = (SELECT id FROM businesses WHERE slug = %s)", (pair.a,)
        )


def test_week_figures_count_each_week_by_local_start(pair: Pair) -> None:
    """Weeks run Monday to Sunday in the business's time zone; holds and other businesses are left out.

    The clocks go back on 25 October 2026, so Monday 26 October starts at 00:00 UTC and Monday 19 October at
    23:00 UTC the evening before.
    """
    rows = [
        # (UTC start, status, payment_status, price)
        ("2026-10-18 22:30", "confirmed", "at_venue", 100),  # Sunday 23:30 local: two weeks ago
        ("2026-10-18 23:30", "confirmed", "at_venue", 200),  # Monday 00:30 local: last week
        ("2026-10-25 23:30", "confirmed", "paid", 300),  # Sunday 23:30 local: last week
        ("2026-10-26 00:30", "confirmed", "paid", 1200),  # this week
        ("2026-10-27 10:00", "confirmed", "paid", 800),  # this week
        ("2026-10-28 10:00", "confirmed", "at_venue", 500),  # this week
        ("2026-10-29 10:00", "cancelled", "refunded", 900),  # this week, cancelled
        ("2026-10-30 10:00", "pending_payment", "awaiting", 700),  # a hold: not counted
        ("2026-11-02 00:30", "confirmed", "paid", 600),  # next week
    ]
    with pair_database() as connection:
        business_id, service_id = connection.execute(
            "SELECT b.id, s.id FROM businesses b JOIN services s ON s.business_id = b.id WHERE b.slug = %s",
            (pair.a,),
        ).fetchone()  # type: ignore[misc]
        for number, (start, status, payment, price) in enumerate(rows):
            starts_at = datetime.fromisoformat(start).replace(tzinfo=UTC)
            ends_at = starts_at + timedelta(minutes=30)
            hold = datetime.now(UTC) + timedelta(hours=1) if status == "pending_payment" else None
            connection.execute(
                "INSERT INTO bookings (business_id, service_id, reference, status, starts_at, ends_at, "
                "blocked_until, price_minor, customer_name, customer_email, payment_status, hold_expires_at, "
                "cancelled_at, cancelled_by) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'C', 'c@example.com', %s, %s, "
                "%s, %s)",
                (
                    business_id,
                    service_id,
                    f"WEEK{number:06d}",
                    status,
                    starts_at,
                    ends_at,
                    ends_at,
                    price,
                    payment,
                    hold,
                    starts_at if status == "cancelled" else None,
                    "owner" if status == "cancelled" else None,
                ),
            )
    found = pair.owners.week_figures(pair.owner_a, pair.a, datetime(2026, 10, 28, 12, tzinfo=UTC))
    assert found.week_start.isoformat() == "2026-10-26"
    assert (found.bookings, found.bookings_last_week, found.cancelled) == (3, 2, 1)
    assert (found.paid_online_minor, found.due_at_venue_minor) == (2000, 500)
    other = pair.owners.week_figures(pair.owner_b, pair.b, datetime(2026, 10, 28, 12, tzinfo=UTC))
    assert (other.bookings, other.bookings_last_week, other.cancelled, other.paid_online_minor) == (0, 0, 0, 0)


def test_returning_customers_had_a_confirmed_appointment_before_this_week(pair: Pair) -> None:
    """One person counts once, whatever the capitals; cancelled history and another business's do not count."""
    rows = [
        # (business, UTC start, status, email)
        ("a", "2026-09-01 10:00", "confirmed", "Back@Example.com"),
        ("a", "2026-10-26 10:00", "confirmed", "back@example.com"),  # returning
        ("a", "2026-10-27 10:00", "confirmed", "BACK@example.com"),  # the same person again
        ("a", "2026-10-28 10:00", "confirmed", "new@example.com"),  # twice this week only: not returning
        ("a", "2026-10-29 10:00", "confirmed", "new@example.com"),
        ("a", "2026-10-20 10:00", "cancelled", "dropped@example.com"),
        ("a", "2026-10-30 10:00", "confirmed", "dropped@example.com"),  # earlier one was cancelled
        ("b", "2026-10-20 11:00", "confirmed", "elsewhere@example.com"),
        ("a", "2026-10-30 12:00", "confirmed", "elsewhere@example.com"),  # history is another business's
        ("a", "2026-10-20 12:00", "confirmed", "gone@example.com"),
        ("a", "2026-10-30 14:00", "cancelled", "gone@example.com"),  # this week's is cancelled
    ]
    with pair_database() as connection:
        found: dict[str, Any] = {}
        for name, slug in (("a", pair.a), ("b", pair.b)):
            found[name] = connection.execute(
                "SELECT b.id, s.id FROM businesses b JOIN services s ON s.business_id = b.id WHERE b.slug = %s",
                (slug,),
            ).fetchone()
        for number, (name, start, status, email) in enumerate(rows):
            starts_at = datetime.fromisoformat(start).replace(tzinfo=UTC)
            ends_at = starts_at + timedelta(minutes=30)
            cancelled = status == "cancelled"
            connection.execute(
                "INSERT INTO bookings (business_id, service_id, reference, status, starts_at, ends_at, "
                "blocked_until, price_minor, customer_name, customer_email, payment_status, cancelled_at, "
                "cancelled_by) VALUES (%s, %s, %s, %s, %s, %s, %s, 100, 'C', %s, 'at_venue', %s, %s)",
                (
                    *found[name],
                    f"BACK{number:06d}",
                    status,
                    starts_at,
                    ends_at,
                    ends_at,
                    email,
                    starts_at if cancelled else None,
                    "owner" if cancelled else None,
                ),
            )
    now = datetime(2026, 10, 28, 12, tzinfo=UTC)
    assert pair.owners.week_figures(pair.owner_a, pair.a, now).returning_customers == 1
    assert pair.owners.week_figures(pair.owner_b, pair.b, now).returning_customers == 0


def test_period_figures_count_complete_weeks_against_the_ones_before(pair: Pair) -> None:
    """The week in progress is left out, edges follow local Mondays and returning means booked before the period.

    "Now" is Wednesday 28 October 2026, so four weeks run from 28 September to 25 October, and the four before from
    31 August. Britain is an hour ahead of UTC until 25 October, when its clocks go back.
    """
    rows = [
        # (UTC start, status, payment_status, price, email)
        ("2026-08-30 22:30", "confirmed", "paid", 100, "old@example.com"),  # before both periods
        ("2026-08-30 23:30", "confirmed", "paid", 200, "a@example.com"),  # previous: its first half hour
        ("2026-09-27 22:30", "confirmed", "paid", 300, "b@example.com"),  # previous: its last half hour
        ("2026-09-27 23:30", "confirmed", "paid", 1200, "OLD@example.com"),  # period: first half hour, returning
        ("2026-10-06 10:00", "confirmed", "at_venue", 500, "b@example.com"),  # period, returning
        ("2026-10-07 10:00", "confirmed", "paid", 800, "new@example.com"),  # twice in the period only
        ("2026-10-14 10:00", "confirmed", "at_venue", 600, "new@example.com"),
        ("2026-10-15 10:00", "cancelled", "refunded", 900, "c@example.com"),
        ("2026-10-16 10:00", "pending_payment", "awaiting", 700, "d@example.com"),
        ("2026-10-26 10:00", "confirmed", "paid", 400, "a@example.com"),  # week in progress
    ]
    with pair_database() as connection:
        ids: Any = connection.execute(
            "SELECT b.id, s.id FROM businesses b JOIN services s ON s.business_id = b.id WHERE b.slug = %s",
            (pair.a,),
        ).fetchone()
        for number, (start, status, payment, price, email) in enumerate(rows):
            starts_at = datetime.fromisoformat(start).replace(tzinfo=UTC)
            ends_at = starts_at + timedelta(minutes=30)
            cancelled = status == "cancelled"
            hold = datetime.now(UTC) + timedelta(hours=1) if status == "pending_payment" else None
            connection.execute(
                "INSERT INTO bookings (business_id, service_id, reference, status, starts_at, ends_at, "
                "blocked_until, price_minor, customer_name, customer_email, payment_status, hold_expires_at, "
                "cancelled_at, cancelled_by) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'C', %s, %s, %s, %s, %s)",
                (
                    *ids,
                    f"PERD{number:06d}",
                    status,
                    starts_at,
                    ends_at,
                    ends_at,
                    price,
                    email,
                    payment,
                    hold,
                    starts_at if cancelled else None,
                    "owner" if cancelled else None,
                ),
            )
    now = datetime(2026, 10, 28, 12, tzinfo=UTC)
    found = pair.owners.period_figures(pair.owner_a, pair.a, 4, now)
    assert (found.first_day.isoformat(), found.last_day.isoformat()) == ("2026-09-28", "2026-10-25")
    assert (found.bookings, found.bookings_previous, found.cancelled) == (4, 2, 1)
    assert (found.paid_online_minor, found.due_at_venue_minor) == (2000, 1100)
    assert found.returning_customers == 2
    other = pair.owners.period_figures(pair.owner_b, pair.b, 4, now)
    assert (other.bookings, other.bookings_previous, other.cancelled, other.returning_customers) == (0, 0, 0, 0)
    year = pair.owners.period_figures(pair.owner_a, pair.a, 52, now)
    assert (year.first_day.isoformat(), year.bookings, year.bookings_previous) == ("2025-10-27", 7, 0)
    with pytest.raises(InvalidChangeError):
        pair.owners.period_figures(pair.owner_a, pair.a, 5, now)
    with pytest.raises(NotFoundError):
        pair.owners.period_figures(pair.owner_a, pair.b, 4, now)


def test_period_figures_list_the_five_most_booked_services(pair: Pair) -> None:
    """Only confirmed appointments inside the period count, equal counts go by name and the sixth is left out."""
    booked = {
        # service name: (active, confirmed appointments inside the period)
        "Foxtrot": (True, 1),
        "Echo": (True, 1),
        "Delta": (True, 2),
        "Charlie": (False, 3),
        "Bravo": (True, 3),
        "Alpha": (True, 4),
    }
    inside = datetime(2026, 10, 1, 9, tzinfo=UTC)
    rows = [(name, "confirmed", inside) for name, (_, count) in booked.items() for _ in range(count)]
    rows += [("Echo", "cancelled", inside)] * 5
    rows += [("Echo", "confirmed", datetime(2026, 10, 27, 9, tzinfo=UTC))] * 5  # the week in progress
    with pair_database() as connection:
        business: Any = connection.execute("SELECT id FROM businesses WHERE slug = %s", (pair.a,)).fetchone()
        ids: dict[str, Any] = {}
        for name, (active, _) in booked.items():
            added: Any = connection.execute(
                "INSERT INTO services (business_id, slug, name, duration_minutes, price_minor, active) "
                "VALUES (%s, %s, %s, 30, 0, %s) RETURNING id",
                (business[0], f"top-{name.lower()}", name, active),
            ).fetchone()
            ids[name] = added[0]
        for number, (name, status, day) in enumerate(rows):
            starts_at = day + timedelta(hours=number)
            ends_at = starts_at + timedelta(minutes=30)
            cancelled = status == "cancelled"
            connection.execute(
                "INSERT INTO bookings (business_id, service_id, reference, status, starts_at, ends_at, "
                "blocked_until, price_minor, customer_name, customer_email, payment_status, cancelled_at, "
                "cancelled_by) VALUES (%s, %s, %s, %s, %s, %s, %s, 0, 'C', 'c@example.com', 'not_required', %s, %s)",
                (
                    business[0],
                    ids[name],
                    f"TOPS{number:06d}",
                    status,
                    starts_at,
                    ends_at,
                    ends_at,
                    starts_at if cancelled else None,
                    "owner" if cancelled else None,
                ),
            )
    now = datetime(2026, 10, 28, 12, tzinfo=UTC)
    found = pair.owners.period_figures(pair.owner_a, pair.a, 4, now)
    assert [(service.name, service.bookings) for service in found.top_services] == [
        ("Alpha", 4),
        ("Bravo", 3),
        ("Charlie", 3),
        ("Delta", 2),
        ("Echo", 1),
    ]
    assert pair.owners.period_figures(pair.owner_b, pair.b, 4, now).top_services == ()


def test_period_figures_count_busy_times_by_the_local_clock(pair: Pair) -> None:
    """Weekday and hour are the business's own, on both sides of a clock change, and cancellations are left out.

    "Now" is Wednesday 4 November 2026, so four weeks run from 5 October to 1 November. Britain's clocks go back on
    25 October, so the same UTC time is an hour apart on the local clock before and after.
    """
    rows = [
        ("2026-10-11 23:30", "confirmed"),  # Monday 00:30 local, still Sunday in UTC
        ("2026-10-12 08:30", "confirmed"),  # Monday 09:30
        ("2026-10-20 09:30", "confirmed"),  # Tuesday 10:30
        ("2026-10-27 09:30", "confirmed"),  # Tuesday 09:30, after the change
        ("2026-10-13 12:00", "cancelled"),
    ]
    with pair_database() as connection:
        ids: Any = connection.execute(
            "SELECT b.id, s.id FROM businesses b JOIN services s ON s.business_id = b.id WHERE b.slug = %s",
            (pair.a,),
        ).fetchone()
        connection.execute("DELETE FROM weekly_hours WHERE business_id = %s", (ids[0],))
        connection.execute(
            "INSERT INTO weekly_hours (business_id, weekday, start_time, end_time) "
            "VALUES (%s, 1, '09:00', '12:00'), (%s, 2, '09:30', '11:00')",
            (ids[0], ids[0]),
        )
        for number, (start, status) in enumerate(rows):
            starts_at = datetime.fromisoformat(start).replace(tzinfo=UTC)
            ends_at = starts_at + timedelta(minutes=30)
            cancelled = status == "cancelled"
            connection.execute(
                "INSERT INTO bookings (business_id, service_id, reference, status, starts_at, ends_at, "
                "blocked_until, price_minor, customer_name, customer_email, payment_status, cancelled_at, "
                "cancelled_by) VALUES (%s, %s, %s, %s, %s, %s, %s, 0, 'C', 'c@example.com', 'not_required', %s, %s)",
                (
                    *ids,
                    f"BUSY{number:06d}",
                    status,
                    starts_at,
                    ends_at,
                    ends_at,
                    starts_at if cancelled else None,
                    "owner" if cancelled else None,
                ),
            )
    found = pair.owners.period_figures(pair.owner_a, pair.a, 4, datetime(2026, 11, 4, 12, tzinfo=UTC))
    assert [(day.weekday, day.open, day.bookings) for day in found.by_weekday] == [
        (0, False, 0),
        (1, True, 2),
        (2, True, 2),
        (3, False, 0),
        (4, False, 0),
        (5, False, 0),
        (6, False, 0),
    ]
    assert [(hour.hour, hour.open, hour.bookings) for hour in found.by_hour] == [
        (0, False, 1),
        (9, True, 2),
        (10, True, 1),
        (11, True, 0),
    ]


def test_customers_are_one_per_email_address_of_this_business(pair: Pair) -> None:
    """Capitals make no second customer, unpaid holds make nobody one, and a cancelled date does not sort."""
    rows = [
        # (email, name, phone, status, UTC start, made on)
        ("Pat@Example.com", "Pat Old", "07000 000001", "confirmed", "2026-10-05 10:00", "2026-10-01"),
        ("pat@example.com", "Pat New", None, "confirmed", "2026-11-20 10:00", "2026-10-02"),
        ("pat@example.com", "Pat New", None, "cancelled", "2026-10-06 10:00", "2026-10-02"),
        ("kim@example.com", "Kim", None, "cancelled", "2026-12-15 10:00", "2026-10-03"),
        ("hold@example.com", "Hold", None, "pending_payment", "2026-12-01 10:00", "2026-10-04"),
    ]
    with pair_database() as connection:
        ids: Any = connection.execute(
            "SELECT b.id, s.id FROM businesses b JOIN services s ON s.business_id = b.id WHERE b.slug = %s",
            (pair.a,),
        ).fetchone()
        for number, (email, name, phone, status, start, made) in enumerate(rows):
            starts_at = datetime.fromisoformat(start).replace(tzinfo=UTC)
            ends_at = starts_at + timedelta(minutes=30)
            cancelled = status == "cancelled"
            held = status == "pending_payment"
            connection.execute(
                "INSERT INTO bookings (business_id, service_id, reference, status, starts_at, ends_at, "
                "blocked_until, price_minor, customer_name, customer_email, customer_phone, payment_status, "
                "hold_expires_at, cancelled_at, cancelled_by, created_at) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, 0, %s, %s, %s, %s, %s, %s, %s, %s)",
                (
                    *ids,
                    f"CUST{number:06d}",
                    status,
                    starts_at,
                    ends_at,
                    ends_at,
                    name,
                    email,
                    phone,
                    "awaiting" if held else "not_required",
                    datetime.now(UTC) + timedelta(hours=1) if held else None,
                    starts_at if cancelled else None,
                    "owner" if cancelled else None,
                    datetime.fromisoformat(made).replace(tzinfo=UTC),
                ),
            )
    found = pair.owners.customers(pair.owner_a, pair.a, datetime(2026, 10, 28, 12, tzinfo=UTC))
    assert not found.more
    assert [(c.name, c.email, c.phone, c.bookings) for c in found.customers] == [
        ("Pat New", "pat@example.com", "07000 000001", 2),
        ("Kim", "kim@example.com", None, 0),
    ]
    pat, kim = found.customers
    assert pat.last_appointment == datetime(2026, 10, 5, 10, tzinfo=UTC)
    assert pat.next_appointment == datetime(2026, 11, 20, 10, tzinfo=UTC)
    assert (kim.last_appointment, kim.next_appointment) == (None, None)
    assert [c.email for c in pair.owners.customers(pair.owner_b, pair.b).customers] == ["b@example.com"]
    with pytest.raises(NotFoundError):
        pair.owners.customers(pair.owner_a, pair.b)

    # One customer: found by the reference the list gives, in either letter case, with all their bookings.
    assert pat.reference in {"CUST000001", "CUST000002"}
    business, history = pair.owners.customer(pair.owner_a, pair.a, "cust000000", datetime(2026, 10, 28, 12, tzinfo=UTC))
    assert (business.slug, history.more, history.customer) == (pair.a, False, pat)
    assert [b.reference for b in history.bookings] == ["CUST000001", "CUST000002", "CUST000000"]
    for slug, owner, reference in [
        (pair.a, pair.owner_a, "CUST000004"),  # an unpaid hold makes nobody a customer
        (pair.a, pair.owner_a, pair.ref_b),  # another business's booking
        (pair.b, pair.owner_a, pair.ref_b),  # another business altogether
        (pair.b, pair.owner_b, "CUST000000"),
    ]:
        with pytest.raises(NotFoundError):
            pair.owners.customer(owner, slug, reference)
