"""Tests for paid bookings and payment events against a real PostgreSQL database.

Skipped unless ``BOOKING_TEST_DATABASE_URL`` is set. The database must have every migration applied. A
fake provider stands in for Stripe. Each test creates its own business and deletes everything it created.

What these tests establish: a paid booking is a hold that blocks its time and carries a checkout built from
database values; only a matching verified payment confirms it, once; a mismatched amount, account or
reference changes nothing; an expired or abandoned hold frees its time; a payment that arrives after its
time was taken is refunded at once instead of double-booking, or kept for the owner if the refund fails; a
failed checkout releases the hold at once; and a business gets exactly one payment account.
"""

import os
import secrets
import threading
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta

import pytest
from test_business_scope_postgres import tapped

from booking.owner import OwnerService
from booking.payments import PaymentService
from booking.service import (
    CHECKOUT_MINUTES,
    HOLD_MINUTES,
    BookingRequest,
    BookingService,
    InvalidSlotError,
    PaymentUnavailableError,
    SlotTakenError,
)
from mail import Message
from payments.base import (
    AccountEvent,
    BookingPaymentEvent,
    CheckoutOrder,
    HostedCheckout,
    ProviderNotSettledError,
    ProviderUnavailableError,
)
from postgres import Database, DatabaseSettings

URL_ENV = "BOOKING_TEST_DATABASE_URL"
SITE = "https://book.example.com"
ACCOUNT = "acct_1TestBusiness"

pytestmark = pytest.mark.skipif(not os.environ.get(URL_ENV), reason=f"{URL_ENV} is not set")


@dataclass
class FakeProvider:
    """A payment provider that records what it is asked and answers without any network.

    Attributes:
        name: The provider name.
        live: Never live.
        orders: Every checkout order received.
        created: Every account created.
        renamed: Every ``(account, name)`` rename asked for.
        ready: The readiness answer.
        fail_checkout: Whether starting a checkout fails.
        fail_rename: Whether renaming an account fails.
        refunds: Every ``(account, payment, reference)`` refund asked for.
        fail_refund: Whether refunding fails.
        fail_ready: Whether asking for readiness fails.
        asked: Every account readiness was asked for.
    """

    name: str = "stripe"
    live: bool = False
    orders: list[CheckoutOrder] = field(default_factory=list)
    created: list[str] = field(default_factory=list)
    renamed: list[tuple[str, str]] = field(default_factory=list)
    ready: bool = True
    fail_checkout: bool = False
    fail_rename: bool = False
    refunds: list[tuple[str, str, str]] = field(default_factory=list)
    fail_refund: bool = False
    fail_ready: bool = False
    asked: list[str] = field(default_factory=list)

    def refund_booking(self, account_id: str, payment_id: str, reference: str) -> None:
        """Record a refund, or fail as configured.

        Args:
            account_id: The business's account.
            payment_id: The payment.
            reference: The booking reference.

        Raises:
            ProviderUnavailableError: If :attr:`fail_refund` is set.
        """
        if self.fail_refund:
            raise ProviderUnavailableError("Stripe could not refund the payment.")
        self.refunds.append((account_id, payment_id, reference))

    def create_account(self, business_name: str, contact_email: str | None, currency: str) -> str:
        """Create an account.

        Args:
            business_name: The business.
            contact_email: Unused.
            currency: Unused.

        Returns:
            A new account identifier.
        """
        self.created.append(business_name)
        return f"acct_new{secrets.token_hex(4)}"

    def onboarding_url(self, account_id: str, return_url: str, refresh_url: str) -> str:
        """Give a link.

        Args:
            account_id: The account.
            return_url: Unused.
            refresh_url: Unused.

        Returns:
            The link.
        """
        return f"https://connect.example.com/{account_id}"

    def rename_account(self, account_id: str, business_name: str) -> None:
        """Record a rename, or fail as configured.

        Args:
            account_id: The account.
            business_name: The new name.

        Raises:
            ProviderUnavailableError: If :attr:`fail_rename` is set.
        """
        self.renamed.append((account_id, business_name))
        if self.fail_rename:
            raise ProviderUnavailableError("Stripe could not rename account.")

    def can_take_payments(self, account_id: str) -> bool:
        """Report readiness, or fail as configured.

        Args:
            account_id: The account, recorded.

        Returns:
            :attr:`ready`.

        Raises:
            ProviderUnavailableError: If :attr:`fail_ready` is set.
        """
        self.asked.append(account_id)
        if self.fail_ready:
            raise ProviderUnavailableError("Stripe could not retrieve account.")
        return self.ready

    def start_checkout(self, order: CheckoutOrder) -> HostedCheckout:
        """Create a checkout, or fail.

        Args:
            order: The order.

        Returns:
            The checkout.

        Raises:
            ProviderUnavailableError: When :attr:`fail_checkout` is set.
        """
        if self.fail_checkout:
            raise ProviderUnavailableError("Stripe could not create checkout.")
        self.orders.append(order)
        return HostedCheckout(
            checkout_id=f"cs_test_{order.reference}", checkout_url=f"https://checkout.example.com/{order.reference}"
        )


