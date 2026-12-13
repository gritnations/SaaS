"""Tests for the owner routes. A fake verifier and a fake owner service stand in for sign-in and the database.

What these tests establish: every owner route needs a valid token, request shapes are validated before
the service is called, outcomes map to the right HTTP answers, booking times are shown in the
business's time zone, and the browser may send the owner's edits from the allowed origin. Membership
checks against a real database are covered by ``test_owner_postgres.py``.
"""

from datetime import UTC, date, datetime, time
from typing import Any

import pytest
from fastapi.testclient import TestClient
from helpers import ORIGIN, TRUSTED_HOST, FakeDatabase

from api.auth import TokenError
from api.main import create_api
from booking.availability import Slot
from booking.caps import EmailUsage
from booking.owner import (
    ConflictError,
    Customer,
    CustomerHistory,
    CustomerList,
    DayCount,
    HourCount,
    HoursBlock,
    InvalidChangeError,
    Membership,
    NewBusiness,
    OwnerBooking,
    OwnerServiceRecord,
    PeriodFigures,
    PermissionDeniedError,
    ReminderChanges,
    ReminderPreview,
    ReminderSettings,
    SearchResult,
    ServiceChanges,
    Settings,
    SettingsChanges,
    SetupChanges,
    SetupState,
    TimeOff,
    TooManyRequestsError,
    TopService,
    WeekFigures,
)
from booking.service import (
    BookingRequest,
    Business,
    DayAvailability,
    IdempotencyKeyReuseError,
    InvalidSlotError,
    NotFoundError,
    PaymentUnavailableError,
    Service,
    SlotTakenError,
)
from main import create_app
from postgres import DatabaseUnavailableError

ACCOUNT = "11111111-1111-4111-8111-111111111111"
GOOD = {"Authorization": "Bearer good-token"}
ENTRY_ID = "0b6c3f0e-6a8e-4d3e-9a51-0f3c1f2d9a10"
BUSINESS = Business(
    id="internal-id",
    slug="example",
    name="Example Advisory",
    time_zone="Europe/London",
    currency="GBP",
    break_minutes=0,
    notice_minutes=240,
    window_days=30,
)
BOOKING = OwnerBooking(
    reference="ZA2JBN2C5B",
    status="confirmed",
    service_slug="intro",
    service_name="Introductory call",
    starts_at=datetime(2026, 10, 20, 8, 30, tzinfo=UTC),
    ends_at=datetime(2026, 10, 20, 9, 0, tzinfo=UTC),
    price_minor=0,
    customer_name="Sample Customer",
    customer_email="customer@example.com",
    customer_phone="+44 7700 900000",
    customer_note=None,
    created_at=datetime(2026, 10, 18, 16, 48, tzinfo=UTC),
)
SERVICE = OwnerServiceRecord(
    slug="intro", name="Introductory call", duration_minutes=30, price_minor=0, active=True, sort_order=1
)
SETTINGS = Settings(
    name="Example Advisory",
    time_zone="Europe/London",
    currency="GBP",
    break_minutes=0,
    notice_minutes=240,
    window_days=30,
)


REMINDERS = ReminderSettings(early_allowed=True, day_enabled=True, early_enabled=True, early_hours=72, note=None)

SETUP = SetupState(services_checked=True, hours_checked=False, link_shared=False, hidden=False)


class FakeVerifier:
    """Accepts exactly one token."""

    def verify(self, token: str) -> str:
        """Accept ``good-token`` only.

        Args:
            token: The bearer token.

        Returns:
            The test account.

        Raises:
            TokenError: For any other token.
        """
        if token != "good-token":
            raise TokenError("The token is not valid.")
        return ACCOUNT

    def email(self, token: str) -> str | None:
        """Give the test account's address for ``good-token`` only.

        Args:
            token: The bearer token.

        Returns:
            The address.

        Raises:
            TokenError: For any other token.
        """
        self.verify(token)
        return "owner@example.com"


