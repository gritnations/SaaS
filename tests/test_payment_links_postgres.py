"""Tests for payment links on bookings the business adds, against a real PostgreSQL database.

Skipped unless ``BOOKING_TEST_DATABASE_URL`` is set. The database must have every migration applied. A fake provider
stands in for Stripe and a recording mailer for the email provider. Each test builds its own business and deletes
everything it created.

What these tests establish: the owner, and staff with both "Add bookings" and "Ask customers to pay online" on, can
add a paid booking and have the customer emailed a payment link; staff without the second switch are refused and
nothing is booked; the link is refused when the business cannot take online payment; the booking is held for about
24 hours, the checkout closes before the hold, and who sent the link is shown; a checkout that cannot be created
frees the time at once and sends nothing; a matching payment confirms the booking with the usual emails; a link that
runs out unpaid is released, and the customer and the business are told once, while a customer's own unpaid checkout
and a paid link are left alone; and the open-times answer lists only the ways of paying this person may choose.
"""

import os
import secrets
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from test_payments_postgres import FakeProvider

from booking.notify import Notifier
from booking.owner import OwnerService, PermissionDeniedError
from booking.payments import PaymentService
from booking.reminders import ReminderService
from booking.service import HOLD_MARGIN, BookingRequest, BookingService, PaymentUnavailableError
from mail import Message
from payments.base import BookingPaymentEvent
from postgres import Database, DatabaseSettings

URL_ENV = "BOOKING_TEST_DATABASE_URL"
SITE = "https://book.example.com"

pytestmark = pytest.mark.skipif(not os.environ.get(URL_ENV), reason=f"{URL_ENV} is not set")


class RecordingMailer:
    """Keeps every message it is asked to send.

    Attributes:
        sent: The messages.
    """

    def __init__(self) -> None:
        """Create the mailer."""
        self.sent: list[Message] = []

    def send(self, message: Message) -> str:
        """Record a message.

        Args:
            message: The message.

        Returns:
            A provider identifier.
        """
        self.sent.append(message)
        return f"id-{len(self.sent)}"


@dataclass
class Desk:
    """A business that takes online payment, with its owner and the services that act on it.

    Attributes:
        database: The database boundary.
        provider: The fake payment provider.
        mailer: The recording mailer.
        owners: The owner service.
        payments: The payment service.
        reminders: The reminder run, which also releases unpaid links.
        slug: The business.
        business_id: Its identifier, for cleaning up.
        account: Its payment account.
        owner: Its owner's account.
        day: A bookable local date three days ahead.
    """

    database: Database
    provider: FakeProvider
    mailer: RecordingMailer
    owners: OwnerService
    payments: PaymentService
    reminders: ReminderService
    slug: str
    business_id: str
    account: str
    owner: str
    day: date


@pytest.fixture
def desk() -> Iterator[Desk]:
    """Build a Pro business open every day 08:00-20:00, with a paid 60-minute service and a ready payment account.

    Yields:
        The desk.
    """
    database = Database(DatabaseSettings.from_env({"DATABASE_URL": os.environ[URL_ENV]}))
    slug = "link-" + secrets.token_hex(5)
    account = "acct_1Link" + secrets.token_hex(4)
    owner = str(uuid.uuid4())
    with database.connection() as connection:
        row: Any = connection.execute(
            "INSERT INTO businesses (slug, name, notice_minutes, plan, contact_email, payment_account_id, "
            "payments_enabled, pay_online, pay_at_venue) "
            "VALUES (%s, 'Link Test', 0, 'pro', 'desk@example.com', %s, true, true, true) RETURNING id::text",
            (slug, account),
        ).fetchone()
        business_id = row[0]
        connection.execute(
            "INSERT INTO business_members (business_id, user_id, role, display_name) VALUES (%s, %s, 'owner', %s)",
            (business_id, owner, "Olive Owner"),
        )
        connection.execute(
            "INSERT INTO services (business_id, slug, name, duration_minutes, price_minor) "
            "VALUES (%s, 'cut', 'Haircut', 60, 2500)",
            (business_id,),
        )
        for weekday in range(7):
            connection.execute(
                "INSERT INTO weekly_hours (business_id, weekday, start_time, end_time) VALUES (%s, %s, '08:00', '20:00')",
                (business_id, weekday),
            )
    provider, mailer = FakeProvider(), RecordingMailer()
    notifier = Notifier(database, mailer, SITE)
    try:
        yield Desk(
            database,
            provider,
            mailer,
            OwnerService(database, notifier=notifier, payments=provider, site_url=SITE),
            PaymentService(database, provider, SITE, notifier=notifier, refunds={provider.name: provider}),
            ReminderService(database, notifier),
            slug,
            business_id,
            account,
            owner,
            datetime.now(UTC).date() + timedelta(days=3),
        )
    finally:
        with database.connection() as connection:
            for table in ("email_log", "bookings", "business_members", "weekly_hours", "services"):
                connection.execute(f"DELETE FROM {table} WHERE business_id = %s", (business_id,))
            connection.execute("DELETE FROM businesses WHERE id = %s", (business_id,))
        database.close()