@dataclass
class RecordingNotifier:
    """Records each booking event instead of sending email.

    Attributes:
        events: ``(kind, booking_id, token)`` for each event.
    """

    events: list[tuple[str, str, str | None]] = field(default_factory=list)

    def booking_event(
        self, kind: str, booking_id: str, manage_token: str | None, business_id: str | None = None
    ) -> None:
        """Record the event.

        Args:
            kind: The event.
            booking_id: The booking.
            manage_token: The manage code.
        """
        self.events.append((kind, booking_id, manage_token))

    def payment_link(self, booking_id: str, checkout_url: str, business_id: str | None = None) -> None:
        """Record a payment link email, with the link in the code's place.

        Args:
            booking_id: The booking.
            checkout_url: The checkout link.
        """
        self.events.append(("payment_link", booking_id, checkout_url))

    def sample_reminder(
        self, business_id: str, to: str, note: str | None, heading: str | None = None, intro: str | None = None
    ) -> Message | None:
        """Build nothing: these tests never preview a reminder.

        Args:
            business_id: The business.
            to: The address.
            note: The note.
            heading: The heading.
            intro: The opening message.

        Returns:
            ``None``.
        """
        return None

    def send_reminder_test(
        self, business_id: str, to: str, note: str | None, heading: str | None = None, intro: str | None = None
    ) -> str:
        """Send nothing: these tests never send a test reminder.

        Args:
            business_id: The business.
            to: The address.
            note: The note.
            heading: The heading.
            intro: The opening message.

        Returns:
            ``skipped``.
        """
        return "skipped"

    def late_payment(self, booking_id: str, refunded: bool) -> None:
        """Record a late payment email, with whether it was refunded in the code's place.

        Args:
            booking_id: The booking.
            refunded: Whether the payment was refunded.
        """
        self.events.append(("late_payment", booking_id, "refunded" if refunded else "not refunded"))

    def payments_changed(self, business_id: str, ready: bool, payments_page: str) -> None:
        """Record a card payments email, with the change and the page link in place of the booking and the code.

        Args:
            business_id: The business.
            ready: Whether card payments started.
            payments_page: The Payments page link.
        """
        self.events.append(("payments_started" if ready else "payments_stopped", business_id, payments_page))


@dataclass
class World:
    """One temporary business that takes payments, and the services bound to it.

    Attributes:
        database: The database boundary.
        provider: The fake provider.
        notifier: The recording notifier.
        bookings: The booking service.
        payments: The payment service.
        slug: The business slug.
        owner: The owner's account.
        day: A bookable local date.
    """

    database: Database
    provider: FakeProvider
    notifier: RecordingNotifier
    bookings: BookingService
    payments: PaymentService
    slug: str
    owner: str
    day: date


