"""The bounded booking service: the only booking code that reaches the database.

Trust path: ``api -> booking.service -> postgres.Database -> PostgreSQL``.

The service decides everything that matters for a booking on the server: which services exist, their
price, which sessions are free and whether a requested time is a real, bookable session. The caller
supplies only identifiers, a date, a time and the customer's details.

Paid services:
    * Each business chooses how its customers pay: online through its own payment account, at the venue,
      or both (:func:`payment_options`). Online needs a ready payment account, the business's choice and
      a plan that includes it (every plan, for now: see :data:`ONLINE_PAYMENTS_NEED_PAID_PLAN`). A paid service with no way to pay raises :class:`PaymentUnavailableError`.
    * A booking paid at the venue is confirmed at once and marked ``at_venue``.
    * A booking paid online starts as a hold (``pending_payment``) that blocks its time for
      :data:`HOLD_MINUTES`, and the customer is sent to a provider-hosted checkout on the business's own
      account. Only a verified payment notification confirms it (see ``booking.payments``).
    * An unpaid hold is released lazily: :func:`release_expired_holds` marks it ``expired`` before any
      new booking or move of the same business, so no scheduler is needed.

Bookings added by the business:
    * The owner, or a staff member allowed to, may add a booking for a customer (:meth:`BookingService.create_booking`
      with ``added_by``). Opening hours, breaks, days off and other bookings apply; the notice period and the
      booking window do not, so a phone booking for later today or far ahead is possible. A time already past is
      never offered. Such a booking is free, paid at the venue, or paid online through a payment link.
    * A payment link is the online checkout sent to the customer by email. The booking is held until
      :func:`link_hold_until`: 24 hours, or the appointment's start if that is sooner. An unpaid link hold is
      released like any other hold, and ``booking.reminders`` tells the customer and the business once.

Double-booking is prevented twice: the service checks availability, and the ``bookings_no_overlap``
exclusion constraint refuses an overlapping row even when two requests race.
"""

import hashlib
import json
import logging
import secrets
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Annotated, Any, Protocol
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import psycopg
from psycopg import errors
from pydantic import BaseModel, InstanceOf, StringConstraints

from booking.availability import (
    Block,
    Slot,
    booking_window,
    day_slots,
    normalize_break,
    session_label,
    time_to_minutes,
    weekday_index,
)
from booking.links import CustomerLinks, as_links
from contracts import (
    STRICT,
    AwareDatetime,
    BookingStatus,
    BreakMinutes,
    BusinessName,
    BusinessSlug,
    Currency,
    CustomerEmail,
    CustomerName,
    CustomerNote,
    CustomerPhone,
    DurationMinutes,
    EventKind,
    IdempotencyKey,
    ManageToken,
    NoticeMinutes,
    PaymentStatus,
    Plan,
    PriceMinor,
    Reference,
    SecureUrl,
    ServiceName,
    ServiceSlug,
    WindowDays,
    from_row,
)
from mail import Message
from payments.base import AccountPayments, CheckoutOrder, ProviderUnavailableError
from postgres import Database, set_business

LOGGER = logging.getLogger(__name__)

IDEMPOTENCY_INDEX = "bookings_idempotency_per_business"
"""The unique index that makes an idempotency key one booking within a business."""

MAX_DAYS_PER_REQUEST = 14
"""The most days one availability request may cover."""

REFERENCE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
"""Booking-reference characters. Letters and digits that are easily confused are left out."""

REFERENCE_LENGTH = 10

MANAGE_TOKEN_BYTES = 24
"""Random bytes in a manage code: 48 hex characters, the only credential a manage link carries."""

PAID_PLANS = ("starter", "pro")
"""Plans billed monthly. Each includes online card payments."""

ONLINE_PAYMENTS_NEED_PAID_PLAN = False
"""Whether online card payments need a paid plan or the trial. Off: every plan includes them until plan
contents are decided. Switching it on restores the plan rule everywhere it is checked."""

TRIAL_DAYS = 14
"""Length of the trial every new business starts with: the paid features, without a card."""

CHECKOUT_MINUTES = 31
"""How long a checkout accepts payment. The provider's minimum is 30 minutes."""

HOLD_MINUTES = CHECKOUT_MINUTES + 5
"""How long a paid booking holds its time: the checkout's life plus a margin, so that a payment made in
the checkout's last minute still finds its time held."""

LINK_CHECKOUT_LIMIT = timedelta(hours=24) - timedelta(minutes=1)
"""How long a payment link's checkout stays open at most. The provider's maximum is 24 hours from the checkout's
creation; the checkout is created just after this is measured, and a minute is kept for clock differences."""

HOLD_MARGIN = timedelta(minutes=HOLD_MINUTES - CHECKOUT_MINUTES)
"""How much longer a hold lasts than its checkout."""

ADDED_DAYS_AHEAD = 366
"""How many days ahead, counting today, the business itself may add or move a booking to."""

