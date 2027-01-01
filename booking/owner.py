"""The owner side of the booking service: what a signed-in owner may see and change.

Trust path: ``api -> booking.owner -> postgres.Database -> PostgreSQL``.

Every operation starts from an account identifier that the API has already verified, and a business
slug. :meth:`OwnerService._member_business` joins the two through ``business_members``; when the account
does not manage the business, the answer is :class:`booking.service.NotFoundError`, exactly as for a
business that does not exist, so the routes reveal nothing about other businesses.

Customer details leave the database only through this module, and only to a member of the business.
"""

import logging
import re
import secrets
import uuid
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime, time, timedelta
from typing import Annotated, Any, Literal
from zoneinfo import ZoneInfo

import psycopg
from psycopg import errors
from pydantic import BaseModel, Field, StringConstraints, model_validator

from booking.availability import normalize_break, time_to_minutes
from booking.caps import EmailUsage, read_usage
from booking.links import CustomerLinks
from booking.refunds import refund_paid_booking
from booking.reminders import MAX_ATTEMPTS
from booking.search import read_query
from booking.service import (
    PAID_PLANS,
    TRIAL_DAYS,
    BookingError,
    BookingNotifier,
    BookingRequest,
    BookingService,
    Business,
    DayAvailability,
    InvalidSlotError,
    NotFoundError,
    Service,
    SlotTakenError,
    online_payments_allowed,
    release_expired_holds,
    wait_for_days_off,
)
from contracts import (
    PHONE_PATTERN,
    STRICT,
    AwareDatetime,
    BookingStatus,
    BreakMinutes,
    BusinessName,
    BusinessSlug,
    Currency,
    CutoffMinutes,
    DisplayName,
    DurationMinutes,
    MeetingLink,
    NoticeMinutes,
    OwnerAddress,
    OwnerBusinessName,
    OwnerBusinessType,
    OwnerEmail,
    OwnerName,
    OwnerReminderHeading,
    OwnerReminderIntro,
    OwnerReminderNote,
    PaymentStatus,
    Plan,
    PlanStatus,
    PriceMinor,
    Reference,
    ReminderEarlyHours,
    Role,
    ServiceName,
    ServiceSlug,
    SortOrder,
    StoredAddress,
    StoredEmail,
    StoredLink,
    StoredPhone,
    StoredReminderHeading,
    StoredReminderIntro,
    StoredReminderNote,
    TimeZoneName,
    TrialPlan,
    Weekday,
    WindowDays,
    from_row,
)
from payments.base import AccountPayments, BookingRefunds, ProviderUnavailableError
from postgres import Database, set_business

LOGGER = logging.getLogger(__name__)

MAX_DAYS_PER_REQUEST = 62
"""The most days one bookings request may cover."""

MAX_SEARCH_RESULTS = 50
"""The most bookings one search returns."""

MAX_BLOCKS = 50
"""The most working blocks a business may have across the week."""

MAX_TIME_OFF = 100
"""The most days-off entries, current or upcoming, a business may have."""

MAX_TIME_OFF_DAYS = 366
"""The longest run of days one days-off entry may cover, both ends included."""

MAX_TIME_OFF_NOTE = 100
"""The longest private note on a days-off entry."""

REFERENCE_PATTERN = re.compile(r"^[A-Z0-9]{10}$")

BUSINESS_TYPES = (
    "barbershop",
    "car_wash",
    "clinic",
    "consulting",
    "education",
    "events",
    "spa",
    "photographer",
    "salon",
    "fitness",
    "other",
)
"""The kinds of business an owner can choose at sign-up. Matches the database check."""

PLANS = ("free", "starter", "pro")
"""Every plan. Matches the database check."""

SIGNUP_PLANS = ("free",)
"""Plans a business can start on. A paid plan is chosen later; at sign-up it can only be tried."""

PLAN_PRICES = {"starter": ("Starter", 900), "pro": ("Pro", 2900)}
"""``plan -> (display name, monthly price in pence)`` for the paid plans. Test placeholders until the real
plans and prices are decided. Every paid plan currently includes the same features as the free plan."""

PLAN_CURRENCY = "GBP"
"""The currency plans are billed in, whatever the business's own currency: prices are set in pounds only.
Provisional: may change once plan pricing for other regions is decided."""

REGIONS = {
    "uk": ("Europe/London", "GBP"),
    "ae": ("Asia/Dubai", "AED"),
    "sa": ("Asia/Riyadh", "SAR"),
    "qa": ("Asia/Qatar", "QAR"),
}
"""``region -> (IANA time zone, ISO 4217 currency)`` a business can be set up in. Both are fixed at sign-up:
bookings store amounts without a currency, and payments are checked against the business's currency, so
changing either later needs a planned move-over. Provisional: the list of regions may change; keep it in
step with ``NewBusinessBody.region`` in ``api/owner.py`` and the region choices on the sign-up and set-up pages."""

BUSINESS_TYPE_PATTERN = "^(" + "|".join(BUSINESS_TYPES) + ")$"
"""The business types as a pattern, for the sign-up record and the API."""

REGION_PATTERN = "^(" + "|".join(REGIONS) + ")$"
"""The regions as a pattern, for the sign-up record and the API."""

DEFAULT_HOURS = [(weekday, time(9, 0), time(17, 0)) for weekday in range(1, 6)]
"""Monday to Friday, 09:00 to 17:00, for a new business."""

DEFAULT_SERVICE = ("intro", "Introductory call", 30, 0)
"""``(slug, name, minutes, price)`` of the one free service a new business starts with."""


def slugify(name: str) -> str:
    """Turn a company name into a business slug.

    Args:
        name: The company name.

    Returns:
        Lower-case letters, digits and single hyphens, 3 to 40 characters. Falls back to ``business``.
    """
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:40].strip("-")
    return slug if len(slug) >= 3 else "business"


class ConflictError(BookingError):
    """The change would clash with existing data, such as a service identifier already in use."""


class InvalidChangeError(BookingError):
    """The change is well formed but not allowed, such as a working block that ends before it starts."""


class TooManyRequestsError(BookingError):
    """The business has done this too often lately, such as sending test emails."""


class PermissionDeniedError(BookingError):
    """The account belongs to the business but may not do this."""


class StaffPermissions(BaseModel):
    """What the owner has switched on for one staff member. Every switch starts off.

    Attributes:
        add_bookings: May add a booking for a customer, and move one.
        cancel_refund: May cancel a booking. A booking paid online is refunded in full.
        request_payment: May send a customer a link to pay an added booking online.
        manage_days_off: May add and remove days off.
    """

    model_config = STRICT

    add_bookings: bool = False
    cancel_refund: bool = False
    request_payment: bool = False
    manage_days_off: bool = False


class Actor(BaseModel):
    """Who is acting on a business.

    Attributes:
        user_id: The sign-in account identifier.
        role: ``owner`` or ``staff``.
        name: The name shown beside what they did.
        permissions: The staff member's switches. Every switch is on for an owner.
    """

    model_config = STRICT

    user_id: str
    role: Role
    name: DisplayName
    permissions: StaffPermissions


Need = Literal["owner", "view", "add_bookings", "cancel_refund", "request_payment", "days_off"]
"""What an operation needs: ``owner`` only, anyone on the team (``view``), or one of the staff switches."""

_PERMISSION_FIELD = {
    "add_bookings": "add_bookings",
    "cancel_refund": "cancel_refund",
    "request_payment": "request_payment",
    "days_off": "manage_days_off",
}

OWNER_NAME = "Owner"
"""The name shown for an owner who gave none at sign-up."""


def team_access_allowed(plan: str, trial_plan: str | None, trial_ends_at: datetime | None, now: datetime) -> bool:
    """Decide whether a business's plan includes staff accounts.

    Args:
        plan: The business's plan.
        trial_plan: The paid plan its trial is of, or ``None``.
        trial_ends_at: When its trial ends, or ``None``.
        now: The current instant.

    Returns:
        ``True`` on the Pro plan (also while a renewal is overdue) or during a Pro trial.
    """
    if plan == "pro":
        return True
    return plan == "free" and trial_plan == "pro" and trial_ends_at is not None and trial_ends_at > now


class Membership(BaseModel):
    """A business an account may manage.

    Attributes:
        slug: The business's public identifier.
        name: Display name.
        role: The account's role, currently always ``owner``.
        display_name: The owner's name as given at sign-up, or ``None``. Private to the dashboard.
        plan: ``free``, ``starter`` or ``pro``.
        plan_status: ``active``, or ``past_due`` when a renewal failed.
        trial_ends_at: When the business's trial ends, or ``None``.
        online_payments: The plan, or the trial, includes online payments now.
        plan_ends_at: When a cancelled paid plan ends, or ``None``.
        time_zone: The business's IANA time zone, which the owner screens show its dates in.
        trial_plan: The paid plan the trial is of, or ``None`` when the business started without a trial.
        permissions: A staff member's switches, or ``None`` for an owner, who may do everything.
        team_access: The plan includes staff accounts now. Always ``True`` for an owner.
    """

    model_config = STRICT

    slug: BusinessSlug
    name: BusinessName
    role: Role
    display_name: DisplayName | None = None
    plan: Plan = "free"
    plan_status: PlanStatus = "active"
    trial_ends_at: AwareDatetime | None = None
    online_payments: bool = False
    plan_ends_at: AwareDatetime | None = None
    time_zone: TimeZoneName = "Europe/London"
    trial_plan: TrialPlan | None = None
    permissions: StaffPermissions | None = None
    team_access: bool = True


class NewBusiness(BaseModel):
    """What an owner gives at sign-up to create their business. The text rules apply: this is input.

    Attributes:
        name: Company name, shown to customers.
        business_type: One of :data:`BUSINESS_TYPES`.
        business_type_other: A short description when the type is ``other``, else ``None``.
        owner_name: The owner's name. Private.
        plan: One of :data:`SIGNUP_PLANS`.
        contact_email: Where booking emails go, or ``None``.
        region: One of :data:`REGIONS`; sets the business's time zone and currency.
        trial_plan: The paid plan to try for :data:`booking.service.TRIAL_DAYS` days, or ``None`` to start on the
            free plan without a trial.
        account_email: The owner's sign-in address, from the verified sign-in token, or ``None``. Trial emails go
            there.
    """

    model_config = STRICT

    name: OwnerBusinessName
    business_type: Annotated[str, StringConstraints(pattern=BUSINESS_TYPE_PATTERN)]
    business_type_other: OwnerBusinessType | None = None
    owner_name: OwnerName
    plan: Plan = "free"
    contact_email: OwnerEmail | None = None
    region: Annotated[str, StringConstraints(pattern=REGION_PATTERN)] = "uk"
    trial_plan: TrialPlan | None = "starter"
    account_email: StoredEmail | None = None