class FakeOwners:
    """An owner service answering from fixed data, recording calls, or raising a chosen outcome.

    Attributes:
        fail_with: If set, every call raises it.
        calls: ``(method, args)`` for each call.
    """

    def __init__(self, fail_with: Exception | None = None) -> None:
        """Create the fake.

        Args:
            fail_with: An exception for every call to raise.
        """
        self.fail_with = fail_with
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    def _record(self, name: str, *args: Any) -> None:
        """Record a call, then raise the configured outcome, if any.

        Args:
            name: The method called.
            *args: Its arguments.

        Raises:
            Exception: Whatever was passed as ``fail_with``.
        """
        self.calls.append((name, args))
        if self.fail_with is not None:
            raise self.fail_with

    def create_business(self, account: str, new: NewBusiness) -> Membership:
        """Echo the new business as a membership.

        Args:
            account: The account.
            new: The sign-up details.

        Returns:
            The membership.
        """
        self._record("create_business", account, new)
        return Membership(slug="new-company", name=new.name, role="owner", display_name=new.owner_name)

    def memberships(self, account: str) -> list[Membership]:
        """Return one membership.

        Args:
            account: The account.

        Returns:
            The membership.
        """
        self._record("memberships", account)
        return [Membership(slug="example", name="Example Advisory", role="owner", time_zone="Asia/Riyadh")]

    def customers(self, account: str, slug: str) -> CustomerList:
        """Return one fixed customer.

        Args:
            account: The account.
            slug: Business slug.

        Returns:
            The list.
        """
        self._record("customers", account, slug)
        sam = Customer(
            reference="ZA2JBN2C5B",
            name="Sam Customer",
            email="sam@example.com",
            phone=None,
            bookings=3,
            last_appointment=datetime(2026, 10, 12, 9, tzinfo=UTC),
            next_appointment=None,
        )
        return CustomerList(customers=(sam,), more=False)

    def customer(self, account: str, slug: str, reference: str) -> tuple[Business, CustomerHistory]:
        """Return one fixed customer with one booking.

        Args:
            account: The account.
            slug: Business slug.
            reference: One of the customer's bookings.

        Returns:
            The business and the history.
        """
        self._record("customer", account, slug, reference)
        business, item = self.booking_by_reference(account, slug, reference)
        sam = self.customers(account, slug).customers[0]
        return business, CustomerHistory(customer=sam, bookings=(item,), more=False)

    def period_figures(self, account: str, slug: str, weeks: int) -> PeriodFigures:
        """Return fixed figures.

        Args:
            account: The account.
            slug: Business slug.
            weeks: The period's length.

        Returns:
            The figures.
        """
        self._record("period_figures", account, slug, weeks)
        return PeriodFigures(
            weeks=weeks,
            first_day=date(2026, 9, 21),
            last_day=date(2026, 10, 18),
            bookings=30,
            bookings_previous=24,
            cancelled=2,
            paid_online_minor=9600,
            due_at_venue_minor=4800,
            returning_customers=11,
            top_services=(TopService(name="Consultation", bookings=18), TopService(name="Review", bookings=12)),
            by_weekday=(DayCount(weekday=1, open=True, bookings=18),),
            by_hour=(HourCount(hour=9, open=False, bookings=7),),
        )

    def week_figures(self, account: str, slug: str) -> WeekFigures:
        """Return fixed figures.

        Args:
            account: The account.
            slug: Business slug.

        Returns:
            The figures.
        """
        self._record("week_figures", account, slug)
        return WeekFigures(
            week_start=date(2026, 10, 19),
            bookings=7,
            bookings_last_week=5,
            cancelled=1,
            paid_online_minor=2400,
            due_at_venue_minor=1200,
            returning_customers=3,
        )

    def email_usage(self, account: str, slug: str) -> EmailUsage:
        """Return a fixed count.

        Args:
            account: The account.
            slug: Business slug.

        Returns:
            The count.
        """
        self._record("email_usage", account, slug)
        return EmailUsage(sent=80, limit=100, state="near")

    def bookings(self, account: str, slug: str, start: date, days: int) -> tuple[Business, list[OwnerBooking]]:
        """Return one booking.

        Args:
            account: The account.
            slug: Business slug.
            start: First date.
            days: Day count.

        Returns:
            The business and booking.
        """
        self._record("bookings", account, slug, start, days)
        return BUSINESS, [BOOKING]

    def booking_by_reference(self, account: str, slug: str, reference: str) -> tuple[Business, OwnerBooking]:
        """Return the booking.

        Args:
            account: The account.
            slug: Business slug.
            reference: Reference.

        Returns:
            The business and booking.
        """
        self._record("booking_by_reference", account, slug, reference)
        return BUSINESS, BOOKING

    def search_bookings(self, account: str, slug: str, query: str) -> tuple[Business, SearchResult]:
        """Find the booking.

        Args:
            account: The account.
            slug: Business slug.
            query: Search text.

        Returns:
            The business and the result.
        """
        self._record("search_bookings", account, slug, query)
        return BUSINESS, SearchResult(understood=("Name starts with: Sam",), bookings=(BOOKING,), more=False)

    def setup_state(self, account: str, slug: str) -> SetupState:
        """Return the set-up steps.

        Args:
            account: The account.
            slug: Business slug.

        Returns:
            The state.
        """
        self._record("setup_state", account, slug)
        return SETUP

    def update_setup_state(self, account: str, slug: str, changes: SetupChanges) -> SetupState:
        """Return the set-up steps.

        Args:
            account: The account.
            slug: Business slug.
            changes: The changes.

        Returns:
            The state.
        """
        self._record("update_setup_state", account, slug, changes)
        return SETUP

    def reminder_settings(self, account: str, slug: str) -> ReminderSettings:
        """Return the reminder settings.

        Args:
            account: The account.
            slug: Business slug.

        Returns:
            The settings.
        """
        self._record("reminder_settings", account, slug)
        return REMINDERS

    def update_reminder_settings(self, account: str, slug: str, changes: ReminderChanges) -> ReminderSettings:
        """Return the reminder settings.

        Args:
            account: The account.
            slug: Business slug.
            changes: The changes.

        Returns:
            The settings.
        """
        self._record("update_reminder_settings", account, slug, changes)
        return REMINDERS

    def preview_reminder(
        self, account: str, slug: str, note: str | None, heading: str | None = None, intro: str | None = None
    ) -> ReminderPreview:
        """Return a sample reminder that shows the note.

        Args:
            account: The account.
            slug: Business slug.
            note: The note as typed.
            heading: The heading as typed.
            intro: The opening message as typed.

        Returns:
            The sample.
        """
        self._record("preview_reminder", account, slug, note, heading, intro)
        return ReminderPreview(subject="Reminder: Intro", html=f"<p>{note or 'no note'}</p>")

    def send_reminder_test(
        self,
        account: str,
        slug: str,
        to: str,
        note: str | None,
        heading: str | None = None,
        intro: str | None = None,
    ) -> str:
        """Pretend to send a test reminder.

        Args:
            account: The account.
            slug: Business slug.
            to: The address.
            note: The note as typed.
            heading: The heading as typed.
            intro: The opening message as typed.

        Returns:
            ``sent``.
        """
        self._record("send_reminder_test", account, slug, to, note, heading, intro)
        return "sent"

    def services(self, account: str, slug: str) -> list[OwnerServiceRecord]:
        """Return one service.

        Args:
            account: The account.
            slug: Business slug.

        Returns:
            The services.
        """
        self._record("services", account, slug)
        return [SERVICE]

    def create_service(self, account: str, slug: str, service: OwnerServiceRecord) -> OwnerServiceRecord:
        """Echo the new service.

        Args:
            account: The account.
            slug: Business slug.
            service: The service.

        Returns:
            The service.
        """
        self._record("create_service", account, slug, service)
        return service

    def update_service(self, account: str, slug: str, service_slug: str, changes: ServiceChanges) -> OwnerServiceRecord:
        """Return the fixed service.

        Args:
            account: The account.
            slug: Business slug.
            service_slug: Service slug.
            changes: The changes.

        Returns:
            The service.
        """
        self._record("update_service", account, slug, service_slug, changes)
        return SERVICE

    def hours(self, account: str, slug: str) -> list[HoursBlock]:
        """Return one block.

        Args:
            account: The account.
            slug: Business slug.

        Returns:
            The blocks.
        """
        self._record("hours", account, slug)
        return [HoursBlock(weekday=1, start=time(9, 0), end=time(17, 0))]

    def replace_hours(self, account: str, slug: str, blocks: list[HoursBlock]) -> list[HoursBlock]:
        """Echo the blocks.

        Args:
            account: The account.
            slug: Business slug.
            blocks: The blocks.

        Returns:
            The blocks.
        """
        self._record("replace_hours", account, slug, blocks)
        return blocks

    def time_off(self, account: str, slug: str) -> list[TimeOff]:
        """Return one day-off entry.

        Args:
            account: The account.
            slug: Business slug.

        Returns:
            The entries.
        """
        self._record("time_off", account, slug)
        return [TimeOff(id=ENTRY_ID, first_day=date(2026, 11, 16), last_day=date(2026, 11, 20), note="Leave")]

    def add_time_off(
        self, account: str, slug: str, first_day: date, last_day: date, note: str | None
    ) -> tuple[list[TimeOff], int]:
        """Echo the new entry and report two bookings in it.

        Args:
            account: The account.
            slug: Business slug.
            first_day: First closed day.
            last_day: Last closed day.
            note: The private note.

        Returns:
            The entries and the number of bookings inside the new days off.
        """
        self._record("add_time_off", account, slug, first_day, last_day, note)
        return [TimeOff(id=ENTRY_ID, first_day=first_day, last_day=last_day, note=note)], 2

    def remove_time_off(self, account: str, slug: str, entry: str) -> list[TimeOff]:
        """Remove an entry and return what is left.

        Args:
            account: The account.
            slug: Business slug.
            entry: The entry identifier.

        Returns:
            The remaining entries.
        """
        self._record("remove_time_off", account, slug, entry)
        return []

    def settings(self, account: str, slug: str) -> Settings:
        """Return the settings.

        Args:
            account: The account.
            slug: Business slug.

        Returns:
            The settings.
        """
        self._record("settings", account, slug)
        return SETTINGS

    def cancel_booking(self, account: str, slug: str, reference: str) -> tuple[Business, OwnerBooking]:
        """Return the booking as cancelled.

        Args:
            account: The account.
            slug: Business slug.
            reference: Reference.

        Returns:
            The business and the cancelled booking.
        """
        self._record("cancel_booking", account, slug, reference)
        return BUSINESS, BOOKING.model_copy(update={"status": "cancelled"})

    def update_settings(self, account: str, slug: str, changes: SettingsChanges) -> Settings:
        """Return the settings.

        Args:
            account: The account.
            slug: Business slug.
            changes: The changes.

        Returns:
            The settings.
        """
        self._record("update_settings", account, slug, changes)
        return SETTINGS

    def open_times(
        self, account: str, slug: str, service_slug: str, start: date, days: int
    ) -> tuple[Business, Service, list[DayAvailability]]:
        """Return one day with one open and one taken session.

        Args:
            account: The account.
            slug: Business slug.
            service_slug: The service.
            start: First local date.
            days: Number of days.

        Returns:
            The business, with both ways of paying open to this person, the service and the day.
        """
        self._record("open_times", account, slug, service_slug, start, days)
        first = datetime(2026, 10, 20, 8, 0, tzinfo=UTC)
        later = datetime(2026, 10, 20, 9, 0, tzinfo=UTC)
        slots = [
            Slot(time="09:00", label="9:00 to 9:30 am", starts_at=first, ends_at=first, available=True),
            Slot(time="10:00", label="10:00 to 10:30 am", starts_at=later, ends_at=later, available=False),
        ]
        return (
            BUSINESS.model_copy(update={"payment_options": ("venue", "online")}),
            Service(id="service-id", slug=service_slug, name="Introductory call", duration_minutes=30, price_minor=0),
            [DayAvailability(date=start, slots=slots)],
        )

    def add_booking(self, account: str, slug: str, request: BookingRequest) -> tuple[Business, OwnerBooking]:
        """Return the sample booking as the new one.

        Args:
            account: The account.
            slug: Business slug.
            request: The booking.

        Returns:
            The business and the booking.
        """
        self._record("add_booking", account, slug, request)
        return BUSINESS, BOOKING

    def move_booking(
        self, account: str, slug: str, reference: str, day: date, start: str
    ) -> tuple[Business, OwnerBooking]:
        """Return the sample booking.

        Args:
            account: The account.
            slug: Business slug.
            reference: Reference.
            day: The new date.
            start: The new start.

        Returns:
            The business and the booking.
        """
        self._record("move_booking", account, slug, reference, day, start)
        return BUSINESS, BOOKING