AddedBy = Callable[[psycopg.Connection[Any]], tuple[str, str]]
"""Checks, on the booking's own connection, that the signed-in person may add a booking, and gives their account
identifier and the name shown beside what they did. It raises when they may not."""


class BookingError(Exception):
    """Base class for booking outcomes the API reports to the caller. Messages are fixed and public."""


class NotFoundError(BookingError):
    """The business or service does not exist, or the service is not offered."""


class PaymentUnavailableError(BookingError):
    """The service has a price and the business cannot take an online payment now."""


class InvalidSlotError(BookingError):
    """The requested date and time are not a bookable session for this service."""


class SlotTakenError(BookingError):
    """The session was free when checked but another booking took it first."""


class IdempotencyKeyReuseError(BookingError):
    """The idempotency key was already used for a different booking request."""


class Business(BaseModel):
    """A business as the booking service needs it.

    Attributes:
        id: Internal identifier. Never sent to a browser.
        slug: Public identifier used in URLs.
        name: Display name.
        time_zone: IANA time zone name.
        currency: ISO 4217 code.
        break_minutes: Break between sessions.
        notice_minutes: How long before a session it may still be booked.
        window_days: How many days ahead, counting today, are open for booking.
        payment_account_id: The business's payment account, or ``None``.
        payments_enabled: Whether the business's payment account can take payments.
        plan: The business's plan.
        trial_ends_at: When the business's trial ends, or ``None``.
        pay_online: The business offers online payment.
        pay_at_venue: The business offers payment at the venue.
        public_address: Address shown to customers, or ``None``.
        public_phone: Phone shown to customers, or ``None``.
        public_email: Email shown to customers, or ``None``.
        payment_options: How paid services can be paid now, filled in by :meth:`BookingService.list_services`.
            It must stay the last field: a business is loaded from a database row by position, and this
            field is never part of the row.
    """

    model_config = STRICT

    id: Annotated[str, StringConstraints(min_length=1)]
    slug: BusinessSlug
    name: BusinessName
    time_zone: Annotated[str, StringConstraints(min_length=1, max_length=64)]
    currency: Currency
    break_minutes: BreakMinutes
    notice_minutes: NoticeMinutes
    window_days: WindowDays
    payment_account_id: Annotated[str, StringConstraints(min_length=1, max_length=255)] | None = None
    payments_enabled: bool = False
    plan: Plan = "free"
    trial_ends_at: AwareDatetime | None = None
    pay_online: bool = False
    pay_at_venue: bool = True
    public_address: Annotated[str, StringConstraints(min_length=3, max_length=200)] | None = None
    public_phone: Annotated[str, StringConstraints(min_length=5, max_length=32)] | None = None
    public_email: Annotated[str, StringConstraints(min_length=3, max_length=254)] | None = None
    payment_options: tuple[Annotated[str, StringConstraints(pattern="^(online|venue)$")], ...] = ()

    @property
    def zone(self) -> ZoneInfo:
        """The business's time zone.

        Returns:
            The zone object.

        Raises:
            NotFoundError: If the stored zone name is unknown, so the business cannot take bookings.
        """
        try:
            return ZoneInfo(self.time_zone)
        except (ZoneInfoNotFoundError, ValueError):
            raise NotFoundError("Business not found.") from None


class Service(BaseModel):
    """A bookable service.

    Attributes:
        id: Internal identifier. Never sent to a browser.
        slug: Public identifier.
        name: Display name.
        duration_minutes: Session length.
        price_minor: Price in minor units, such as pence. ``0`` means free.
    """

    model_config = STRICT

    id: Annotated[str, StringConstraints(min_length=1)]
    slug: ServiceSlug
    name: ServiceName
    duration_minutes: DurationMinutes
    price_minor: PriceMinor


@dataclass(frozen=True)
class DayAvailability:
    """One day's sessions for one service.

    Attributes:
        date: The local date.
        slots: The sessions, available or not.
    """

    date: date
    slots: list[Slot]


class BookingRequest(BaseModel):
    """What a customer asks for. The API checks the same rules before it arrives here, with the same types, so a
    request the API accepts is never refused here.

    Attributes:
        service: Service slug.
        date: Local date.
        time: Local start time as ``HH:MM``.
        name: Customer name.
        email: Customer email.
        phone: Customer phone, if given.
        note: Customer's note or question, if given.
        pay: ``online`` or ``venue`` for a paid service, or ``None`` to let the business's options decide,
            preferring online.
        idempotency_key: A random key the customer's page sends with one booking attempt. A repeat of the same
            request with the same key returns the booking already made. ``None`` means no repeat protection.
    """

    model_config = STRICT

    service: ServiceSlug
    date: date
    time: Annotated[str, StringConstraints(pattern=r"^\d{2}:\d{2}$")]
    name: CustomerName
    email: CustomerEmail
    phone: CustomerPhone | None
    note: CustomerNote | None
    pay: Annotated[str, StringConstraints(pattern="^(online|venue)$")] | None = None
    idempotency_key: IdempotencyKey | None = None