@pytest.fixture
def world() -> Iterator[World]:
    """Create a business open every day 08:00-20:00 with a paid 60-minute service and a payment account.

    Yields:
        The temporary business.
    """
    database = Database(DatabaseSettings.from_env({"DATABASE_URL": os.environ[URL_ENV]}))
    slug = "paytest-" + secrets.token_hex(5)
    owner = str(uuid.uuid4())
    with database.connection() as connection:
        row = connection.execute(
            "INSERT INTO businesses (slug, name, notice_minutes, payment_account_id, payments_enabled, pay_online, "
            "trial_ends_at) VALUES (%s, 'Pay test', 0, %s, true, true, now() + interval '14 days') RETURNING id::text",
            (slug, ACCOUNT + secrets.token_hex(4)),
        ).fetchone()
        assert row is not None
        business_id = row[0]
        connection.execute(
            "INSERT INTO business_members (business_id, user_id, role) VALUES (%s, %s, 'owner')",
            (business_id, owner),
        )
        connection.execute(
            "INSERT INTO services (business_id, slug, name, duration_minutes, price_minor) VALUES "
            "(%s, 'cut', 'Haircut', 60, 2500), (%s, 'free', 'Chat', 60, 0)",
            (business_id, business_id),
        )
        for weekday in range(7):
            connection.execute(
                "INSERT INTO weekly_hours (business_id, weekday, start_time, end_time) VALUES (%s, %s, '08:00', '20:00')",
                (business_id, weekday),
            )
    provider, notifier = FakeProvider(), RecordingNotifier()
    try:
        yield World(
            database,
            provider,
            notifier,
            BookingService(database, notifier=notifier, payments=provider, site_url=SITE),
            PaymentService(database, provider, SITE, notifier=notifier, refunds={provider.name: provider}),
            slug,
            owner,
            datetime.now(UTC).date() + timedelta(days=3),
        )
    finally:
        with database.connection() as connection:
            for table in ("email_log", "bookings", "business_members", "weekly_hours", "services"):
                connection.execute(f"DELETE FROM {table} WHERE business_id = %s", (business_id,))
            connection.execute("DELETE FROM businesses WHERE id = %s", (business_id,))
        database.close()


def book(world: World, start: str = "10:00", service: str = "cut") -> tuple[str, str | None]:
    """Book a session on the test day.

    Args:
        world: The temporary business.
        start: Local start time.
        service: Service slug.

    Returns:
        The reference and the checkout link.
    """
    request = BookingRequest(
        service=service,
        date=world.day,
        time=start,
        name="Test Customer",
        email="customer@example.com",
        phone=None,
        note=None,
    )
    made = world.bookings.create_booking(world.slug, request)
    return made.reference, made.checkout_url


def row(world: World, reference: str) -> tuple[str, str, str | None, bool]:
    """Read a booking's state.

    Args:
        world: The temporary business.
        reference: The booking.

    Returns:
        ``(status, payment_status, checkout_id, has_manage_hash)``.
    """
    with world.database.connection() as connection:
        found = connection.execute(
            "SELECT status, payment_status, checkout_id, manage_token_hash IS NOT NULL FROM bookings WHERE reference = %s",
            (reference,),
        ).fetchone()
    assert found is not None
    return found[0], found[1], found[2], found[3]


def account(world: World) -> str:
    """Read the business's payment account.

    Args:
        world: The temporary business.

    Returns:
        The account identifier.
    """
    with world.database.connection() as connection:
        found = connection.execute(
            "SELECT payment_account_id FROM businesses WHERE slug = %s", (world.slug,)
        ).fetchone()
    assert found is not None and found[0]
    return str(found[0])


def paid(world: World, reference: str, **change: object) -> BookingPaymentEvent:
    """Build the verified paid event for a booking.

    Args:
        world: The temporary business.
        reference: The booking.
        **change: Fields to alter.

    Returns:
        The event.
    """
    base = BookingPaymentEvent(
        provider="stripe",
        order_reference=reference,
        status="paid",
        live=False,
        checkout_id=f"cs_test_{reference}",
        account_id=account(world),
        amount_minor=2500,
        currency="GBP",
        payment_id="pi_test_1",
    )
    return base.model_copy(update=change)


def provider_of(world: World, reference: str) -> str | None:
    """Read the gateway recorded as having taken a booking's payment.

    Args:
        world: The test business.
        reference: The booking.

    Returns:
        The gateway name, or ``None``.
    """
    with world.database.connection() as connection:
        found = connection.execute(
            "SELECT payment_provider FROM bookings WHERE reference = %s", (reference,)
        ).fetchone()
    assert found is not None
    provider: str | None = found[0]
    return provider


def free_times(world: World) -> set[str]:
    """List the available times of the paid service on the test day.

    Args:
        world: The temporary business.

    Returns:
        The available start times.
    """
    _, _, days = world.bookings.availability(world.slug, "cut", world.day, 1)
    return {slot.time for slot in days[0].slots if slot.available}