def client_for(owners: FakeOwners | None, verifier: FakeVerifier | None = None) -> TestClient:
    """Build a test client around the full application.

    Args:
        owners: The fake owner service, or ``None``.
        verifier: The fake verifier, or ``None`` for sign-in not configured.

    Returns:
        A client that reports server errors as responses.
    """
    environ = {"APP_ENV": "test", "ALLOWED_HOSTS": TRUSTED_HOST, "CORS_ALLOWED_ORIGINS": ORIGIN}
    api = create_api(environ, database=FakeDatabase(), owners=owners, verifier=verifier)
    return TestClient(create_app(environ, api=api), raise_server_exceptions=False)


def signed_in(owners: FakeOwners | None = None) -> TestClient:
    """Build a client with sign-in configured.

    Args:
        owners: The fake owner service. ``None`` means a fresh one.

    Returns:
        The client.
    """
    return client_for(owners if owners is not None else FakeOwners(), FakeVerifier())


ROUTES: list[tuple[str, str, dict[str, Any] | None]] = [
    ("get", "/owner/me", None),
    ("get", "/owner/businesses/example/bookings?start=2026-10-19", None),
    ("get", "/owner/businesses/example/week-figures", None),
    ("get", "/owner/businesses/example/email-usage", None),
    ("get", "/owner/businesses/example/period-figures", None),
    ("get", "/owner/businesses/example/customers", None),
    ("get", "/owner/businesses/example/customers/ZA2JBN2C5B", None),
    ("get", "/owner/businesses/example/bookings/ZA2JBN2C5B", None),
    ("post", "/owner/businesses/example/bookings/search", {"query": "Sam"}),
    ("get", "/owner/businesses/example/services", None),
    ("post", "/owner/businesses/example/services", {"slug": "x1", "name": "X", "duration_minutes": 30}),
    ("patch", "/owner/businesses/example/services/intro", {"name": "Y"}),
    ("get", "/owner/businesses/example/hours", None),
    ("put", "/owner/businesses/example/hours", {"blocks": []}),
    ("get", "/owner/businesses/example/time-off", None),
    ("post", "/owner/businesses/example/time-off", {"first_day": "2026-11-16"}),
    ("post", f"/owner/businesses/example/time-off/{ENTRY_ID}/remove", None),
    ("get", "/owner/businesses/example/settings", None),
    ("get", "/owner/businesses/example/setup", None),
    ("patch", "/owner/businesses/example/setup", {"hidden": True}),
    ("get", "/owner/businesses/example/reminders", None),
    ("patch", "/owner/businesses/example/reminders", {"day_enabled": False}),
    ("post", "/owner/businesses/example/reminders/preview", {"note": "Hello"}),
    ("post", "/owner/businesses/example/reminders/test", {"note": "Hello"}),
    ("patch", "/owner/businesses/example/settings", {"window_days": 14}),
    ("get", "/owner/businesses/example/open-times?service=intro&start=2026-10-20", None),
    ("post", "/owner/businesses/example/bookings", None),
    ("post", "/owner/businesses/example/bookings/ZA2JBN2C5B/move", {"date": "2026-10-21", "time": "10:00"}),
]


@pytest.mark.parametrize(("method", "path", "body"), ROUTES)
@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer bad"}, {"Authorization": "Basic abc"}])
def test_every_owner_route_needs_a_valid_token(
    method: str, path: str, body: dict[str, Any] | None, headers: dict[str, str]
) -> None:
    """Without a valid bearer token each route answers 401 and the service is never called."""
    owners = FakeOwners()
    kwargs: dict[str, Any] = {"headers": headers}
    if body is not None:
        kwargs["json"] = body
    response = getattr(signed_in(owners), method)(path, **kwargs)
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"
    assert owners.calls == []


