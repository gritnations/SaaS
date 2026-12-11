"""Owner routes: what a signed-in business owner can see and change.

Every route needs ``Authorization: Bearer <token>`` from the identity provider. The token is verified
here (``api.auth``); which business the account may manage is checked by ``booking.owner``. A business
the account does not manage answers 404, the same as one that does not exist.

Routes:
    * ``GET /owner/me``: the businesses the account manages.
    * ``GET /owner/businesses/{business}/bookings``: bookings with customer details for a run of days.
    * ``GET /owner/businesses/{business}/week-figures``: this week's totals against last week's.
    * ``GET /owner/businesses/{business}/email-usage``: this month's customer emails against the plan's limit.
    * ``GET /owner/businesses/{business}/period-figures``: the last 4, 13 or 52 complete weeks against the same
      number before them.
    * ``GET /owner/businesses/{business}/customers``: the people who have booked, built from their bookings.
    * ``GET /owner/businesses/{business}/customers/{reference}``: one customer and their bookings.
    * ``GET /owner/businesses/{business}/bookings/{reference}``: one booking by reference.
    * ``POST /owner/businesses/{business}/bookings``: add a booking for a customer (phone or walk-in).
    * ``GET /owner/businesses/{business}/open-times``: the sessions the business may book a customer into.
    * ``POST /owner/businesses/{business}/bookings/{reference}/move``: move a booking.
    * ``POST /owner/businesses/{business}/bookings/search``: search all bookings from typed text. A POST, so
      that customer names and email addresses stay out of web addresses and the logs that record them.
    * ``GET`` and ``POST /owner/businesses/{business}/services``; ``PATCH .../services/{service}``.
    * ``GET`` and ``PUT /owner/businesses/{business}/hours``.
    * ``GET`` and ``PATCH /owner/businesses/{business}/settings``.
    * ``GET`` and ``PATCH /owner/businesses/{business}/reminders``: what reminder emails customers get.
    * ``POST .../reminders/preview`` and ``POST .../reminders/test``: a sample reminder to look at, and to send to
      the owner's own sign-in address.
    * ``GET`` and ``PATCH /owner/businesses/{business}/setup``: confirmed set-up steps.
    * ``/owner/businesses/{business}/look...``: the booking page look editor (``api.look``).

Responses carry customer details, so the ingress boundary's ``Cache-Control: no-store`` applies.
"""

import unicodedata
from collections.abc import Callable
from datetime import date, datetime, time
from functools import partial
from typing import Annotated, Any, Literal, Protocol, TypeVar

from fastapi import APIRouter, Depends, Header, HTTPException, Path, Query
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints, field_validator, model_validator

from api import google as google_routes
from api import team as team_routes
from api.auth import TokenError, TokenVerifier
from api.booking import PHONE_PATTERN, BookingBody, DayOut, IdempotencyKey, Slug, _slot_out
from api.look import LookBackend, add_owner_routes
from api.team import TeamBackend
from booking.availability import session_label, time_to_minutes
from booking.billing import BillingBackend
from booking.caps import EmailUsage
from booking.owner import (
    BUSINESS_TYPE_PATTERN,
    CLEARABLE_SETTINGS,
    MAX_DAYS_PER_REQUEST,
    PERIOD_WEEKS,
    REGION_PATTERN,
    ConflictError,
    CustomerHistory,
    CustomerList,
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
    WeekFigures,
)
from booking.payments import InvalidOptionsError, PaymentsBackend, PaymentSettings, PlanRequiredError
from booking.refunds import RefundUnavailableError
from booking.search import MAX_QUERY_LENGTH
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
from contracts import (
    SERVICE_SLUG_PATTERN,
    OwnerBusinessName,
    OwnerName,
    OwnerServiceName,
    ReminderEarlyHours,
    TrialPlan,
    clean_email,
    clean_name,
    clean_note,
    clean_reminder_heading,
    clean_reminder_intro,
    clean_reminder_note,
)
from payments.base import ProviderUnavailableError
from postgres import DatabaseUnavailableError


class OwnerBackend(Protocol):
    """What the owner routes need from the booking domain. Tests substitute a fake."""

    def create_business(self, account: str, new: NewBusiness) -> Membership:
        """See :meth:`booking.owner.OwnerService.create_business`.

        Args:
            account: The verified account identifier.
            new: What the owner gave at sign-up.

        Returns:
            The new membership.
        """
        ...

    def memberships(self, account: str) -> list[Membership]:
        """See :meth:`booking.owner.OwnerService.memberships`.

        Args:
            account: The verified account identifier.

        Returns:
            The memberships.
        """
        ...

    def customers(self, account: str, slug: str) -> CustomerList:
        """List the people who have booked with the business.

        Args:
            account: The account.
            slug: Business slug.

        Returns:
            The customers.
        """
        ...

    def customer(self, account: str, slug: str, reference: str) -> tuple[Business, CustomerHistory]:
        """See :meth:`booking.owner.OwnerService.customer`.

        Args:
            account: The account.
            slug: Business slug.
            reference: One of the customer's bookings.

        Returns:
            The business and the customer's history.
        """
        ...

    def period_figures(self, account: str, slug: str, weeks: int) -> PeriodFigures:
        """See :meth:`booking.owner.OwnerService.period_figures`.

        Args:
            account: The verified account identifier.
            slug: Business slug.
            weeks: The period's length.

        Returns:
            The figures.
        """
        ...

    def week_figures(self, account: str, slug: str) -> WeekFigures:
        """See :meth:`booking.owner.OwnerService.week_figures`.

        Args:
            account: The verified account identifier.
            slug: Business slug.

        Returns:
            The figures.
        """
        ...

    def email_usage(self, account: str, slug: str) -> EmailUsage:
        """See :meth:`booking.owner.OwnerService.email_usage`.

        Args:
            account: The verified account identifier.
            slug: Business slug.

        Returns:
            The count against the limit.
        """
        ...

    def bookings(self, account: str, slug: str, start: date, days: int) -> tuple[Business, list[OwnerBooking]]:
        """See :meth:`booking.owner.OwnerService.bookings`.

        Args:
            account: The verified account identifier.
            slug: Business slug.
            start: First local date.
            days: Number of days.

        Returns:
            The business and its bookings.
        """
        ...

    def booking_by_reference(self, account: str, slug: str, reference: str) -> tuple[Business, OwnerBooking]:
        """See :meth:`booking.owner.OwnerService.booking_by_reference`.

        Args:
            account: The verified account identifier.
            slug: Business slug.
            reference: Booking reference.

        Returns:
            The business and the booking.
        """
        ...

    def search_bookings(self, account: str, slug: str, query: str) -> tuple[Business, SearchResult]:
        """See :meth:`booking.owner.OwnerService.search_bookings`.

        Args:
            account: The verified account identifier.
            slug: Business slug.
            query: The search text.

        Returns:
            The business and what was found.
        """
        ...

    def reminder_settings(self, account: str, slug: str) -> ReminderSettings:
        """See :meth:`booking.owner.OwnerService.reminder_settings`.

        Args:
            account: The verified account identifier.
            slug: Business slug.

        Returns:
            The settings.
        """
        ...

    def update_reminder_settings(self, account: str, slug: str, changes: ReminderChanges) -> ReminderSettings:
        """See :meth:`booking.owner.OwnerService.update_reminder_settings`.

        Args:
            account: The verified account identifier.
            slug: Business slug.
            changes: The changes.

        Returns:
            The updated settings.
        """
        ...

    def preview_reminder(
        self, account: str, slug: str, note: str | None, heading: str | None = None, intro: str | None = None
    ) -> ReminderPreview:
        """See :meth:`booking.owner.OwnerService.preview_reminder`.

        Args:
            account: The verified account identifier.
            slug: Business slug.
            note: The note as typed, or ``None``.
            heading: The heading as typed, or ``None``.
            intro: The opening message as typed, or ``None``.

        Returns:
            The sample reminder.
        """
        ...

    def send_reminder_test(
        self,
        account: str,
        slug: str,
        to: str,
        note: str | None,
        heading: str | None = None,
        intro: str | None = None,
    ) -> str:
        """See :meth:`booking.owner.OwnerService.send_reminder_test`.

        Args:
            account: The verified account identifier.
            slug: Business slug.
            to: The owner's sign-in address.
            note: The note as typed, or ``None``.
            heading: The heading as typed, or ``None``.
            intro: The opening message as typed, or ``None``.

        Returns:
            ``sent``, ``skipped`` or ``failed``.
        """
        ...

    def setup_state(self, account: str, slug: str) -> SetupState:
        """See :meth:`booking.owner.OwnerService.setup_state`.

        Args:
            account: The verified account identifier.
            slug: Business slug.

        Returns:
            The state.
        """
        ...

    def update_setup_state(self, account: str, slug: str, changes: SetupChanges) -> SetupState:
        """See :meth:`booking.owner.OwnerService.update_setup_state`.

        Args:
            account: The verified account identifier.
            slug: Business slug.
            changes: The changes.

        Returns:
            The updated state.
        """
        ...

    def services(self, account: str, slug: str) -> list[OwnerServiceRecord]:
        """See :meth:`booking.owner.OwnerService.services`.

        Args:
            account: The verified account identifier.
            slug: Business slug.

        Returns:
            The services.
        """
        ...

    def create_service(self, account: str, slug: str, service: OwnerServiceRecord) -> OwnerServiceRecord:
        """See :meth:`booking.owner.OwnerService.create_service`.

        Args:
            account: The verified account identifier.
            slug: Business slug.
            service: The new service.

        Returns:
            The stored service.
        """
        ...

    def update_service(self, account: str, slug: str, service_slug: str, changes: ServiceChanges) -> OwnerServiceRecord:
        """See :meth:`booking.owner.OwnerService.update_service`.

        Args:
            account: The verified account identifier.
            slug: Business slug.
            service_slug: Service slug.
            changes: Fields to change.

        Returns:
            The updated service.
        """
        ...

    def hours(self, account: str, slug: str) -> list[HoursBlock]:
        """See :meth:`booking.owner.OwnerService.hours`.

        Args:
            account: The verified account identifier.
            slug: Business slug.

        Returns:
            The working blocks.
        """
        ...

    def replace_hours(self, account: str, slug: str, blocks: list[HoursBlock]) -> list[HoursBlock]:
        """See :meth:`booking.owner.OwnerService.replace_hours`.

        Args:
            account: The verified account identifier.
            slug: Business slug.
            blocks: The new set.

        Returns:
            The stored blocks.
        """
        ...

    def time_off(self, account: str, slug: str) -> list[TimeOff]:
        """See :meth:`booking.owner.OwnerService.time_off`.

        Args:
            account: The verified account identifier.
            slug: Business slug.

        Returns:
            The current and upcoming entries.
        """
        ...

    def add_time_off(
        self, account: str, slug: str, first_day: date, last_day: date, note: str | None
    ) -> tuple[list[TimeOff], int]:
        """See :meth:`booking.owner.OwnerService.add_time_off`.

        Args:
            account: The verified account identifier.
            slug: Business slug.
            first_day: First closed local date.
            last_day: Last closed local date.
            note: A private note, or ``None``.

        Returns:
            The entries and how many live bookings fall inside the new days off.
        """
        ...

    def remove_time_off(self, account: str, slug: str, entry: str) -> list[TimeOff]:
        """See :meth:`booking.owner.OwnerService.remove_time_off`.

        Args:
            account: The verified account identifier.
            slug: Business slug.
            entry: The entry's identifier.

        Returns:
            The entries that remain.
        """
        ...

    def settings(self, account: str, slug: str) -> Settings:
        """See :meth:`booking.owner.OwnerService.settings`.

        Args:
            account: The verified account identifier.
            slug: Business slug.

        Returns:
            The settings.
        """
        ...

    def cancel_booking(self, account: str, slug: str, reference: str) -> tuple[Business, OwnerBooking]:
        """See :meth:`booking.owner.OwnerService.cancel_booking`.

        Args:
            account: The verified account identifier.
            slug: Business slug.
            reference: Booking reference.

        Returns:
            The business and the booking after the change.
        """
        ...

    def update_settings(self, account: str, slug: str, changes: SettingsChanges) -> Settings:
        """See :meth:`booking.owner.OwnerService.update_settings`.

        Args:
            account: The verified account identifier.
            slug: Business slug.
            changes: Fields to change.

        Returns:
            The updated settings.
        """
        ...

    def open_times(
        self, account: str, slug: str, service_slug: str, start: date, days: int
    ) -> tuple[Business, Service, list[DayAvailability]]:
        """See :meth:`booking.owner.OwnerService.open_times`.

        Args:
            account: The verified account identifier.
            slug: Business slug.
            service_slug: The service.
            start: First local date.
            days: Number of days.

        Returns:
            The business, the service and each open day's sessions.
        """
        ...

    def add_booking(self, account: str, slug: str, request: BookingRequest) -> tuple[Business, OwnerBooking]:
        """See :meth:`booking.owner.OwnerService.add_booking`.

        Args:
            account: The verified account identifier.
            slug: Business slug.
            request: The booking.

        Returns:
            The business and the new booking.
        """
        ...

    def move_booking(
        self, account: str, slug: str, reference: str, day: date, start: str
    ) -> tuple[Business, OwnerBooking]:
        """See :meth:`booking.owner.OwnerService.move_booking`.

        Args:
            account: The verified account identifier.
            slug: Business slug.
            reference: Booking reference.
            day: The new local date.
            start: The new local start.

        Returns:
            The business and the booking after the move.
        """
        ...