class OwnerBooking(BaseModel):
    """A booking with the customer's details, for the business's own staff.

    Attributes:
        reference: Public booking reference.
        status: ``confirmed``, ``cancelled``, ``pending_payment`` (held while the customer pays) or
            ``expired`` (only listed when a payment arrived after its hold ran out and its automatic refund failed,
            so it needs a refund).
        service_slug: The booked service's identifier.
        service_name: The booked service's name.
        starts_at: Start, aware.
        ends_at: End, aware.
        price_minor: Price charged, in minor units.
        customer_name: Customer name.
        customer_email: Customer email.
        customer_phone: Customer phone, if given.
        customer_note: Customer's note, if given.
        created_at: When the booking was made.
        payment_status: ``not_required``, ``awaiting``, ``paid`` or ``refunded``.
        added_by: The name of the owner or staff member who added the booking, or ``None`` when the customer
            booked it. ``(removed)`` follows the name of someone no longer on the team.
        cancelled_by_name: The name of the owner or staff member who cancelled it, or ``None``.
        hold_expires_at: When an unpaid hold runs out, while the booking waits for its payment; else ``None``.
        payment_link_by: The name of the owner or staff member who sent the customer a payment link, or ``None``.
        reminder_sent_at: When the email provider accepted the 24-hour reminder for the booking's current time, or
            ``None`` when it has not been sent.
        reminder_failed: The 24-hour reminder could not be sent, and will not be tried again.
        reminder_early_sent_at: The same for the earlier reminder.
        reminder_early_failed: The same for the earlier reminder.
    """

    model_config = STRICT

    reference: Reference
    status: BookingStatus
    service_slug: ServiceSlug
    service_name: ServiceName
    starts_at: AwareDatetime
    ends_at: AwareDatetime
    price_minor: Annotated[int, Field(ge=0)]
    customer_name: Annotated[str, StringConstraints(min_length=1, max_length=100)]
    customer_email: StoredEmail
    customer_phone: StoredPhone | None
    customer_note: Annotated[str, StringConstraints(max_length=1000)] | None
    created_at: AwareDatetime
    payment_status: PaymentStatus = "not_required"
    added_by: Annotated[str, StringConstraints(max_length=120)] | None = None
    cancelled_by_name: Annotated[str, StringConstraints(max_length=120)] | None = None
    hold_expires_at: AwareDatetime | None = None
    payment_link_by: Annotated[str, StringConstraints(max_length=100)] | None = None
    reminder_sent_at: AwareDatetime | None = None
    reminder_failed: bool = False
    reminder_early_sent_at: AwareDatetime | None = None
    reminder_early_failed: bool = False


class OwnerServiceRecord(BaseModel):
    """A service as the owner manages it, including inactive ones.

    Attributes:
        slug: Public identifier.
        name: Display name.
        duration_minutes: Session length.
        price_minor: Price in minor units.
        active: Whether customers can see and book it.
        sort_order: Display position.
        online: Whether the service is held in an online meeting.
    """

    model_config = STRICT

    slug: ServiceSlug
    name: ServiceName
    duration_minutes: DurationMinutes
    price_minor: PriceMinor
    active: bool
    sort_order: SortOrder
    online: bool = False


class ServiceChanges(BaseModel):
    """Changes to a service. A field left as ``None`` is not changed.

    Attributes:
        name: Display name.
        duration_minutes: Session length.
        price_minor: Price in minor units.
        active: Whether customers can see and book it.
        sort_order: Display position.
        online: Whether the service is held in an online meeting.
    """

    model_config = STRICT

    name: ServiceName | None = None
    duration_minutes: DurationMinutes | None = None
    price_minor: PriceMinor | None = None
    active: bool | None = None
    sort_order: SortOrder | None = None
    online: bool | None = None


class HoursBlock(BaseModel):
    """One working block.

    Attributes:
        weekday: 0 = Sunday ... 6 = Saturday.
        start: Local start time.
        end: Local end time, after ``start``. Checked by :meth:`OwnerService.replace_hours`, which answers a
            clear error, rather than here.
    """

    model_config = STRICT

    weekday: Weekday
    start: time
    end: time


class TimeOff(BaseModel):
    """A run of whole local days the business is closed, on top of its weekly hours.

    Attributes:
        id: The entry's identifier.
        first_day: First closed local date.
        last_day: Last closed local date, both ends included.
        note: A private note for the owner, or ``None``.
    """

    model_config = STRICT

    id: Annotated[str, StringConstraints(min_length=1)]
    first_day: date
    last_day: date
    note: Annotated[str, StringConstraints(max_length=100)] | None = None

    @model_validator(mode="after")
    def check_range(self) -> "TimeOff":
        """Refuse a run that ends before it starts or is longer than the database allows.

        Returns:
            The entry.

        Raises:
            ValueError: If ``last_day`` is before ``first_day``, or more than 365 days after it.
        """
        if not 0 <= (self.last_day - self.first_day).days <= 365:
            raise ValueError("last_day must be 0 to 365 days after first_day")
        return self


class Settings(BaseModel):
    """The business's booking settings.

    Attributes:
        name: Display name.
        time_zone: IANA time zone. Read-only here.
        currency: ISO 4217 code. Read-only here.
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

    model_config = STRICT

    name: BusinessName
    time_zone: TimeZoneName
    currency: Currency
    break_minutes: BreakMinutes
    notice_minutes: NoticeMinutes
    window_days: WindowDays
    cancel_cutoff_minutes: CutoffMinutes = 1440
    move_cutoff_minutes: CutoffMinutes = 1440
    contact_email: StoredEmail | None = None
    meeting_link: StoredLink | None = None
    public_address: StoredAddress | None = None
    public_phone: StoredPhone | None = None
    public_email: StoredEmail | None = None


CLEARABLE_SETTINGS = ("contact_email", "meeting_link", "public_address", "public_phone", "public_email")
"""The settings an owner may clear by giving ``None``."""


class SettingsChanges(BaseModel):
    """Changes to the booking settings. The text rules apply: this is input.

    Only the fields given are changed. A field given as ``None`` is cleared; only :data:`CLEARABLE_SETTINGS` may
    be cleared.

    Attributes:
        name: Display name.
        break_minutes: Break between sessions.
        notice_minutes: How long before a session it may still be booked.
        window_days: How many days ahead, counting today, are open for booking.
        cancel_cutoff_minutes: How long before a session a customer may still cancel online.
        move_cutoff_minutes: How long before a session a customer may still move it online.
        contact_email: Where the business receives booking emails.
        meeting_link: A link included in customer emails.
        public_address: Address shown to customers.
        public_phone: Phone shown to customers.
        public_email: Email shown to customers.
    """

    model_config = STRICT

    name: OwnerBusinessName | None = None
    break_minutes: BreakMinutes | None = None
    notice_minutes: NoticeMinutes | None = None
    window_days: WindowDays | None = None
    cancel_cutoff_minutes: CutoffMinutes | None = None
    move_cutoff_minutes: CutoffMinutes | None = None
    contact_email: OwnerEmail | None = None
    meeting_link: MeetingLink | None = None
    public_address: OwnerAddress | None = None
    public_phone: Annotated[str, StringConstraints(pattern=PHONE_PATTERN)] | None = None
    public_email: OwnerEmail | None = None

    @model_validator(mode="after")
    def check_clearing(self) -> "SettingsChanges":
        """Refuse ``None`` for a setting that cannot be cleared.

        Returns:
            The changes.

        Raises:
            ValueError: If a setting outside :data:`CLEARABLE_SETTINGS` is given as ``None``.
        """
        for name in sorted(self.model_fields_set - set(CLEARABLE_SETTINGS)):
            if getattr(self, name) is None:
                raise ValueError(f"{name} cannot be cleared")
        return self

    def values(self) -> dict[str, Any]:
        """List the fields given, in field order.

        Returns:
            Field name to new value; ``None`` clears.
        """
        return {name: getattr(self, name) for name in type(self).model_fields if name in self.model_fields_set}


_BOOKING_COLUMNS = (
    "b.reference, b.status, s.slug, s.name, b.starts_at, b.ends_at, b.price_minor, b.customer_name, "
    "b.customer_email, b.customer_phone, b.customer_note, b.created_at, b.payment_status, "
    "(b.created_by_name || CASE WHEN b.created_by IS NOT NULL AND NOT EXISTS (SELECT 1 FROM business_members m "
    "WHERE m.user_id = b.created_by AND m.business_id = b.business_id) THEN ' (removed)' ELSE '' END), "
    "(b.cancelled_by_name || CASE WHEN b.cancelled_by_user IS NOT NULL AND NOT EXISTS (SELECT 1 FROM "
    "business_members m WHERE m.user_id = b.cancelled_by_user AND m.business_id = b.business_id) "
    "THEN ' (removed)' ELSE '' END), "
    "CASE WHEN b.status = 'pending_payment' THEN b.hold_expires_at END, b.payment_link_by_name, "
    "CASE WHEN b.reminder_starts_at = b.starts_at THEN b.reminder_sent_at END, "
    f"(b.reminder_attempts >= {MAX_ATTEMPTS} AND b.reminder_starts_at IS DISTINCT FROM b.starts_at), "
    "CASE WHEN b.reminder_early_starts_at = b.starts_at THEN b.reminder_early_sent_at END, "
    f"(b.reminder_early_attempts >= {MAX_ATTEMPTS} AND b.reminder_early_starts_at IS DISTINCT FROM b.starts_at)"
)
"""The columns of an owner's booking, in the order of :class:`OwnerBooking`. A reminder counts as sent only for
the booking's current start, because a move leaves the old send time behind. It counts as failed after
:data:`booking.reminders.MAX_ATTEMPTS` tries, once the claim has been released."""
_SERVICE_COLUMNS = "slug, name, duration_minutes, price_minor, active, sort_order, online"
_LISTED = (
    "NOT (b.status = 'expired' AND b.payment_status <> 'paid') "
    "AND NOT (b.status = 'pending_payment' AND b.hold_expires_at <= now())"
)
"""Which bookings owners are shown: holds that ran out unpaid are left out."""


class SearchResult(BaseModel):
    """What a search of a business's bookings found.

    Attributes:
        understood: How the search text was read, one line for each condition.
        bookings: Upcoming bookings first, soonest first, then past ones, latest first.
        more: Whether further bookings matched beyond :data:`MAX_SEARCH_RESULTS`.
    """

    model_config = STRICT

    understood: tuple[str, ...]
    bookings: tuple[OwnerBooking, ...]
    more: bool


class WeekFigures(BaseModel):
    """A business's figures for one week, Monday to Sunday in its time zone, by when each appointment starts.

    Attributes:
        week_start: The Monday the figures are for.
        bookings: Confirmed appointments this week, including those still to come.
        bookings_last_week: Confirmed appointments in the week before.
        cancelled: Cancelled appointments this week, whoever cancelled them.
        paid_online_minor: The price of this week's confirmed appointments that are paid online, in minor units.
        due_at_venue_minor: The price of this week's confirmed appointments to be paid at the venue, in minor units.
        returning_customers: People with a confirmed appointment this week who also had one before this week,
            told apart by email address, ignoring capitals.
    """

    model_config = STRICT

    week_start: date
    bookings: int
    bookings_last_week: int
    cancelled: int
    paid_online_minor: int
    due_at_venue_minor: int
    returning_customers: int


PERIOD_WEEKS = (4, 13, 52)
"""The period lengths, in complete weeks, that the longer figures can be read for."""


TOP_SERVICES = 5
"""How many of a period's most booked services are listed."""