def test_owner_routes_answer_503_when_sign_in_is_not_configured() -> None:
    """With no verifier, the dashboard is unavailable rather than open."""
    response = client_for(FakeOwners(), None).get("/owner/me", headers=GOOD)
    assert response.status_code == 503


def test_me_lists_the_accounts_businesses() -> None:
    """The verified account's memberships come back with each business's time zone; the service saw that account."""
    owners = FakeOwners()
    response = signed_in(owners).get("/owner/me", headers=GOOD)
    assert response.status_code == 200
    assert response.json() == {
        "businesses": [
            {
                "slug": "example",
                "name": "Example Advisory",
                "role": "owner",
                "display_name": None,
                "plan": "free",
                "plan_status": "active",
                "trial_ends_at": None,
                "trial_plan": None,
                "online_payments": False,
                "plan_ends_at": None,
                "time_zone": "Asia/Riyadh",
                "permissions": None,
                "team_access": True,
            }
        ]
    }
    assert owners.calls == [("memberships", (ACCOUNT,))]


def test_week_figures_are_returned_as_numbers_only() -> None:
    """The answer holds the week and its totals, with no customer details."""
    owners = FakeOwners()
    response = signed_in(owners).get("/owner/businesses/example/week-figures", headers=GOOD)
    assert response.status_code == 200
    assert response.json() == {
        "week_start": "2026-10-19",
        "bookings": 7,
        "bookings_last_week": 5,
        "cancelled": 1,
        "paid_online_minor": 2400,
        "due_at_venue_minor": 1200,
        "returning_customers": 3,
    }
    assert owners.calls == [("week_figures", (ACCOUNT, "example"))]


def test_email_usage_is_returned_as_a_count_and_a_state() -> None:
    """The answer holds this month's count, the limit and where it stands."""
    owners = FakeOwners()
    response = signed_in(owners).get("/owner/businesses/example/email-usage", headers=GOOD)
    assert response.status_code == 200
    assert response.json() == {"sent": 80, "limit": 100, "state": "near", "held": 0}
    assert owners.calls == [("email_usage", (ACCOUNT, "example"))]


@pytest.mark.parametrize(("query", "weeks"), [("", 4), ("?weeks=4", 4), ("?weeks=13", 13), ("?weeks=52", 52)])
def test_period_figures_are_returned_as_numbers_only(query: str, weeks: int) -> None:
    """The answer holds the period and its totals; four weeks is the default."""
    owners = FakeOwners()
    response = signed_in(owners).get(f"/owner/businesses/example/period-figures{query}", headers=GOOD)
    assert response.status_code == 200
    assert response.json() == {
        "weeks": weeks,
        "first_day": "2026-09-21",
        "last_day": "2026-10-18",
        "bookings": 30,
        "bookings_previous": 24,
        "cancelled": 2,
        "paid_online_minor": 9600,
        "due_at_venue_minor": 4800,
        "returning_customers": 11,
        "top_services": [{"name": "Consultation", "bookings": 18}, {"name": "Review", "bookings": 12}],
        "by_weekday": [{"weekday": 1, "open": True, "bookings": 18}],
        "by_hour": [{"hour": 9, "open": False, "bookings": 7}],
    }
    assert owners.calls == [("period_figures", (ACCOUNT, "example", weeks))]


@pytest.mark.parametrize("weeks", ["0", "1", "12", "53", "-4", "four", ""])
def test_period_figures_refuse_other_lengths(weeks: str) -> None:
    """Only the offered lengths reach the service."""
    owners = FakeOwners()
    response = signed_in(owners).get(f"/owner/businesses/example/period-figures?weeks={weeks}", headers=GOOD)
    assert response.status_code == 422
    assert owners.calls == []


def test_bookings_show_customer_details_in_local_time() -> None:
    """08:30 UTC on 20 October is 09:30 in London, and the customer's details are included."""
    response = signed_in().get("/owner/businesses/example/bookings?start=2026-10-19&days=7", headers=GOOD)
    assert response.status_code == 200
    item = response.json()["bookings"][0]
    assert item["reference"] == "ZA2JBN2C5B"
    assert (item["date"], item["time"], item["label"]) == ("2026-10-20", "09:30", "9:30 to 10:00 am")
    assert item["customer_email"] == "customer@example.com"
    assert item["starts_at"] == "2026-10-20T09:30:00+01:00"


def test_reference_lookup_accepts_any_letter_case() -> None:
    """The path allows lower case; the service normalises it."""
    owners = FakeOwners()
    assert signed_in(owners).get("/owner/businesses/example/bookings/za2jbn2c5b", headers=GOOD).status_code == 200
    assert owners.calls[0][1][2] == "za2jbn2c5b"


@pytest.mark.parametrize("reference", ["SHORT", "ZA2JBN2C5B1", "ZA2JBN-C5B"])
def test_malformed_references_are_rejected(reference: str) -> None:
    """Only 10 letters or digits reach the service."""
    response = signed_in().get(f"/owner/businesses/example/bookings/{reference}", headers=GOOD)
    assert response.status_code in (404, 422)


SEARCH = "/owner/businesses/example/bookings/search"


def test_a_search_passes_the_typed_text_and_answers_in_local_time() -> None:
    """The text is trimmed and passed on; results look like listed bookings, with what was understood."""
    owners = FakeOwners()
    response = signed_in(owners).post(SEARCH, headers=GOOD, json={"query": "  Sam*  "})
    assert response.status_code == 200
    body = response.json()
    assert body["understood"] == ["Name starts with: Sam"]
    assert (body["bookings"][0]["time"], body["more"], body["time_zone"]) == ("09:30", False, "Europe/London")
    assert owners.calls == [("search_bookings", (ACCOUNT, "example", "Sam*"))]
    assert response.headers["cache-control"] == "no-store"


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"query": ""},
        {"query": "   "},
        {"query": "x" * 201},
        {"query": "a\u0000b"},
        {"query": "a\nb"},
        {"query": 7},
        {"query": "Sam", "business": "other"},
    ],
)
def test_unusable_searches_are_rejected(body: dict[str, Any]) -> None:
    """Empty, overlong, control characters and extra fields never reach the service."""
    owners = FakeOwners()
    assert signed_in(owners).post(SEARCH, headers=GOOD, json=body).status_code == 422
    assert owners.calls == []


def test_searching_needs_a_valid_token() -> None:
    """Without sign-in nothing is searched."""
    owners = FakeOwners()
    assert signed_in(owners).post(SEARCH, json={"query": "Sam"}).status_code == 401
    assert owners.calls == []


def test_searching_a_business_that_is_not_yours_finds_nothing() -> None:
    """The answer is the same as for a business that does not exist."""
    owners = FakeOwners(fail_with=NotFoundError("Business not found."))
    assert signed_in(owners).post(SEARCH, headers=GOOD, json={"query": "Sam"}).status_code == 404