class Confirmation(BaseModel):
    """A new booking, as returned to the customer.

    Attributes:
        reference: The public booking reference.
        service: The booked service.
        slot: The booked session.
        manage_token: The manage code, given once to the person who booked. Only its hash is stored. A
            paid booking gets its code by email once the payment is confirmed.
        status: ``confirmed``, or ``pending_payment`` while a paid booking waits for its payment. A replay
            reports the booking's current status, which may be any booking status.
        checkout_url: Where to pay, for a booking paid online.
        payment_status: ``not_required``, ``awaiting`` (paying online) or ``at_venue``; on a replay, the
            booking's current payment status.
        replayed: ``True`` when this is a booking made by an earlier request with the same idempotency key. It
            carries no manage code and no checkout link, which are not stored.
    """

    model_config = STRICT

    reference: Reference
    service: InstanceOf[Service]
    slot: InstanceOf[Slot]
    manage_token: ManageToken | None = None
    status: BookingStatus = "confirmed"
    checkout_url: SecureUrl | None = None
    payment_status: PaymentStatus = "not_required"
    replayed: bool = False


class BookingNotifier(Protocol):
    """What the booking services need to announce a change. It must never raise."""

    def booking_event(
        self, kind: EventKind, booking_id: str, manage_token: str | None, business_id: str | None = None
    ) -> None:
        """Send the emails for one booking event and record the attempts.

        Args:
            kind: ``confirmed``, ``cancelled`` or ``moved``.
            booking_id: The booking's internal identifier.
            manage_token: The manage code when the caller holds it, so a link can be included.
            business_id: The business, when already known by the caller.
        """
        ...

    def payment_link(self, booking_id: str, checkout_url: str, business_id: str | None = None) -> None:
        """Email the customer the link to pay for a booking the business added, and record the attempt.

        Args:
            booking_id: The booking's internal identifier.
            checkout_url: The checkout link. It is not stored, so it can only be sent now.
            business_id: The business, when already known by the caller.
        """
        ...

    def sample_reminder(
        self, business_id: str, to: str, note: str | None, heading: str | None = None, intro: str | None = None
    ) -> Message | None:
        """Build the reminder a customer would get, for a made-up booking, using the given note.

        Args:
            business_id: The business's internal identifier.
            to: Where the message is addressed.
            note: The note to show, or ``None``.
            heading: The heading to show, or ``None`` for the standard one.
            intro: The opening message to show, or ``None`` for the standard one.

        Returns:
            The message, or ``None`` when the business is gone.
        """
        ...

    def send_reminder_test(
        self, business_id: str, to: str, note: str | None, heading: str | None = None, intro: str | None = None
    ) -> str:
        """Send the sample reminder to one address and record it.

        Args:
            business_id: The business's internal identifier.
            to: The address to send to.
            note: The note to show, or ``None``.
            heading: The heading to show, or ``None`` for the standard one.
            intro: The opening message to show, or ``None`` for the standard one.

        Returns:
            ``sent``, ``skipped``, ``failed`` or ``dropped``.
        """
        ...


class BookingBackend(Protocol):
    """What the API needs from the booking service. Tests substitute a fake."""

    def list_services(self, business_slug: str) -> tuple[Business, list[Service]]:
        """See :meth:`BookingService.list_services`.

        Args:
            business_slug: The business's public identifier.

        Returns:
            The business and its offered services.
        """
        ...

    def availability(
        self, business_slug: str, service_slug: str, start: date, days: int
    ) -> tuple[Business, Service, list[DayAvailability]]:
        """See :meth:`BookingService.availability`.

        Args:
            business_slug: The business's public identifier.
            service_slug: The service's public identifier.
            start: First local date wanted.
            days: Number of days wanted.

        Returns:
            The business, the service and each day's sessions.
        """
        ...

    def create_booking(self, business_slug: str, request: BookingRequest) -> Confirmation:
        """See :meth:`BookingService.create_booking`.

        Args:
            business_slug: The business's public identifier.
            request: What the customer asked for.

        Returns:
            The confirmed booking.
        """
        ...


def request_fingerprint(request: BookingRequest) -> bytes:
    """Hash what a booking request asks for, apart from its idempotency key.

    Args:
        request: The request.

    Returns:
        A SHA-256 digest that is the same for the same request, so a key reused for another request is noticed.
    """
    parts = [
        request.service,
        request.date.isoformat(),
        request.time,
        request.name,
        request.email,
        request.phone,
        request.note,
        request.pay,
    ]
    return hashlib.sha256(json.dumps(parts, ensure_ascii=True, separators=(",", ":")).encode("ascii")).digest()


def hash_token(token: str) -> bytes:
    """Hash a manage code for storage and comparison.

    Args:
        token: The manage code.

    Returns:
        Its SHA-256 digest.
    """
    return hashlib.sha256(token.encode("ascii", "replace")).digest()