def test_a_paid_booking_is_a_hold_with_a_checkout_built_from_the_database(world: World) -> None:
    """The hold blocks its time; the order's amount, currency, account and expiry come from the server."""
    reference, link = book(world)
    assert link == f"https://checkout.example.com/{reference}"
    assert row(world, reference) == ("pending_payment", "awaiting", f"cs_test_{reference}", False)
    order = world.provider.orders[0]
    assert (order.amount_minor, order.currency, order.account_id) == (2500, "GBP", account(world))
    assert order.success_url == f"{SITE}/?b={world.slug}#paid={reference}"
    assert (
        timedelta(minutes=CHECKOUT_MINUTES - 1)
        < order.expires_at - datetime.now(UTC)
        < timedelta(minutes=CHECKOUT_MINUTES + 1)
    )
    with world.database.connection() as connection:
        held = connection.execute("SELECT hold_expires_at FROM bookings WHERE reference = %s", (reference,)).fetchone()
    assert held is not None and held[0] - order.expires_at == timedelta(minutes=HOLD_MINUTES - CHECKOUT_MINUTES)
    assert "10:00" not in free_times(world)
    with pytest.raises(InvalidSlotError):
        book(world)
    assert world.notifier.events == []


def test_a_matching_payment_confirms_the_booking_once(world: World) -> None:
    """The booking is confirmed with a new manage code and emailed; a repeat notification does nothing."""
    reference, _ = book(world)
    assert world.payments.record(paid(world, reference)) is True
    assert row(world, reference)[:2] == ("confirmed", "paid")
    assert row(world, reference)[3] is True
    assert provider_of(world, reference) == "stripe"
    [(kind, _, token)] = world.notifier.events
    assert kind == "confirmed" and token is not None and len(token) == 48
    assert world.payments.record(paid(world, reference)) is False
    assert len(world.notifier.events) == 1


@pytest.mark.parametrize(
    "change",
    [{"amount_minor": 100}, {"currency": "EUR"}, {"account_id": "acct_someoneelse"}, {"order_reference": "ZZZZZZZZZZ"}],
)
def test_a_mismatched_payment_changes_nothing(world: World, change: dict[str, object]) -> None:
    """A wrong amount, currency, account or reference never confirms a booking."""
    reference, _ = book(world)
    assert world.payments.record(paid(world, reference, **change)) is False
    assert row(world, reference)[:2] == ("pending_payment", "awaiting")
    assert world.notifier.events == []


def test_an_expired_or_failed_checkout_frees_the_time(world: World) -> None:
    """The provider's expiry or a failed payment releases the hold."""
    first, _ = book(world, "10:00")
    second, _ = book(world, "12:00")
    assert world.payments.record(paid(world, first, status="expired")) is True
    assert world.payments.record(paid(world, second, status="failed")) is True
    assert row(world, first)[0] == row(world, second)[0] == "expired"
    assert {"10:00", "12:00"} <= free_times(world)


def taken_late(world: World) -> tuple[str, str]:
    """Let a paid booking's hold run out and another customer take its time.

    Args:
        world: The temporary business.

    Returns:
        ``(late, taker)``: the booking whose payment will arrive late, and the booking that took the time.
    """
    late, _ = book(world)
    with world.database.connection() as connection:
        connection.execute(
            "UPDATE bookings SET hold_expires_at = now() - interval '1 minute' WHERE reference = %s", (late,)
        )
    assert "10:00" in free_times(world)
    taker, _ = book(world, service="free")
    assert row(world, late)[0] == "expired"
    return late, taker


def booking_id(world: World, reference: str) -> str:
    """Read a booking's internal identifier.

    Args:
        world: The temporary business.
        reference: The booking.

    Returns:
        The identifier.
    """
    with world.database.connection() as connection:
        found = connection.execute("SELECT id::text FROM bookings WHERE reference = %s", (reference,)).fetchone()
    assert found is not None
    return str(found[0])


def late_events(world: World) -> list[tuple[str, str, str | None]]:
    """List the late payment emails asked for, leaving out the other booking events.

    Args:
        world: The temporary business.

    Returns:
        The ``late_payment`` events, in order.
    """
    return [event for event in world.notifier.events if event[0] == "late_payment"]