@pytest.mark.parametrize(
    ("outcome", "status"),
    [
        (NotFoundError("Business not found."), 404),
        (ConflictError("A service with that identifier already exists."), 409),
        (InvalidChangeError("Each working block must end after it starts, on a weekday 0 to 6."), 422),
        (DatabaseUnavailableError("The database is unavailable."), 503),
    ],
)
def test_owner_outcomes_map_to_http_answers(outcome: Exception, status: int) -> None:
    """Each owner outcome has its own status."""
    response = signed_in(FakeOwners(fail_with=outcome)).get("/owner/businesses/example/services", headers=GOOD)
    assert response.status_code == status


def test_creating_a_service_passes_validated_fields() -> None:
    """A new service reaches the service layer with defaults filled in."""
    owners = FakeOwners()
    response = signed_in(owners).post(
        "/owner/businesses/example/services",
        headers=GOOD,
        json={"slug": "deep-dive", "name": " Deep dive ", "duration_minutes": 120, "price_minor": 0},
    )
    assert response.status_code == 201
    created = owners.calls[0][1][2]
    assert (created.slug, created.name, created.duration_minutes, created.active) == (
        "deep-dive",
        "Deep dive",
        120,
        True,
    )


@pytest.mark.parametrize(
    "body",
    [
        {"slug": "Bad Slug", "name": "X", "duration_minutes": 30},
        {"slug": "ok", "name": "", "duration_minutes": 30},
        {"slug": "ok", "name": "X", "duration_minutes": 4},
        {"slug": "ok", "name": "X", "duration_minutes": 30, "price_minor": -1},
        {"slug": "ok", "name": "X", "duration_minutes": 30, "business_id": "other"},
    ],
)
def test_invalid_new_services_are_rejected(body: dict[str, Any]) -> None:
    """Bad slugs, names, durations, prices or extra fields never reach the service."""
    owners = FakeOwners()
    response = signed_in(owners).post("/owner/businesses/example/services", headers=GOOD, json=body)
    assert response.status_code == 422
    assert owners.calls == []


def test_updating_a_service_sends_only_the_fields_given() -> None:
    """A partial update changes only what was sent."""
    owners = FakeOwners()
    response = signed_in(owners).patch("/owner/businesses/example/services/intro", headers=GOOD, json={"active": False})
    assert response.status_code == 200
    assert owners.calls[0][1][3] == ServiceChanges(active=False)


def test_the_online_switch_is_accepted_and_returned() -> None:
    """A new service can start online, the switch can be changed, and the answers carry it."""
    owners = FakeOwners()
    client = signed_in(owners)
    body = {"slug": "call", "name": "Call", "duration_minutes": 30, "online": True}
    created = client.post("/owner/businesses/example/services", headers=GOOD, json=body)
    assert created.status_code == 201 and created.json()["online"] is True
    updated = client.patch("/owner/businesses/example/services/intro", headers=GOOD, json={"online": True})
    assert updated.status_code == 200 and updated.json()["online"] is False  # the fake returns its fixed service
    assert owners.calls[1][1][3] == ServiceChanges(online=True)


@pytest.mark.parametrize(
    "block",
    [
        {"weekday": 7, "start": "09:00", "end": "17:00"},
        {"weekday": 1, "start": "9:00", "end": "17:00"},
        {"weekday": 1, "start": "09:00", "end": "24:00"},
        {"weekday": 1, "start": "09:00", "end": "17:00", "extra": 1},
    ],
)
def test_invalid_hours_are_rejected(block: dict[str, Any]) -> None:
    """Weekdays outside 0-6, malformed times and extra fields are refused."""
    owners = FakeOwners()
    response = signed_in(owners).put("/owner/businesses/example/hours", headers=GOOD, json={"blocks": [block]})
    assert response.status_code == 422
    assert owners.calls == []


def test_too_many_hour_blocks_are_rejected() -> None:
    """More than 50 blocks is refused."""
    blocks = [{"weekday": 1, "start": "09:00", "end": "10:00"}] * 51
    assert signed_in().put("/owner/businesses/example/hours", headers=GOOD, json={"blocks": blocks}).status_code == 422


def test_hours_round_trip() -> None:
    """Blocks sent are parsed to times and returned in the same text form."""
    blocks = [{"weekday": 2, "start": "13:00", "end": "17:30"}, {"weekday": 2, "start": "09:00", "end": "12:00"}]
    response = signed_in().put("/owner/businesses/example/hours", headers=GOOD, json={"blocks": blocks})
    assert response.status_code == 200
    assert response.json()["blocks"] == blocks


@pytest.mark.parametrize(
    "body", [{"break_minutes": 241}, {"notice_minutes": -1}, {"window_days": 0}, {"currency": "USD"}]
)
def test_invalid_settings_are_rejected(body: dict[str, Any]) -> None:
    """Out-of-range settings and read-only fields are refused."""
    owners = FakeOwners()
    response = signed_in(owners).patch("/owner/businesses/example/settings", headers=GOOD, json=body)
    assert response.status_code == 422
    assert owners.calls == []


def test_the_allowed_origin_may_send_owner_edits() -> None:
    """A browser preflight for PATCH with an Authorization header is allowed from the configured origin only."""
    client = signed_in()
    headers = {"Access-Control-Request-Method": "PATCH", "Access-Control-Request-Headers": "authorization,content-type"}
    allowed = client.options("/owner/businesses/example/settings", headers={"Origin": ORIGIN, **headers})
    other = client.options("/owner/businesses/example/settings", headers={"Origin": "https://other.example", **headers})
    assert allowed.status_code == 200
    assert allowed.headers["access-control-allow-origin"] == ORIGIN
    assert other.status_code == 400


def test_owner_answers_are_never_cached() -> None:
    """Responses carrying customer details are marked no-store."""
    response = signed_in().get("/owner/businesses/example/bookings?start=2026-10-19", headers=GOOD)
    assert response.headers["cache-control"] == "no-store"


def test_a_paid_booking_that_cannot_be_refunded_automatically_is_not_cancelled_and_says_why() -> None:
    """The owner is told to refund with the payment provider first (409)."""
    from booking.refunds import RefundUnavailableError

    class Refusing(FakeOwners):
        """Owners whose cancel cannot refund."""

        def cancel_booking(self, account: str, slug: str, reference: str) -> tuple[Business, OwnerBooking]:
            """Refuse the cancel.

            Args:
                account: The account.
                slug: Business slug.
                reference: Reference.

            Raises:
                RefundUnavailableError: Always.
            """
            raise RefundUnavailableError("This booking was paid online and cannot be refunded automatically.")

    response = client_for(Refusing(), FakeVerifier()).post(
        "/owner/businesses/example/bookings/ZA2JBN2C5B/cancel", headers=GOOD
    )
    assert response.status_code == 409
    assert "Refund it with your payment provider first." in response.json()["detail"]