def online_payments_allowed(plan: str, trial_ends_at: datetime | None, now: datetime) -> bool:
    """Decide whether a business's plan includes online card payments.

    Args:
        plan: The business's plan.
        trial_ends_at: When its trial ends, or ``None``.
        now: The current instant.

    Returns:
        ``True`` on every plan while :data:`ONLINE_PAYMENTS_NEED_PAID_PLAN` is off. Otherwise ``True`` on a
        paid plan (also while a renewal is overdue) or during the trial.
    """
    if not ONLINE_PAYMENTS_NEED_PAID_PLAN:
        return True
    return plan in PAID_PLANS or (trial_ends_at is not None and trial_ends_at > now)


def link_hold_until(now: datetime, starts_at: datetime) -> datetime | None:
    """Decide how long a payment link holds a booking's time.

    The checkout closes at the earlier of :data:`LINK_CHECKOUT_LIMIT` from now and :data:`HOLD_MARGIN` before the
    start. The hold lasts :data:`HOLD_MARGIN` longer, so a payment made in the checkout's last minute still finds its
    time held; it never lasts past the start.

    Args:
        now: The current instant.
        starts_at: When the booking starts.

    Returns:
        When the hold runs out, or ``None`` when the start is too close for the provider's shortest checkout of
        :data:`CHECKOUT_MINUTES`.
    """
    closes = min(now + LINK_CHECKOUT_LIMIT, starts_at - HOLD_MARGIN)
    if closes < now + timedelta(minutes=CHECKOUT_MINUTES):
        return None
    return closes + HOLD_MARGIN


def wait_for_days_off(connection: psycopg.Connection[Any], business_id: str) -> None:
    """Take a share lock on the business row before its days off are read for a booking or a move.

    The owner adds days off while holding this row for update. Without the lock, a booking could read the days
    off just before a new one commits, land on it, and be missed by the owner's count of bookings inside it.
    With it, the booking waits for the owner's change and then sees the new day off. Bookings for the same
    business share the lock, so they do not wait for each other.

    Args:
        connection: An open connection, inside the transaction that is about to take a time.
        business_id: The business.
    """
    connection.execute("SELECT 1 FROM businesses WHERE id = %s FOR SHARE", (business_id,))


def release_expired_holds(connection: psycopg.Connection[Any], business_id: str) -> None:
    """Mark a business's unpaid holds whose time has run out as ``expired``, releasing their time.

    Args:
        connection: An open connection, inside the transaction that is about to take a time.
        business_id: The business.
    """
    connection.execute(
        "UPDATE bookings SET status = 'expired' "
        "WHERE business_id = %s AND status = 'pending_payment' AND hold_expires_at <= now()",
        (business_id,),
    )


def new_reference() -> str:
    """Generate a booking reference from a cryptographically secure source.

    Returns:
        :data:`REFERENCE_LENGTH` characters from :data:`REFERENCE_ALPHABET`.
    """
    return "".join(secrets.choice(REFERENCE_ALPHABET) for _ in range(REFERENCE_LENGTH))


