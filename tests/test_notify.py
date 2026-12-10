"""Tests for the booking email builders. Pure: no database, no network.

What these tests establish: who receives which email, that customer-supplied text is escaped, that the
manage link is present only where it should be and carries the code after ``#``, that times are shown
in the business's time zone, and that the calendar file is well formed. What they do not establish:
how a real mail client renders the messages.
"""

from datetime import UTC, datetime
from typing import Any

import pytest

from booking.notify import (
    Context,
    InviteContext,
    NotifyConfigError,
    PaymentsChangeContext,
    calendar_file,
    customer_message,
    invitation_message,
    late_payment_messages,
    manage_url,
    owner_message,
    payment_row,
    payments_change_message,
    reminder_message,
    sender_name,
    sentence_end,
    site_url_from_environment,
    when_text,
)
from mail import Message


def replace(context: Context, **changes: Any) -> Context:
    """Copy a context with some fields changed, as the builders would receive it.

    Args:
        context: The context.
        **changes: Fields to change.

    Returns:
        The copy. ``model_copy`` does not re-check it, so record checks are tested separately.
    """
    return context.model_copy(update=changes)


TOKEN = "a" * 48
BASE = Context(
    kind="confirmed",
    business_name="Example Advisory",
    business_slug="example",
    time_zone="Europe/London",
    contact_email="owner@example.com",
    meeting_link="https://meet.example.com/room",
    reference="ZA2JBN2C5B",
    service_name="Introductory call",
    starts_at=datetime(2026, 7, 7, 8, 30, tzinfo=UTC),
    ends_at=datetime(2026, 7, 7, 9, 0, tzinfo=UTC),
    customer_name="Sample <script>alert(1)</script> Customer",
    customer_email="customer@example.com",
    customer_phone="+44 7700 900000",
    customer_note="Bring the <b>figures</b> & notes",
    cancelled_by=None,
    sequence=0,
    manage_url=manage_url("https://book.example.com", "example", "ZA2JBN2C5B", TOKEN),
)


def test_manage_link_carries_the_code_after_the_hash() -> None:
    """The code is in the fragment, which browsers never send to a server."""
    assert BASE.manage_url == f"https://book.example.com/#manage=example.ZA2JBN2C5B.{TOKEN}"


def test_times_are_shown_in_the_business_time_zone() -> None:
    """08:30 UTC in July is 09:30 in London."""
    assert when_text(BASE) == "Tue 7 Jul 2026, 9:30 to 10:00 am (UK time)"


@pytest.mark.parametrize(
    ("name", "sentence"),
    [("Example Advisory", "Example Advisory."), ("Example Ltd.", "Example Ltd."), ("Go!", "Go!")],
)
def test_sentence_end_adds_a_full_stop_only_when_the_name_has_none(name: str, sentence: str) -> None:
    """A name that already ends in a full stop, such as a company's "Ltd.", does not get a second one."""
    assert sentence_end(name) == sentence


def test_a_business_name_ending_in_a_full_stop_is_not_doubled() -> None:
    """The customer and business emails end the sentence once after "Ltd."."""
    context = replace(BASE, business_name="Example Ltd.")
    for message in (customer_message(context), owner_message(context)):
        assert message is not None
        assert "Ltd.." not in message.text and "Ltd.." not in message.html


def test_owner_email_leaves_out_an_empty_phone_and_note() -> None:
    """A customer who gave no phone or note has no empty rows in the business's email."""
    message = owner_message(replace(BASE, customer_phone=None, customer_note=None))
    assert message is not None
    assert "Phone" not in message.text and "Note" not in message.text
    assert "Phone" not in message.html and "Note" not in message.html
    assert "Email: customer@example.com" in message.text


def test_customer_confirmation_has_details_link_and_calendar_file() -> None:
    """The confirmation goes to the customer, replies go to the business, and the link and file are included."""
    message = customer_message(BASE, "mail.example.com")
    assert message.to == "customer@example.com"
    assert message.reply_to == "owner@example.com"
    assert "ZA2JBN2C5B" in message.text
    assert TOKEN in message.html and TOKEN in message.text
    assert "https://meet.example.com/room" in message.text
    assert message.attachments[0].filename == "booking-ZA2JBN2C5B.ics"