T = TypeVar("T")


class AddBookingBody(BookingBody):
    """A booking the business adds for a customer: the customer booking body, with the email required as there.

    For a paid service, ``pay`` is ``venue`` (or left out) for payment at the venue, or ``online`` to email the
    customer a payment link. The open-times answer lists which of these the person may choose.
    """


class MoveBody(BaseModel):
    """Where to move a booking.

    Attributes:
        date: The new local date.
        time: The new local start as ``HH:MM``.
    """

    model_config = ConfigDict(extra="forbid")

    date: date
    time: Annotated[str, StringConstraints(pattern=r"^\d{2}:\d{2}$")]


class OpenTimesOut(BaseModel):
    """The sessions the business may book a customer into.

    Attributes:
        service: The service's identifier.
        duration_minutes: Session length.
        price_minor: Price in minor units.
        time_zone: IANA time zone that dates and times are in.
        days: Open days, with their sessions.
        pay_options: How a paid booking this person adds may be paid: ``venue``, and ``online`` for a payment link.
    """

    service: str
    duration_minutes: int
    price_minor: int
    time_zone: str
    days: list[DayOut]
    pay_options: list[str] = []


ServiceSlug = Annotated[str, Path(pattern=SERVICE_SLUG_PATTERN)]
"""A service slug as it appears in a request path."""

Duration = Annotated[int, Field(ge=5, le=480)]
Price = Annotated[int, Field(ge=0, le=10_000_000)]
SortOrder = Annotated[int, Field(ge=0, le=10_000)]
ClockTime = Annotated[str, StringConstraints(pattern=r"^\d{2}:\d{2}$")]


class MembershipOut(BaseModel):
    """A business the account manages.

    Attributes:
        slug: Public identifier.
        name: Display name.
        role: The account's role.
        display_name: The owner's name as given at sign-up, or ``None``.
        plan: ``free``, ``starter`` or ``pro``.
        plan_status: ``active``, or ``past_due`` when a renewal failed.
        trial_ends_at: When the trial ends, ISO 8601, or ``None``.
        online_payments: The plan, or the trial, includes online payments now.
        plan_ends_at: When a cancelled paid plan ends, ISO 8601, or ``None``.
        time_zone: The business's IANA time zone, for showing its dates.
        trial_plan: ``starter`` or ``pro``, the plan the trial is of, or ``None``.
        permissions: A staff member's switches, or ``None`` for an owner, who may do everything.
        team_access: The plan includes staff accounts now. Always ``True`` for an owner.
    """

    slug: str
    name: str
    role: str
    display_name: str | None = None
    plan: str = "free"
    plan_status: str = "active"
    trial_ends_at: str | None = None
    online_payments: bool = False
    plan_ends_at: str | None = None
    time_zone: str = "Europe/London"
    trial_plan: str | None = None
    permissions: team_routes.PermissionsOut | None = None
    team_access: bool = True


class NewBusinessBody(BaseModel):
    """The sign-up details that create the account's business.

    Attributes:
        name: Company name, shown to customers.
        business_type: The kind of business.
        business_type_other: A short description, required when the type is ``other``.
        owner_name: The owner's name. Private.
        plan: ``free``: a paid plan is chosen later.
        trial_plan: ``starter`` or ``pro`` to try that plan, or ``null`` to start on the free plan without a trial.
            Left out, it is ``starter``, which older pages rely on.
        contact_email: Where booking emails go. Optional.
        region: Where the business is: sets its time zone and currency. Fixed after sign-up.
    """

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: OwnerBusinessName
    business_type: Annotated[str, StringConstraints(pattern=BUSINESS_TYPE_PATTERN)]
    business_type_other: Annotated[str, StringConstraints(max_length=60)] | None = None
    owner_name: OwnerName
    plan: Literal["free"] = "free"
    contact_email: Annotated[str, StringConstraints(max_length=254)] | None = None
    region: Annotated[str, StringConstraints(pattern=REGION_PATTERN)] = "uk"
    trial_plan: TrialPlan | None = "starter"

    @field_validator("business_type_other", "contact_email")
    @classmethod
    def blank_is_none(cls, value: str | None) -> str | None:
        """Treat a blank optional field as absent.

        Args:
            value: The submitted value.

        Returns:
            The value, or ``None`` if blank.
        """
        return value or None

    @field_validator("business_type_other")
    @classmethod
    def check_other(cls, value: str | None) -> str | None:
        """Apply the name rule to a given description.

        Args:
            value: The submitted description, blank already made ``None``.

        Returns:
            The cleaned description, or ``None``.

        Raises:
            TextRefusedError: If it breaks the name rule.
        """
        return None if value is None else clean_name(value, "business_type_other", 60)

    @field_validator("contact_email")
    @classmethod
    def check_email(cls, value: str | None) -> str | None:
        """Apply the email rule to a given address.

        Args:
            value: The submitted address, blank already made ``None``.

        Returns:
            The normalised address, or ``None``.

        Raises:
            TextRefusedError: If it breaks the email rule.
        """
        return None if value is None else clean_email(value, "owner_email")


class MeOut(BaseModel):
    """The answer to ``/owner/me``.

    Attributes:
        businesses: The businesses the account manages. Empty when it manages none.
    """

    businesses: list[MembershipOut]


