"""Tests for how long a payment link holds a booking, and for its emails. No database is needed.

What these tests establish: a link holds the time for about 24 hours, never past the start, and always a little longer
than its checkout stays open; a start too close for the provider's shortest checkout gets no link; the payment link
email carries the link, the price and when to pay by; and the release emails tell the customer and the business,
naming who sent the link.
"""

from datetime import UTC, datetime, timedelta

from booking.notify import Context, payment_link_message, released_messages
from booking.service import CHECKOUT_MINUTES, HOLD_MARGIN, LINK_CHECKOUT_LIMIT, link_hold_until

NOW = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)


def test_a_link_far_ahead_holds_for_the_checkout_limit_plus_the_margin() -> None:
    """Three days ahead: the checkout's 24-hour limit decides."""
    assert link_hold_until(NOW, NOW + timedelta(days=3)) == NOW + LINK_CHECKOUT_LIMIT + HOLD_MARGIN
    assert LINK_CHECKOUT_LIMIT <= timedelta(hours=24)


def test_a_link_for_today_holds_until_the_start() -> None:
    """Five hours ahead: the hold ends at the start, and the checkout closes the margin before."""
    start = NOW + timedelta(hours=5)
    assert link_hold_until(NOW, start) == start


def test_a_start_too_close_for_the_shortest_checkout_gets_no_link() -> None:
    """The checkout must stay open at least the provider's minimum before closing the margin ahead of the start."""
    shortest = timedelta(minutes=CHECKOUT_MINUTES) + HOLD_MARGIN
    assert link_hold_until(NOW, NOW + shortest) == NOW + shortest
    assert link_hold_until(NOW, NOW + shortest - timedelta(seconds=1)) is None
    assert link_hold_until(NOW, NOW - timedelta(hours=1)) is None


def context() -> Context:
    """Build a booking waiting for its payment link.

    Returns:
        The context.
    """
    return Context(
        kind="confirmed",
        business_name="Example Studio",
        business_slug="example",
        time_zone="Europe/London",
        contact_email="desk@example.com",
        meeting_link=None,
        reference="ZA2JBN2C5B",
        service_name="Haircut",
        starts_at=datetime(2026, 12, 5, 10, 0, tzinfo=UTC),
        ends_at=datetime(2026, 12, 5, 11, 0, tzinfo=UTC),
        customer_name="Pat <b>Customer</b>",
        customer_email="pat@example.com",
        customer_phone=None,
        customer_note=None,
        cancelled_by=None,
        sequence=0,
        manage_url=None,
        payment_status="awaiting",
        price_minor=2500,
        currency="GBP",
        hold_expires_at=datetime(2026, 12, 3, 12, 4, tzinfo=UTC),
        payment_link_by="Sam Staff",
    )


def test_the_payment_link_email_carries_the_link_price_and_deadline() -> None:
    """The customer can pay from the email and knows by when; their name is escaped in the HTML."""
    message = payment_link_message(context(), "https://checkout.example.com/c/pay_123")
    assert message.to == "pat@example.com"
    assert message.reply_to == "desk@example.com"
    assert message.sender_name == "Example Studio"
    assert "Pay now: https://checkout.example.com/c/pay_123" in message.text
    assert "To pay: £25.00" in message.text
    assert "Pay by: Thu 3 Dec 2026, 12:04 pm (UK time)\n" in message.text
    assert "<b>Customer</b>" not in message.html and "&lt;b&gt;" in message.html
    assert message.attachments == ()


def test_the_release_emails_tell_the_customer_and_name_who_sent_the_link() -> None:
    """The customer hears the time was released; the business sees the customer and who sent the link."""
    found = dict(released_messages(context()))
    assert sorted(found) == ["customer", "owner"]
    assert found["customer"].to == "pat@example.com" and "released" in found["customer"].text
    assert found["owner"].to == "desk@example.com"
    assert "Link sent by: Sam Staff" in found["owner"].text
    assert "Phone" not in found["owner"].text, "a customer with no phone has no empty Phone row"
    assert found["owner"].reply_to == "pat@example.com"
    assert found["customer"].sender_name == "Example Studio"
    assert found["owner"].sender_name is None, "the business's own copy comes from the platform"
    unnamed = dict(released_messages(context().model_copy(update={"payment_link_by": None})))
    assert "Link sent by" not in unnamed["owner"].text


def test_no_business_email_without_a_contact_address() -> None:
    """Only the customer is told when the business has no contact email."""
    quiet = context().model_copy(update={"contact_email": None})
    assert [role for role, _ in released_messages(quiet)] == ["customer"]