class TopService(BaseModel):
    """One of a period's most booked services.

    Attributes:
        name: The service's name as it is now.
        bookings: Confirmed appointments for it in the period.
    """

    model_config = STRICT

    name: str
    bookings: int


class DayCount(BaseModel):
    """One weekday's confirmed appointments in a period.

    Attributes:
        weekday: 0 = Sunday ... 6 = Saturday, matching the stored working hours.
        open: Whether the business has working hours on that weekday now.
        bookings: Confirmed appointments that start on it, in the business's time zone.
    """

    model_config = STRICT

    weekday: int
    open: bool
    bookings: int


class HourCount(BaseModel):
    """The confirmed appointments that start within one hour of the day, over a period.

    Attributes:
        hour: 0 to 23, in the business's time zone. 10 means from 10:00 up to 11:00.
        open: Whether a working block covers the whole hour on at least one weekday now.
        bookings: Confirmed appointments that start in it.
    """

    model_config = STRICT

    hour: int
    open: bool
    bookings: int


class PeriodFigures(BaseModel):
    """A business's figures for a run of complete weeks, in its time zone, by when each appointment starts.

    Attributes:
        weeks: How many weeks the period holds.
        first_day: The Monday the period starts on.
        last_day: The Sunday the period ends on.
        bookings: Confirmed appointments in the period.
        bookings_previous: Confirmed appointments in the period of the same length just before.
        cancelled: Cancelled appointments in the period, whoever cancelled them.
        paid_online_minor: The price of the period's confirmed appointments that are paid online, in minor units.
        due_at_venue_minor: The price of the period's confirmed appointments to be paid at the venue, in minor units.
        returning_customers: People with a confirmed appointment in the period who also had one before it,
            told apart by email address, ignoring capitals.
        top_services: Up to :data:`TOP_SERVICES` services with the most confirmed appointments in the period, most
            first; equal counts are in name order. A service since switched off is still listed.
        by_weekday: All seven weekdays, Sunday first, with their confirmed appointments.
        by_hour: The hours of the day that the business is open for or that had a confirmed appointment, earliest
            first. "Open" is by today's working hours, not those of the period, and ignores time off.
    """

    model_config = STRICT

    weeks: int
    first_day: date
    last_day: date
    bookings: int
    bookings_previous: int
    cancelled: int
    paid_online_minor: int
    due_at_venue_minor: int
    returning_customers: int
    top_services: tuple[TopService, ...]
    by_weekday: tuple[DayCount, ...]
    by_hour: tuple[HourCount, ...]


_WEEK_FIGURES = (
    "SELECT count(*) FILTER (WHERE status = 'confirmed' AND starts_at >= %(monday)s), "
    "count(*) FILTER (WHERE status = 'confirmed' AND starts_at < %(monday)s), "
    "count(*) FILTER (WHERE status = 'cancelled' AND starts_at >= %(monday)s), "
    "COALESCE(sum(price_minor) FILTER (WHERE status = 'confirmed' AND payment_status = 'paid' "
    "AND starts_at >= %(monday)s), 0)::bigint, "
    "COALESCE(sum(price_minor) FILTER (WHERE status = 'confirmed' AND payment_status = 'at_venue' "
    "AND starts_at >= %(monday)s), 0)::bigint "
    "FROM bookings WHERE business_id = %(business)s AND starts_at >= %(previous)s AND starts_at < %(next)s"
)
"""Count a period and the one before it in one statement. Unpaid holds are neither confirmed nor cancelled.

The period runs from ``monday`` to ``next``; the one before it starts at ``previous``.
"""

_RETURNING_CUSTOMERS = (
    "SELECT count(DISTINCT lower(w.customer_email)) FROM bookings w "
    "WHERE w.business_id = %(business)s AND w.status = 'confirmed' "
    "AND w.starts_at >= %(monday)s AND w.starts_at < %(next)s "
    "AND lower(w.customer_email) IN (SELECT lower(e.customer_email) FROM bookings e "
    "WHERE e.business_id = %(business)s AND e.status = 'confirmed' AND e.starts_at < %(monday)s)"
)
"""Count the period's customers who had a confirmed appointment with the same business before the period."""

_TOP_SERVICES = (
    "SELECT s.name, count(*) FROM bookings b "
    "JOIN services s ON s.business_id = b.business_id AND s.id = b.service_id "
    "WHERE b.business_id = %(business)s AND b.status = 'confirmed' "
    "AND b.starts_at >= %(monday)s AND b.starts_at < %(next)s "
    "GROUP BY s.id, s.name ORDER BY count(*) DESC, s.name, s.id LIMIT %(limit)s"
)
"""Count the period's confirmed appointments by service and keep the most booked."""

_BUSY_TIMES = (
    "SELECT EXTRACT(DOW FROM b.local)::int, EXTRACT(HOUR FROM b.local)::int, count(*) "
    "FROM (SELECT starts_at AT TIME ZONE %(zone)s AS local FROM bookings "
    "WHERE business_id = %(business)s AND status = 'confirmed' "
    "AND starts_at >= %(monday)s AND starts_at < %(next)s) AS b GROUP BY 1, 2"
)
"""Count the period's confirmed appointments by local weekday (0 = Sunday) and local start hour."""