def test_a_refund_that_failed_leaves_the_booking_alone_and_asks_to_try_again() -> None:
    """The owner is told nothing changed (503), with no provider detail."""
    from payments.base import ProviderUnavailableError

    class Failing(FakeOwners):
        """Owners whose refund fails."""

        def cancel_booking(self, account: str, slug: str, reference: str) -> tuple[Business, OwnerBooking]:
            """Fail the cancel.

            Args:
                account: The account.
                slug: Business slug.
                reference: Reference.

            Raises:
                ProviderUnavailableError: Always.
            """
            raise ProviderUnavailableError("Stripe could not refund the booking.")

    response = client_for(Failing(), FakeVerifier()).post(
        "/owner/businesses/example/bookings/ZA2JBN2C5B/cancel", headers=GOOD
    )
    assert response.status_code == 503
    assert "nothing has changed" in response.json()["detail"]


REMINDER_PATH = "/owner/businesses/example/reminders"


def test_reminder_settings_are_read() -> None:
    """The settings come back with whether the plan includes the earlier reminder."""
    response = signed_in().get(REMINDER_PATH, headers=GOOD)
    assert response.status_code == 200
    assert response.json() == {
        "early_allowed": True,
        "day_enabled": True,
        "early_enabled": True,
        "early_hours": 72,
        "note": None,
        "heading": None,
        "intro": None,
    }


@pytest.mark.parametrize(
    ("body", "sent"),
    [
        ({"day_enabled": False}, {"day_enabled": False}),
        ({"early_enabled": True, "early_hours": 168}, {"early_enabled": True, "early_hours": 168}),
        ({"note": "  Please arrive 5 minutes early.  "}, {"note": "Please arrive 5 minutes early."}),
        ({"note": ""}, {"note": None}),
        ({"note": None}, {"note": None}),
        (
            {"heading": "  Your visit  ", "intro": " see you tomorrow "},
            {"heading": "Your visit", "intro": "see you tomorrow"},
        ),
        ({"heading": "", "intro": None}, {"heading": None, "intro": None}),
    ],
)
def test_only_the_reminder_fields_sent_are_changed(body: dict[str, Any], sent: dict[str, Any]) -> None:
    """The service receives exactly what was sent; an empty note clears it."""
    owners = FakeOwners()
    assert signed_in(owners).patch(REMINDER_PATH, headers=GOOD, json=body).status_code == 200
    changes = owners.calls[0][1][2]
    assert {name: getattr(changes, name) for name in changes.model_fields_set} == sent


@pytest.mark.parametrize(
    "body",
    [
        {"day_enabled": None},
        {"early_hours": None},
        {"early_hours": 24},
        {"early_hours": "72"},
        {"day_enabled": "yes"},
        {"day_enabled": 1},
        {"note": "x" * 201},
        {"note": "Book again at https://example.com"},
        {"note": "line one\nline two"},
        {"heading": "x" * 61},
        {"heading": "Visit www.example.com"},
        {"intro": "x" * 201},
        {"intro": "line one\nline two"},
        {"early_allowed": True},
    ],
)
def test_unusable_reminder_changes_are_rejected(body: dict[str, Any]) -> None:
    """Wrong types, other timings, links and extra fields never reach the service."""
    owners = FakeOwners()
    assert signed_in(owners).patch(REMINDER_PATH, headers=GOOD, json=body).status_code == 422
    assert owners.calls == []


def test_the_reminder_preview_uses_the_note_as_typed() -> None:
    """The note in the request, cleaned, reaches the service; the answer carries the subject and body."""
    owners = FakeOwners()
    response = signed_in(owners).post(f"{REMINDER_PATH}/preview", headers=GOOD, json={"note": "  Bring a towel.  "})
    assert response.status_code == 200
    assert response.json() == {"subject": "Reminder: Intro", "html": "<p>Bring a towel.</p>"}
    assert owners.calls[0][1][2] == "Bring a towel."


def test_an_empty_note_previews_without_one() -> None:
    """An empty note is passed on as no note."""
    owners = FakeOwners()
    assert signed_in(owners).post(f"{REMINDER_PATH}/preview", headers=GOOD, json={}).status_code == 200
    assert owners.calls[0][1][2] is None


def test_the_test_reminder_goes_to_the_signed_in_address_only() -> None:
    """The recipient is the address on the verified token; the body cannot name one."""
    owners = FakeOwners()
    response = signed_in(owners).post(f"{REMINDER_PATH}/test", headers=GOOD, json={"note": "Hi"})
    assert response.status_code == 200
    assert response.json() == {"status": "sent", "to": "owner@example.com"}
    assert owners.calls[0][1][2] == "owner@example.com"
    refused = signed_in(owners).post(f"{REMINDER_PATH}/test", headers=GOOD, json={"to": "other@example.com"})
    assert refused.status_code == 422
    assert len(owners.calls) == 1


@pytest.mark.parametrize("path", ["preview", "test"])
def test_the_sample_takes_the_typed_heading_and_message(path: str) -> None:
    """Preview and test pass the cleaned wording on, and refuse what the settings would refuse."""
    owners = FakeOwners()
    body = {"heading": "  Your visit  ", "intro": "see you tomorrow"}
    assert signed_in(owners).post(f"{REMINDER_PATH}/{path}", headers=GOOD, json=body).status_code == 200
    assert owners.calls[0][1][-2:] == ("Your visit", "see you tomorrow")
    refused = signed_in(owners).post(f"{REMINDER_PATH}/{path}", headers=GOOD, json={"heading": "x" * 61})
    assert refused.status_code == 422 and len(owners.calls) == 1


@pytest.mark.parametrize("path", ["preview", "test"])
@pytest.mark.parametrize("note", ["x" * 201, "Book at https://example.com", "line one\nline two"])
def test_an_unusable_sample_note_never_reaches_the_service(path: str, note: str) -> None:
    """Notes the settings would refuse are refused here too."""
    owners = FakeOwners()
    assert signed_in(owners).post(f"{REMINDER_PATH}/{path}", headers=GOOD, json={"note": note}).status_code == 422
    assert owners.calls == []


def test_too_many_test_reminders_answer_429() -> None:
    """The service's limit becomes a 429 with its words."""
    owners = FakeOwners(TooManyRequestsError("Please try again in a little while."))
    response = signed_in(owners).post(f"{REMINDER_PATH}/test", headers=GOOD, json={})
    assert response.status_code == 429
    assert response.json()["detail"] == "Please try again in a little while."