class OwnerBookingOut(BaseModel):
    """A booking with the customer's details.

    Attributes:
        reference: Booking reference.
        status: ``confirmed`` or ``cancelled``.
        service: Service slug.
        service_name: Service name.
        date: Local date.
        time: Local start as ``HH:MM``.
        label: The session as people read it.
        starts_at: Start, ISO 8601 with offset.
        ends_at: End, ISO 8601 with offset.
        price_minor: Price charged, in minor units.
        customer_name: Customer name.
        customer_email: Customer email.
        customer_phone: Customer phone, or ``None``.
        customer_note: Customer's note, or ``None``.
        created_at: When it was booked, ISO 8601.
        payment_status: ``not_required``, ``awaiting``, ``paid`` or ``refunded``.
        added_by: The owner or staff member who added it, or ``None`` when the customer booked it.
        cancelled_by_name: The owner or staff member who cancelled it, or ``None``.
        hold_expires_at: While it waits for its payment, when the unpaid hold runs out, ISO 8601; else ``None``.
        payment_link_by: The owner or staff member who sent the customer a payment link, or ``None``.
        reminder_sent_at: When the 24-hour reminder was sent, ISO 8601, or ``None`` when it has not been.
        reminder_failed: The 24-hour reminder could not be sent and will not be tried again.
        reminder_early_sent_at: When the earlier reminder was sent, ISO 8601, or ``None``.
        reminder_early_failed: The earlier reminder could not be sent and will not be tried again.
    """

    reference: str
    status: str
    service: str
    service_name: str
    date: date
    time: str
    label: str
    starts_at: str
    ends_at: str
    price_minor: int
    customer_name: str
    customer_email: str
    customer_phone: str | None
    customer_note: str | None
    created_at: str
    payment_status: str = "not_required"
    added_by: str | None = None
    cancelled_by_name: str | None = None
    hold_expires_at: str | None = None
    payment_link_by: str | None = None
    reminder_sent_at: str | None = None
    reminder_failed: bool = False
    reminder_early_sent_at: str | None = None
    reminder_early_failed: bool = False


class BookingsOut(BaseModel):
    """The answer to a bookings request.

    Attributes:
        time_zone: IANA time zone that dates and times are in.
        bookings: Bookings in start order.
    """

    time_zone: str
    bookings: list[OwnerBookingOut]


def _period_weeks(value: int) -> int:
    """Accept only the period lengths the figures are offered for.

    Args:
        value: The number of weeks asked for.

    Returns:
        The same number.

    Raises:
        ValueError: If it is not one of :data:`booking.owner.PERIOD_WEEKS`.
    """
    if value not in PERIOD_WEEKS:
        raise ValueError("unknown period")
    return value


class TopServiceOut(BaseModel):
    """One of a period's most booked services.

    Attributes:
        name: The service's name.
        bookings: Confirmed appointments for it in the period.
    """

    name: str
    bookings: int


class CustomerOut(BaseModel):
    """One person who has booked with the business.

    Attributes:
        reference: Their most recently made booking, used to ask for their page.
        name: Their name as last given.
        email: Their email address.
        phone: Their phone number as last given, or ``None``.
        bookings: Their confirmed appointments, past and coming.
        last_appointment: When their latest finished appointment started, or ``None``.
        next_appointment: When their next appointment starts, or ``None``.
    """

    reference: str
    name: str
    email: str
    phone: str | None
    bookings: int
    last_appointment: datetime | None
    next_appointment: datetime | None


class CustomersOut(BaseModel):
    """The business's customers.

    Attributes:
        customers: Those with the latest appointment dates first.
        more: Whether there are others that are not listed.
    """

    customers: list[CustomerOut]
    more: bool


class CustomerHistoryOut(BaseModel):
    """One customer and their bookings.

    Attributes:
        customer: The customer.
        currency: The business's ISO 4217 currency code.
        bookings: Confirmed and cancelled bookings, latest appointment first.
        more: Whether there are older ones that are not listed.
    """

    customer: CustomerOut
    currency: str
    bookings: list[OwnerBookingOut]
    more: bool


class DayCountOut(BaseModel):
    """One weekday's confirmed appointments in a period.

    Attributes:
        weekday: 0 = Sunday ... 6 = Saturday.
        open: Whether the business has working hours on it now.
        bookings: Confirmed appointments that start on it.
    """

    weekday: int
    open: bool
    bookings: int


class HourCountOut(BaseModel):
    """The confirmed appointments that start within one hour of the day.

    Attributes:
        hour: 0 to 23, in the business's time zone.
        open: Whether the business is open for the whole hour on some weekday now.
        bookings: Confirmed appointments that start in it.
    """

    hour: int
    open: bool
    bookings: int


class PeriodFiguresOut(BaseModel):
    """A run of complete weeks against the same number of weeks before it.

    Attributes:
        weeks: How many weeks the period holds.
        first_day: The Monday the period starts on, in the business's time zone.
        last_day: The Sunday the period ends on.
        bookings: Confirmed appointments in the period.
        bookings_previous: Confirmed appointments in the period just before.
        cancelled: Cancelled appointments in the period.
        paid_online_minor: Paid online for the period's confirmed appointments, in minor units.
        due_at_venue_minor: To be paid at the venue for the period's confirmed appointments, in minor units.
        returning_customers: The period's customers who also had a confirmed appointment before it.
        top_services: The services with the most confirmed appointments in the period, at most five, most first.
        by_weekday: All seven weekdays with their confirmed appointments.
        by_hour: The hours that are open or had a confirmed appointment, earliest first.
    """

    weeks: int
    first_day: date
    last_day: date
    bookings: int
    bookings_previous: int
    cancelled: int
    paid_online_minor: int
    due_at_venue_minor: int
    returning_customers: int
    top_services: list[TopServiceOut]
    by_weekday: list[DayCountOut]
    by_hour: list[HourCountOut]


class WeekFiguresOut(BaseModel):
    """This week's figures against last week's.

    Attributes:
        week_start: The Monday the figures are for, in the business's time zone.
        bookings: Confirmed appointments this week, including those still to come.
        bookings_last_week: Confirmed appointments in the week before.
        cancelled: Cancelled appointments this week.
        paid_online_minor: Paid online for this week's confirmed appointments, in minor units.
        due_at_venue_minor: To be paid at the venue for this week's confirmed appointments, in minor units.
        returning_customers: This week's customers who also had a confirmed appointment before this week.
    """

    week_start: date
    bookings: int
    bookings_last_week: int
    cancelled: int
    paid_online_minor: int
    due_at_venue_minor: int
    returning_customers: int


class SearchOut(BaseModel):
    """The answer to a bookings search.

    Attributes:
        time_zone: IANA time zone that dates and times are in.
        understood: How the search text was read, one line for each condition. Empty for every booking.
        bookings: Upcoming bookings first, then past ones, latest first.
        more: Whether further bookings matched than are listed.
    """

    time_zone: str
    understood: list[str]
    bookings: list[OwnerBookingOut]
    more: bool


def _search_text(value: str) -> str:
    """Refuse characters that cannot be typed into a search box or stored in the database.

    Args:
        value: The text.

    Returns:
        The same text.

    Raises:
        ValueError: If it holds a control character or half of a character.
    """
    if any(unicodedata.category(character) in ("Cc", "Cs") for character in value):
        raise ValueError("The search holds characters that are not allowed.")
    return value


class SearchBody(BaseModel):
    """What the owner typed into the search box.

    Attributes:
        query: A service, a date, a name, ``Name*``, an email address, a status or a reference.
    """

    model_config = ConfigDict(extra="forbid")

    query: Annotated[
        str,
        StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_QUERY_LENGTH),
        AfterValidator(_search_text),
    ]


class ServiceRecordOut(BaseModel):
    """A service as the owner manages it.

    Attributes:
        slug: Public identifier.
        name: Display name.
        duration_minutes: Session length.
        price_minor: Price in minor units.
        active: Whether customers can see and book it.
        sort_order: Display position.
        online: Whether the service is held in an online meeting.
    """

    slug: str
    name: str
    duration_minutes: int
    price_minor: int
    active: bool
    sort_order: int
    online: bool


class ServiceCreateBody(BaseModel):
    """A new service.

    Attributes:
        slug: Public identifier, lower-case letters, digits and hyphens.
        name: Display name.
        duration_minutes: Session length, 5 to 480.
        price_minor: Price in minor units. Paid services cannot be booked until payments exist.
        active: Whether customers can see and book it.
        sort_order: Display position.
        online: Whether the service is held in an online meeting.
    """

    model_config = ConfigDict(extra="forbid")

    slug: Annotated[str, StringConstraints(pattern=SERVICE_SLUG_PATTERN)]
    name: OwnerServiceName
    duration_minutes: Duration
    price_minor: Price = 0
    active: bool = True
    sort_order: SortOrder = 0
    online: bool = False


class ServiceUpdateBody(BaseModel):
    """Changes to a service. Only the fields sent are changed.

    Attributes:
        name: Display name.
        duration_minutes: Session length, 5 to 480.
        price_minor: Price in minor units.
        active: Whether customers can see and book it.
        sort_order: Display position.
        online: Whether the service is held in an online meeting.
    """

    model_config = ConfigDict(extra="forbid")

    name: OwnerServiceName | None = None
    duration_minutes: Duration | None = None
    price_minor: Price | None = None
    active: bool | None = None
    sort_order: SortOrder | None = None
    online: bool | None = None


class HoursBlockBody(BaseModel):
    """One working block.

    Attributes:
        weekday: 0 = Sunday ... 6 = Saturday.
        start: Local start, ``HH:MM``.
        end: Local end, ``HH:MM``, after ``start``. ``24:00`` is not accepted; use ``23:59``.
    """

    model_config = ConfigDict(extra="forbid")

    weekday: Annotated[int, Field(ge=0, le=6)]
    start: ClockTime
    end: ClockTime

    @field_validator("start", "end")
    @classmethod
    def check_time(cls, value: str) -> str:
        """Accept only a real 24-hour time.

        Args:
            value: The submitted time.

        Returns:
            The time.

        Raises:
            ValueError: If it is not a valid time.
        """
        if time_to_minutes(value) is None:
            raise ValueError("not a valid time")
        return value


class HoursBody(BaseModel):
    """The complete set of working blocks.

    Attributes:
        blocks: Every working block of the week. An empty list closes every day.
    """

    model_config = ConfigDict(extra="forbid")

    blocks: Annotated[list[HoursBlockBody], Field(max_length=50)]


class HoursOut(BaseModel):
    """The working blocks.

    Attributes:
        blocks: Blocks by weekday and start.
    """

    blocks: list[HoursBlockBody]