def test_a_hold_that_ran_out_frees_its_time_and_a_late_payment_is_refunded(world: World) -> None:
    """Once the hold ends another customer can take the time; the first customer's late payment is then refunded
    in full at once and both sides are told, never double-booked. A repeated notification changes nothing."""
    late, taker = taken_late(world)
    assert world.payments.record(paid(world, late)) is True
    assert row(world, late)[:2] == ("expired", "refunded")
    assert provider_of(world, late) == "stripe"
    assert row(world, taker)[0] == "confirmed"
    assert world.provider.refunds == [(account(world), "pi_test_1", late)]
    assert late_events(world) == [("late_payment", booking_id(world, late), "refunded")]
    _, listed = OwnerService(world.database).bookings(world.owner, world.slug, world.day, 1)
    assert {(b.reference, b.status, b.payment_status) for b in listed} == {(taker, "confirmed", "not_required")}
    assert world.payments.record(paid(world, late)) is False
    assert len(world.provider.refunds) == 1 and len(late_events(world)) == 1


def test_a_late_payment_whose_refund_fails_is_kept_for_the_owner_to_refund(world: World) -> None:
    """If the refund fails the payment stays ``paid``, is listed to the owner, and only the business is told."""
    world.provider.fail_refund = True
    late, taker = taken_late(world)
    assert world.payments.record(paid(world, late)) is True
    assert row(world, late)[:2] == ("expired", "paid")
    assert late_events(world) == [("late_payment", booking_id(world, late), "not refunded")]
    _, listed = OwnerService(world.database).bookings(world.owner, world.slug, world.day, 1)
    assert {(b.reference, b.status, b.payment_status) for b in listed} == {
        (late, "expired", "paid"),
        (taker, "confirmed", "not_required"),
    }
    assert world.payments.record(paid(world, late)) is False
    assert len(late_events(world)) == 1


def test_a_late_payment_still_confirms_when_the_time_is_free(world: World) -> None:
    """A hold that ran out but whose time nobody took is confirmed by its payment."""
    reference, _ = book(world)
    with world.database.connection() as connection:
        connection.execute(
            "UPDATE bookings SET status = 'expired', hold_expires_at = now() - interval '1 minute' "
            "WHERE reference = %s",
            (reference,),
        )
    assert world.payments.record(paid(world, reference)) is True
    assert row(world, reference)[:2] == ("confirmed", "paid")


def test_a_failed_checkout_releases_the_hold_at_once(world: World) -> None:
    """If the checkout cannot be created the customer is told and the time is free again."""
    world.provider.fail_checkout = True
    with pytest.raises(PaymentUnavailableError):
        book(world)
    assert "10:00" in free_times(world)


def test_paid_services_need_a_business_that_takes_payments(world: World) -> None:
    """With the account not ready a paid service is paid at the venue; with no venue option either it
    cannot be booked; a free one always can."""
    with world.database.connection() as connection:
        connection.execute("UPDATE businesses SET payments_enabled = false WHERE slug = %s", (world.slug,))
    reference, link = book(world)
    assert link is None and row(world, reference)[:2] == ("confirmed", "at_venue")
    with world.database.connection() as connection:
        connection.execute("UPDATE businesses SET pay_at_venue = false WHERE slug = %s", (world.slug,))
    with pytest.raises(PaymentUnavailableError):
        book(world, "12:00")
    reference, link = book(world, "14:00", service="free")
    assert link is None and row(world, reference)[:2] == ("confirmed", "not_required")


def test_a_business_gets_one_payment_account_and_readiness_is_refreshed(world: World) -> None:
    """Connecting twice creates one account; the owner's set-up follows the provider's readiness."""
    with world.database.connection() as connection:
        connection.execute(
            "UPDATE businesses SET payment_account_id = NULL, payments_enabled = false WHERE slug = %s", (world.slug,)
        )
    assert world.payments.settings(world.owner, world.slug).connected is False
    first = world.payments.connect(world.owner, world.slug)
    second = world.payments.connect(world.owner, world.slug)
    assert first == second and len(world.provider.created) == 1
    world.provider.ready = False
    assert world.payments.settings(world.owner, world.slug).enabled is False
    world.provider.ready = True
    assert world.payments.settings(world.owner, world.slug).enabled is True
    with pytest.raises(Exception):
        world.payments.connect(str(uuid.uuid4()), world.slug)