def staff(desk: Desk, request_payment: bool) -> str:
    """Add a staff member who may add bookings, and send payment links if asked.

    Args:
        desk: The desk.
        request_payment: Whether the "Ask customers to pay online" switch is on.

    Returns:
        Their account.
    """
    account = str(uuid.uuid4())
    with desk.database.connection() as connection:
        connection.execute(
            "INSERT INTO business_members (business_id, user_id, role, display_name, can_add_bookings, "
            "can_request_payment) VALUES (%s, %s, 'staff', 'Sam Staff', true, %s)",
            (desk.business_id, account, request_payment),
        )
    return account


def linked(desk: Desk, start: str = "10:00", pay: str = "online") -> BookingRequest:
    """Build a paid booking the business adds.

    Args:
        desk: The desk.
        start: The local start.
        pay: ``online`` for a payment link, or ``venue``.

    Returns:
        The request.
    """
    return BookingRequest(
        service="cut",
        date=desk.day,
        time=start,
        name="Link Customer",
        email="link@example.com",
        phone=None,
        note=None,
        pay=pay,
    )


def stored(desk: Desk, reference: str) -> tuple[Any, ...]:
    """Read what matters about a booking.

    Args:
        desk: The desk.
        reference: The booking.

    Returns:
        ``(status, payment_status, hold_expires_at, payment_link_sent_at, payment_link_by_name, link_released_at)``.
    """
    with desk.database.connection() as connection:
        row: Any = connection.execute(
            "SELECT status, payment_status, hold_expires_at, payment_link_sent_at, payment_link_by_name, "
            "link_released_at FROM bookings WHERE reference = %s",
            (reference,),
        ).fetchone()
    return tuple(row)


def logged(desk: Desk, kind: str) -> list[str]:
    """List who an email of one kind was recorded for.

    Args:
        desk: The desk.
        kind: The email kind.

    Returns:
        The recipient roles, sorted.
    """
    with desk.database.connection() as connection:
        rows = connection.execute(
            "SELECT recipient_role FROM email_log WHERE business_id = %s AND kind = %s", (desk.business_id, kind)
        ).fetchall()
    return sorted(r[0] for r in rows)


def expire(desk: Desk, reference: str) -> None:
    """Make a booking's hold run out now.

    Args:
        desk: The desk.
        reference: The booking.
    """
    with desk.database.connection() as connection:
        connection.execute(
            "UPDATE bookings SET hold_expires_at = now() - interval '1 minute' WHERE reference = %s", (reference,)
        )


def test_the_owner_sends_a_payment_link_and_the_time_is_held_for_a_day(desk: Desk) -> None:
    """The booking waits for payment, the hold outlasts the checkout by the margin, and the customer gets the link."""
    before = datetime.now(UTC)
    _, added = desk.owners.add_booking(desk.owner, desk.slug, linked(desk))
    after = datetime.now(UTC)
    assert (added.status, added.payment_status, added.payment_link_by) == ("pending_payment", "awaiting", "Olive Owner")
    status, payment, hold, sent_at, by, released = stored(desk, added.reference)
    assert (status, payment, by, released) == ("pending_payment", "awaiting", "Olive Owner", None)
    assert sent_at is not None
    assert before + timedelta(hours=24) - timedelta(minutes=1) + HOLD_MARGIN <= hold
    assert hold <= after + timedelta(hours=24) - timedelta(minutes=1) + HOLD_MARGIN
    assert added.hold_expires_at == hold
    [order] = desk.provider.orders
    assert order.expires_at == hold - HOLD_MARGIN
    assert (order.reference, order.amount_minor, order.account_id) == (added.reference, 2500, desk.account)
    [message] = desk.mailer.sent
    assert message.to == "link@example.com"
    assert f"https://checkout.example.com/{added.reference}" in message.text
    assert "Pay now" in message.text and "£25.00" in message.text
    assert logged(desk, "payment_link") == ["customer"]
    assert logged(desk, "confirmed") == []