class TimeOffBody(BaseModel):
    """A run of whole days the business is closed.

    Attributes:
        first_day: First closed local date.
        last_day: Last closed local date, both ends included. Leave it out to close a single day.
        note: A private note for the owner, up to 100 characters.
    """

    model_config = ConfigDict(extra="forbid")

    first_day: date
    last_day: date | None = None
    note: (
        Annotated[
            str,
            StringConstraints(strip_whitespace=True, max_length=100),
            AfterValidator(partial(clean_note, field="time_off_note", max_length=100)),
        ]
        | None
    ) = None

    @model_validator(mode="after")
    def check_range(self) -> "TimeOffBody":
        """Refuse a run that ends before it starts.

        Returns:
            The body.

        Raises:
            ValueError: If ``last_day`` is before ``first_day``.
        """
        if self.last_day is not None and self.last_day < self.first_day:
            raise ValueError("last_day is before first_day")
        return self


class TimeOffOut(BaseModel):
    """One days-off entry.

    Attributes:
        id: The entry's identifier.
        first_day: First closed local date.
        last_day: Last closed local date.
        note: The private note, or ``None``.
    """

    id: str
    first_day: date
    last_day: date
    note: str | None


class TimeOffListOut(BaseModel):
    """The current and upcoming days off.

    Attributes:
        entries: Earliest first.
    """

    entries: list[TimeOffOut]


class TimeOffAddedOut(TimeOffListOut):
    """The days off after one was added.

    Attributes:
        bookings_affected: How many live bookings fall inside the new days off. They are not changed.
    """

    bookings_affected: int


class SettingsOut(BaseModel):
    """The booking settings.

    Attributes:
        name: Display name.
        time_zone: IANA time zone.
        currency: ISO 4217 code.
        break_minutes: Break between sessions.
        notice_minutes: How long before a session it may still be booked.
        window_days: How many days ahead, counting today, are open for booking.
        cancel_cutoff_minutes: How long before a session a customer may still cancel online.
        move_cutoff_minutes: How long before a session a customer may still move it online.
        contact_email: Where the business receives booking emails, or ``None``.
        meeting_link: A link included in customer emails, or ``None``.
        public_address: Address shown to customers, or ``None``.
        public_phone: Phone shown to customers, or ``None``.
        public_email: Email shown to customers, or ``None``.
    """

    name: str
    time_zone: str
    currency: str
    break_minutes: int
    notice_minutes: int
    window_days: int
    cancel_cutoff_minutes: int
    move_cutoff_minutes: int
    contact_email: str | None
    meeting_link: str | None
    public_address: str | None = None
    public_phone: str | None = None
    public_email: str | None = None


class SetupOut(BaseModel):
    """What a business has confirmed on its set-up steps.

    Attributes:
        services_checked: The services are confirmed.
        hours_checked: The opening hours are confirmed.
        link_shared: The booking link has been shared.
        hidden: The set-up box is put away.
    """

    services_checked: bool
    hours_checked: bool
    link_shared: bool
    hidden: bool


class SetupBody(BaseModel):
    """Changes to the set-up steps. Only the fields sent are changed; sending the same body again is safe.

    Attributes:
        services_checked: ``true`` confirms the services. A confirmation cannot be taken back.
        hours_checked: ``true`` confirms the opening hours.
        link_shared: ``true`` records that the booking link was shared.
        hidden: Put the set-up box away, or bring it back.
    """

    model_config = ConfigDict(extra="forbid")

    services_checked: Annotated[bool, Field(strict=True)] | None = None
    hours_checked: Annotated[bool, Field(strict=True)] | None = None
    link_shared: Annotated[bool, Field(strict=True)] | None = None
    hidden: Annotated[bool, Field(strict=True)] | None = None

    @model_validator(mode="after")
    def check_values(self) -> "SetupBody":
        """Refuse ``null``, and refuse taking a confirmation back.

        Returns:
            The body.

        Raises:
            ValueError: If a field is ``null``, or a step is ``false``.
        """
        for name in sorted(self.model_fields_set):
            value = getattr(self, name)
            if value is None:
                raise ValueError(f"{name} cannot be null")
            if name != "hidden" and not value:
                raise ValueError(f"{name} can only be true")
        return self

    def changes(self) -> SetupChanges:
        """Turn the body into the service's changes.

        Returns:
            Only the fields sent.
        """
        return SetupChanges(**{name: getattr(self, name) for name in self.model_fields_set})


class RemindersOut(BaseModel):
    """A business's reminder settings.

    Attributes:
        early_allowed: The plan or trial includes the earlier reminder.
        day_enabled: The 24-hour reminder is on.
        early_enabled: The earlier reminder is on, while the plan allows it.
        early_hours: How early the earlier reminder is: 48, 72 or 168 hours.
        note: The note added to reminders, or ``None``.
        heading: The business's own reminder heading, or ``None`` for the standard one.
        intro: The business's own opening message, or ``None`` for the standard one.
    """

    early_allowed: bool
    day_enabled: bool
    early_enabled: bool
    early_hours: int
    note: str | None
    heading: str | None
    intro: str | None


class RemindersBody(BaseModel):
    """Changes to the reminder settings. Only the fields sent are changed.

    Attributes:
        day_enabled: Send the 24-hour reminder.
        early_enabled: Send the earlier reminder. Paid plans and the trial only.
        early_hours: 48, 72 or 168. Paid plans and the trial only.
        note: Up to 200 characters, one line, no links. An empty string clears it.
        heading: Up to 60 characters, same rules. An empty string restores the standard heading.
        intro: Up to 200 characters, same rules. An empty string restores the standard message.
    """

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    day_enabled: Annotated[bool, Field(strict=True)] | None = None
    early_enabled: Annotated[bool, Field(strict=True)] | None = None
    early_hours: ReminderEarlyHours | None = None
    note: Annotated[str, StringConstraints(max_length=200)] | None = None
    heading: Annotated[str, StringConstraints(max_length=60)] | None = None
    intro: Annotated[str, StringConstraints(max_length=200)] | None = None

    @field_validator("heading")
    @classmethod
    def check_heading(cls, value: str | None) -> str | None:
        """Accept a heading that follows the text rules, or an empty one.

        Args:
            value: The submitted heading.

        Returns:
            The cleaned heading, or an empty string.

        Raises:
            TextRefusedError: If it has hidden characters or a link.
        """
        return clean_reminder_heading(value) if value else value

    @field_validator("intro")
    @classmethod
    def check_intro(cls, value: str | None) -> str | None:
        """Accept an opening message that follows the text rules, or an empty one.

        Args:
            value: The submitted message.

        Returns:
            The cleaned message, or an empty string.

        Raises:
            TextRefusedError: If it has hidden characters or a link.
        """
        return clean_reminder_intro(value) if value else value

    @field_validator("note")
    @classmethod
    def check_note(cls, value: str | None) -> str | None:
        """Accept a note that follows the text rules, or an empty string to clear.

        Args:
            value: The submitted note.

        Returns:
            The cleaned note, or an empty string.

        Raises:
            TextRefusedError: If it has hidden characters or a link.
        """
        return clean_reminder_note(value) if value else value

    @model_validator(mode="after")
    def check_nulls(self) -> "RemindersBody":
        """Refuse ``null`` for anything but the wording.

        Returns:
            The body.

        Raises:
            ValueError: If a switch or the timing is ``null``.
        """
        for name in sorted(self.model_fields_set - {"note", "heading", "intro"}):
            if getattr(self, name) is None:
                raise ValueError(f"{name} cannot be null")
        return self

    def changes(self) -> ReminderChanges:
        """Turn the body into the service's changes.

        Returns:
            Only the fields sent; an empty or ``null`` note, heading or message clears it.
        """
        sent = {name: getattr(self, name) for name in self.model_fields_set}
        for name in ("note", "heading", "intro"):
            if name in sent:
                sent[name] = sent[name] or None
        return ReminderChanges(**sent)


class SettingsBody(BaseModel):
    """Changes to the booking settings. Only the fields sent are changed.

    Attributes:
        name: Display name.
        break_minutes: Break between sessions, 0 to 240.
        notice_minutes: Notice period, 0 to 43200 (30 days).
        window_days: Booking window, 1 to 365.
        cancel_cutoff_minutes: Online cancellation closes this long before a session, 0 to 43200.
        move_cutoff_minutes: Online moving closes this long before a session, 0 to 43200.
        contact_email: Where booking emails go. An empty string clears it.
        meeting_link: An ``https://`` link for customers. An empty string clears it.
        public_address: Address shown to customers, 3 to 200 characters. An empty string clears it.
        public_phone: Phone shown to customers. An empty string clears it.
        public_email: Email shown to customers. An empty string clears it.
    """

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: OwnerBusinessName | None = None
    break_minutes: Annotated[int, Field(ge=0, le=240)] | None = None
    notice_minutes: Annotated[int, Field(ge=0, le=43200)] | None = None
    window_days: Annotated[int, Field(ge=1, le=365)] | None = None
    cancel_cutoff_minutes: Annotated[int, Field(ge=0, le=43200)] | None = None
    move_cutoff_minutes: Annotated[int, Field(ge=0, le=43200)] | None = None
    contact_email: Annotated[str, StringConstraints(max_length=254)] | None = None
    meeting_link: Annotated[str, StringConstraints(max_length=500)] | None = None
    public_address: Annotated[str, StringConstraints(max_length=200)] | None = None
    public_phone: Annotated[str, StringConstraints(max_length=32)] | None = None
    public_email: Annotated[str, StringConstraints(max_length=254)] | None = None

    @field_validator("public_address")
    @classmethod
    def check_address(cls, value: str | None) -> str | None:
        """Accept an address of at least 3 characters, or an empty string to clear.

        Args:
            value: The submitted address.

        Returns:
            The address, or an empty string.

        Raises:
            TextRefusedError: If it breaks the name rule or is shorter than 3 characters once cleaned.
        """
        return clean_name(value, "public_address", 200, 3) if value else value

    @field_validator("public_phone")
    @classmethod
    def check_phone(cls, value: str | None) -> str | None:
        """Accept a phone number, or an empty string to clear.

        Args:
            value: The submitted phone number.

        Returns:
            The phone number, or an empty string.

        Raises:
            ValueError: If it is neither.
        """
        if value and not PHONE_PATTERN.match(value):
            raise ValueError("not a phone number")
        return value

    @field_validator("contact_email", "public_email")
    @classmethod
    def check_email(cls, value: str | None) -> str | None:
        """Accept a plausible address, or an empty string to clear.

        Args:
            value: The submitted address.

        Returns:
            The normalised address, or an empty string.

        Raises:
            TextRefusedError: If it breaks the email rule.
        """
        return clean_email(value, "owner_email") if value else value

    @field_validator("meeting_link")
    @classmethod
    def check_link(cls, value: str | None) -> str | None:
        """Accept an ``https://`` link without spaces, or an empty string to clear.

        Args:
            value: The submitted link.

        Returns:
            The link, or an empty string.

        Raises:
            ValueError: If it is neither.
        """
        if value and (not value.startswith("https://") or any(c.isspace() for c in value) or len(value) < 12):
            raise ValueError("not an https link")
        return value

    def changes(self) -> SettingsChanges:
        """List the fields to change. A sent-but-empty optional text field means clear.

        Returns:
            The changes.
        """
        sent = self.model_dump(exclude_unset=True)
        out: dict[str, Any] = {}
        for name, value in sent.items():
            if name in CLEARABLE_SETTINGS:
                out[name] = value or None
            elif value is not None:
                out[name] = value
        return SettingsChanges(**out)