def test_customer_text_is_escaped_in_html() -> None:
    """Markup typed by a customer is shown as text, never run."""
    for message in (customer_message(BASE), owner_message(BASE)):
        assert message is not None
        assert "<script>" not in message.html
        assert "&lt;script&gt;" in message.html
    owner = owner_message(BASE)
    assert owner is not None
    assert "<b>figures</b>" not in owner.html


def test_owner_gets_the_customer_details_and_can_reply_to_the_customer() -> None:
    """The business email names the customer and replies go to them; it carries no manage link."""
    message = owner_message(BASE)
    assert message is not None
    assert message.to == "owner@example.com"
    assert message.reply_to == "customer@example.com"
    assert "customer@example.com" in message.text and "+44 7700 900000" in message.text
    assert TOKEN not in message.html and TOKEN not in message.text


def test_no_owner_email_without_a_contact_address_or_when_the_owner_cancelled() -> None:
    """Without a contact email, or for the owner's own cancellation, the business is not emailed."""
    assert owner_message(replace(BASE, contact_email=None)) is None
    assert owner_message(replace(BASE, kind="cancelled", cancelled_by="owner")) is None
    assert owner_message(replace(BASE, kind="cancelled", cancelled_by="customer")) is not None


def test_cancellation_email_has_no_manage_link_and_says_who_cancelled() -> None:
    """A cancelled booking cannot be managed, so no link; the wording follows who cancelled."""
    by_owner = customer_message(replace(BASE, kind="cancelled", cancelled_by="owner"))
    assert TOKEN not in by_owner.html
    assert "by the business" in by_owner.text
    assert "as you asked" in customer_message(replace(BASE, kind="cancelled", cancelled_by="customer")).text


def test_calendar_file_is_well_formed_and_escaped() -> None:
    """CRLF lines, UTC times, a stable identifier, and escaped commas in the summary."""
    data = calendar_file(replace(BASE, business_name="Smith, Jones; Partners")).decode()
    lines = data.split("\r\n")
    assert lines[0] == "BEGIN:VCALENDAR" and "END:VCALENDAR" in lines
    assert "DTSTART:20260707T083000Z" in lines
    assert "UID:ZA2JBN2C5B@example.com" in lines
    assert any(line.startswith("SUMMARY:") and "Smith\\, Jones\\; Partners" in line for line in lines)


def test_a_moved_booking_updates_the_same_calendar_event() -> None:
    """The identifier stays the same and the sequence rises, so calendars update rather than duplicate."""
    data = calendar_file(replace(BASE, kind="moved", sequence=2)).decode()
    assert "UID:ZA2JBN2C5B@example.com" in data and "SEQUENCE:2" in data
    cancel = calendar_file(replace(BASE, kind="cancelled", sequence=2)).decode()
    assert "METHOD:CANCEL" in cancel and "STATUS:CANCELLED" in cancel


@pytest.mark.parametrize("url", ["http://book.example.com", "book.example.com", "https://", "javascript:alert(1)"])
def test_an_unsafe_site_url_is_refused(url: str) -> None:
    """Manage links only point at https sites (or localhost while developing)."""
    with pytest.raises(NotifyConfigError):
        site_url_from_environment({"PUBLIC_SITE_URL": url})


def test_site_url_accepts_https_and_localhost() -> None:
    """A trailing slash is trimmed."""
    assert (
        site_url_from_environment({"PUBLIC_SITE_URL": "https://preview.example.com/"}) == "https://preview.example.com"
    )
    assert site_url_from_environment({"PUBLIC_SITE_URL": "http://localhost:5500"}) == "http://localhost:5500"
    assert site_url_from_environment({}) is None


def test_the_calendar_identifier_uses_the_sending_domain() -> None:
    """The event identifier follows the configured sender, not a fixed domain."""
    message = customer_message(BASE, "mail.example.com")
    assert b"UID:ZA2JBN2C5B@mail.example.com" in message.attachments[0].content


CANCELLED = replace(
    BASE, kind="cancelled", cancelled_by="customer", payment_status="refunded", price_minor=1500, currency="GBP"
)