def test_staff_need_the_payment_switch_to_send_a_link(desk: Desk) -> None:
    """Without it the link is refused and nothing is booked; with it the link is sent and names them."""
    without = staff(desk, request_payment=False)
    with pytest.raises(PermissionDeniedError):
        desk.owners.add_booking(without, desk.slug, linked(desk))
    assert desk.provider.orders == [] and desk.mailer.sent == []
    _, at_venue = desk.owners.add_booking(without, desk.slug, linked(desk, pay="venue"))
    assert (at_venue.status, at_venue.payment_status) == ("confirmed", "at_venue")
    allowed = staff(desk, request_payment=True)
    _, added = desk.owners.add_booking(allowed, desk.slug, linked(desk, start="12:00"))
    assert (added.status, added.payment_link_by) == ("pending_payment", "Sam Staff")


def test_a_link_is_refused_when_the_business_cannot_take_online_payment(desk: Desk) -> None:
    """Online payment switched off, or an account not ready: refused, nothing held, no checkout."""
    for change in ("pay_online = false", "payments_enabled = false"):
        with desk.database.connection() as connection:
            connection.execute(f"UPDATE businesses SET {change} WHERE id = %s", (desk.business_id,))
        with pytest.raises(PaymentUnavailableError):
            desk.owners.add_booking(desk.owner, desk.slug, linked(desk))
        with desk.database.connection() as connection:
            connection.execute(
                "UPDATE businesses SET pay_online = true, payments_enabled = true WHERE id = %s", (desk.business_id,)
            )
    assert desk.provider.orders == []
    with desk.database.connection() as connection:
        count: Any = connection.execute(
            "SELECT count(*) FROM bookings WHERE business_id = %s", (desk.business_id,)
        ).fetchone()
    assert count[0] == 0


def test_open_times_offer_the_link_only_to_whoever_may_send_it(desk: Desk) -> None:
    """The owner and allowed staff see both ways; other staff, or a business without online payment, the venue only."""
    first = desk.day

    def options(account: str) -> tuple[str, ...]:
        """Read the ways of paying offered to one person."""
        return desk.owners.open_times(account, desk.slug, "cut", first, 1)[0].payment_options

    assert options(desk.owner) == ("venue", "online")
    assert options(staff(desk, request_payment=True)) == ("venue", "online")
    assert options(staff(desk, request_payment=False)) == ("venue",)
    with desk.database.connection() as connection:
        connection.execute("UPDATE businesses SET pay_online = false WHERE id = %s", (desk.business_id,))
    assert options(desk.owner) == ("venue",)


def test_a_failed_checkout_frees_the_time_and_sends_nothing(desk: Desk) -> None:
    """The hold is released and marked so no release email follows; the same time can be booked again at once."""
    desk.provider.fail_checkout = True
    with pytest.raises(PaymentUnavailableError):
        desk.owners.add_booking(desk.owner, desk.slug, linked(desk))
    with desk.database.connection() as connection:
        row: Any = connection.execute(
            "SELECT status, link_released_at IS NOT NULL FROM bookings WHERE business_id = %s", (desk.business_id,)
        ).fetchone()
    assert tuple(row) == ("expired", True)
    assert desk.mailer.sent == []
    desk.provider.fail_checkout = False
    _, again = desk.owners.add_booking(desk.owner, desk.slug, linked(desk))
    assert again.status == "pending_payment"
    assert desk.reminders.run().released == 0