def busy_times(
    counts: Sequence[tuple[int, int, int]], blocks: Sequence[tuple[int, time, time]]
) -> tuple[tuple[DayCount, ...], tuple[HourCount, ...]]:
    """Add the counts up by weekday and by hour, and mark which of each the business is open for.

    Args:
        counts: Rows of weekday, start hour and number of appointments.
        blocks: The working blocks as weekday, start and end.

    Returns:
        All seven weekdays, then the hours that are open or had an appointment.
    """
    days = [0] * 7
    hours: dict[int, int] = {}
    for weekday, hour, bookings in counts:
        days[weekday] += bookings
        hours[hour] = hours.get(hour, 0) + bookings
    open_days = {weekday for weekday, _, _ in blocks}
    open_hours: set[int] = set()
    for _, start, end in blocks:
        # Only hours that lie wholly inside a block: a half hour at either end is not a fair "quietest".
        open_hours.update(range((start.hour * 60 + start.minute + 59) // 60, (end.hour * 60 + end.minute) // 60))
    return (
        tuple(DayCount(weekday=day, open=day in open_days, bookings=days[day]) for day in range(7)),
        tuple(
            HourCount(hour=hour, open=hour in open_hours, bookings=hours.get(hour, 0))
            for hour in sorted(open_hours | hours.keys())
        ),
    )


MAX_CUSTOMERS = 200
"""How many customers one list holds."""


class Customer(BaseModel):
    """One person who has booked with a business, told apart by email address, ignoring capitals.

    Attributes:
        reference: Their most recently made booking, which names them in an address without their email.
        name: The name on their most recently made booking.
        email: The address on that booking.
        phone: The phone number on the most recently made booking that has one, or ``None``.
        bookings: Their confirmed appointments, past and coming.
        last_appointment: When their latest confirmed appointment that has ended started, or ``None``.
        next_appointment: When their earliest confirmed appointment still to end starts, or ``None``.
    """

    model_config = STRICT

    reference: Reference
    name: str
    email: StoredEmail
    phone: str | None
    bookings: int
    last_appointment: AwareDatetime | None
    next_appointment: AwareDatetime | None


class CustomerList(BaseModel):
    """A business's customers.

    Attributes:
        customers: Up to :data:`MAX_CUSTOMERS`, latest confirmed appointment first, then those with none.
        more: Whether there are others that are not listed.
    """

    model_config = STRICT

    customers: tuple[Customer, ...]
    more: bool


_CUSTOMER_ROWS = (
    "SELECT (array_agg(reference ORDER BY created_at DESC, id))[1], "
    "(array_agg(customer_name ORDER BY created_at DESC, id))[1], "
    "(array_agg(customer_email ORDER BY created_at DESC, id))[1], "
    "(array_agg(customer_phone ORDER BY created_at DESC, id) FILTER (WHERE customer_phone IS NOT NULL))[1], "
    "count(*) FILTER (WHERE status = 'confirmed'), "
    "max(starts_at) FILTER (WHERE status = 'confirmed' AND ends_at <= %(now)s), "
    "min(starts_at) FILTER (WHERE status = 'confirmed' AND ends_at > %(now)s) "
    "FROM bookings WHERE business_id = %(business)s AND status IN ('confirmed', 'cancelled') "
)
"""One row for each group of a business's confirmed and cancelled bookings. Unpaid holds make nobody a customer."""

_CUSTOMERS = _CUSTOMER_ROWS + (
    "GROUP BY lower(customer_email) "
    "ORDER BY max(starts_at) FILTER (WHERE status = 'confirmed') DESC NULLS LAST, lower(customer_email) LIMIT %(limit)s"
)
"""Every customer: the bookings grouped by email address."""

_ONE_CUSTOMER = _CUSTOMER_ROWS + "AND lower(customer_email) = %(email)s GROUP BY lower(customer_email)"
"""The customer with one email address, given in lower case."""

MAX_CUSTOMER_BOOKINGS = 100
"""How many of one customer's bookings are listed."""


class CustomerHistory(BaseModel):
    """One customer and their bookings.

    Attributes:
        customer: The customer, as in the list.
        bookings: Up to :data:`MAX_CUSTOMER_BOOKINGS` confirmed and cancelled bookings, latest appointment first.
        more: Whether there are older ones that are not listed.
    """

    model_config = STRICT

    customer: Customer
    bookings: tuple[OwnerBooking, ...]
    more: bool


class ReminderSettings(BaseModel):
    """A business's reminder settings.

    Attributes:
        early_allowed: The business's plan or trial includes the earlier reminder now.
        day_enabled: Customers get the reminder about 24 hours before.
        early_enabled: Customers get the earlier reminder, while the plan allows it.
        early_hours: How early the earlier reminder is, in hours.
        note: The note added to reminders, or ``None``.
        heading: The business's own reminder heading, or ``None`` for the standard one.
        intro: The business's own opening message, or ``None`` for the standard one.
    """

    model_config = STRICT

    early_allowed: bool
    day_enabled: bool
    early_enabled: bool
    early_hours: ReminderEarlyHours
    note: StoredReminderNote | None
    heading: StoredReminderHeading | None = None
    intro: StoredReminderIntro | None = None


class ReminderPreview(BaseModel):
    """The reminder a customer would get, built from a made-up booking.

    Attributes:
        subject: The subject line.
        html: The HTML body, with every interpolated value already escaped.
    """

    model_config = STRICT

    subject: str
    html: str


class ReminderChanges(BaseModel):
    """Changes to the reminder settings. Only the fields given are changed.

    Attributes:
        day_enabled: Send the 24-hour reminder.
        early_enabled: Send the earlier reminder.
        early_hours: How early the earlier reminder is, in hours.
        note: The note for reminders; ``None`` clears it.
        heading: The reminder heading; ``None`` restores the standard one.
        intro: The opening message; ``None`` restores the standard one.
    """

    model_config = STRICT

    day_enabled: bool | None = None
    early_enabled: bool | None = None
    early_hours: ReminderEarlyHours | None = None
    note: OwnerReminderNote | None = None
    heading: OwnerReminderHeading | None = None
    intro: OwnerReminderIntro | None = None

    @model_validator(mode="after")
    def check_clearing(self) -> "ReminderChanges":
        """Refuse ``None`` for anything but the wording.

        Returns:
            The changes.

        Raises:
            ValueError: If a switch or the timing is given as ``None``.
        """
        for name in sorted(self.model_fields_set - {"note", "heading", "intro"}):
            if getattr(self, name) is None:
                raise ValueError(f"{name} cannot be cleared")
        return self


_REMINDER_COLUMNS = {
    "day_enabled": "reminder_day_enabled",
    "early_enabled": "reminder_early_enabled",
    "early_hours": "reminder_early_hours",
    "note": "reminder_note",
    "heading": "reminder_heading",
    "intro": "reminder_intro",
}


class SetupState(BaseModel):
    """What a business has confirmed on its set-up steps.

    Attributes:
        services_checked: The owner has confirmed or saved the services.
        hours_checked: The owner has confirmed or saved the opening hours.
        link_shared: The owner has copied or shared the booking link.
        hidden: The set-up box is put away.
    """

    model_config = STRICT

    services_checked: bool
    hours_checked: bool
    link_shared: bool
    hidden: bool


class SetupChanges(BaseModel):
    """Changes to the set-up steps. Only the fields given are changed, and a confirmed step stays confirmed.

    Attributes:
        services_checked: ``True`` to record that the services are confirmed.
        hours_checked: ``True`` to record that the opening hours are confirmed.
        link_shared: ``True`` to record that the booking link has been shared.
        hidden: Put the set-up box away, or bring it back.
    """

    model_config = STRICT

    services_checked: bool | None = None
    hours_checked: bool | None = None
    link_shared: bool | None = None
    hidden: bool | None = None

    @model_validator(mode="after")
    def check_values(self) -> "SetupChanges":
        """Refuse ``None``, and refuse taking a confirmation back.

        Returns:
            The changes.

        Raises:
            ValueError: If a field is given as ``None``, or a step is given as ``False``.
        """
        for name in sorted(self.model_fields_set):
            value = getattr(self, name)
            if value is None:
                raise ValueError(f"{name} cannot be cleared")
            if name != "hidden" and not value:
                raise ValueError(f"{name} can only be set to true")
        return self


_SETUP_STEPS = {
    "services_checked": "services_checked_at",
    "hours_checked": "hours_checked_at",
    "link_shared": "link_shared_at",
}


REMINDER_TESTS_PER_HOUR = 5
"""Test reminders one business may send to its owner in an hour."""


_SLUG_CONSTRAINT = "businesses_slug_key"
_ACCOUNT_BUSINESS_CONSTRAINT = "business_members_one_business_per_account"
_MAX_SLUG_SEARCH = 100
_MAX_RANDOM_SLUG_SEARCH = 10
_MAX_SLUG_RETRIES = 10


class OwnerService:
    """Owner operations backed by PostgreSQL."""

    def __init__(
        self,
        database: Database,
        notifier: BookingNotifier | None = None,
        refunds: Mapping[str, BookingRefunds] | None = None,
        payments: AccountPayments | None = None,
        site_url: str | CustomerLinks | None = None,
    ) -> None:
        """Create the service. Performs no I/O.

        Args:
            database: The database boundary.
            notifier: Sends booking emails after an owner change is committed. ``None`` sends nothing.
            refunds: Refund adapters by gateway name, to give a paid booking's payment back when the business
                cancels it. ``None`` means a paid booking cannot be cancelled here.
            payments: The payment provider, for payment links on added bookings and for passing a new business
                name to the business's payment account. ``None`` means neither.
            site_url: Where a payment link's checkout returns to. ``None`` means no payment links.
        """
        self._database = database
        self._notifier = notifier
        self._refunds = refunds
        self._payments = payments
        self._bookings = BookingService(database, notifier=notifier, payments=payments, site_url=site_url)

    @staticmethod
    def _access(
        connection: psycopg.Connection[Any], account: str, slug: str, need: Need = "owner"
    ) -> tuple[Business, Actor]:
        """Load a business the account works for and check that it may do what is needed.

        Everything not marked otherwise needs the owner, so a new operation is closed to staff until it names
        what staff may do.

        Args:
            connection: An open connection.
            account: The verified account identifier.
            slug: The business's public identifier.
            need: What the operation needs: ``owner``, ``view``, or one of the staff switches.

        Returns:
            The business and who is acting.

        Raises:
            NotFoundError: If the business does not exist or the account is not on its team.
            PermissionDeniedError: If a staff member may not do this, or the plan no longer includes staff.
        """
        found: Any = connection.execute("SELECT app_private.business_id_for_member(%s, %s)", (slug, account)).fetchone()
        if found[0] is None:
            raise NotFoundError("Business not found.")
        set_business(connection, str(found[0]))
        row: Any = connection.execute(
            "SELECT b.id::text, b.slug, b.name, b.time_zone, b.currency, b.break_minutes, b.notice_minutes, "
            "b.window_days, m.role, m.display_name, m.can_add_bookings, m.can_cancel_refund, m.can_request_payment, "
            "m.can_manage_days_off, b.plan, b.trial_plan, b.trial_ends_at "
            "FROM businesses b JOIN business_members m ON m.business_id = b.id "
            "WHERE b.slug = %s AND m.user_id = %s",
            (slug, account),
        ).fetchone()
        if row is None:
            raise NotFoundError("Business not found.")
        business = from_row(Business, row[:8])
        role = row[8]
        if role == "owner":
            everything = StaffPermissions(
                add_bookings=True, cancel_refund=True, request_payment=True, manage_days_off=True
            )
            return business, Actor(user_id=account, role="owner", name=row[9] or OWNER_NAME, permissions=everything)
        if not team_access_allowed(row[14], row[15], row[16], datetime.now(UTC)):
            raise PermissionDeniedError("Team access is paused. Ask the owner of this business.")
        permissions = StaffPermissions(
            add_bookings=row[10], cancel_refund=row[11], request_payment=row[12], manage_days_off=row[13]
        )
        if need == "owner" or (need != "view" and not getattr(permissions, _PERMISSION_FIELD[need])):
            raise PermissionDeniedError("You don't have permission to do that. Ask the owner of this business.")
        return business, Actor(user_id=account, role="staff", name=row[9] or "Staff", permissions=permissions)

    @staticmethod
    def _member_business(
        connection: psycopg.Connection[Any], account: str, slug: str, need: Need = "owner"
    ) -> Business:
        """Load a business the account works for, as :meth:`_access`, for operations that need no audit.

        Args:
            connection: An open connection.
            account: The verified account identifier.
            slug: The business's public identifier.
            need: What the operation needs; the owner by default.

        Returns:
            The business.

        Raises:
            NotFoundError: If the business does not exist or the account is not on its team.
            PermissionDeniedError: If a staff member may not do this.
        """
        return OwnerService._access(connection, account, slug, need)[0]

    def memberships(self, account: str) -> list[Membership]:
        """List the businesses an account manages.

        Args:
            account: The verified account identifier.

        Returns:
            The memberships, by business name.
        """
        rows: list[Any] = []
        with self._database.connection() as connection:
            business_ids = connection.execute("SELECT app_private.business_ids_for_user(%s)", (account,)).fetchall()
            for (business_id,) in business_ids:
                # One business at a time: the transaction acts for a single business.
                set_business(connection, str(business_id))
                rows += connection.execute(
                    "SELECT b.slug, b.name, m.role, m.display_name, b.plan, b.plan_status, b.trial_ends_at, "
                    "b.plan_ends_at, b.time_zone, b.trial_plan, m.can_add_bookings, m.can_cancel_refund, "
                    "m.can_request_payment, m.can_manage_days_off "
                    "FROM business_members m JOIN businesses b ON b.id = m.business_id "
                    "WHERE m.user_id = %s AND b.id = %s",
                    (account, business_id),
                ).fetchall()
            # Order by name as the database does, so the list keeps the collation ORDER BY b.name used. Only the
            # names already read are sorted; no table is read here.
            order = connection.execute(
                "SELECT i FROM unnest(%s::text[]) WITH ORDINALITY AS t(n, i) ORDER BY n, i",
                ([r[1] for r in rows],),
            ).fetchall()
        rows = [rows[i - 1] for (i,) in order]
        now = datetime.now(UTC)
        return [
            Membership(
                slug=r[0],
                name=r[1],
                role=r[2],
                display_name=r[3],
                plan=r[4],
                plan_status=r[5],
                trial_ends_at=r[6],
                online_payments=online_payments_allowed(r[4], r[6], now),
                plan_ends_at=r[7],
                time_zone=r[8],
                trial_plan=r[9],
                permissions=(
                    StaffPermissions(
                        add_bookings=r[10], cancel_refund=r[11], request_payment=r[12], manage_days_off=r[13]
                    )
                    if r[2] == "staff"
                    else None
                ),
                team_access=r[2] == "owner" or team_access_allowed(r[4], r[9], r[6], now),
            )
            for r in rows
        ]

    def create_business(self, account: str, new: NewBusiness) -> Membership:
        """Create the account's business with sensible defaults, in one transaction.

        The business gets a unique slug from its name, Monday to Friday 09:00 to 17:00, one free 30-minute
        service, the time zone and currency of the chosen region, payment at the venue, the account as its owner and
        the free plan. When a paid plan is chosen to try, a :data:`booking.service.TRIAL_DAYS`-day trial of it starts.

        Args:
            account: The verified account identifier.
            new: What the owner gave at sign-up.

        Returns:
            The new membership.

        Raises:
            ConflictError: If the account already has a business.
            InvalidChangeError: If the type or plan is not offered, or ``other`` has no description.
        """
        if new.business_type not in BUSINESS_TYPES or new.plan not in SIGNUP_PLANS:
            raise InvalidChangeError("That business type or plan is not available.")
        if new.region not in REGIONS:
            raise InvalidChangeError("That region is not available.")
        time_zone, currency = REGIONS[new.region]
        if (new.business_type == "other") != bool(new.business_type_other):
            raise InvalidChangeError("Describe the business when its type is other.")
        base = slugify(new.name)
        counter = 1
        for _attempt in range(_MAX_SLUG_RETRIES):
            try:
                with self._database.connection() as connection:
                    if connection.execute("SELECT app_private.business_ids_for_user(%s)", (account,)).fetchone():
                        raise ConflictError("This account already has a business.")
                    slug: str | None = None
                    for _step in range(_MAX_SLUG_SEARCH):
                        if counter == 1:
                            candidate = base
                        else:
                            suffix = f"-{counter}"
                            candidate = base[: 40 - len(suffix)].rstrip("-") + suffix
                        counter += 1
                        if connection.execute(
                            "SELECT app_private.business_id_for_slug(%s)", (candidate,)
                        ).fetchone() == (None,):
                            slug = candidate
                            break
                    if slug is None:
                        for _rand_step in range(_MAX_RANDOM_SLUG_SEARCH):
                            suffix = f"-{secrets.token_hex(3)}"
                            candidate = base[: 40 - len(suffix)].rstrip("-") + suffix
                            if connection.execute(
                                "SELECT app_private.business_id_for_slug(%s)", (candidate,)
                            ).fetchone() == (None,):
                                slug = candidate
                                break
                    if slug is None:
                        raise ConflictError("Could not allocate a unique business address. Please try again.")
                    # The identifier is made here, so the transaction can act for the new business before saving it.
                    new_id = str(uuid.uuid4())
                    set_business(connection, new_id)
                    row: Any = connection.execute(
                        "INSERT INTO businesses (id, slug, name, business_type, business_type_other, plan, "
                        "contact_email, time_zone, currency, account_email, trial_plan, trial_ends_at) "
                        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, "
                        "CASE WHEN %s::boolean THEN now() + make_interval(days => %s) END) "
                        "RETURNING id::text, trial_ends_at",
                        (
                            new_id,
                            slug,
                            new.name,
                            new.business_type,
                            new.business_type_other,
                            new.plan,
                            new.contact_email,
                            time_zone,
                            currency,
                            new.account_email,
                            new.trial_plan,
                            new.trial_plan is not None,
                            TRIAL_DAYS,
                        ),
                    ).fetchone()
                    business_id, trial_ends_at = str(row[0]), row[1]
                    connection.execute(
                        "INSERT INTO business_members (business_id, user_id, role, display_name) "
                        "VALUES (%s, %s, 'owner', %s)",
                        (business_id, account, new.owner_name),
                    )
                    service_slug, service_name, minutes, price = DEFAULT_SERVICE
                    connection.execute(
                        "INSERT INTO services (business_id, slug, name, duration_minutes, price_minor, sort_order) "
                        "VALUES (%s, %s, %s, %s, %s, 1)",
                        (business_id, service_slug, service_name, minutes, price),
                    )
                    for weekday, start, end in DEFAULT_HOURS:
                        connection.execute(
                            "INSERT INTO weekly_hours (business_id, weekday, start_time, end_time) "
                            "VALUES (%s, %s, %s, %s)",
                            (business_id, weekday, start, end),
                        )
                    return Membership(
                        slug=slug,
                        name=new.name,
                        role="owner",
                        display_name=new.owner_name,
                        plan=new.plan,
                        plan_status="active",
                        trial_ends_at=trial_ends_at,
                        online_payments=online_payments_allowed(new.plan, trial_ends_at, datetime.now(UTC)),
                        time_zone=time_zone,
                        trial_plan=new.trial_plan,
                    )
            except errors.UniqueViolation as exc:
                constraint = exc.diag.constraint_name
                if constraint == _ACCOUNT_BUSINESS_CONSTRAINT:
                    raise ConflictError("This account already has a business.") from None
                if constraint == _SLUG_CONSTRAINT:
                    continue
                raise
        raise ConflictError("Could not allocate a unique business address. Please try again.")

    def bookings(self, account: str, slug: str, start: date, days: int) -> tuple[Business, list[OwnerBooking]]:
        """List bookings that start within a run of local days, with customer details.

        Args:
            account: The verified account identifier.
            slug: The business's public identifier.
            start: First local date.
            days: Number of days, capped at :data:`MAX_DAYS_PER_REQUEST`.

        Returns:
            The business and its bookings in start order, cancelled ones included. Holds that ran out
            unpaid are left out.

        Raises:
            NotFoundError: If the account does not manage the business.
        """
        count = min(max(days, 1), MAX_DAYS_PER_REQUEST)
        with self._database.connection() as connection:
            business = self._member_business(connection, account, slug, "view")
            zone = business.zone
            period_start = datetime.combine(start, time.min, zone)
            period_end = datetime.combine(start + timedelta(days=count), time.min, zone)
            rows = connection.execute(
                f"SELECT {_BOOKING_COLUMNS} FROM bookings b JOIN services s ON s.id = b.service_id "
                "WHERE b.business_id = %s AND b.starts_at >= %s AND b.starts_at < %s "
                f"AND {_LISTED} ORDER BY b.starts_at",
                (business.id, period_start, period_end),
            ).fetchall()
        return business, [from_row(OwnerBooking, row) for row in rows]

    def week_figures(self, account: str, slug: str, now: datetime | None = None) -> WeekFigures:
        """Count this week's bookings against last week's, with cancellations, money and returning customers.

        Owner only.

        Args:
            account: The verified account identifier.
            slug: The business's public identifier.
            now: The moment that decides which week is "this week". ``None`` means the present.

        Returns:
            The figures.

        Raises:
            NotFoundError: If the account does not manage the business.
            PermissionDeniedError: If the account is a staff member.
        """
        with self._database.connection() as connection:
            business = self._member_business(connection, account, slug)
            zone = business.zone
            today = (now or datetime.now(UTC)).astimezone(zone).date()
            monday = today - timedelta(days=today.weekday())
            bounds = {
                "business": business.id,
                "previous": datetime.combine(monday - timedelta(days=7), time.min, zone),
                "monday": datetime.combine(monday, time.min, zone),
                "next": datetime.combine(monday + timedelta(days=7), time.min, zone),
            }
            row: Any = connection.execute(_WEEK_FIGURES, bounds).fetchone()
            returning: Any = connection.execute(_RETURNING_CUSTOMERS, bounds).fetchone()
        return WeekFigures(
            week_start=monday,
            bookings=row[0],
            bookings_last_week=row[1],
            cancelled=row[2],
            paid_online_minor=row[3],
            due_at_venue_minor=row[4],
            returning_customers=returning[0],
        )

    def email_usage(self, account: str, slug: str) -> EmailUsage:
        """Read what the business has used of this month's customer emails.

        Owner only.

        Args:
            account: The verified account identifier.
            slug: The business's public identifier.

        Returns:
            The count against the limit.

        Raises:
            NotFoundError: If the account does not manage the business.
            PermissionDeniedError: If the account is a staff member.
        """
        with self._database.connection() as connection:
            business = self._member_business(connection, account, slug)
            return read_usage(connection, business.id)

    def period_figures(self, account: str, slug: str, weeks: int, now: datetime | None = None) -> PeriodFigures:
        """Count the last complete weeks against the same number of weeks before them.

        The week in progress is left out. Owner only.

        Args:
            account: The verified account identifier.
            slug: The business's public identifier.
            weeks: The period's length, one of :data:`PERIOD_WEEKS`.
            now: The moment that decides which week is in progress. ``None`` means the present.

        Returns:
            The figures.

        Raises:
            InvalidChangeError: If ``weeks`` is not one of :data:`PERIOD_WEEKS`.
            NotFoundError: If the account does not manage the business.
            PermissionDeniedError: If the account is a staff member.
        """
        if weeks not in PERIOD_WEEKS:
            raise InvalidChangeError("unknown period")
        with self._database.connection() as connection:
            business = self._member_business(connection, account, slug)
            zone = business.zone
            today = (now or datetime.now(UTC)).astimezone(zone).date()
            end = today - timedelta(days=today.weekday())
            start = end - timedelta(weeks=weeks)
            bounds = {
                "business": business.id,
                "previous": datetime.combine(start - timedelta(weeks=weeks), time.min, zone),
                "monday": datetime.combine(start, time.min, zone),
                "next": datetime.combine(end, time.min, zone),
            }
            row: Any = connection.execute(_WEEK_FIGURES, bounds).fetchone()
            returning: Any = connection.execute(_RETURNING_CUSTOMERS, bounds).fetchone()
            top = connection.execute(_TOP_SERVICES, {**bounds, "limit": TOP_SERVICES}).fetchall()
            counts: Any = connection.execute(_BUSY_TIMES, {**bounds, "zone": zone.key}).fetchall()
            blocks: Any = connection.execute(
                "SELECT weekday, start_time, end_time FROM weekly_hours WHERE business_id = %s", (business.id,)
            ).fetchall()
        by_weekday, by_hour = busy_times(counts, blocks)
        return PeriodFigures(
            weeks=weeks,
            first_day=start,
            last_day=end - timedelta(days=1),
            bookings=row[0],
            bookings_previous=row[1],
            cancelled=row[2],
            paid_online_minor=row[3],
            due_at_venue_minor=row[4],
            returning_customers=returning[0],
            top_services=tuple(from_row(TopService, row) for row in top),
            by_weekday=by_weekday,
            by_hour=by_hour,
        )

    def booking_by_reference(self, account: str, slug: str, reference: str) -> tuple[Business, OwnerBooking]:
        """Find one booking by its reference.

        Args:
            account: The verified account identifier.
            slug: The business's public identifier.
            reference: The booking reference, in any letter case.

        Returns:
            The business and the booking.

        Raises:
            NotFoundError: If the account does not manage the business, or the business has no booking
                with that reference.
        """
        wanted = reference.strip().upper()
        if not REFERENCE_PATTERN.match(wanted):
            raise NotFoundError("Booking not found.")
        with self._database.connection() as connection:
            business = self._member_business(connection, account, slug, "view")
            row = connection.execute(
                f"SELECT {_BOOKING_COLUMNS} FROM bookings b JOIN services s ON s.id = b.service_id "
                "WHERE b.business_id = %s AND b.reference = %s",
                (business.id, wanted),
            ).fetchone()
        if row is None:
            raise NotFoundError("Booking not found.")
        return business, from_row(OwnerBooking, row)

    def customers(self, account: str, slug: str, now: datetime | None = None) -> CustomerList:
        """List the people who have booked with the business. Owner only.

        Args:
            account: The verified account identifier.
            slug: The business's public identifier.
            now: The moment that parts past appointments from coming ones. ``None`` means the present.

        Returns:
            The customers.

        Raises:
            NotFoundError: If the account does not manage the business.
            PermissionDeniedError: If the account is a staff member.
        """
        with self._database.connection() as connection:
            business = self._member_business(connection, account, slug)
            rows = connection.execute(
                _CUSTOMERS,
                {"business": business.id, "now": now or datetime.now(UTC), "limit": MAX_CUSTOMERS + 1},
            ).fetchall()
        return CustomerList(
            customers=tuple(from_row(Customer, row) for row in rows[:MAX_CUSTOMERS]),
            more=len(rows) > MAX_CUSTOMERS,
        )

    def customer(
        self, account: str, slug: str, reference: str, now: datetime | None = None
    ) -> tuple[Business, CustomerHistory]:
        """Show one customer and their bookings. Owner only.

        The customer is whoever made the booking with this reference, so that no email address is part of a request
        address.

        Args:
            account: The verified account identifier.
            slug: The business's public identifier.
            reference: One of the customer's confirmed or cancelled bookings, in any letter case.
            now: The moment that parts past appointments from coming ones. ``None`` means the present.

        Returns:
            The business and the customer's history.

        Raises:
            NotFoundError: If the account does not manage the business, or the business has no confirmed or
                cancelled booking with that reference.
            PermissionDeniedError: If the account is a staff member.
        """
        with self._database.connection() as connection:
            business = self._member_business(connection, account, slug)
            found = connection.execute(
                "SELECT lower(customer_email) FROM bookings WHERE business_id = %s AND reference = %s "
                "AND status IN ('confirmed', 'cancelled')",
                (business.id, reference.strip().upper()),
            ).fetchone()
            if found is None:
                raise NotFoundError("Customer not found.")
            email = str(found[0])
            person: Any = connection.execute(
                _ONE_CUSTOMER, {"business": business.id, "email": email, "now": now or datetime.now(UTC)}
            ).fetchone()
            rows = connection.execute(
                f"SELECT {_BOOKING_COLUMNS} FROM bookings b JOIN services s ON s.id = b.service_id "
                "WHERE b.business_id = %s AND lower(b.customer_email) = %s AND b.status IN ('confirmed', 'cancelled') "
                "ORDER BY b.starts_at DESC, b.reference LIMIT %s",
                (business.id, email, MAX_CUSTOMER_BOOKINGS + 1),
            ).fetchall()
        if person is None:
            raise NotFoundError("Customer not found.")
        return business, CustomerHistory(
            customer=from_row(Customer, person),
            bookings=tuple(from_row(OwnerBooking, row) for row in rows[:MAX_CUSTOMER_BOOKINGS]),
            more=len(rows) > MAX_CUSTOMER_BOOKINGS,
        )

    def search_bookings(self, account: str, slug: str, query: str) -> tuple[Business, SearchResult]:
        """Search all of a business's bookings, past and future, from what the owner typed.

        The text is read by :func:`booking.search.read_query`. Everything taken from it reaches the database as a
        query parameter, never as part of the statement.

        Args:
            account: The verified account identifier.
            slug: The business's public identifier.
            query: The search text. Its length and characters are validated by the API.

        Returns:
            The business and what was found. Holds that ran out unpaid are left out, unless the search names
            their reference.

        Raises:
            NotFoundError: If the account does not manage the business.
        """
        with self._database.connection() as connection:
            business = self._member_business(connection, account, slug, "view")
            zone = business.zone
            offered = connection.execute(
                "SELECT slug, name FROM services WHERE business_id = %s ORDER BY sort_order, name", (business.id,)
            ).fetchall()
            plan = read_query(query, [(str(row[0]), str(row[1])) for row in offered], datetime.now(zone).date())
            conditions = ["b.business_id = %s"]
            values: list[object] = [business.id]
            references = [text.upper() for text in plan.texts if REFERENCE_PATTERN.match(text.upper())]
            conditions.append(f"(({_LISTED}) OR b.reference = ANY(%s::text[]))")
            values.append(references)
            if plan.services:
                conditions.append("s.slug = ANY(%s::text[])")
                values.append(list(plan.services))
            if plan.days:
                ranges = " OR ".join("(b.starts_at >= %s AND b.starts_at < %s)" for _ in plan.days)
                conditions.append(f"({ranges})")
                for days in plan.days:
                    values.append(datetime.combine(days.first, time.min, zone))
                    values.append(datetime.combine(days.last + timedelta(days=1), time.min, zone))
            if plan.statuses:
                conditions.append("b.status = ANY(%s::text[])")
                values.append(list(plan.statuses))
            if plan.timing:
                conditions.append("b.starts_at >= now()" if plan.timing == "upcoming" else "b.starts_at < now()")
            for email in plan.emails:
                conditions.append("position(lower(%s::text) in lower(b.customer_email)) > 0")
                values.append(email)
            for start in plan.name_starts:
                conditions.append("starts_with(lower(b.customer_name), lower(%s::text))")
                values.append(start)
            for text in plan.texts:
                conditions.append(
                    "(position(lower(%s::text) in lower(b.customer_name)) > 0 "
                    "OR position(lower(%s::text) in lower(s.name)) > 0 OR b.reference = upper(%s::text))"
                )
                values.extend((text, text, text))
            rows = connection.execute(
                f"SELECT {_BOOKING_COLUMNS} FROM bookings b JOIN services s ON s.id = b.service_id "
                f"WHERE {' AND '.join(conditions)} "
                "ORDER BY b.starts_at < now(), CASE WHEN b.starts_at >= now() THEN b.starts_at END, "
                "b.starts_at DESC LIMIT %s",
                (*values, MAX_SEARCH_RESULTS + 1),
            ).fetchall()
        found = tuple(from_row(OwnerBooking, row) for row in rows[:MAX_SEARCH_RESULTS])
        return business, SearchResult(
            understood=tuple(plan.understood()), bookings=found, more=len(rows) > MAX_SEARCH_RESULTS
        )

    def services(self, account: str, slug: str) -> list[OwnerServiceRecord]:
        """List all services of the business, active or not.

        Args:
            account: The verified account identifier.
            slug: The business's public identifier.

        Returns:
            The services in display order.

        Raises:
            NotFoundError: If the account does not manage the business.
        """
        with self._database.connection() as connection:
            business = self._member_business(connection, account, slug, "view")
            rows = connection.execute(
                f"SELECT {_SERVICE_COLUMNS} FROM services WHERE business_id = %s ORDER BY sort_order, name",
                (business.id,),
            ).fetchall()
        return [from_row(OwnerServiceRecord, row) for row in rows]

    def create_service(self, account: str, slug: str, service: OwnerServiceRecord) -> OwnerServiceRecord:
        """Add a service.

        Args:
            account: The verified account identifier.
            slug: The business's public identifier.
            service: The new service. Its shape is validated by the API.

        Returns:
            The stored service.

        Raises:
            NotFoundError: If the account does not manage the business.
            ConflictError: If the business already has a service with that identifier.
        """
        try:
            with self._database.connection() as connection:
                business = self._member_business(connection, account, slug)
                row = connection.execute(
                    "INSERT INTO services (business_id, slug, name, duration_minutes, price_minor, active, sort_order, online) "
                    f"VALUES (%s, %s, %s, %s, %s, %s, %s, %s) RETURNING {_SERVICE_COLUMNS}",
                    (
                        business.id,
                        service.slug,
                        service.name,
                        service.duration_minutes,
                        service.price_minor,
                        service.active,
                        service.sort_order,
                        service.online,
                    ),
                ).fetchone()
        except errors.UniqueViolation:
            raise ConflictError("A service with that identifier already exists.") from None
        assert row is not None  # an INSERT ... RETURNING always returns its row
        return from_row(OwnerServiceRecord, row)

    def update_service(self, account: str, slug: str, service_slug: str, changes: ServiceChanges) -> OwnerServiceRecord:
        """Change some fields of a service. Existing bookings keep the times and price they were made with.

        Args:
            account: The verified account identifier.
            slug: The business's public identifier.
            service_slug: The service's identifier.
            changes: The fields to change; a field left as ``None`` is not changed.

        Returns:
            The updated service.

        Raises:
            NotFoundError: If the account does not manage the business or the service does not exist.
        """
        values = changes.model_dump(exclude_none=True)
        fields = list(values)
        with self._database.connection() as connection:
            business = self._member_business(connection, account, slug)
            if fields:
                assignments = ", ".join(f"{field} = %s" for field in fields)
                row = connection.execute(
                    f"UPDATE services SET {assignments} WHERE business_id = %s AND slug = %s "
                    f"RETURNING {_SERVICE_COLUMNS}",
                    (*[values[field] for field in fields], business.id, service_slug),
                ).fetchone()
            else:
                row = connection.execute(
                    f"SELECT {_SERVICE_COLUMNS} FROM services WHERE business_id = %s AND slug = %s",
                    (business.id, service_slug),
                ).fetchone()
        if row is None:
            raise NotFoundError("Service not found.")
        return from_row(OwnerServiceRecord, row)

    def hours(self, account: str, slug: str) -> list[HoursBlock]:
        """List the working blocks.

        Args:
            account: The verified account identifier.
            slug: The business's public identifier.

        Returns:
            The blocks by weekday and start.

        Raises:
            NotFoundError: If the account does not manage the business.
        """
        with self._database.connection() as connection:
            business = self._member_business(connection, account, slug, "view")
            rows = connection.execute(
                "SELECT weekday, start_time, end_time FROM weekly_hours WHERE business_id = %s "
                "ORDER BY weekday, start_time",
                (business.id,),
            ).fetchall()
        return [from_row(HoursBlock, row) for row in rows]

    def replace_hours(self, account: str, slug: str, blocks: list[HoursBlock]) -> list[HoursBlock]:
        """Replace all working blocks in one transaction. Existing bookings are not affected.

        Args:
            account: The verified account identifier.
            slug: The business's public identifier.
            blocks: The complete new set. An empty list closes every day.

        Returns:
            The stored blocks.

        Raises:
            NotFoundError: If the account does not manage the business.
            InvalidChangeError: If a block ends before it starts, a weekday is out of range, or there are
                more than :data:`MAX_BLOCKS` blocks.
        """
        if len(blocks) > MAX_BLOCKS:
            raise InvalidChangeError(f"At most {MAX_BLOCKS} working blocks are allowed.")
        for block in blocks:
            if not 0 <= block.weekday <= 6 or block.end <= block.start:
                raise InvalidChangeError("Each working block must end after it starts, on a weekday 0 to 6.")
        with self._database.connection() as connection:
            business = self._member_business(connection, account, slug)
            connection.execute("DELETE FROM weekly_hours WHERE business_id = %s", (business.id,))
            for block in blocks:
                connection.execute(
                    "INSERT INTO weekly_hours (business_id, weekday, start_time, end_time) VALUES (%s, %s, %s, %s)",
                    (business.id, block.weekday, block.start, block.end),
                )
        return sorted(blocks, key=lambda block: (block.weekday, block.start))

    @staticmethod
    def _upcoming_time_off(connection: psycopg.Connection[Any], business: Business) -> list[TimeOff]:
        """List the entries that have not ended yet, in the business's own calendar.

        Args:
            connection: An open connection.
            business: The business.

        Returns:
            The current and upcoming entries, earliest first.
        """
        today = datetime.now(ZoneInfo(business.time_zone)).date()
        rows = connection.execute(
            "SELECT id::text, first_day, last_day, note FROM time_off "
            "WHERE business_id = %s AND last_day >= %s ORDER BY first_day, last_day, created_at",
            (business.id, today),
        ).fetchall()
        return [from_row(TimeOff, row) for row in rows]

    def time_off(self, account: str, slug: str) -> list[TimeOff]:
        """List the days off that are current or upcoming.

        Args:
            account: The verified account identifier.
            slug: The business's public identifier.

        Returns:
            The entries, earliest first.

        Raises:
            NotFoundError: If the account does not manage the business.
        """
        with self._database.connection() as connection:
            business = self._member_business(connection, account, slug, "view")
            return self._upcoming_time_off(connection, business)

    def add_time_off(
        self, account: str, slug: str, first_day: date, last_day: date, note: str | None
    ) -> tuple[list[TimeOff], int]:
        """Close a run of whole local days. A booking that already exists is never changed or cancelled.

        Args:
            account: The verified account identifier.
            slug: The business's public identifier.
            first_day: First closed local date.
            last_day: Last closed local date, both ends included.
            note: A private note, or ``None``.

        Returns:
            The current and upcoming entries, and how many live bookings fall inside the new days off.

        Raises:
            NotFoundError: If the account does not manage the business.
            InvalidChangeError: If the run ends before it starts, covers more than :data:`MAX_TIME_OFF_DAYS`
                days, starts in the past (in the business's own calendar), the note is longer than
                :data:`MAX_TIME_OFF_NOTE` characters, or the business already has :data:`MAX_TIME_OFF` entries.
        """
        if last_day < first_day or (last_day - first_day).days + 1 > MAX_TIME_OFF_DAYS:
            raise InvalidChangeError(
                f"Days off must end on or after they start, and cover at most {MAX_TIME_OFF_DAYS} days."
            )
        text = (note or "").strip() or None
        if text is not None and len(text) > MAX_TIME_OFF_NOTE:
            raise InvalidChangeError(f"A note can have at most {MAX_TIME_OFF_NOTE} characters.")
        with self._database.connection() as connection:
            business = self._member_business(connection, account, slug, "days_off")
            zone = ZoneInfo(business.time_zone)
            if first_day < datetime.now(zone).date():
                raise InvalidChangeError("Days off cannot start in the past.")
            connection.execute("SELECT 1 FROM businesses WHERE id = %s FOR UPDATE", (business.id,))
            if len(self._upcoming_time_off(connection, business)) >= MAX_TIME_OFF:
                raise InvalidChangeError(f"At most {MAX_TIME_OFF} days-off entries are allowed.")
            connection.execute(
                "INSERT INTO time_off (business_id, first_day, last_day, note) VALUES (%s, %s, %s, %s)",
                (business.id, first_day, last_day, text),
            )
            row = connection.execute(
                "SELECT count(*) FROM bookings WHERE business_id = %s AND status IN ('confirmed', 'pending_payment') "
                "AND starts_at >= %s AND starts_at < %s",
                (
                    business.id,
                    datetime.combine(first_day, time.min, zone),
                    datetime.combine(last_day + timedelta(days=1), time.min, zone),
                ),
            ).fetchone()
            entries = self._upcoming_time_off(connection, business)
        return entries, int(row[0]) if row else 0

    def remove_time_off(self, account: str, slug: str, entry: str) -> list[TimeOff]:
        """Remove one days-off entry, which opens those days again.

        Args:
            account: The verified account identifier.
            slug: The business's public identifier.
            entry: The entry's identifier.

        Returns:
            The entries that remain, current or upcoming.

        Raises:
            NotFoundError: If the account does not manage the business, or the business has no such entry.
        """
        try:
            entry_id = str(uuid.UUID(entry))
        except ValueError:
            raise NotFoundError("Day off not found.") from None
        with self._database.connection() as connection:
            business = self._member_business(connection, account, slug, "days_off")
            removed = connection.execute(
                "DELETE FROM time_off WHERE id = %s AND business_id = %s", (entry_id, business.id)
            ).rowcount
            if removed == 0:
                raise NotFoundError("Day off not found.")
            return self._upcoming_time_off(connection, business)

    @staticmethod
    def _settings(connection: psycopg.Connection[Any], business: Business) -> Settings:
        """Read the settings of a loaded business, including the notification and manage-link rules.

        Args:
            connection: An open connection.
            business: The business.

        Returns:
            Its settings.
        """
        extra: Any = connection.execute(
            "SELECT cancel_cutoff_minutes, move_cutoff_minutes, contact_email, meeting_link, public_address, "
            "public_phone, public_email FROM businesses WHERE id = %s",
            (business.id,),
        ).fetchone()
        return from_row(
            Settings,
            (
                business.name,
                business.time_zone,
                business.currency,
                business.break_minutes,
                business.notice_minutes,
                business.window_days,
                *extra,
            ),
        )

    def settings(self, account: str, slug: str) -> Settings:
        """Read the booking settings.

        Args:
            account: The verified account identifier.
            slug: The business's public identifier.

        Returns:
            The settings.

        Raises:
            NotFoundError: If the account does not manage the business.
        """
        with self._database.connection() as connection:
            return self._settings(connection, self._member_business(connection, account, slug))

    def update_settings(self, account: str, slug: str, changes: SettingsChanges) -> Settings:
        """Change some booking settings. Existing bookings are not affected.

        A new business name is also given to the business's payment account, if it has one, after the change is
        saved, so customers see it when they pay. If the provider cannot be reached the name is still saved
        here and a warning is logged.

        Args:
            account: The verified account identifier.
            slug: The business's public identifier.
            changes: The fields to change, checked by the record.

        Returns:
            The updated settings.

        Raises:
            NotFoundError: If the account does not manage the business.
        """
        values = changes.values()
        fields = list(values)
        with self._database.connection() as connection:
            business = self._member_business(connection, account, slug)
            if fields:
                assignments = ", ".join(f"{field} = %s" for field in fields)
                connection.execute(
                    f"UPDATE businesses SET {assignments} WHERE id = %s",
                    (*values.values(), business.id),
                )
                business = self._member_business(connection, account, slug)
            payment_account = self._payment_account(connection, business) if "name" in fields else None
            settings = self._settings(connection, business)
        if payment_account is not None and self._payments is not None:
            try:
                self._payments.rename_account(payment_account, business.name)
            except ProviderUnavailableError:
                LOGGER.warning("payment account not renamed business=%s", slug)
        return settings

    @staticmethod
    def _payment_account(connection: psycopg.Connection[Any], business: Business) -> str | None:
        """Read the business's payment account, if it has one.

        Args:
            connection: An open connection.
            business: The business.

        Returns:
            The account identifier, or ``None``.
        """
        row: Any = connection.execute(
            "SELECT payment_account_id FROM businesses WHERE id = %s", (business.id,)
        ).fetchone()
        return None if row is None else row[0]

    @staticmethod
    def _reminder_settings(connection: psycopg.Connection[Any], business: Business) -> ReminderSettings:
        """Read the reminder settings of a loaded business.

        Args:
            connection: An open connection.
            business: The business.

        Returns:
            Its reminder settings, and whether its plan includes the earlier reminder.
        """
        row: Any = connection.execute(
            "SELECT (plan = ANY(%s::text[]) OR COALESCE(trial_ends_at > now(), false)), reminder_day_enabled, "
            "reminder_early_enabled, reminder_early_hours::int, reminder_note, reminder_heading, reminder_intro "
            "FROM businesses WHERE id = %s",
            (list(PAID_PLANS), business.id),
        ).fetchone()
        return from_row(ReminderSettings, row)

    def reminder_settings(self, account: str, slug: str) -> ReminderSettings:
        """Read a business's reminder settings.

        Args:
            account: The verified account identifier.
            slug: The business's public identifier.

        Returns:
            The settings.

        Raises:
            NotFoundError: If the account does not manage the business.
        """
        with self._database.connection() as connection:
            return self._reminder_settings(connection, self._member_business(connection, account, slug))

    def update_reminder_settings(self, account: str, slug: str, changes: ReminderChanges) -> ReminderSettings:
        """Change some reminder settings. Reminders not yet sent follow the new settings.

        Args:
            account: The verified account identifier.
            slug: The business's public identifier.
            changes: The fields to change, checked by the record.

        Returns:
            The updated settings.

        Raises:
            NotFoundError: If the account does not manage the business.
            InvalidChangeError: If the earlier reminder is changed on a plan that does not include it. Nothing is
                changed.
        """
        given = changes.model_fields_set
        fields = [name for name in _REMINDER_COLUMNS if name in given]
        with self._database.connection() as connection:
            business = self._member_business(connection, account, slug)
            current = self._reminder_settings(connection, business)
            if not current.early_allowed and given & {"early_enabled", "early_hours"}:
                raise InvalidChangeError("The earlier reminder is part of the paid plans. Upgrade to change it.")
            if fields:
                assignments = ", ".join(f"{_REMINDER_COLUMNS[name]} = %s" for name in fields)
                connection.execute(
                    f"UPDATE businesses SET {assignments} WHERE id = %s",
                    (*(getattr(changes, name) for name in fields), business.id),
                )
            return self._reminder_settings(connection, business)

    def preview_reminder(
        self,
        account: str,
        slug: str,
        note: OwnerReminderNote | None,
        heading: OwnerReminderHeading | None = None,
        intro: OwnerReminderIntro | None = None,
    ) -> ReminderPreview:
        """Show the reminder customers get, using wording that may not be saved yet.

        Args:
            account: The verified account identifier.
            slug: The business's public identifier.
            note: The note as typed, already checked, or ``None`` for no note.
            heading: The heading as typed, or ``None`` for the standard one.
            intro: The opening message as typed, or ``None`` for the standard one.

        Returns:
            The subject and HTML body of the reminder for a made-up booking.

        Raises:
            NotFoundError: If the account does not manage the business, or there is no email sender here.
        """
        with self._database.connection() as connection:
            business = self._member_business(connection, account, slug)
        if self._notifier is None:
            raise NotFoundError("Reminders are not available here.")
        message = self._notifier.sample_reminder(business.id, "customer@example.com", note, heading, intro)
        if message is None:
            raise NotFoundError("Business not found.")
        return ReminderPreview(subject=message.subject, html=message.html)

    def send_reminder_test(
        self,
        account: str,
        slug: str,
        to: str,
        note: OwnerReminderNote | None,
        heading: OwnerReminderHeading | None = None,
        intro: OwnerReminderIntro | None = None,
    ) -> str:
        """Email the reminder, for a made-up booking, to the owner's own address.

        Args:
            account: The verified account identifier.
            slug: The business's public identifier.
            to: The owner's sign-in address, read from their verified token, never from the request.
            note: The note as typed, already checked, or ``None`` for no note.
            heading: The heading as typed, or ``None`` for the standard one.
            intro: The opening message as typed, or ``None`` for the standard one.

        Returns:
            ``sent``, ``skipped`` when email is not configured, or ``failed``.

        Raises:
            NotFoundError: If the account does not manage the business, or there is no email sender here.
            TooManyRequestsError: If the business has already sent :data:`REMINDER_TESTS_PER_HOUR` in the last hour.
        """
        with self._database.connection() as connection:
            business = self._member_business(connection, account, slug)
            if self._notifier is None:
                raise NotFoundError("Reminders are not available here.")
            connection.execute("SELECT 1 FROM businesses WHERE id = %s FOR UPDATE", (business.id,))
            row: Any = connection.execute(
                "SELECT count(*) FROM reminder_tests WHERE business_id = %s AND created_at > now() - interval '1 hour'",
                (business.id,),
            ).fetchone()
            if int(row[0]) >= REMINDER_TESTS_PER_HOUR:
                raise TooManyRequestsError("You have sent several test emails. Please try again in a little while.")
            connection.execute("INSERT INTO reminder_tests (business_id) VALUES (%s)", (business.id,))
        outcome = self._notifier.send_reminder_test(business.id, to, note, heading, intro)
        if outcome == "dropped":
            raise NotFoundError("Business not found.")
        return outcome

    @staticmethod
    def _setup_state(connection: psycopg.Connection[Any], business: Business) -> SetupState:
        """Read a business's set-up steps.

        Args:
            connection: An open connection.
            business: The business.

        Returns:
            The state.
        """
        row: Any = connection.execute(
            "SELECT services_checked_at IS NOT NULL, hours_checked_at IS NOT NULL, link_shared_at IS NOT NULL, "
            "setup_hidden FROM businesses WHERE id = %s",
            (business.id,),
        ).fetchone()
        return SetupState(services_checked=row[0], hours_checked=row[1], link_shared=row[2], hidden=row[3])

    def setup_state(self, account: str, slug: str) -> SetupState:
        """Read what a business has confirmed on its set-up steps.

        Args:
            account: The verified account identifier.
            slug: The business's public identifier.

        Returns:
            The state.

        Raises:
            NotFoundError: If the account does not manage the business.
        """
        with self._database.connection() as connection:
            return self._setup_state(connection, self._member_business(connection, account, slug))

    def update_setup_state(self, account: str, slug: str, changes: SetupChanges) -> SetupState:
        """Record confirmed set-up steps, or put the set-up box away. A repeat changes nothing.

        Args:
            account: The verified account identifier.
            slug: The business's public identifier.
            changes: The fields to change, checked by the record.

        Returns:
            The updated state.

        Raises:
            NotFoundError: If the account does not manage the business.
        """
        given = changes.model_fields_set
        assignments = [
            f"{column} = COALESCE({column}, now())" for name, column in _SETUP_STEPS.items() if name in given
        ]
        values: list[object] = []
        if "hidden" in given:
            assignments.append("setup_hidden = %s")
            values.append(changes.hidden)
        with self._database.connection() as connection:
            business = self._member_business(connection, account, slug)
            if assignments:
                connection.execute(
                    f"UPDATE businesses SET {', '.join(assignments)} WHERE id = %s", (*values, business.id)
                )
            return self._setup_state(connection, business)

    def open_times(
        self, account: str, slug: str, service_slug: str, start: date, days: int
    ) -> tuple[Business, Service, list[DayAvailability]]:
        """List the sessions the business itself may book a customer into, and how this person may have one paid.

        Opening hours, breaks, days off and other bookings apply; the notice period and the booking window do not.

        Args:
            account: The verified account identifier.
            slug: The business's public identifier.
            service_slug: The service.
            start: First local date.
            days: Number of days, capped at the same limit as a customer's request.

        Returns:
            The business, with ``payment_options`` set to how a paid booking this person adds may be paid
            (``venue``, and ``online`` for a payment link when the business takes online payment and the person may
            send one), the service and each open day's sessions.

        Raises:
            NotFoundError: If the account is not on the team, or the business offers no such service.
            PermissionDeniedError: If a staff member has not been allowed to add bookings.
        """
        count = min(max(days, 1), MAX_DAYS_PER_REQUEST)
        dates = [start + timedelta(days=offset) for offset in range(count)]
        with self._database.connection() as connection:
            actor = self._access(connection, account, slug, "add_bookings")[1]
            business = BookingService._business(connection, slug)
            service = BookingService._service(connection, business, service_slug)
            found = self._bookings._days(connection, business, service, dates, for_business=True)
        options = []
        if business.pay_at_venue:
            options.append("venue")
        if actor.permissions.request_payment and "online" in self._bookings.payment_options(business):
            options.append("online")
        return business.model_copy(update={"payment_options": tuple(options)}), service, found

    def add_booking(self, account: str, slug: str, request: BookingRequest) -> tuple[Business, OwnerBooking]:
        """Add a booking for a customer, as a phone or walk-in booking. The customer gets the usual emails.

        See :meth:`booking.service.BookingService.create_booking` with ``added_by``: the notice period and booking
        window do not apply, and the booking is free, paid at the venue, or paid through a payment link emailed to
        the customer (``pay`` is ``online``). It records who added it, and who sent the link.

        Args:
            account: The verified account identifier.
            slug: The business's public identifier.
            request: The booking. The customer's email is required.

        Returns:
            The business and the new booking, or the one an earlier request with the same idempotency key made.

        Raises:
            NotFoundError: If the account is not on the team, or the business offers no such service.
            PermissionDeniedError: If a staff member has not been allowed to add bookings, or to send a payment link
                when one was asked for.
            booking.service.PaymentUnavailableError: If a payment link was asked for and the business cannot take
                online payment or the appointment is too soon, or a paid service cannot be paid at the venue.
            booking.service.InvalidSlotError: If the time is not an open session.
            booking.service.SlotTakenError: If another booking took the time first.
            booking.service.IdempotencyKeyReuseError: If the key was used for a different request.
        """

        def check(connection: psycopg.Connection[Any]) -> tuple[str, str]:
            """Check the person may add bookings, and send a payment link if asked, on the booking's own connection."""
            actor = self._access(connection, account, slug, "add_bookings")[1]
            if request.pay == "online" and not actor.permissions.request_payment:
                raise PermissionDeniedError("You don't have permission to do that. Ask the owner of this business.")
            return actor.user_id, actor.name

        made = self._bookings.create_booking(slug, request, added_by=check)
        return self.booking_by_reference(account, slug, made.reference)

    def move_booking(
        self, account: str, slug: str, reference: str, day: date, start: str
    ) -> tuple[Business, OwnerBooking]:
        """Move a confirmed booking that has not started to another open session of the same service.

        The notice period and booking window do not apply. The customer is emailed the new time.

        Args:
            account: The verified account identifier.
            slug: The business's public identifier.
            reference: The booking reference, in any letter case.
            day: The new local date.
            start: The new local start, ``HH:MM``.

        Returns:
            The business and the booking after the move.

        Raises:
            NotFoundError: If the account is not on the team, or it has no such booking.
            PermissionDeniedError: If a staff member has not been allowed to add and move bookings.
            InvalidChangeError: If the booking is not confirmed, or has already started.
            booking.service.InvalidSlotError: If the new time is not an open session, or is the current time.
            booking.service.SlotTakenError: If another booking took the new time first.
        """
        wanted = reference.strip().upper()
        if not REFERENCE_PATTERN.match(wanted):
            raise NotFoundError("Booking not found.")
        if time_to_minutes(start) is None:
            raise InvalidSlotError("That time is not available.")
        try:
            with self._database.connection() as connection:
                business = self._member_business(connection, account, slug, "add_bookings")
                locked: Any = connection.execute(
                    "SELECT b.id::text, b.status, b.starts_at, s.id::text, s.slug, s.name, s.duration_minutes, "
                    "b.price_minor FROM bookings b JOIN services s ON s.id = b.service_id "
                    "WHERE b.business_id = %s AND b.reference = %s FOR UPDATE OF b",
                    (business.id, wanted),
                ).fetchone()
                if locked is None:
                    raise NotFoundError("Booking not found.")
                if locked[1] != "confirmed":
                    raise InvalidChangeError("Only a confirmed booking can be moved.")
                if locked[2] <= datetime.now(UTC):
                    raise InvalidChangeError("This booking has already started, so it can't be moved.")
                service = from_row(Service, (locked[3], locked[4], locked[5], locked[6], locked[7]))
                wait_for_days_off(connection, business.id)
                release_expired_holds(connection, business.id)
                found = self._bookings._days(
                    connection, business, service, [day], exclude_reference=wanted, for_business=True
                )
                slot = next((s for d in found for s in d.slots if s.time == start and s.available), None)
                if slot is None or slot.starts_at == locked[2]:
                    raise InvalidSlotError("That time is not available.")
                gap = timedelta(minutes=normalize_break(business.break_minutes))
                connection.execute(
                    "UPDATE bookings SET starts_at = %s, ends_at = %s, blocked_until = %s, "
                    "move_count = move_count + 1, moved_at = now(), reminder_attempts = 0, reminder_early_attempts = 0 "
                    "WHERE id = %s",
                    (slot.starts_at, slot.ends_at, slot.ends_at + gap, locked[0]),
                )
        except (errors.ExclusionViolation, errors.DeadlockDetected):
            # See BookingService.create_booking: a deadlock between overlapping requests means the time is taken.
            raise SlotTakenError("That time has just been booked.") from None
        if self._notifier is not None:
            self._notifier.booking_event("moved", str(locked[0]), None)
        return self.booking_by_reference(account, slug, wanted)

    def cancel_booking(self, account: str, slug: str, reference: str) -> tuple[Business, OwnerBooking]:
        """Cancel a booking on the business's behalf. No deadline applies; the customer is emailed.

        A booking paid online is refunded in full first, through the gateway that took the payment; if that
        fails, the booking is left as it was. Cancelling an already cancelled booking changes nothing and sends
        nothing.

        Args:
            account: The verified account identifier.
            slug: The business's public identifier.
            reference: The booking reference, in any letter case.

        Returns:
            The business and the booking after the change.

        Raises:
            NotFoundError: If the account is not on the business's team, or it has no such booking.
            PermissionDeniedError: If a staff member has not been allowed to cancel.
            booking.refunds.RefundUnavailableError: If a paid booking cannot be refunded automatically.
            payments.base.ProviderUnavailableError: If the refund failed. Nothing was changed; a repeat is safe.
        """
        wanted = reference.strip().upper()
        if not REFERENCE_PATTERN.match(wanted):
            raise NotFoundError("Booking not found.")
        with self._database.connection() as connection:
            business, actor = self._access(connection, account, slug, "cancel_refund")
            locked: Any = connection.execute(
                "SELECT b.id::text, b.payment_status, b.payment_provider, b.payment_id, z.payment_account_id "
                "FROM bookings b JOIN businesses z ON z.id = b.business_id "
                "WHERE b.business_id = %s AND b.reference = %s AND b.status = 'confirmed' FOR UPDATE OF b",
                (business.id, wanted),
            ).fetchone()
            changed: Any = None
            if locked is not None:
                paid = locked[1] == "paid"
                if paid:
                    # The refund comes first: a failed refund leaves the booking untouched, and a repeat is safe.
                    refund_paid_booking(self._refunds, locked[2], locked[4], locked[3], wanted)
                changed = connection.execute(
                    "UPDATE bookings SET status = 'cancelled', cancelled_at = now(), cancelled_by = %s, "
                    "cancelled_by_user = %s, cancelled_by_name = %s, "
                    "payment_status = CASE WHEN %s THEN 'refunded' ELSE payment_status END "
                    "WHERE id = %s RETURNING id::text",
                    (actor.role, actor.user_id, actor.name, paid, locked[0]),
                ).fetchone()
            row = connection.execute(
                f"SELECT {_BOOKING_COLUMNS} FROM bookings b JOIN services s ON s.id = b.service_id "
                "WHERE b.business_id = %s AND b.reference = %s",
                (business.id, wanted),
            ).fetchone()
        if row is None:
            raise NotFoundError("Booking not found.")
        if changed is not None and self._notifier is not None:
            self._notifier.booking_event("cancelled", str(changed[0]), None)
        return business, from_row(OwnerBooking, row)