def test_a_refunded_cancellation_tells_the_customer_the_card_payment_was_refunded() -> None:
    """The customer's email names the amount, says it is refunded in full, and promises no timing."""
    message = customer_message(CANCELLED)
    assert "Your card payment of £15.00 has been refunded in full." in message.text
    assert "depends on your bank" in message.text
    assert "days" not in message.text.split("Refund", 1)[1]


@pytest.mark.parametrize(
    "message",
    [customer_message(CANCELLED), dict(late_payment_messages(CANCELLED, refunded=True))["customer"]],
    ids=["cancelled", "late-payment"],
)
def test_a_customer_refund_says_what_happens_to_a_payment_in_another_currency(message: Message) -> None:
    """Both customer refund emails say a payment made in another currency comes back in full in that currency."""
    expected = "If you paid in another currency, you get back the full amount you paid in that currency."
    assert expected in message.text
    assert expected in message.html


def test_a_refunded_cancellation_tells_the_business_there_is_nothing_to_do() -> None:
    """The business's email says the refund was made, so it does not refund by hand."""
    message = owner_message(CANCELLED)
    assert message is not None
    assert "card payment of £15.00 was refunded in full" in message.text
    assert "another currency" not in message.text


@pytest.mark.parametrize(
    "change",
    [
        {"payment_status": "paid"},
        {"payment_status": "at_venue"},
        {"payment_status": "not_required"},
        {"kind": "confirmed"},
        {"price_minor": 0},
    ],
)
def test_no_refund_is_mentioned_unless_a_card_payment_was_refunded(change: dict[str, object]) -> None:
    """Free, pay-at-venue, still-paid and non-cancellation emails never mention a refund."""
    context = replace(CANCELLED, **change)
    owner = owner_message(context)
    for message in (customer_message(context), owner):
        assert message is not None
        assert "refunded" not in message.text.lower()


def test_a_staff_cancel_emails_the_owner_naming_the_person_and_tells_the_customer_the_business_cancelled() -> None:
    """The owner is told of a cancel by staff, with the name; the customer is told it was by the business."""
    context = replace(BASE, kind="cancelled", cancelled_by="staff", cancelled_by_name="Sam <b>Staff</b>")
    owner = owner_message(context)
    assert owner is not None
    assert "Cancelled by: Sam <b>Staff</b>" in owner.text
    assert "Sam <b>Staff</b>" not in owner.html and "Sam &lt;b&gt;Staff&lt;/b&gt;" in owner.html
    assert "by the business" in customer_message(context).text
    assert owner_message(replace(BASE, kind="cancelled", cancelled_by="staff")) is not None
    assert "Cancelled by" not in owner_message(replace(BASE, kind="cancelled", cancelled_by="customer")).text  # type: ignore[union-attr]


INVITE = InviteContext(
    business_name="Example <b>Advisory</b>",
    invitee_name="Sam <script>x</script>",
    invitee_email="sam@example.com",
    join_url="https://owners.example.com/join/#" + "s" * 43,
    expires_at=datetime(2026, 12, 8, 12, 0, tzinfo=UTC),
    time_zone="Europe/London",
)


def test_the_invitation_goes_to_the_invited_address_with_the_link_and_escapes_names() -> None:
    """The link carries the secret after ``#``; every name is escaped in the HTML."""
    message = invitation_message(INVITE)
    assert message.to == "sam@example.com"
    assert message.text.count("https://owners.example.com/join/#" + "s" * 43) == 1
    assert "8 December 2026" in message.text
    assert "<script>" not in message.html and "<b>Advisory" not in message.html
    assert "Sam &lt;script&gt;" in message.html
    assert message.reply_to is None
    assert message.sender_name is None, "an invitation comes from the platform"
    assert "ignore this email" in message.text


def test_a_refunded_late_payment_tells_the_customer_and_the_business() -> None:
    """The customer learns the time was taken and the full amount is refunded; the business that nothing is needed."""
    late = replace(CANCELLED, kind="cancelled", payment_status="refunded")
    found = dict(late_payment_messages(late, refunded=True))
    assert set(found) == {"customer", "owner"}
    customer, owner = found["customer"], found["owner"]
    assert customer.to == "customer@example.com" and owner.to == "owner@example.com"
    assert "booked by someone else" in customer.text
    assert "Your card payment of £15.00 has been refunded in full." in customer.text
    assert "was refunded in full" in owner.text and "Nothing more to do" in owner.text
    assert owner.reply_to == "customer@example.com"
    assert customer.sender_name == "Example Advisory" and owner.sender_name is None
    assert "<script>" not in customer.html and "<script>" not in owner.html