class BookingService:
    """Booking operations backed by PostgreSQL."""

    def __init__(
        self,
        database: Database,
        clock: Callable[[], datetime] | None = None,
        notifier: BookingNotifier | None = None,
        payments: AccountPayments | None = None,
        site_url: str | CustomerLinks | None = None,
    ) -> None:
        """Create the service. Performs no I/O.

        Args:
            database: The database boundary.
            clock: Returns the current aware instant. ``None`` means the system clock in UTC.
            notifier: Sends booking emails after a change is committed. ``None`` sends nothing.
            payments: The payment provider for paid services. ``None`` means paid services cannot be booked.
            site_url: Where checkouts return to: a site URL (staging page layout) or customer links. ``None``
                means paid services cannot be booked.
        """
        self._database = database
        self._clock = clock if clock is not None else (lambda: datetime.now(UTC))
        self._notifier = notifier
        self._payments = payments
        self._links = as_links(site_url)

    @staticmethod
    def _business(connection: psycopg.Connection[Any], slug: str) -> Business:
        """Load a business by slug.

        Args:
            connection: An open connection.
            slug: The business's public identifier.

        Returns:
            The business.

        Raises:
            NotFoundError: If no business has that slug.
        """
        found = connection.execute("SELECT app_private.business_id_for_slug(%s)", (slug,)).fetchone()
        if found is None or found[0] is None:
            raise NotFoundError("Business not found.")
        business_id = str(found[0])
        set_business(connection, business_id)
        row = connection.execute(
            "SELECT id::text, slug, name, time_zone, currency, break_minutes, notice_minutes, window_days, "
            "payment_account_id, payments_enabled, plan, trial_ends_at, pay_online, pay_at_venue, "
            "public_address, public_phone, public_email "
            "FROM businesses WHERE id = %s AND slug = %s",
            (business_id, slug),
        ).fetchone()
        if row is None:
            raise NotFoundError("Business not found.")
        return from_row(Business, row)

    @staticmethod
    def _service(connection: psycopg.Connection[Any], business: Business, slug: str) -> Service:
        """Load an offered service of a business by slug.

        Args:
            connection: An open connection.
            business: The business.
            slug: The service's public identifier.

        Returns:
            The service.

        Raises:
            NotFoundError: If the business offers no active service with that slug.
        """
        row = connection.execute(
            "SELECT id::text, slug, name, duration_minutes, price_minor FROM services "
            "WHERE business_id = %s AND slug = %s AND active",
            (business.id, slug),
        ).fetchone()
        if row is None:
            raise NotFoundError("Service not found.")
        return from_row(Service, row)

    @staticmethod
    def _blocks(connection: psycopg.Connection[Any], business: Business) -> dict[int, list[Block]]:
        """Load the business's working blocks, grouped by weekday (0 = Sunday).

        Args:
            connection: An open connection.
            business: The business.

        Returns:
            Blocks per weekday. A weekday with no blocks is closed.
        """
        rows = connection.execute(
            "SELECT weekday, start_time, end_time FROM weekly_hours WHERE business_id = %s",
            (business.id,),
        ).fetchall()
        blocks: dict[int, list[Block]] = {}
        for weekday, start, end in rows:
            blocks.setdefault(weekday, []).append(Block(start.hour * 60 + start.minute, end.hour * 60 + end.minute))
        return blocks

    @staticmethod
    def _closed_days(connection: psycopg.Connection[Any], business: Business, first: date, last: date) -> set[date]:
        """Load the days the business has taken off within a run of dates.

        A day off closes whole local days. It never changes a booking that already exists: it only removes
        sessions from what customers can choose, book or move to.

        Args:
            connection: An open connection.
            business: The business.
            first: The first date asked about.
            last: The last date asked about.

        Returns:
            The closed dates between ``first`` and ``last``.
        """
        rows = connection.execute(
            "SELECT first_day, last_day FROM time_off WHERE business_id = %s AND last_day >= %s AND first_day <= %s",
            (business.id, first, last),
        ).fetchall()
        closed: set[date] = set()
        for start, end in rows:
            day = max(start, first)
            while day <= min(end, last):
                closed.add(day)
                day += timedelta(days=1)
        return closed

    @staticmethod
    def _booked(
        connection: psycopg.Connection[Any],
        business: Business,
        start: datetime,
        end: datetime,
        exclude_reference: str | None = None,
    ) -> list[tuple[datetime, datetime]]:
        """Load the ranges already taken that touch a period.

        Args:
            connection: An open connection.
            business: The business.
            start: Start of the period.
            end: End of the period.
            exclude_reference: A booking to leave out, so that moving a booking does not collide with itself.

        Returns:
            ``(starts_at, blocked_until)`` for each confirmed booking and each unexpired hold overlapping
            the period, widened by the current break so that a new session cannot start inside the break
            before a booking.
        """
        gap = timedelta(minutes=normalize_break(business.break_minutes))
        rows = connection.execute(
            "SELECT starts_at, blocked_until FROM bookings WHERE business_id = %s "
            "AND (status = 'confirmed' OR (status = 'pending_payment' AND hold_expires_at > now())) "
            "AND starts_at < %s AND blocked_until > %s AND reference IS DISTINCT FROM %s",
            (business.id, end + gap, start - gap, exclude_reference),
        ).fetchall()
        return [(row[0], row[1]) for row in rows]

    def _days(
        self,
        connection: psycopg.Connection[Any],
        business: Business,
        service: Service,
        dates: Sequence[date],
        exclude_reference: str | None = None,
        for_business: bool = False,
    ) -> list[DayAvailability]:
        """Build the sessions for a run of dates inside the booking window.

        Args:
            connection: An open connection.
            business: The business.
            service: The service.
            dates: Local dates, in order. Dates outside the booking window are skipped.
            exclude_reference: A booking whose own time does not count as taken.
            for_business: The business itself is booking: the notice period and the booking window do not apply,
                only :data:`ADDED_DAYS_AHEAD`, and any session not yet started is open.

        Returns:
            One entry per open date in the window that has at least one session.
        """
        zone = business.zone
        now = self._clock()
        first, last = booking_window(now, zone, ADDED_DAYS_AHEAD if for_business else business.window_days)
        wanted = [day for day in dates if first <= day <= last]
        if not wanted:
            return []
        period_start = datetime.combine(wanted[0], datetime.min.time(), zone)
        period_end = datetime.combine(wanted[-1] + timedelta(days=1), datetime.min.time(), zone)
        blocks = self._blocks(connection, business)
        closed = self._closed_days(connection, business, wanted[0], wanted[-1])
        booked = self._booked(connection, business, period_start, period_end, exclude_reference)
        earliest = now if for_business else now + timedelta(minutes=business.notice_minutes)
        result = []
        for day in wanted:
            if day in closed:
                continue
            slots = day_slots(
                day,
                blocks.get(weekday_index(day), []),
                service.duration_minutes,
                business.break_minutes,
                zone,
                booked,
                earliest,
            )
            if slots:
                result.append(DayAvailability(day, slots))
        return result

    def list_services(self, business_slug: str) -> tuple[Business, list[Service]]:
        """List the services a business offers.

        Args:
            business_slug: The business's public identifier.

        Returns:
            The business and its active services, in display order.

        Raises:
            NotFoundError: If the business does not exist.
            postgres.DatabaseUnavailableError: If the database cannot be reached.
        """
        with self._database.connection() as connection:
            business = self._business(connection, business_slug)
            rows = connection.execute(
                "SELECT id::text, slug, name, duration_minutes, price_minor FROM services "
                "WHERE business_id = %s AND active ORDER BY sort_order, name",
                (business.id,),
            ).fetchall()
        options = tuple(self.payment_options(business))
        return business.model_copy(update={"payment_options": options}), [from_row(Service, row) for row in rows]

    def availability(
        self, business_slug: str, service_slug: str, start: date, days: int
    ) -> tuple[Business, Service, list[DayAvailability]]:
        """List a service's sessions for a run of days.

        Args:
            business_slug: The business's public identifier.
            service_slug: The service's public identifier.
            start: First local date wanted.
            days: Number of days wanted, capped at :data:`MAX_DAYS_PER_REQUEST`.

        Returns:
            The business, the service and each open day's sessions inside the booking window.

        Raises:
            NotFoundError: If the business or service does not exist.
            postgres.DatabaseUnavailableError: If the database cannot be reached.
        """
        count = min(max(days, 1), MAX_DAYS_PER_REQUEST)
        dates = [start + timedelta(days=offset) for offset in range(count)]
        with self._database.connection() as connection:
            business = self._business(connection, business_slug)
            service = self._service(connection, business, service_slug)
            return business, service, self._days(connection, business, service, dates)

    @staticmethod
    def _replay(
        connection: psycopg.Connection[Any], business: Business, key: str, fingerprint: bytes
    ) -> Confirmation | None:
        """Find the booking an earlier request with this idempotency key made.

        Args:
            connection: An open connection.
            business: The business.
            key: The idempotency key.
            fingerprint: The hash of the present request.

        Returns:
            The booking as it is now, without a manage code or checkout link, or ``None`` when the key is new.

        Raises:
            IdempotencyKeyReuseError: If the key was used for a different request.
        """
        row = connection.execute(
            "SELECT b.reference, b.status, b.payment_status, b.starts_at, b.request_hash, "
            "s.id::text, s.slug, s.name, s.duration_minutes, s.price_minor "
            "FROM bookings b JOIN services s ON s.id = b.service_id "
            "WHERE b.business_id = %s AND b.idempotency_key = %s",
            (business.id, key),
        ).fetchone()
        if row is None:
            return None
        if bytes(row[4]) != fingerprint:
            raise IdempotencyKeyReuseError("That key was already used for a different booking.")
        service = from_row(Service, row[5:10])
        start = row[3].astimezone(business.zone)
        slot = Slot(
            time=start.strftime("%H:%M"),
            label=session_label(start.hour * 60 + start.minute, service.duration_minutes),
            starts_at=start,
            ends_at=start + timedelta(minutes=service.duration_minutes),
            available=False,
        )
        return Confirmation(
            reference=row[0], service=service, slot=slot, status=row[1], payment_status=row[2], replayed=True
        )

    def _find_replay(self, business_slug: str, key: str, fingerprint: bytes) -> Confirmation | None:
        """Look for an earlier booking under the key, in a fresh transaction, after a clash on insert.

        Args:
            business_slug: The business's public identifier.
            key: The idempotency key.
            fingerprint: The hash of the present request.

        Returns:
            The earlier booking, or ``None``.

        Raises:
            IdempotencyKeyReuseError: If the key was used for a different request.
        """
        with self._database.connection() as connection:
            return self._replay(connection, self._business(connection, business_slug), key, fingerprint)

    def create_booking(
        self, business_slug: str, request: BookingRequest, added_by: AddedBy | None = None
    ) -> Confirmation:
        """Book a session. A free service is confirmed at once; a paid one is held until it is paid.

        The requested time must be an available session as :meth:`availability` would list it at this
        moment. The insert runs in the same transaction as the check, and the database's exclusion
        constraint settles any race. For a paid service the checkout is created after the hold is
        committed; if that fails, the hold is released at once.

        A booking added by the business (``added_by``) is checked against opening hours, breaks, days off and other
        bookings, but not the notice period or booking window. It is free, paid at the venue, or paid online through
        a payment link (``pay`` is ``online``), and records who added it. The permission check runs first, on the
        same connection as the insert. A payment link holds the time until :func:`link_hold_until`, and the link is
        emailed to the customer once its checkout exists.

        Args:
            business_slug: The business's public identifier.
            request: What the customer asked for.
            added_by: For a booking the business adds: checks the person may, and names them. ``None`` for a
                customer's own booking.

        Returns:
            The booking: confirmed, or waiting for payment with the checkout link.

        Raises:
            NotFoundError: If the business or service does not exist.
            PaymentUnavailableError: If the service has a price and the business cannot take an online
                payment now, or a payment link was asked for and the appointment is too soon for one.
            InvalidSlotError: If the date and time are not an available session.
            SlotTakenError: If another booking took the session first.
            IdempotencyKeyReuseError: If the idempotency key was used for a different request.
            postgres.DatabaseUnavailableError: If the database cannot be reached.
            Exception: Whatever ``added_by`` raises when the person may not add a booking.
        """
        if time_to_minutes(request.time) is None:
            raise InvalidSlotError("That time is not available.")
        key = request.idempotency_key
        fingerprint = request_fingerprint(request) if key else None
        try:
            with self._database.connection() as connection:
                who = added_by(connection) if added_by is not None else None
                business = self._business(connection, business_slug)
                if key and fingerprint:
                    earlier = self._replay(connection, business, key, fingerprint)
                    if earlier is not None:
                        return earlier
                service = self._service(connection, business, request.service)
                if who is None:
                    method = self._payment_method(business, service, request.pay)
                else:
                    method = self._added_payment_method(business, service, request.pay)
                paid = method == "online"
                link = paid and who is not None
                wait_for_days_off(connection, business.id)
                release_expired_holds(connection, business.id)
                days = self._days(connection, business, service, [request.date], for_business=who is not None)
                slot = next(
                    (s for day in days for s in day.slots if s.time == request.time and s.available),
                    None,
                )
                if slot is None:
                    if key and fingerprint:
                        # The same request may have committed since the check above: then this is its repeat.
                        earlier = self._replay(connection, business, key, fingerprint)
                        if earlier is not None:
                            return earlier
                    raise InvalidSlotError("That time is not available.")
                hold_until = link_hold_until(self._clock(), slot.starts_at) if link else None
                if link and hold_until is None:
                    raise PaymentUnavailableError(
                        "That appointment is too soon for a payment link. Choose pay at the venue instead."
                    )
                blocked_until = slot.ends_at + timedelta(minutes=normalize_break(business.break_minutes))
                reference = new_reference()
                token = None if paid else secrets.token_hex(MANAGE_TOKEN_BYTES)
                row = connection.execute(
                    "INSERT INTO bookings (business_id, service_id, reference, status, starts_at, ends_at, "
                    "blocked_until, price_minor, customer_name, customer_email, customer_phone, customer_note, "
                    "manage_token_hash, payment_status, hold_expires_at, idempotency_key, request_hash, "
                    "created_by, created_by_name, payment_link_sent_at, payment_link_by, payment_link_by_name) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, "
                    "CASE WHEN %s THEN COALESCE(%s::timestamptz, now() + make_interval(mins => %s)) END, "
                    "%s, %s, %s, %s, CASE WHEN %s THEN now() END, %s, %s) "
                    "RETURNING id::text, hold_expires_at",
                    (
                        business.id,
                        service.id,
                        reference,
                        "pending_payment" if paid else "confirmed",
                        slot.starts_at,
                        slot.ends_at,
                        blocked_until,
                        service.price_minor,
                        request.name,
                        request.email,
                        request.phone,
                        request.note,
                        None if token is None else hash_token(token),
                        {"online": "awaiting", "venue": "at_venue"}.get(method, "not_required"),
                        paid,
                        hold_until,
                        HOLD_MINUTES,
                        key,
                        fingerprint,
                        None if who is None else who[0],
                        None if who is None else who[1],
                        link,
                        who[0] if link and who is not None else None,
                        who[1] if link and who is not None else None,
                    ),
                ).fetchone()
        except (errors.ExclusionViolation, errors.DeadlockDetected, errors.UniqueViolation) as clash:
            if isinstance(clash, errors.UniqueViolation) and clash.diag.constraint_name != IDEMPOTENCY_INDEX:
                raise
            # A request with the same key may have committed first: if so, this one is its repeat.
            if key and fingerprint:
                earlier = self._find_replay(business_slug, key, fingerprint)
                if earlier is not None:
                    return earlier
            # A deadlock here is two overlapping requests waiting on each other's overlap check: PostgreSQL
            # stops one of them, and for that one the time is just as taken as if it had lost the check.
            raise SlotTakenError("That time has just been booked.") from None
        if row is None:
            raise SlotTakenError("That time has just been booked.")
        booking_id, hold_expires_at = str(row[0]), row[1]
        if not paid:
            if self._notifier is not None:
                self._notifier.booking_event("confirmed", booking_id, token, business_id=business.id)
            status: PaymentStatus = "at_venue" if method == "venue" else "not_required"
            return Confirmation(
                reference=reference, service=service, slot=slot, manage_token=token, payment_status=status
            )
        checkout_url = self._start_checkout(business, service, reference, request.email, booking_id, hold_expires_at)
        if link and self._notifier is not None:
            self._notifier.payment_link(booking_id, checkout_url, business_id=business.id)
        return Confirmation(
            reference=reference,
            service=service,
            slot=slot,
            status="pending_payment",
            checkout_url=checkout_url,
            payment_status="awaiting",
        )

    def _release(self, business_id: str, booking_id: str) -> None:
        """Release a hold whose checkout could not be created, so its time is free again at once.

        It is also marked as released, so a payment link hold gets no release email: the person who sent it saw the
        error.

        Args:
            business_id: The business's internal identifier.
            booking_id: The hold's internal identifier.
        """
        with self._database.connection() as connection:
            set_business(connection, business_id)
            connection.execute(
                "UPDATE bookings SET status = 'expired', link_released_at = now() "
                "WHERE id = %s AND business_id = %s AND status = 'pending_payment'",
                (booking_id, business_id),
            )

    def payment_options(self, business: Business) -> list[str]:
        """List how the business's customers can pay for a paid service now.

        Args:
            business: The business.

        Returns:
            ``online`` when it offers online payment, its plan includes it and its payment account is
            ready; ``venue`` when it offers payment at the venue. Empty when a paid service cannot be booked.
        """
        options = []
        online = (
            business.pay_online
            and online_payments_allowed(business.plan, business.trial_ends_at, self._clock())
            and self._payments is not None
            and self._links is not None
            and business.payments_enabled
            and business.payment_account_id is not None
        )
        if online:
            options.append("online")
        if business.pay_at_venue:
            options.append("venue")
        return options

    def _payment_method(self, business: Business, service: Service, wanted: str | None) -> str:
        """Choose how a booking is paid.

        Args:
            business: The business.
            service: The booked service.
            wanted: The customer's choice, or ``None``.

        Returns:
            ``free`` for a free service, else ``online`` or ``venue``.

        Raises:
            PaymentUnavailableError: If the service has a price and the wanted way, or every way, is not
                available.
        """
        if service.price_minor == 0:
            return "free"
        options = self.payment_options(business)
        if wanted is not None:
            if wanted not in options:
                raise PaymentUnavailableError("That way of paying is not available for this business.")
            return wanted
        if not options:
            raise PaymentUnavailableError("This service cannot be booked online yet.")
        return options[0]

    def _added_payment_method(self, business: Business, service: Service, wanted: str | None) -> str:
        """Choose how a booking the business adds is paid: free, at the venue, or online through a payment link.

        Whether the person may send a payment link is checked by the caller's ``added_by``.

        Args:
            business: The business.
            service: The booked service.
            wanted: The choice sent: ``online`` for a payment link, ``venue``, or ``None`` for the venue.

        Returns:
            ``free`` for a free service, else ``online`` or ``venue``.

        Raises:
            PaymentUnavailableError: If a payment link was asked for and the business cannot take an online payment
                now, or the venue was meant and the business does not take payment there.
        """
        if service.price_minor == 0:
            return "free"
        if wanted == "online":
            if "online" not in self.payment_options(business):
                raise PaymentUnavailableError(
                    "This business can't take online payment right now, so a payment link can't be sent."
                )
            return "online"
        if not business.pay_at_venue:
            raise PaymentUnavailableError(
                "This service has a price and the business doesn't take payment at the venue, so it can't be "
                "added yet."
            )
        return "venue"

    def _start_checkout(
        self,
        business: Business,
        service: Service,
        reference: str,
        email: str,
        booking_id: str,
        hold_expires_at: datetime,
    ) -> str:
        """Create the checkout for a committed hold and store its identifier; release the hold on failure.

        Args:
            business: The business. Its payment account is known to be set.
            service: The booked service.
            reference: The booking reference.
            email: The customer's email, prefilled at checkout.
            booking_id: The hold's internal identifier.
            hold_expires_at: When the hold runs out.

        Returns:
            The checkout link.

        Raises:
            PaymentUnavailableError: If the checkout could not be created. The hold is released.
        """
        if self._payments is None or self._links is None or business.payment_account_id is None:
            self._release(business.id, booking_id)
            raise PaymentUnavailableError("Online payment is not available for this business yet.")
        back = self._links.booking(business.slug)
        order = CheckoutOrder(
            reference=reference,
            amount_minor=service.price_minor,
            currency=business.currency,
            description=f"{service.name}, {business.name}",
            account_id=business.payment_account_id,
            customer_email=email,
            success_url=f"{back}#paid={reference}",
            cancel_url=f"{back}#unpaid={reference}",
            expires_at=hold_expires_at - HOLD_MARGIN,
        )
        try:
            checkout = self._payments.start_checkout(order)
        except ProviderUnavailableError:
            self._release(business.id, booking_id)
            raise PaymentUnavailableError("Online payment is unavailable right now. Please try again.") from None
        with self._database.connection() as connection:
            set_business(connection, business.id)
            connection.execute(
                "UPDATE bookings SET checkout_id = %s WHERE id = %s AND business_id = %s",
                (checkout.checkout_id, booking_id, business.id),
            )
        LOGGER.info("checkout started reference=%s", reference)
        return checkout.checkout_url