def _clock(value: time) -> str:
    """Format a time of day as ``HH:MM``.

    Args:
        value: The time.

    Returns:
        The text.
    """
    return f"{value.hour:02d}:{value.minute:02d}"


def _booking_out(business: Business, booking: OwnerBooking) -> OwnerBookingOut:
    """Convert a booking for the response, in the business's time zone.

    Args:
        business: The business.
        booking: The booking.

    Returns:
        Its public form for the owner.
    """
    zone = business.zone
    local: datetime = booking.starts_at.astimezone(zone)
    minutes = local.hour * 60 + local.minute
    duration = int((booking.ends_at - booking.starts_at).total_seconds() // 60)
    return OwnerBookingOut(
        reference=booking.reference,
        status=booking.status,
        service=booking.service_slug,
        service_name=booking.service_name,
        date=local.date(),
        time=_clock(local.time()),
        label=session_label(minutes, duration),
        starts_at=local.isoformat(),
        ends_at=booking.ends_at.astimezone(zone).isoformat(),
        price_minor=booking.price_minor,
        customer_name=booking.customer_name,
        customer_email=booking.customer_email,
        customer_phone=booking.customer_phone,
        customer_note=booking.customer_note,
        created_at=booking.created_at.astimezone(zone).isoformat(),
        payment_status=booking.payment_status,
        added_by=booking.added_by,
        cancelled_by_name=booking.cancelled_by_name,
        hold_expires_at=booking.hold_expires_at.astimezone(zone).isoformat() if booking.hold_expires_at else None,
        payment_link_by=booking.payment_link_by,
        reminder_sent_at=booking.reminder_sent_at.astimezone(zone).isoformat() if booking.reminder_sent_at else None,
        reminder_failed=booking.reminder_failed,
        reminder_early_sent_at=(
            booking.reminder_early_sent_at.astimezone(zone).isoformat() if booking.reminder_early_sent_at else None
        ),
        reminder_early_failed=booking.reminder_early_failed,
    )


def _setup_out(state: SetupState) -> SetupOut:
    """Convert the set-up steps for the response.

    Args:
        state: The state.

    Returns:
        Its public form.
    """
    return SetupOut(
        services_checked=state.services_checked,
        hours_checked=state.hours_checked,
        link_shared=state.link_shared,
        hidden=state.hidden,
    )


class ReminderSampleBody(BaseModel):
    """The wording to show in a sample reminder, as typed, whether or not it is saved.

    Attributes:
        note: Up to 200 characters, one line, no links. Empty or missing means no note.
        heading: Up to 60 characters, same rules. Empty or missing means the standard heading.
        intro: Up to 200 characters, same rules. Empty or missing means the standard message.
    """

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    note: Annotated[str, StringConstraints(max_length=200)] | None = None
    heading: Annotated[str, StringConstraints(max_length=60)] | None = None
    intro: Annotated[str, StringConstraints(max_length=200)] | None = None

    @field_validator("heading")
    @classmethod
    def check_heading(cls, value: str | None) -> str | None:
        """Accept a heading that follows the text rules, or an empty one.

        Args:
            value: The submitted heading.

        Returns:
            The cleaned heading, or ``None`` when empty.

        Raises:
            TextRefusedError: If it has hidden characters or a link.
        """
        return clean_reminder_heading(value) if value else None

    @field_validator("intro")
    @classmethod
    def check_intro(cls, value: str | None) -> str | None:
        """Accept an opening message that follows the text rules, or an empty one.

        Args:
            value: The submitted message.

        Returns:
            The cleaned message, or ``None`` when empty.

        Raises:
            TextRefusedError: If it has hidden characters or a link.
        """
        return clean_reminder_intro(value) if value else None

    @field_validator("note")
    @classmethod
    def check_note(cls, value: str | None) -> str | None:
        """Accept a note that follows the text rules, or an empty one.

        Args:
            value: The submitted note.

        Returns:
            The cleaned note, or ``None`` when empty.

        Raises:
            TextRefusedError: If it has hidden characters or a link.
        """
        return clean_reminder_note(value) if value else None


class ReminderPreviewOut(BaseModel):
    """A sample reminder for the screen.

    Attributes:
        subject: The subject line.
        html: The HTML body. The screen shows it in a frame that runs no scripts.
    """

    subject: str
    html: str


class ReminderTestOut(BaseModel):
    """What happened to a test reminder.

    Attributes:
        status: ``sent``, ``skipped`` when email is not set up here, or ``failed``.
        to: The address it went to: the owner's own sign-in address.
    """

    status: Literal["sent", "skipped", "failed"]
    to: str


def _reminders_out(settings: ReminderSettings) -> RemindersOut:
    """Convert reminder settings for the response.

    Args:
        settings: The settings.

    Returns:
        Their public form.
    """
    return RemindersOut(
        early_allowed=settings.early_allowed,
        day_enabled=settings.day_enabled,
        early_enabled=settings.early_enabled,
        early_hours=settings.early_hours,
        note=settings.note,
        heading=settings.heading,
        intro=settings.intro,
    )


def _service_out(service: OwnerServiceRecord) -> ServiceRecordOut:
    """Convert a service for the response.

    Args:
        service: The service.

    Returns:
        Its public form for the owner.
    """
    return ServiceRecordOut(
        slug=service.slug,
        name=service.name,
        duration_minutes=service.duration_minutes,
        price_minor=service.price_minor,
        active=service.active,
        sort_order=service.sort_order,
        online=service.online,
    )


def _hours_out(blocks: list[HoursBlock]) -> HoursOut:
    """Convert working blocks for the response.

    Args:
        blocks: The blocks.

    Returns:
        Their public form.
    """
    return HoursOut(
        blocks=[HoursBlockBody(weekday=b.weekday, start=_clock(b.start), end=_clock(b.end)) for b in blocks]
    )


def _settings_out(settings: Settings) -> SettingsOut:
    """Convert settings for the response.

    Args:
        settings: The settings.

    Returns:
        Their public form.
    """
    return SettingsOut(
        name=settings.name,
        time_zone=settings.time_zone,
        currency=settings.currency,
        break_minutes=settings.break_minutes,
        notice_minutes=settings.notice_minutes,
        window_days=settings.window_days,
        cancel_cutoff_minutes=settings.cancel_cutoff_minutes,
        move_cutoff_minutes=settings.move_cutoff_minutes,
        contact_email=settings.contact_email,
        meeting_link=settings.meeting_link,
        public_address=settings.public_address,
        public_phone=settings.public_phone,
        public_email=settings.public_email,
    )


def _parse_time(value: str) -> time:
    """Parse a validated ``HH:MM`` time.

    Args:
        value: The time text, already validated.

    Returns:
        The time of day.
    """
    return time(int(value[:2]), int(value[3:]))


class PaymentsOut(BaseModel):
    """A business's payment set-up.

    Attributes:
        available: Online payments are offered on this platform at all.
        provider: The payment provider's name, or ``None`` when not available.
        connected: The business has an account with the provider.
        enabled: The account can take payments.
        online_allowed: The plan, or the trial, includes online payments.
        pay_online: The business offers online payment.
        pay_at_venue: The business offers payment at the venue.
    """

    available: bool
    provider: str | None
    connected: bool
    enabled: bool
    online_allowed: bool = False
    pay_online: bool = False
    pay_at_venue: bool = True


class PaymentOptionsBody(BaseModel):
    """How the business's customers may pay for paid services. Omitted fields are left as they are.

    Attributes:
        pay_online: Offer online payment.
        pay_at_venue: Offer payment at the venue.
    """

    model_config = ConfigDict(extra="forbid")

    pay_online: bool | None = None
    pay_at_venue: bool | None = None


class UpgradeBody(BaseModel):
    """The paid plan an owner upgrades to. The price is decided on the server.

    Attributes:
        plan: ``starter`` or ``pro``.
    """

    model_config = ConfigDict(extra="forbid")

    plan: Annotated[str, StringConstraints(pattern="^(starter|pro)$")]


def _payments_out(current: PaymentSettings) -> PaymentsOut:
    """Convert a payment set-up for the response.

    Args:
        current: The set-up.

    Returns:
        Its public form for the owner.
    """
    return PaymentsOut(
        available=True,
        provider=current.provider,
        connected=current.connected,
        enabled=current.enabled,
        online_allowed=current.online_allowed,
        pay_online=current.pay_online,
        pay_at_venue=current.pay_at_venue,
    )


class ConnectOut(BaseModel):
    """Where the owner completes their sign-up with the payment provider.

    Attributes:
        url: The provider's single-use link.
    """

    url: str


class CancelPlanOut(BaseModel):
    """What cancelling a plan refunds, or refunded. Worked out on the server.

    Attributes:
        refund_minor: The refund in minor units, ``0`` when nothing is owed.
        currency: Upper-case ISO 4217 code.
        unused_days: Whole days of the paid period that are not used.
    """

    refund_minor: int
    currency: str
    unused_days: int


class InvoiceOut(BaseModel):
    """One of the platform's invoices to the business for its plan.

    Attributes:
        number: The invoice number, or ``None``.
        created: When the invoice was created.
        amount_minor: The invoice total in minor units.
        currency: Upper-case ISO 4217 code.
        status: ``"paid"``, ``"open"``, ``"void"`` or ``"uncollectible"``.
        page_url: The provider's page for the invoice, or ``None``.
        pdf_url: The provider's PDF of the invoice, or ``None``.
    """

    number: str | None
    created: datetime
    amount_minor: int
    currency: str
    status: Literal["paid", "open", "void", "uncollectible"]
    page_url: str | None
    pdf_url: str | None


class InvoicesOut(BaseModel):
    """The business's plan invoices, newest first.

    Attributes:
        invoices: The invoices, at most 24.
    """

    invoices: list[InvoiceOut]


def _time_off_out(entries: list[TimeOff]) -> list[TimeOffOut]:
    """Convert days-off entries for the response.

    Args:
        entries: The entries.

    Returns:
        Their public form for the owner.
    """
    return [TimeOffOut(id=e.id, first_day=e.first_day, last_day=e.last_day, note=e.note) for e in entries]


def _membership_out(found: Membership) -> MembershipOut:
    """Convert a membership for the response.

    Args:
        found: The membership.

    Returns:
        Its public form for the owner.
    """
    return MembershipOut(
        slug=found.slug,
        name=found.name,
        role=found.role,
        display_name=found.display_name,
        plan=found.plan,
        plan_status=found.plan_status,
        trial_ends_at=found.trial_ends_at.isoformat() if found.trial_ends_at else None,
        online_payments=found.online_payments,
        plan_ends_at=found.plan_ends_at.isoformat() if found.plan_ends_at else None,
        time_zone=found.time_zone,
        trial_plan=found.trial_plan,
        permissions=team_routes.PermissionsOut(**found.permissions.model_dump()) if found.permissions else None,
        team_access=found.team_access,
    )


def build_router(
    verifier: Callable[[], TokenVerifier | None],
    backend: Callable[[], OwnerBackend | None],
    payments: Callable[[], PaymentsBackend | None] = lambda: None,
    billing: Callable[[], BillingBackend | None] = lambda: None,
    looks: Callable[[], LookBackend | None] = lambda: None,
    teams: Callable[[], TeamBackend | None] = lambda: None,
    google: Callable[[], google_routes.GoogleBackend | None] = lambda: None,
) -> APIRouter:
    """Build the owner routes.

    Args:
        verifier: Returns the token verifier, or ``None`` when sign-in is not configured.
        backend: Returns the owner service, or ``None`` when the database is not configured.
        payments: Returns the payment service, or ``None`` when online payments are not configured.
        billing: Returns the plan billing service, or ``None`` when paid plans cannot be billed.
        looks: Returns the booking page look service, or ``None`` when the database is not configured.
        teams: Returns the team service, or ``None`` when the database is not configured.
        google: Returns the Google connection service, or ``None`` when the database is not configured.

    Returns:
        The router, to be included in the API.
    """
    router = APIRouter(prefix="/owner")

    def account(authorization: Annotated[str | None, Header()] = None) -> str:
        """Verify the bearer token and give the account identifier.

        Args:
            authorization: The ``Authorization`` header.

        Returns:
            The account identifier.

        Raises:
            HTTPException: 503 when sign-in is not configured, 401 when the token is missing or invalid.
        """
        checker = verifier()
        if checker is None:
            raise HTTPException(status_code=503, detail="Sign-in is unavailable.")
        token = authorization[7:].strip() if authorization and authorization.startswith("Bearer ") else ""
        if not token:
            raise HTTPException(status_code=401, detail="Sign-in required.", headers={"WWW-Authenticate": "Bearer"})
        try:
            return checker.verify(token)
        except TokenError:
            raise HTTPException(
                status_code=401, detail="Sign-in required.", headers={"WWW-Authenticate": "Bearer"}
            ) from None

    Account = Annotated[str, Depends(account)]
    add_owner_routes(router, account, looks)

    def account_email(who: Account, authorization: Annotated[str | None, Header()] = None) -> str | None:
        """Read the signed-in account's address from the token that was just accepted.

        Args:
            who: The verified account; asking for it first means a bad token answers 401 as everywhere.
            authorization: The ``Authorization`` header.

        Returns:
            The address, or ``None``.
        """
        checker = verifier()
        token = authorization[7:].strip() if authorization and authorization.startswith("Bearer ") else ""
        if checker is None or not token:
            return None
        try:
            return checker.email(token)
        except TokenError:
            return None

    team_routes.add_owner_routes(router, account, account_email, teams)
    google_routes.add_owner_routes(router, account, google)

    def service() -> OwnerBackend:
        """Get the owner service, or answer 503 when there is none.

        Returns:
            The owner service.

        Raises:
            HTTPException: 503 when the database is not configured.
        """
        found = backend()
        if found is None:
            raise HTTPException(status_code=503, detail="The dashboard is unavailable.")
        return found

    def answer(call: Callable[[], T]) -> T:
        """Run an owner operation and turn its outcomes into HTTP answers.

        Args:
            call: The operation.

        Returns:
            Its result.

        Raises:
            HTTPException: 403 not allowed for this staff member, 404 not found, 409 conflict (including a refund
                that cannot be made automatically, and a time that is not open or was just taken),
                422 invalid change (including a way of paying that is not available, and an idempotency key used
                for a different request), 429 too many test emails, 503 database or payment provider unreachable.
        """
        try:
            return call()
        except PermissionDeniedError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from None
        except NotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from None
        except ConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from None
        except InvalidChangeError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None
        except TooManyRequestsError as exc:
            raise HTTPException(status_code=429, detail=str(exc)) from None
        except (InvalidSlotError, SlotTakenError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from None
        except (PaymentUnavailableError, IdempotencyKeyReuseError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None
        except RefundUnavailableError:
            raise HTTPException(
                status_code=409,
                detail="This booking was paid online and the refund can't be made automatically, "
                "so it has not been cancelled. Refund it with your payment provider first.",
            ) from None
        except DatabaseUnavailableError:
            raise HTTPException(status_code=503, detail="The dashboard is unavailable.") from None

    @router.get("/me", response_model=MeOut)
    def me(who: Account) -> MeOut:
        """List the businesses the signed-in account manages.

        Args:
            who: The verified account.

        Returns:
            The memberships.
        """
        found = answer(lambda: service().memberships(who))
        return MeOut(businesses=[_membership_out(m) for m in found])

    @router.post("/businesses", response_model=MembershipOut, status_code=201)
    def create_business(
        who: Account, body: NewBusinessBody, address: Annotated[str | None, Depends(account_email)]
    ) -> MembershipOut:
        """Create the signed-in account's business on the chosen plan.

        Args:
            who: The verified account.
            body: The sign-up details.
            address: The account's sign-in address, from its token.

        Returns:
            The new membership, on the free plan with its trial.
        """
        new = NewBusiness(
            name=body.name,
            business_type=body.business_type,
            business_type_other=body.business_type_other,
            owner_name=body.owner_name,
            plan=body.plan,
            contact_email=body.contact_email,
            region=body.region,
            trial_plan=body.trial_plan,
            account_email=address,
        )
        return _membership_out(answer(lambda: service().create_business(who, new)))

    @router.get("/businesses/{business}/bookings", response_model=BookingsOut)
    def bookings(
        who: Account,
        business: Slug,
        start: date,
        days: Annotated[int, Query(ge=1, le=MAX_DAYS_PER_REQUEST)] = 7,
    ) -> BookingsOut:
        """List bookings with customer details.

        Args:
            who: The verified account.
            business: Business slug.
            start: First local date.
            days: Number of days.

        Returns:
            The bookings.
        """
        found, items = answer(lambda: service().bookings(who, business, start, days))
        return BookingsOut(time_zone=found.time_zone, bookings=[_booking_out(found, item) for item in items])

    @router.get("/businesses/{business}/week-figures", response_model=WeekFiguresOut)
    def week_figures(who: Account, business: Slug) -> WeekFiguresOut:
        """Read this week's figures against last week's. Owner only.

        Args:
            who: The verified account.
            business: Business slug.

        Returns:
            The figures.
        """
        found = answer(lambda: service().week_figures(who, business))
        return WeekFiguresOut(**found.model_dump())

    @router.get("/businesses/{business}/email-usage", response_model=EmailUsage)
    def email_usage(who: Account, business: Slug) -> EmailUsage:
        """Read this month's customer emails against the plan's limit. Owner only.

        Args:
            who: The verified account.
            business: Business slug.

        Returns:
            The count against the limit.
        """
        return answer(lambda: service().email_usage(who, business))

    @router.get("/businesses/{business}/period-figures", response_model=PeriodFiguresOut)
    def period_figures(
        who: Account, business: Slug, weeks: Annotated[int, AfterValidator(_period_weeks), Query()] = 4
    ) -> PeriodFiguresOut:
        """Read the last complete weeks against the same number before them. Owner only.

        Args:
            who: The verified account.
            business: Business slug.
            weeks: The period's length.

        Returns:
            The figures.
        """
        found = answer(lambda: service().period_figures(who, business, weeks))
        return PeriodFiguresOut(**found.model_dump())

    @router.get("/businesses/{business}/customers", response_model=CustomersOut)
    def customers(who: Account, business: Slug) -> CustomersOut:
        """List the people who have booked with the business. Owner only.

        Args:
            who: The verified account.
            business: Business slug.

        Returns:
            The customers.
        """
        found = answer(lambda: service().customers(who, business))
        return CustomersOut(**found.model_dump())

    @router.get("/businesses/{business}/customers/{reference}", response_model=CustomerHistoryOut)
    def customer(
        who: Account, business: Slug, reference: Annotated[str, Path(pattern=r"^[A-Za-z0-9]{10}$")]
    ) -> CustomerHistoryOut:
        """Show one customer and their bookings. Owner only.

        Args:
            who: The verified account.
            business: Business slug.
            reference: One of the customer's bookings, any letter case.

        Returns:
            The customer and their bookings.
        """
        found, history = answer(lambda: service().customer(who, business, reference))
        return CustomerHistoryOut(
            customer=CustomerOut(**history.customer.model_dump()),
            currency=found.currency,
            bookings=[_booking_out(found, item) for item in history.bookings],
            more=history.more,
        )

    @router.get("/businesses/{business}/bookings/{reference}", response_model=OwnerBookingOut)
    def booking(
        who: Account, business: Slug, reference: Annotated[str, Path(pattern=r"^[A-Za-z0-9]{10}$")]
    ) -> OwnerBookingOut:
        """Find one booking by reference.

        Args:
            who: The verified account.
            business: Business slug.
            reference: Booking reference, any letter case.

        Returns:
            The booking with the customer's details.
        """
        found, item = answer(lambda: service().booking_by_reference(who, business, reference))
        return _booking_out(found, item)

    @router.post("/businesses/{business}/bookings/search", response_model=SearchOut)
    def search_bookings(who: Account, business: Slug, body: SearchBody) -> SearchOut:
        """Search all bookings, past and future, from typed text.

        Args:
            who: The verified account.
            business: Business slug.
            body: What the owner typed.

        Returns:
            What was understood and the bookings found.
        """
        found, result = answer(lambda: service().search_bookings(who, business, body.query))
        return SearchOut(
            time_zone=found.time_zone,
            understood=list(result.understood),
            bookings=[_booking_out(found, item) for item in result.bookings],
            more=result.more,
        )

    @router.get("/businesses/{business}/services", response_model=list[ServiceRecordOut])
    def list_services(who: Account, business: Slug) -> list[ServiceRecordOut]:
        """List all services, active or not.

        Args:
            who: The verified account.
            business: Business slug.

        Returns:
            The services.
        """
        return [_service_out(s) for s in answer(lambda: service().services(who, business))]

    @router.post("/businesses/{business}/services", response_model=ServiceRecordOut, status_code=201)
    def create_service(who: Account, business: Slug, body: ServiceCreateBody) -> ServiceRecordOut:
        """Add a service.

        Args:
            who: The verified account.
            business: Business slug.
            body: The new service.

        Returns:
            The stored service.
        """
        record = OwnerServiceRecord(
            slug=body.slug,
            name=body.name,
            duration_minutes=body.duration_minutes,
            price_minor=body.price_minor,
            active=body.active,
            sort_order=body.sort_order,
            online=body.online,
        )
        return _service_out(answer(lambda: service().create_service(who, business, record)))

    @router.patch("/businesses/{business}/services/{service_slug}", response_model=ServiceRecordOut)
    def update_service(
        who: Account, business: Slug, service_slug: ServiceSlug, body: ServiceUpdateBody
    ) -> ServiceRecordOut:
        """Change some fields of a service.

        Args:
            who: The verified account.
            business: Business slug.
            service_slug: Service slug.
            body: The changes.

        Returns:
            The updated service.
        """
        changes = ServiceChanges(**body.model_dump(exclude_none=True))
        return _service_out(answer(lambda: service().update_service(who, business, service_slug, changes)))

    @router.get("/businesses/{business}/hours", response_model=HoursOut)
    def get_hours(who: Account, business: Slug) -> HoursOut:
        """List the working blocks.

        Args:
            who: The verified account.
            business: Business slug.

        Returns:
            The blocks.
        """
        return _hours_out(answer(lambda: service().hours(who, business)))

    @router.put("/businesses/{business}/hours", response_model=HoursOut)
    def put_hours(who: Account, business: Slug, body: HoursBody) -> HoursOut:
        """Replace all working blocks.

        Args:
            who: The verified account.
            business: Business slug.
            body: The complete new set.

        Returns:
            The stored blocks.
        """
        blocks = [
            HoursBlock(weekday=b.weekday, start=_parse_time(b.start), end=_parse_time(b.end)) for b in body.blocks
        ]
        return _hours_out(answer(lambda: service().replace_hours(who, business, blocks)))

    @router.get("/businesses/{business}/time-off", response_model=TimeOffListOut)
    def get_time_off(who: Account, business: Slug) -> TimeOffListOut:
        """List the days off that are current or upcoming.

        Args:
            who: The verified account.
            business: Business slug.

        Returns:
            The entries.
        """
        return TimeOffListOut(entries=_time_off_out(answer(lambda: service().time_off(who, business))))

    @router.post("/businesses/{business}/time-off", response_model=TimeOffAddedOut, status_code=201)
    def post_time_off(who: Account, business: Slug, body: TimeOffBody) -> TimeOffAddedOut:
        """Close a run of whole days. Existing bookings are not changed; the answer says how many fall inside.

        Args:
            who: The verified account.
            business: Business slug.
            body: The days and an optional private note.

        Returns:
            The entries, and how many live bookings fall inside the new days off.
        """
        entries, affected = answer(
            lambda: service().add_time_off(
                who, business, body.first_day, body.last_day or body.first_day, body.note or None
            )
        )
        return TimeOffAddedOut(entries=_time_off_out(entries), bookings_affected=affected)

    @router.post("/businesses/{business}/time-off/{entry}/remove", response_model=TimeOffListOut)
    def remove_time_off(
        who: Account, business: Slug, entry: Annotated[str, Path(pattern=r"^[0-9a-fA-F-]{36}$")]
    ) -> TimeOffListOut:
        """Remove one days-off entry, which opens those days again.

        This is a POST because the API's cross-origin rules allow GET, POST, PUT and PATCH only.

        Args:
            who: The verified account.
            business: Business slug.
            entry: The entry identifier.

        Returns:
            The entries that remain.
        """
        return TimeOffListOut(entries=_time_off_out(answer(lambda: service().remove_time_off(who, business, entry))))

    @router.get("/businesses/{business}/setup", response_model=SetupOut)
    def get_setup(who: Account, business: Slug) -> SetupOut:
        """Read the set-up steps.

        Args:
            who: The verified account.
            business: Business slug.

        Returns:
            The state.
        """
        return _setup_out(answer(lambda: service().setup_state(who, business)))

    @router.patch("/businesses/{business}/setup", response_model=SetupOut)
    def patch_setup(who: Account, business: Slug, body: SetupBody) -> SetupOut:
        """Record confirmed set-up steps, or put the set-up box away.

        Args:
            who: The verified account.
            business: Business slug.
            body: The changes.

        Returns:
            The updated state.
        """
        changes = body.changes()
        return _setup_out(answer(lambda: service().update_setup_state(who, business, changes)))

    @router.get("/businesses/{business}/reminders", response_model=RemindersOut)
    def get_reminders(who: Account, business: Slug) -> RemindersOut:
        """Read the reminder settings.

        Args:
            who: The verified account.
            business: Business slug.

        Returns:
            The settings.
        """
        return _reminders_out(answer(lambda: service().reminder_settings(who, business)))

    @router.patch("/businesses/{business}/reminders", response_model=RemindersOut)
    def patch_reminders(who: Account, business: Slug, body: RemindersBody) -> RemindersOut:
        """Change some reminder settings.

        Args:
            who: The verified account.
            business: Business slug.
            body: The changes.

        Returns:
            The updated settings.
        """
        changes = body.changes()
        return _reminders_out(answer(lambda: service().update_reminder_settings(who, business, changes)))

    @router.post("/businesses/{business}/reminders/preview", response_model=ReminderPreviewOut)
    def post_reminder_preview(who: Account, business: Slug, body: ReminderSampleBody) -> ReminderPreviewOut:
        """Show the reminder customers get, for a made-up booking, with the wording as typed.

        Args:
            who: The verified account.
            business: Business slug.
            body: The wording to show.

        Returns:
            The subject and HTML of the sample reminder.
        """
        shown = answer(lambda: service().preview_reminder(who, business, body.note, body.heading, body.intro))
        return ReminderPreviewOut(subject=shown.subject, html=shown.html)

    @router.post("/businesses/{business}/reminders/test", response_model=ReminderTestOut)
    def post_reminder_test(
        who: Account, business: Slug, body: ReminderSampleBody, email: Annotated[str | None, Depends(account_email)]
    ) -> ReminderTestOut:
        """Email the sample reminder to the signed-in owner's own address, never to an address in the request.

        Args:
            who: The verified account.
            business: Business slug.
            body: The wording to show.
            email: The address on the verified token.

        Returns:
            What happened, and where it went.

        Raises:
            HTTPException: 422 when the sign-in has no email address.
        """
        if not email:
            raise HTTPException(status_code=422, detail="Your sign-in has no email address to send a test to.")
        status = answer(lambda: service().send_reminder_test(who, business, email, body.note, body.heading, body.intro))
        if status == "sent":
            return ReminderTestOut(status="sent", to=email)
        return ReminderTestOut(status="skipped" if status == "skipped" else "failed", to=email)

    @router.get("/businesses/{business}/settings", response_model=SettingsOut)
    def get_settings(who: Account, business: Slug) -> SettingsOut:
        """Read the booking settings.

        Args:
            who: The verified account.
            business: Business slug.

        Returns:
            The settings.
        """
        return _settings_out(answer(lambda: service().settings(who, business)))

    @router.patch("/businesses/{business}/settings", response_model=SettingsOut)
    def patch_settings(who: Account, business: Slug, body: SettingsBody) -> SettingsOut:
        """Change some booking settings.

        Args:
            who: The verified account.
            business: Business slug.
            body: The changes.

        Returns:
            The updated settings.
        """
        changes = body.changes()
        return _settings_out(answer(lambda: service().update_settings(who, business, changes)))

    @router.get("/businesses/{business}/open-times", response_model=OpenTimesOut)
    def open_times(
        who: Account,
        business: Slug,
        service_slug: Annotated[str, Query(alias="service", pattern=SERVICE_SLUG_PATTERN)],
        start: date,
        days: Annotated[int, Query(ge=1, le=MAX_DAYS_PER_REQUEST)] = 7,
    ) -> OpenTimesOut:
        """List the sessions the business may book a customer into: no notice period or booking window.

        Args:
            who: The verified account.
            business: Business slug.
            service_slug: The service.
            start: First local date.
            days: Number of days.

        Returns:
            The open days with their sessions.
        """
        found, offered, open_days = answer(lambda: service().open_times(who, business, service_slug, start, days))
        return OpenTimesOut(
            service=offered.slug,
            duration_minutes=offered.duration_minutes,
            price_minor=offered.price_minor,
            time_zone=found.time_zone,
            days=[DayOut(date=day.date, slots=[_slot_out(slot) for slot in day.slots]) for day in open_days],
            pay_options=list(found.payment_options),
        )

    @router.post("/businesses/{business}/bookings", response_model=OwnerBookingOut, status_code=201)
    def add_booking(
        who: Account, business: Slug, body: AddBookingBody, idempotency_key: IdempotencyKey = None
    ) -> OwnerBookingOut:
        """Add a booking for a customer. The customer gets the usual confirmation email, or for a payment link
        (``pay`` is ``online``) an email with the link, and the confirmation once they pay.

        With an ``Idempotency-Key`` header, a repeat of the same request returns the booking already made.

        Args:
            who: The verified account.
            business: Business slug.
            body: The booking.
            idempotency_key: The optional key for this attempt.

        Returns:
            The new booking.
        """
        request = BookingRequest(
            service=body.service,
            date=body.date,
            time=body.time,
            name=body.name,
            email=body.email,
            phone=body.phone,
            note=body.note,
            pay=body.pay,
            idempotency_key=idempotency_key,
        )
        found, item = answer(lambda: service().add_booking(who, business, request))
        return _booking_out(found, item)

    @router.post("/businesses/{business}/bookings/{reference}/move", response_model=OwnerBookingOut)
    def move_booking(
        who: Account,
        business: Slug,
        reference: Annotated[str, Path(pattern=r"^[A-Za-z0-9]{10}$")],
        body: MoveBody,
    ) -> OwnerBookingOut:
        """Move a booking to another open session. The customer is emailed the new time.

        Args:
            who: The verified account.
            business: Business slug.
            reference: Booking reference.
            body: The new date and time.

        Returns:
            The booking after the move.
        """
        found, item = answer(lambda: service().move_booking(who, business, reference, body.date, body.time))
        return _booking_out(found, item)

    @router.post("/businesses/{business}/bookings/{reference}/cancel", response_model=OwnerBookingOut)
    def cancel_booking(
        who: Account, business: Slug, reference: Annotated[str, Path(pattern=r"^[A-Za-z0-9]{10}$")]
    ) -> OwnerBookingOut:
        """Cancel a booking on the business's behalf. The customer is emailed.

        Args:
            who: The verified account.
            business: Business slug.
            reference: Booking reference.

        Returns:
            The booking after the change.
        """
        try:
            found, item = answer(lambda: service().cancel_booking(who, business, reference))
        except ProviderUnavailableError:
            raise HTTPException(
                status_code=503,
                detail="We couldn't cancel this just now, so nothing has changed. Please try again in a moment.",
            ) from None
        return _booking_out(found, item)

    def payment_answer(call: Callable[[], T]) -> T:
        """Run a payment or plan operation and turn its outcomes into HTTP answers.

        Args:
            call: The operation.

        Returns:
            Its result.

        Raises:
            HTTPException: 403 when the plan does not include it, 422 for options that are not allowed, 503
                when the provider cannot be reached, and the owner answers for everything else.
        """
        try:
            return answer(call)
        except PlanRequiredError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from None
        except InvalidOptionsError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None
        except ProviderUnavailableError:
            raise HTTPException(status_code=503, detail="Payments are unavailable right now.") from None

    def require_payments() -> PaymentsBackend:
        """Get the payment service, or answer 503 when there is none.

        Returns:
            The payment service.

        Raises:
            HTTPException: 503 when online payments are not configured here.
        """
        found = payments()
        if found is None:
            raise HTTPException(status_code=503, detail="Online payments are not available yet.")
        return found

    @router.get("/businesses/{business}/payments", response_model=PaymentsOut)
    def get_payments(who: Account, business: Slug) -> PaymentsOut:
        """Read the business's payment set-up, refreshed from the provider.

        Args:
            who: The verified account.
            business: Business slug.

        Returns:
            The set-up. ``available`` is ``False`` when online payments are not configured here.
        """
        found = payments()
        if found is None:
            service()
            return PaymentsOut(available=False, provider=None, connected=False, enabled=False)
        return _payments_out(payment_answer(lambda: found.settings(who, business)))

    @router.patch("/businesses/{business}/payments", response_model=PaymentsOut)
    def patch_payments(who: Account, business: Slug, body: PaymentOptionsBody) -> PaymentsOut:
        """Choose how the business's customers pay: online, at the venue, or both.

        Args:
            who: The verified account.
            business: Business slug.
            body: The choices to change.

        Returns:
            The set-up after the change.
        """
        found = require_payments()
        return _payments_out(
            payment_answer(lambda: found.set_options(who, business, body.pay_online, body.pay_at_venue))
        )

    @router.post("/businesses/{business}/payments/connect", response_model=ConnectOut)
    def connect_payments(who: Account, business: Slug) -> ConnectOut:
        """Start or continue the business's sign-up with the payment provider. Needs Starter, Pro or the trial.

        Args:
            who: The verified account.
            business: Business slug.

        Returns:
            The provider's link. The page sends the owner there.
        """
        found = require_payments()
        return ConnectOut(url=payment_answer(lambda: found.connect(who, business)))

    def require_billing() -> BillingBackend:
        """Get the billing service, or answer 503 when there is none.

        Returns:
            The billing service.

        Raises:
            HTTPException: 503 when paid plans cannot be billed here.
        """
        found = billing()
        if found is None:
            raise HTTPException(status_code=503, detail="Paid plans are not available yet.")
        return found

    @router.post("/businesses/{business}/billing/upgrade", response_model=ConnectOut)
    def plan_upgrade(who: Account, business: Slug, body: UpgradeBody) -> ConnectOut:
        """Start the payment that upgrades a free business, on its trial or not, to a paid plan.

        Args:
            who: The verified account.
            business: Business slug.
            body: The plan wanted.

        Returns:
            The provider's checkout link.
        """
        found = require_billing()
        return ConnectOut(url=payment_answer(lambda: found.upgrade(who, business, body.plan)))

    @router.post("/businesses/{business}/billing/portal", response_model=ConnectOut)
    def plan_portal(who: Account, business: Slug) -> ConnectOut:
        """Open the provider's page where the business changes or cancels its plan and updates its card.

        Args:
            who: The verified account.
            business: Business slug.

        Returns:
            The provider's link.
        """
        found = require_billing()
        return ConnectOut(url=payment_answer(lambda: found.portal(who, business)))

    @router.get("/businesses/{business}/billing/invoices", response_model=InvoicesOut)
    def plan_invoices(who: Account, business: Slug) -> InvoicesOut:
        """List the platform's invoices to the business for its plan, newest first. Owner only.

        Args:
            who: The verified account.
            business: Business slug.

        Returns:
            The invoices, with the provider's page and PDF links.
        """
        found = require_billing()
        listed = payment_answer(lambda: found.invoices(who, business))
        return InvoicesOut(invoices=[InvoiceOut(**invoice.model_dump()) for invoice in listed])

    @router.get("/businesses/{business}/billing/cancel-quote", response_model=CancelPlanOut)
    def plan_cancel_quote(who: Account, business: Slug) -> CancelPlanOut:
        """Show what cancelling the plan now would refund, without changing anything.

        Args:
            who: The verified account.
            business: Business slug.

        Returns:
            The refund and the unused days.
        """
        found = require_billing()
        quote = payment_answer(lambda: found.cancel_quote(who, business))
        return CancelPlanOut(refund_minor=quote.refund_minor, currency=quote.currency, unused_days=quote.unused_days)

    @router.post("/businesses/{business}/billing/cancel", response_model=CancelPlanOut)
    def plan_cancel(who: Account, business: Slug) -> CancelPlanOut:
        """Cancel the paid plan at once, refund the unused days and move the business to the free plan.

        The amount is worked out on the server; the request carries none.

        Args:
            who: The verified account.
            business: Business slug.

        Returns:
            What was refunded.
        """
        found = require_billing()
        refunded = payment_answer(lambda: found.cancel_plan(who, business))
        return CancelPlanOut(
            refund_minor=refunded.refund_minor, currency=refunded.currency, unused_days=refunded.unused_days
        )

    return router