@pytest.mark.parametrize(
    ("currency", "amount"), [("GBP", "£15.00"), ("EUR", "€15.00"), ("USD", "$15.00"), ("SAR", "SAR 15.00")]
)
def test_a_refunded_late_payment_shows_the_amount_in_the_booking_currency(currency: str, amount: str) -> None:
    """Both emails name the refunded amount in the currency it was charged in, never as pounds."""
    late = replace(CANCELLED, kind="cancelled", payment_status="refunded", currency=currency)
    found = dict(late_payment_messages(late, refunded=True))
    assert f"Your card payment of {amount} has been refunded in full." in found["customer"].text
    assert f"Their payment of {amount} was refunded in full" in found["owner"].text
    failed = late_payment_messages(late, refunded=False)
    assert f"The automatic refund of {amount} didn't go through" in failed[0][1].text
    if currency != "GBP":
        for message in (found["customer"], found["owner"], failed[0][1]):
            assert "£" not in message.text


def test_a_failed_late_refund_asks_only_the_business_to_refund_it() -> None:
    """When the refund did not go through the customer is not told it did; the business is asked to refund it."""
    late = replace(CANCELLED, kind="cancelled", payment_status="paid")
    found = late_payment_messages(late, refunded=False)
    assert [role for role, _ in found] == ["owner"]
    text = found[0][1].text
    assert "didn't go through" in text and "refund it in full" in text
    assert found[0][1].subject.startswith("Refund needed")


def test_a_late_payment_without_a_business_contact_email_tells_only_the_customer() -> None:
    """With no contact address, only the customer is emailed, and only when the payment was refunded."""
    late = replace(CANCELLED, kind="cancelled", contact_email=None)
    assert [role for role, _ in late_payment_messages(late, refunded=True)] == ["customer"]
    assert late_payment_messages(late, refunded=False) == []


def test_customer_emails_show_the_business_as_the_sender_and_owner_emails_do_not() -> None:
    """The customer sees the business's name in their inbox; the business's own copy comes from the platform."""
    for kind in ("confirmed", "moved", "cancelled"):
        assert customer_message(replace(BASE, kind=kind)).sender_name == "Example Advisory"
    owner = owner_message(BASE)
    assert owner is not None and owner.sender_name is None


@pytest.mark.parametrize(
    ("stored", "shown"),
    [
        ("Example Advisory", "Example Advisory"),
        ("Old\r\nName", "Old Name"),
        ("  Spaced   out\tname ", "Spaced out name"),
        ("\n\t", None),
        ("x" * 120, "x" * 100),
    ],
)
def test_the_sender_name_is_cleaned_so_the_email_is_still_sent(stored: str, shown: str | None) -> None:
    """A stored name from before the text rules never stops an email: control characters become spaces."""
    assert sender_name(stored) == shown


def change(ready: bool, pay_online: bool = True, pay_at_venue: bool = True) -> PaymentsChangeContext:
    """Build a card payments change for a test business.

    Args:
        ready: Whether card payments started.
        pay_online: The business offers online payment.
        pay_at_venue: The business offers payment at the venue.

    Returns:
        The context.
    """
    return PaymentsChangeContext(
        ready=ready,
        business_name="Fade & Co <b>",
        recipient="owner@example.com",
        pay_online=pay_online,
        pay_at_venue=pay_at_venue,
        payments_page="https://app.example.com/app/payments/",
    )


@pytest.mark.parametrize(
    ("pay_online", "pay_at_venue", "expected"),
    [
        (True, True, "They can still book, and pay at the venue"),
        (True, False, "Paid services can't be booked until card payments are back"),
        (False, True, "Nothing changes for them: you don't offer online payment"),
    ],
)
def test_the_stopped_email_says_what_customers_can_still_do(
    pay_online: bool, pay_at_venue: bool, expected: str
) -> None:
    """The stopped email fits how the business takes payment, and points to the Payments page."""
    message = payments_change_message(change(False, pay_online, pay_at_venue))
    assert message.to == "owner@example.com" and message.reply_to is None
    assert message.subject == "Card payments have stopped for Fade & Co <b>"
    assert expected in message.text and "Continue with Stripe" in message.text
    assert "https://app.example.com/app/payments/" in message.text
    assert "<b>" not in message.html and "Fade &amp; Co &lt;b&gt;" in message.html