SIGN_UP = {"name": "New Company", "business_type": "salon", "owner_name": "Sample Owner"}


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ({}, "starter"),
        ({"trial_plan": "starter"}, "starter"),
        ({"trial_plan": "pro"}, "pro"),
        ({"trial_plan": None}, None),
    ],
)
def test_sign_up_passes_the_chosen_trial(body: dict[str, Any], expected: str | None) -> None:
    """Starter or Pro is passed on, ``null`` starts without a trial, and older pages that send nothing get Starter."""
    owners = FakeOwners()
    response = signed_in(owners).post("/owner/businesses", headers=GOOD, json={**SIGN_UP, **body})
    assert response.status_code == 201
    assert owners.calls[0][1][1].trial_plan == expected
    assert owners.calls[0][1][1].plan == "free"


@pytest.mark.parametrize("body", [{"trial_plan": "free"}, {"trial_plan": "gold"}, {"trial_plan": ""}, {"plan": "pro"}])
def test_sign_up_refuses_other_trials_and_starting_on_a_paid_plan(body: dict[str, Any]) -> None:
    """Only the two paid plans can be tried, and sign-up never starts a paid plan."""
    owners = FakeOwners()
    assert signed_in(owners).post("/owner/businesses", headers=GOOD, json={**SIGN_UP, **body}).status_code == 422
    assert owners.calls == []


def test_sign_up_records_the_address_from_the_token_not_the_body() -> None:
    """The service receives the verified address; a body cannot supply one."""
    owners = FakeOwners()
    assert signed_in(owners).post("/owner/businesses", headers=GOOD, json=SIGN_UP).status_code == 201
    assert owners.calls[0][1][1].account_email == "owner@example.com"
    refused = {**SIGN_UP, "account_email": "other@example.com"}
    assert signed_in(owners).post("/owner/businesses", headers=GOOD, json=refused).status_code == 422
    assert len(owners.calls) == 1


SETUP_PATH = "/owner/businesses/example/setup"


def test_set_up_steps_are_read() -> None:
    """The confirmed steps and the box's hidden switch come back."""
    response = signed_in().get(SETUP_PATH, headers=GOOD)
    assert response.status_code == 200
    assert response.json() == {
        "services_checked": True,
        "hours_checked": False,
        "link_shared": False,
        "hidden": False,
    }


@pytest.mark.parametrize(
    "body",
    [
        {"services_checked": True},
        {"hours_checked": True, "link_shared": True},
        {"hidden": True},
        {"hidden": False},
    ],
)
def test_only_the_set_up_fields_sent_are_changed(body: dict[str, Any]) -> None:
    """The service receives exactly what was sent."""
    owners = FakeOwners()
    assert signed_in(owners).patch(SETUP_PATH, headers=GOOD, json=body).status_code == 200
    changes = owners.calls[0][1][2]
    assert {name: getattr(changes, name) for name in changes.model_fields_set} == body


@pytest.mark.parametrize(
    "body",
    [
        {"services_checked": False},
        {"hours_checked": None},
        {"link_shared": "true"},
        {"link_shared": 1},
        {"hidden": None},
        {"hidden": "yes"},
        {"services_checked_at": "2026-12-01T00:00:00Z"},
        {"plan": "pro"},
    ],
)
def test_unusable_set_up_changes_are_rejected(body: dict[str, Any]) -> None:
    """Taking a step back, wrong types and extra fields never reach the service."""
    owners = FakeOwners()
    assert signed_in(owners).patch(SETUP_PATH, headers=GOOD, json=body).status_code == 422
    assert owners.calls == []


ADDED = {
    "service": "intro",
    "date": "2026-10-20",
    "time": "09:00",
    "name": "Phone Customer",
    "email": "phone@example.com",
    "phone": "+44 7700 900001",
    "pay": "venue",
}


def test_adding_a_booking_passes_the_validated_request_and_the_key() -> None:
    """A booking the business adds reaches the service with its fields and the idempotency key."""
    owners = FakeOwners()
    response = signed_in(owners).post(
        "/owner/businesses/example/bookings", headers={**GOOD, "Idempotency-Key": "add-12345678"}, json=ADDED
    )
    assert response.status_code == 201
    assert response.json()["reference"] == "ZA2JBN2C5B"
    name, (account, slug, request) = owners.calls[0]
    assert (name, account, slug) == ("add_booking", ACCOUNT, "example")
    assert request.email == "phone@example.com"
    assert (request.service, request.date, request.time, request.pay) == ("intro", date(2026, 10, 20), "09:00", "venue")
    assert request.idempotency_key == "add-12345678"


@pytest.mark.parametrize(
    "change",
    [
        {"email": None},
        {"email": "not-an-email"},
        {"name": ""},
        {"time": "9am"},
        {"pay": "card"},
        {"extra": "field"},
    ],
)
def test_unusable_added_bookings_are_rejected(change: dict[str, Any]) -> None:
    """The email is required and the same checks as a customer's booking apply, before the service is called."""
    owners = FakeOwners()
    body = {key: value for key, value in {**ADDED, **change}.items() if value is not None}
    response = signed_in(owners).post("/owner/businesses/example/bookings", headers=GOOD, json=body)
    assert response.status_code == 422
    assert owners.calls == []


def test_a_malformed_idempotency_key_is_rejected() -> None:
    """The key has the same shape as on the customer's booking route."""
    owners = FakeOwners()
    response = signed_in(owners).post(
        "/owner/businesses/example/bookings", headers={**GOOD, "Idempotency-Key": "short"}, json=ADDED
    )
    assert response.status_code == 422
    assert owners.calls == []


def test_a_payment_link_is_asked_for_as_online_payment() -> None:
    """Choosing a payment link reaches the service as ``pay`` ``online``; the person's permission is checked there."""
    owners = FakeOwners()
    response = signed_in(owners).post(
        "/owner/businesses/example/bookings", headers=GOOD, json={**ADDED, "pay": "online"}
    )
    assert response.status_code == 201
    assert owners.calls[0][1][2].pay == "online"


def test_a_booking_waiting_for_its_payment_link_shows_the_hold_and_who_sent_it() -> None:
    """The hold's end is given in the business's time zone, with the name of the person who sent the link."""
    held = BOOKING.model_copy(
        update={
            "status": "pending_payment",
            "payment_status": "awaiting",
            "hold_expires_at": datetime(2026, 10, 19, 12, 5, tzinfo=UTC),
            "payment_link_by": "Sample Staff",
        }
    )

    class Holding(FakeOwners):
        """Answers with a booking that waits for its payment link."""

        def add_booking(self, account: str, slug: str, request: BookingRequest) -> tuple[Business, OwnerBooking]:
            """Return the held booking.

            Args:
                account: The account.
                slug: Business slug.
                request: The booking.

            Returns:
                The business and the held booking.
            """
            return BUSINESS, held

    response = signed_in(Holding()).post(
        "/owner/businesses/example/bookings", headers=GOOD, json={**ADDED, "pay": "online"}
    )
    body = response.json()
    assert (body["status"], body["payment_status"]) == ("pending_payment", "awaiting")
    assert body["hold_expires_at"] == "2026-10-19T13:05:00+01:00"
    assert body["payment_link_by"] == "Sample Staff"