def test_paying_the_link_confirms_the_booking_with_the_usual_emails(desk: Desk) -> None:
    """A matching verified payment confirms it; the customer gets the confirmation with a manage link."""
    _, added = desk.owners.add_booking(desk.owner, desk.slug, linked(desk))
    desk.mailer.sent.clear()
    event = BookingPaymentEvent(
        provider="stripe",
        order_reference=added.reference,
        status="paid",
        live=False,
        checkout_id=f"cs_test_{added.reference}",
        account_id=desk.account,
        amount_minor=2500,
        currency="GBP",
        payment_id="pi_test_link",
    )
    assert desk.payments.record(event) is True
    assert stored(desk, added.reference)[:2] == ("confirmed", "paid")
    customer = [m for m in desk.mailer.sent if m.to == "link@example.com"]
    assert len(customer) == 1 and "#manage=" in customer[0].text
    assert desk.reminders.run().released == 0


def test_an_unpaid_link_is_released_and_both_sides_told_once(desk: Desk) -> None:
    """The run releases it and emails the customer and the business; a second run sends nothing more."""
    _, added = desk.owners.add_booking(desk.owner, desk.slug, linked(desk))
    expire(desk, added.reference)
    desk.mailer.sent.clear()
    assert desk.reminders.run().released == 1
    status, payment, _, _, _, released = stored(desk, added.reference)
    assert (status, payment) == ("expired", "awaiting") and released is not None
    assert sorted(m.to for m in desk.mailer.sent) == ["desk@example.com", "link@example.com"]
    assert all(added.reference in m.text for m in desk.mailer.sent)
    assert logged(desk, "hold_released") == ["customer", "owner"]
    desk.mailer.sent.clear()
    assert desk.reminders.run().released == 0
    assert desk.mailer.sent == []
    _, again = desk.owners.add_booking(desk.owner, desk.slug, linked(desk, pay="venue"))
    assert again.status == "confirmed"


def test_a_hold_released_by_a_new_booking_is_still_told(desk: Desk) -> None:
    """A booking that releases the expired hold first does not stop the release emails."""
    _, added = desk.owners.add_booking(desk.owner, desk.slug, linked(desk))
    expire(desk, added.reference)
    desk.owners.add_booking(desk.owner, desk.slug, linked(desk, pay="venue"))
    assert stored(desk, added.reference)[0] == "expired"
    desk.mailer.sent.clear()
    assert desk.reminders.run().released == 1
    assert sorted(m.to for m in desk.mailer.sent) == ["desk@example.com", "link@example.com"]


def test_a_customers_own_unpaid_checkout_gets_no_release_email(desk: Desk) -> None:
    """Only payment links are released by the run; a customer's short checkout hold is not emailed about."""
    bookings = BookingService(desk.database, payments=desk.provider, site_url=SITE)
    made = bookings.create_booking(desk.slug, linked(desk, start="15:00"))
    assert made.status == "pending_payment"
    expire(desk, made.reference)
    assert desk.reminders.run().released == 0
    assert desk.mailer.sent == []
    assert stored(desk, made.reference)[3] is None


def test_a_link_paid_after_its_time_was_taken_is_refunded_and_both_sides_emailed(desk: Desk) -> None:
    """A late payment for a released link whose time was then booked is refunded once, and the customer and the
    business each get one late payment email, recorded in the email log."""
    _, added = desk.owners.add_booking(desk.owner, desk.slug, linked(desk))
    expire(desk, added.reference)
    assert desk.reminders.run().released == 1
    _, taker = desk.owners.add_booking(desk.owner, desk.slug, linked(desk, pay="venue"))
    assert taker.status == "confirmed"
    desk.mailer.sent.clear()
    event = BookingPaymentEvent(
        provider="stripe",
        order_reference=added.reference,
        status="paid",
        live=False,
        checkout_id=f"cs_test_{added.reference}",
        account_id=desk.account,
        amount_minor=2500,
        currency="GBP",
        payment_id="pi_test_late",
    )
    assert desk.payments.record(event) is True
    assert stored(desk, added.reference)[:2] == ("expired", "refunded")
    assert desk.provider.refunds == [(desk.account, "pi_test_late", added.reference)]
    assert sorted(m.to for m in desk.mailer.sent) == ["desk@example.com", "link@example.com"]
    assert logged(desk, "late_payment") == ["customer", "owner"]
    assert desk.payments.record(event) is False
    assert len(desk.provider.refunds) == 1 and len(desk.mailer.sent) == 2