@pytest.mark.parametrize(
    ("pay_online", "expected"),
    [
        (True, "They can pay by card when they book a paid service"),
        (False, "switch on online payment on your Payments page"),
    ],
)
def test_the_started_email_says_whether_customers_can_pay_by_card_yet(pay_online: bool, expected: str) -> None:
    """The started email tells an owner who has not switched online payment on how to do it."""
    message = payments_change_message(change(True, pay_online))
    assert message.subject == "Card payments are on for Fade & Co <b>"
    assert expected in message.text
    assert message.text.endswith("Sent by GritNations.\n") and "Sent by GritNations." in message.html


def test_every_email_has_a_head_naming_its_character_set_and_title() -> None:
    """A plain browser or strict mail client reads "£" correctly, and the title is escaped like the heading."""
    invite = invitation_message(INVITE)
    owner = owner_message(BASE)
    assert owner is not None
    for message in (customer_message(BASE), owner, invite):
        assert message.html.startswith('<!doctype html><html lang="en"><head><meta charset="utf-8">')
        assert "<title>" in message.html and "</head><body" in message.html
    assert "<title>New booking: Sample &lt;script&gt;" in owner.html


def test_customer_and_business_emails_say_who_sent_them_and_why() -> None:
    """The sender line closes both versions of each email, naming the platform and the business."""
    customer = customer_message(BASE)
    owner = owner_message(BASE)
    assert owner is not None
    customer_line = "Sent by GritNations for Example Advisory, because a booking was made with them."
    owner_line = "Sent by GritNations because Example Advisory gets its booking emails at this address."
    assert customer.text.endswith(customer_line + "\n") and customer_line in customer.html
    assert owner.text.endswith(owner_line + "\n") and owner_line in owner.html
    assert reminder_message(BASE).text.endswith(customer_line + "\n")


def test_a_sender_line_naming_a_business_is_escaped_in_html() -> None:
    """A business name with markup is shown as text in the sender line too."""
    message = customer_message(replace(BASE, business_name="Example <b>Bold</b>"))
    assert "<b>Bold</b>" not in message.html
    assert "Sent by GritNations for Example &lt;b&gt;Bold&lt;/b&gt;" in message.html


def test_a_booking_paid_online_shows_what_was_paid() -> None:
    """The confirmation, reminder and business email all show the amount paid online."""
    paid = replace(BASE, payment_status="paid", price_minor=2500)
    owner = owner_message(paid)
    assert owner is not None
    for message in (customer_message(paid), reminder_message(paid), owner):
        assert "Payment: Paid online: £25.00\n" in message.text
        assert "Paid online: £25.00" in message.html


@pytest.mark.parametrize(
    ("change", "row"),
    [
        ({"payment_status": "paid", "price_minor": 2500}, ("Payment", "Paid online: £25.00")),
        ({"payment_status": "at_venue", "price_minor": 2500}, ("Payment", "Pay at the venue: £25.00")),
        ({"payment_status": "paid", "price_minor": 0}, None),
        ({"payment_status": "awaiting", "price_minor": 2500}, None),
        ({"payment_status": "refunded", "price_minor": 2500}, None),
        ({"payment_status": "not_required", "price_minor": 0}, None),
    ],
)
def test_the_payment_row_shows_only_how_a_priced_booking_is_paid(
    change: dict[str, object], row: tuple[str, str] | None
) -> None:
    """Only a paid or pay-at-the-venue booking with a price gets a payment row."""
    assert payment_row(replace(BASE, **change)) == row


def test_a_cancelled_paid_booking_shows_the_refund_not_the_payment() -> None:
    """Once cancelled and refunded, the customer sees the refund row and no "Paid online" row."""
    message = customer_message(replace(BASE, kind="cancelled", payment_status="refunded", price_minor=2500))
    assert "Paid online" not in message.text
    assert "Refund: Your card payment of £25.00 has been refunded in full." in message.text