@pytest.mark.parametrize(
    ("outcome", "status"),
    [
        (InvalidSlotError("That time is not available."), 409),
        (SlotTakenError("That time has just been booked."), 409),
        (
            PaymentUnavailableError(
                "That appointment is too soon for a payment link. Choose pay at the venue instead."
            ),
            422,
        ),
        (PermissionDeniedError("You don't have permission to do that. Ask the owner of this business."), 403),
        (IdempotencyKeyReuseError("That key was used for a different booking."), 422),
    ],
)
def test_added_booking_outcomes_map_to_http_answers(outcome: Exception, status: int) -> None:
    """A taken or closed time is a conflict; a way of paying that is not offered, or a reused key, is refused."""
    response = signed_in(FakeOwners(fail_with=outcome)).post(
        "/owner/businesses/example/bookings", headers=GOOD, json=ADDED
    )
    assert response.status_code == status
    assert response.json()["detail"] == str(outcome)


def test_open_times_list_each_session_without_internal_ids() -> None:
    """The business sees open and taken sessions for the service, and never the service's internal id."""
    owners = FakeOwners()
    response = signed_in(owners).get(
        "/owner/businesses/example/open-times?service=intro&start=2026-10-20&days=3", headers=GOOD
    )
    assert response.status_code == 200
    body = response.json()
    assert body == {
        "service": "intro",
        "duration_minutes": 30,
        "price_minor": 0,
        "time_zone": "Europe/London",
        "days": [
            {
                "date": "2026-10-20",
                "slots": [
                    {"time": "09:00", "label": "9:00 to 9:30 am", "available": True},
                    {"time": "10:00", "label": "10:00 to 10:30 am", "available": False},
                ],
            }
        ],
        "pay_options": ["venue", "online"],
    }
    assert owners.calls == [("open_times", (ACCOUNT, "example", "intro", date(2026, 10, 20), 3))]


@pytest.mark.parametrize(
    "query",
    ["service=intro", "start=2026-10-20", "service=Bad Slug&start=2026-10-20", "service=intro&start=2026-10-20&days=0"],
)
def test_unusable_open_time_requests_are_rejected(query: str) -> None:
    """The service and start are required, and the number of days is bounded."""
    owners = FakeOwners()
    response = signed_in(owners).get(f"/owner/businesses/example/open-times?{query}", headers=GOOD)
    assert response.status_code == 422
    assert owners.calls == []


def test_moving_a_booking_passes_the_new_time() -> None:
    """The reference, date and time reach the service as sent."""
    owners = FakeOwners()
    response = signed_in(owners).post(
        "/owner/businesses/example/bookings/za2jbn2c5b/move", headers=GOOD, json={"date": "2026-10-21", "time": "10:00"}
    )
    assert response.status_code == 200
    assert owners.calls == [("move_booking", (ACCOUNT, "example", "za2jbn2c5b", date(2026, 10, 21), "10:00"))]


@pytest.mark.parametrize(
    "body",
    [{"date": "2026-10-21"}, {"time": "10:00"}, {"date": "2026-10-21", "time": "10"}, {"date": "x", "time": "10:00"}],
)
def test_unusable_moves_are_rejected(body: dict[str, Any]) -> None:
    """A move needs a date and an ``HH:MM`` time."""
    owners = FakeOwners()
    response = signed_in(owners).post("/owner/businesses/example/bookings/ZA2JBN2C5B/move", headers=GOOD, json=body)
    assert response.status_code == 422
    assert owners.calls == []


def test_a_move_to_a_time_that_is_not_open_is_a_conflict() -> None:
    """A closed or taken time answers 409 with the reason."""
    owners = FakeOwners(fail_with=InvalidSlotError("That time is not available."))
    response = signed_in(owners).post(
        "/owner/businesses/example/bookings/ZA2JBN2C5B/move", headers=GOOD, json={"date": "2026-10-21", "time": "10:00"}
    )
    assert response.status_code == 409
    assert response.json()["detail"] == "That time is not available."


def test_a_booking_shows_when_its_reminders_were_sent_in_the_business_time_zone() -> None:
    """Send times are given in the business's time zone; a reminder given up on is flagged as failed."""
    reminded = BOOKING.model_copy(
        update={
            "reminder_sent_at": datetime(2026, 10, 19, 8, 30, tzinfo=UTC),
            "reminder_early_failed": True,
        }
    )

    class Reminded(FakeOwners):
        """Answers with a booking that has had a reminder."""

        def booking_by_reference(self, account: str, slug: str, reference: str) -> tuple[Business, OwnerBooking]:
            """Return the reminded booking.

            Args:
                account: The account.
                slug: Business slug.
                reference: Booking reference.

            Returns:
                The business and the booking.
            """
            return BUSINESS, reminded

    body = signed_in(Reminded()).get(f"/owner/businesses/example/bookings/{BOOKING.reference}", headers=GOOD).json()
    assert body["reminder_sent_at"] == "2026-10-19T09:30:00+01:00"
    assert (body["reminder_failed"], body["reminder_early_sent_at"], body["reminder_early_failed"]) == (
        False,
        None,
        True,
    )


def test_customers_are_returned_with_their_dates() -> None:
    """The list holds each customer's contact details, count and dates, and says whether there are more."""
    owners = FakeOwners()
    response = signed_in(owners).get("/owner/businesses/example/customers", headers=GOOD)
    assert response.status_code == 200
    assert response.json() == {
        "customers": [
            {
                "reference": "ZA2JBN2C5B",
                "name": "Sam Customer",
                "email": "sam@example.com",
                "phone": None,
                "bookings": 3,
                "last_appointment": "2026-10-12T09:00:00Z",
                "next_appointment": None,
            }
        ],
        "more": False,
    }
    assert owners.calls == [("customers", (ACCOUNT, "example"))]


def test_one_customer_is_returned_with_their_bookings() -> None:
    """A customer's page holds the customer, the currency and their bookings, and refuses a malformed reference."""
    owners = FakeOwners()
    client = signed_in(owners)
    response = client.get("/owner/businesses/example/customers/ZA2JBN2C5B", headers=GOOD)
    assert response.status_code == 200
    body = response.json()
    assert set(body) == {"customer", "currency", "bookings", "more"}
    assert body["customer"]["email"] == "sam@example.com"
    assert len(body["currency"]) == 3 and body["more"] is False
    assert [b["reference"] for b in body["bookings"]] == ["ZA2JBN2C5B"]
    assert owners.calls[0] == ("customer", (ACCOUNT, "example", "ZA2JBN2C5B"))
    assert client.get("/owner/businesses/example/customers/sam@example.com", headers=GOOD).status_code == 422