def test_racing_requests_for_one_paid_session_make_exactly_one_hold(world: World) -> None:
    """Six simultaneous requests for the same paid session: one hold with one checkout, the rest are refused."""
    barrier = threading.Barrier(6)
    outcomes: list[object] = [None] * 6

    def attempt(index: int) -> None:
        """Wait for every thread, then try to book the paid session at 10:00.

        Args:
            index: Which racing request.
        """
        barrier.wait()
        try:
            outcomes[index] = book(world)
        except Exception as exc:  # noqa: BLE001 - the outcome is the point of the test
            outcomes[index] = exc

    threads = [threading.Thread(target=attempt, args=(i,)) for i in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    holds = [o for o in outcomes if isinstance(o, tuple)]
    refused = [o for o in outcomes if isinstance(o, InvalidSlotError | SlotTakenError)]
    assert len(holds) == 1 and len(refused) == 5, f"unexpected outcomes: {outcomes!r}"
    assert len(world.provider.orders) == 1
    assert row(world, holds[0][0])[:2] == ("pending_payment", "awaiting")
    assert "10:00" not in free_times(world)


def test_a_payment_refunded_in_full_outside_the_product_marks_the_booking_refunded(world: World) -> None:
    """The booking stays confirmed; only its payment status changes; a repeat or another account does nothing."""
    reference, _ = book(world)
    assert world.payments.record(paid(world, reference)) is True
    refund = BookingPaymentEvent(
        provider="stripe", status="refunded", live=False, account_id=account(world),
        amount_minor=2500, currency="GBP", payment_id="pi_test_1",
    )  # fmt: skip
    assert world.payments.record(refund.model_copy(update={"account_id": "acct_other"})) is False
    assert world.payments.record(refund.model_copy(update={"payment_id": "pi_unknown"})) is False
    assert world.payments.record(refund.model_copy(update={"provider": "stub"})) is False
    assert row(world, reference)[:2] == ("confirmed", "paid")
    assert world.payments.record(refund) is True
    assert row(world, reference)[:2] == ("confirmed", "refunded")
    assert world.payments.record(refund) is False


def test_a_refund_event_without_its_payment_or_account_does_nothing(world: World) -> None:
    """An incomplete event never matches a booking."""
    reference, _ = book(world)
    world.payments.record(paid(world, reference))
    incomplete = BookingPaymentEvent(provider="stripe", status="refunded", live=False)
    assert world.payments.record(incomplete) is False
    assert world.payments.record(incomplete.model_copy(update={"payment_id": "pi_test_1"})) is False
    assert row(world, reference)[:2] == ("confirmed", "paid")


def changes(world: World) -> list[tuple[str, str, str | None]]:
    """List the card payments emails asked for so far.

    Args:
        world: The temporary business.

    Returns:
        The ``payments_started`` and ``payments_stopped`` events.
    """
    return [event for event in world.notifier.events if event[0] in ("payments_started", "payments_stopped")]


def enabled(world: World) -> bool:
    """Read the business's stored readiness.

    Args:
        world: The temporary business.

    Returns:
        ``businesses.payments_enabled``.
    """
    with world.database.connection() as connection:
        found = connection.execute("SELECT payments_enabled FROM businesses WHERE slug = %s", (world.slug,)).fetchone()
    assert found is not None
    return bool(found[0])


def changed_event(world: World, says_active: bool | None = None) -> AccountEvent:
    """Build a verified account event for the business's payment account.

    Args:
        world: The temporary business.
        says_active: What the event itself says about card payments: ``True`` active, ``False`` not, ``None`` nothing.

    Returns:
        The event.
    """
    return AccountEvent(
        provider="stripe",
        live=False,
        account_id=account(world),
        event_id="evt_test_account",
        card_payments_active=says_active,
    )


def test_an_account_change_refreshes_readiness_and_emails_the_owner_once_per_change(world: World) -> None:
    """Ready, then not ready, then ready: one email each way; a repeat of each event changes and sends nothing."""
    page = f"{SITE}/app/payments/"
    assert world.payments.refresh_account(changed_event(world)) is False
    assert enabled(world) is True and changes(world) == []
    world.provider.ready = False
    assert world.payments.refresh_account(changed_event(world)) is True
    assert world.payments.refresh_account(changed_event(world)) is False
    assert enabled(world) is False
    world.provider.ready = True
    assert world.payments.refresh_account(changed_event(world)) is True
    assert world.payments.refresh_account(changed_event(world)) is False
    assert enabled(world) is True
    business = changes(world)[0][1]
    assert changes(world) == [("payments_stopped", business, page), ("payments_started", business, page)]
    with world.database.connection() as connection:
        found = connection.execute("SELECT pay_online FROM businesses WHERE slug = %s", (world.slug,)).fetchone()
    assert found is not None and found[0] is True


def test_the_payments_page_refresh_also_emails_the_owner_once(world: World) -> None:
    """A change found when the owner opens the Payments page sends the email; the event after it finds nothing."""
    world.provider.ready = False
    assert world.payments.settings(world.owner, world.slug).enabled is False
    assert world.payments.refresh_account(changed_event(world)) is False
    assert [event[0] for event in changes(world)] == ["payments_stopped"]


def test_an_account_change_for_an_unknown_account_is_ignored(world: World) -> None:
    """An account that belongs to no business changes nothing and Stripe is not asked."""
    event = AccountEvent(provider="stripe", live=False, account_id="acct_1Unknown" + secrets.token_hex(4))
    world.provider.ready = False
    assert world.payments.refresh_account(event) is False
    assert world.provider.asked == [] and enabled(world) is True and changes(world) == []


def test_an_account_change_when_stripe_cannot_be_asked_changes_nothing(world: World) -> None:
    """Stripe unreachable: the error reaches the caller (so the webhook answers 503) and nothing is stored or sent."""
    world.provider.ready, world.provider.fail_ready = False, True
    with pytest.raises(ProviderUnavailableError):
        world.payments.refresh_account(changed_event(world))
    assert enabled(world) is True and changes(world) == []


def test_an_event_that_says_active_while_stripe_still_says_not_is_retried_then_applied_once(world: World) -> None:
    """Stripe's event can arrive before its own answer catches up: nothing is saved or sent, and the retry applies it."""
    page = f"{SITE}/app/payments/"
    world.provider.ready = False
    assert world.payments.refresh_account(changed_event(world)) is True
    assert enabled(world) is False and [event[0] for event in changes(world)] == ["payments_stopped"]
    with pytest.raises(ProviderNotSettledError):
        world.payments.refresh_account(changed_event(world, says_active=True))
    assert enabled(world) is False and [event[0] for event in changes(world)] == ["payments_stopped"]
    world.provider.ready = True
    assert world.payments.refresh_account(changed_event(world, says_active=True)) is True
    assert world.payments.refresh_account(changed_event(world, says_active=True)) is False
    business = changes(world)[0][1]
    assert changes(world) == [("payments_stopped", business, page), ("payments_started", business, page)]


def test_an_event_that_says_active_is_not_retried_when_stripe_agrees_or_the_event_says_otherwise(world: World) -> None:
    """Only a disagreement is retried: agreement, an event that is not about activation, and no claim all answer."""
    assert world.payments.refresh_account(changed_event(world, says_active=True)) is False
    world.provider.ready = False
    assert world.payments.refresh_account(changed_event(world, says_active=False)) is True
    assert world.payments.refresh_account(changed_event(world, says_active=False)) is False
    assert world.payments.refresh_account(changed_event(world, says_active=None)) is False


def test_an_event_that_says_active_for_an_unknown_account_is_ignored_not_retried(world: World) -> None:
    """An account that belongs to no business is never retried, whatever the event says."""
    event = AccountEvent(
        provider="stripe",
        live=False,
        account_id="acct_1Unknown" + secrets.token_hex(4),
        card_payments_active=True,
    )
    world.provider.ready = False
    assert world.payments.refresh_account(event) is False
    assert world.provider.asked == [] and enabled(world) is True and changes(world) == []


def test_the_payments_page_names_the_business_before_refreshing_its_readiness(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Opening the Payments page reads readiness on a new connection, which names the business first."""
    world.payments.connect(world.owner, world.slug)
    with world.database.connection() as connection:
        found = connection.execute("SELECT id::text FROM businesses WHERE slug = %s", (world.slug,)).fetchone()
    assert found is not None
    with tapped(world.database, monkeypatch) as seen:
        world.payments.settings(world.owner, world.slug)
    assert [setting for label, setting in seen if label == "readiness lock"] == [str(found[0])]
