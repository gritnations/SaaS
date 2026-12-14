"""Booking emails: what is sent to whom for each booking event, and the record of every attempt.

The message builders are pure: they take a :class:`Context` and return messages. :class:`Notifier` loads
the context from the database, sends through ``mail.Mailer`` and records each attempt in ``email_log``.
It never raises: a failed email is logged and the booking change stands.

Who receives what:
    * ``confirmed``: the customer (details, calendar file, manage link) and the business's contact email.
    * ``cancelled``: the customer, and the business unless the business cancelled it itself.
    * ``moved``: the customer (new time, updated calendar file, manage link) and the business.
    * ``trial_started``, ``trial_ending`` and ``trial_ended``: the business's owner, sent by ``booking.trials``.
    * ``payments_stopped`` and ``payments_started``: the business's owner, when its payment account stopped or started
      being able to take card payments. Sent by ``booking.payments``, once per change.
    * ``reminder`` and ``reminder_early``: the customer only; the first about 24 hours before, sent by ``booking.reminders``. It has no manage
      link, because only the link's hash is stored; it points to the link in the confirmation email.
    * ``payment_link``: the customer, for a paid booking the business added and asked them to pay online. It
      carries the checkout link, which is not stored, so it is sent once, when the checkout is created.
    * ``hold_released``: the customer and the business, when a payment link was not paid in time and the booking's
      time was released. Sent by ``booking.reminders``.
    * ``late_payment``: when an online payment arrived after its hold ran out and the time was taken. Refunded
      automatically: the customer and the business. Refund failed: the business only, asked to refund it. Sent by
      ``booking.payments``.

Emails to a customer show the business's name as the sender, from the configured address, with replies going to
the business. Emails to the business and invitations keep the configured sender.

Every value that came from a person is HTML-escaped before it is placed in an HTML body. The log holds no
message body and no address.
"""

import html
import logging
import re
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal, get_args
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field, StringConstraints

from booking.availability import clock_text, time_range_text
from booking.caps import Crossing, count_sent
from booking.links import CustomerLinks, as_links
from contracts import (
    SITE_URL_PATTERN,
    STRICT,
    AwareDatetime,
    BusinessName,
    BusinessSlug,
    CancelledBy,
    Currency,
    EventKind,
    PaymentStatus,
    Reference,
    ReturnUrl,
    ServiceName,
    StoredEmail,
    StoredLink,
    StoredPhone,
    StoredReminderHeading,
    StoredReminderIntro,
    StoredReminderNote,
    TimeZoneName,
    TrialPlan,
)
from mail import MAX_SENDER_NAME, Attachment, Mailer, MailError, Message, has_controls
from postgres import Database, DatabaseUnavailableError

LOGGER = logging.getLogger(__name__)

SITE_URL_ENV = "PUBLIC_SITE_URL"
_SITE_PATTERN = re.compile(SITE_URL_PATTERN)
KINDS: tuple[str, ...] = get_args(EventKind)

PLATFORM_NAME = "GritNations"
"""The platform's name, as the sender line of every email shows it."""

ReminderKind = Literal["reminder", "reminder_early"]
"""The 24-hour reminder, or the earlier one. Values of ``email_log.kind``."""

REMINDER_TEST_KIND = "reminder_test"
"""The ``email_log.kind`` of a test reminder an owner sent to themselves."""

SAMPLE_CUSTOMER_NAME = "Alex Sample"
"""The customer's name in a sample reminder."""

SAMPLE_SERVICE_NAME = "Your service"
"""The service in a sample reminder, when the business has none yet."""

ReminderOutcome = Literal["sent", "skipped", "failed", "dropped"]
"""What happened to one reminder: see :meth:`Notifier.reminder`."""


TrialNotice = Literal["ended", "ending", "started"]
"""The emails about a trial, the most pressing first. Values of ``trial_notices.kind``."""

_TRIAL_INCLUDES = {
    "starter": "Card payments, an earlier reminder, days off and booking rules",
    "pro": "Everything in Starter, plus your own page design, website button and team access",
}

_TRIAL_SWITCHES_OFF = {
    "starter": "The earlier reminder and your own page design",
    "pro": "The earlier reminder, your own page design and team access",
}


class TrialContext(BaseModel):
    """Everything one email about a trial needs.

    Attributes:
        kind: Which email.
        business_name: The business's display name.
        time_zone: IANA time zone for showing the date.
        plan: The paid plan being tried.
        plan_name: Its display name.
        price: Its monthly price, as people read it.
        ends_at: When the trial ends or ended.
        recipient: The owner's address.
        owner_site: Where the owner pages are, or ``None`` to leave the button out.
    """

    model_config = STRICT

    kind: TrialNotice
    business_name: BusinessName
    time_zone: TimeZoneName
    plan: TrialPlan
    plan_name: Annotated[str, StringConstraints(min_length=1, max_length=40)]
    price: Annotated[str, StringConstraints(min_length=1, max_length=20)]
    ends_at: AwareDatetime
    recipient: StoredEmail
    owner_site: ReturnUrl | None


def trial_message(context: TrialContext) -> Message:
    """Build the owner's email about a trial.

    Args:
        context: The trial.

    Returns:
        The message.
    """
    local = context.ends_at.astimezone(ZoneInfo(context.time_zone))
    ends = f"{local.day} {local:%B %Y} at {clock_text(_minutes(local))}"
    plan = context.plan_name
    off = _TRIAL_SWITCHES_OFF[context.plan]
    keep = f"Choose {plan} on your Plan page, {context.price} a month"
    if context.kind == "started":
        subject = f"Your {plan} trial has started"
        intro = f"{context.business_name} is trying {plan} free for 14 days. No card is needed."
        rows = [
            ("Includes", _TRIAL_INCLUDES[context.plan]),
            ("Trial ends", ends),
            ("Afterwards", "The Free plan, free for ever, unless you choose a paid plan"),
            (f"To keep {plan}", keep),
        ]
    elif context.kind == "ending":
        subject = f"Your {plan} trial ends on {local.day} {local:%B}"
        intro = f"The {plan} trial for {context.business_name} is nearly over."
        rows = [
            ("Trial ends", ends),
            (f"To keep {plan}", keep),
            (
                "If you do nothing",
                "You move to the Free plan, free for ever. Your bookings and settings are kept; "
                f"{off[0].lower()}{off[1:]} switch off",
            ),
        ]
    else:
        subject = f"Your {plan} trial has ended"
        intro = f"{context.business_name} is now on the Free plan, free for ever. The trial cost nothing."
        rows = [
            ("Trial ended", ends),
            ("Kept", "Your bookings and settings"),
            ("Switched off", off),
            (f"To get {plan} back", keep),
        ]
    link = ("Open your Plan page", f"{context.owner_site}/app/plan/") if context.owner_site else None
    footer = (
        "You get this because you set up a business account."
        if context.kind == "ended"
        else "Choosing a paid plan starts payment straight away."
    )
    return Message(
        to=context.recipient,
        subject=subject_line(subject),
        html=_page(subject, intro, rows, link, footer, f"Sent by {PLATFORM_NAME}."),
        text=_text(subject, intro, rows, link, footer, f"Sent by {PLATFORM_NAME}."),
        reply_to=None,
    )


class PaymentsChangeContext(BaseModel):
    """Everything the owner's email about card payments stopping or starting needs.

    Attributes:
        ready: ``True`` when card payments started, ``False`` when they stopped.
        business_name: The business's display name.
        recipient: The owner's address.
        pay_online: The business offers online payment.
        pay_at_venue: The business offers payment at the venue.
        payments_page: The owner's Payments page, for the button.
    """

    model_config = STRICT

    ready: bool
    business_name: BusinessName
    recipient: StoredEmail
    pay_online: bool
    pay_at_venue: bool
    payments_page: ReturnUrl


def payments_change_message(context: PaymentsChangeContext) -> Message:
    """Build the owner's email about card payments stopping or starting.

    Args:
        context: The change.

    Returns:
        The message.
    """
    name = context.business_name
    if context.ready:
        subject = f"Card payments are on for {name}"
        intro = "Stripe has finished checking your details. Your account can now take card payments."
        customers = (
            "They can pay by card when they book a paid service"
            if context.pay_online
            else "Nothing yet: switch on online payment on your Payments page to let them pay by card"
        )
        rows = [("Customers", customers)]
    else:
        subject = f"Card payments have stopped for {name}"
        intro = "Stripe needs something from you before your account can take card payments again."
        if not context.pay_online:
            customers = "Nothing changes for them: you don't offer online payment"
        elif context.pay_at_venue:
            customers = "They can still book, and pay at the venue"
        else:
            customers = "Paid services can't be booked until card payments are back. Free services still can"
        rows = [
            ("Customers", customers),
            ("To fix it", "Open your Payments page and press Continue with Stripe to finish what Stripe asks for"),
        ]
    link = ("Open your Payments page", context.payments_page)
    footer = "You get this because you set up card payments for your business."
    return Message(
        to=context.recipient,
        subject=subject_line(subject),
        html=_page(subject, intro, rows, link, footer, f"Sent by {PLATFORM_NAME}."),
        text=_text(subject, intro, rows, link, footer, f"Sent by {PLATFORM_NAME}."),
        reply_to=None,
    )


class CapContext(BaseModel):
    """Everything the owner's warning about the monthly email cap needs.

    Attributes:
        warning: ``near`` at 80 percent of the limit, ``reached`` at the limit.
        business_name: The business's display name.
        recipient: The owner's address.
        sent: Customer emails sent this month.
        limit: The month's limit.
    """

    model_config = STRICT

    warning: Crossing
    business_name: BusinessName
    recipient: StoredEmail
    sent: Annotated[int, Field(ge=0)]
    limit: Annotated[int, Field(ge=0)]


def cap_message(context: CapContext) -> Message:
    """Build the owner's email about the month's customer emails running out.

    Args:
        context: The warning.

    Returns:
        The message.
    """
    name = context.business_name
    used = f"{context.sent} of {context.limit}"
    if context.warning == "near":
        subject = f"{name} has used most of this month's emails"
        intro = "Your business has used most of the customer emails included in your plan this month."
        rows = [
            ("Used this month", used),
            ("If you reach the limit", "Reminders pause until next month. Booking confirmations still go out"),
        ]
    else:
        subject = f"{name} has reached this month's email limit"
        intro = "Your business has used all the customer emails included in your plan this month."
        rows = [
            ("Used this month", used),
            ("What happens now", "Reminders are paused until next month. Booking confirmations still go out"),
        ]
    footer = "A higher plan includes more emails."
    return Message(
        to=context.recipient,
        subject=subject_line(subject),
        html=_page(subject, intro, rows, None, footer, f"Sent by {PLATFORM_NAME}."),
        text=_text(subject, intro, rows, None, footer, f"Sent by {PLATFORM_NAME}."),
        reply_to=None,
    )


class NotifyConfigError(RuntimeError):
    """Raised when ``PUBLIC_SITE_URL`` is set but unusable."""


class Context(BaseModel):
    """Everything the messages for one booking event need.

    Attributes:
        kind: ``confirmed``, ``cancelled`` or ``moved``.
        business_name: The business's display name.
        business_slug: The business's public identifier.
        time_zone: IANA time zone for showing times.
        contact_email: Where the business gets its emails, or ``None``.
        meeting_link: This booking's own meeting link, else the business's, or ``None``.
        reference: Booking reference.
        service_name: The booked service.
        starts_at: Start, aware.
        ends_at: End, aware.
        customer_name: Customer name.
        customer_email: Customer email.
        customer_phone: Customer phone, or ``None``.
        customer_note: Customer note, or ``None``.
        cancelled_by: ``customer``, ``owner``, ``staff`` or ``None``.
        cancelled_by_name: The name of the owner or staff member who cancelled it, or ``None``.
        sequence: How many times the booking has been moved, for calendar updates.
        manage_url: The private manage link, or ``None`` when it cannot be included.
        payment_status: ``not_required``, ``awaiting``, ``paid``, ``at_venue`` or ``refunded``.
        price_minor: The booking's price in minor units.
        currency: The business's ISO 4217 currency.
        reminder_note: The business's note for its reminders, or ``None``.
        reminder_heading: The business's own reminder heading, or ``None`` for the standard one.
        reminder_intro: The business's own reminder opening message, or ``None`` for the standard one.
        added_by_name: The name of the owner or staff member who added the booking, or ``None`` when the customer
            booked it.
        added_by_owner: The booking was added by the business's owner, who needs no email about it.
        hold_expires_at: When the booking's unpaid hold runs out, or ``None``.
        payment_link_by: The name of the owner or staff member who sent a payment link, or ``None``.
    """

    model_config = STRICT

    kind: EventKind
    business_name: BusinessName
    business_slug: BusinessSlug
    time_zone: TimeZoneName
    contact_email: StoredEmail | None
    meeting_link: StoredLink | None
    reference: Reference
    service_name: ServiceName
    starts_at: AwareDatetime
    ends_at: AwareDatetime
    customer_name: Annotated[str, StringConstraints(min_length=1, max_length=100)]
    customer_email: StoredEmail
    customer_phone: StoredPhone | None
    customer_note: Annotated[str, StringConstraints(max_length=1000)] | None
    cancelled_by: CancelledBy | None
    sequence: Annotated[int, Field(ge=0)]
    manage_url: ReturnUrl | None
    payment_status: PaymentStatus = "not_required"
    price_minor: Annotated[int, Field(ge=0)] = 0
    currency: Currency = "GBP"
    reminder_note: StoredReminderNote | None = None
    reminder_heading: StoredReminderHeading | None = None
    reminder_intro: StoredReminderIntro | None = None
    cancelled_by_name: Annotated[str, StringConstraints(max_length=100)] | None = None
    added_by_name: Annotated[str, StringConstraints(max_length=100)] | None = None
    added_by_owner: bool = False
    hold_expires_at: AwareDatetime | None = None
    payment_link_by: Annotated[str, StringConstraints(max_length=100)] | None = None


def manage_url(site_url: str, slug: str, reference: str, token: str) -> str:
    """Build a manage link. The code travels after ``#``, so it never reaches a server's logs.

    Args:
        site_url: The public site, without a trailing slash.
        slug: Business slug.
        reference: Booking reference.
        token: Manage code.

    Returns:
        The link.
    """
    return f"{site_url}/#manage={slug}.{reference}.{token}"


def money_text(context: Context) -> str:
    """Show the booking's price with its currency.

    Args:
        context: The event.

    Returns:
        Text such as ``£40.00``.
    """
    symbol = {"GBP": "£", "EUR": "€", "USD": "$"}.get(context.currency, context.currency + " ")
    return f"{symbol}{context.price_minor / 100:.2f}"


def payment_row(context: Context) -> tuple[str, str] | None:
    """Describe how a priced booking is paid: at the venue, or already paid online.

    Args:
        context: The event.

    Returns:
        A ``("Payment", text)`` row, or ``None`` when the booking is free, waiting for its payment or refunded.
    """
    if context.price_minor <= 0:
        return None
    if context.payment_status == "at_venue":
        return ("Payment", f"Pay at the venue: {money_text(context)}")
    if context.payment_status == "paid":
        return ("Payment", f"Paid online: {money_text(context)}")
    return None


def customer_refund_text(amount: str) -> str:
    """Tell a customer their card payment was refunded, including when they paid in another currency.

    Args:
        amount: The booking's price, in the business's currency.

    Returns:
        The text of the customer's refund row.
    """
    return (
        f"Your card payment of {amount} has been refunded in full. If you paid in another currency, you get back the "
        "full amount you paid in that currency. How soon it shows on your statement depends on your bank."
    )


def refund_row(context: Context, for_business: bool) -> tuple[str, str] | None:
    """Describe a refund of the card payment, for a booking its customer cancelled.

    Args:
        context: The event.
        for_business: Whether the row is for the business's email rather than the customer's.

    Returns:
        A ``("Refund", text)`` row, or ``None`` when no card payment was refunded.
    """
    if context.kind != "cancelled" or context.payment_status != "refunded" or context.price_minor <= 0:
        return None
    symbol = {"GBP": "£", "EUR": "€", "USD": "$"}.get(context.currency, context.currency + " ")
    amount = f"{symbol}{context.price_minor / 100:.2f}"
    if for_business:
        return ("Refund", f"The customer's card payment of {amount} was refunded in full. Nothing more to do.")
    return ("Refund", customer_refund_text(amount))


def when_text(context: Context) -> str:
    """Describe the session time in the business's time zone.

    Args:
        context: The event.

    Returns:
        Text such as ``Tue 3 Nov 2026, 9:00 to 9:30 am (UK time)``.
    """
    zone = ZoneInfo(context.time_zone)
    start = context.starts_at.astimezone(zone)
    end = context.ends_at.astimezone(zone)
    times = time_range_text(_minutes(start), _minutes(end))
    return f"{start:%a} {start.day} {start:%b %Y}, {times} ({zone_label(context.time_zone)})"


def zone_label(time_zone: str) -> str:
    """Name the time zone that times in an email are shown in.

    Args:
        time_zone: IANA time zone.

    Returns:
        ``UK time`` for London, otherwise the zone's name.
    """
    return "UK time" if time_zone == "Europe/London" else time_zone


def _minutes(moment: datetime) -> int:
    """Read a local time of day as minutes since midnight.

    Args:
        moment: A time already in the business's time zone.

    Returns:
        The minutes since midnight.
    """
    return moment.hour * 60 + moment.minute


def sentence_end(name: str) -> str:
    """End a sentence with a name without doubling its own full stop.

    Args:
        name: A name that may already end in punctuation, such as ``Example Ltd.``.

    Returns:
        The name followed by a full stop, unless it already ends with ``.``, ``!`` or ``?``.
    """
    return name if name.endswith((".", "!", "?")) else f"{name}."


def _ics_text(value: str) -> str:
    """Escape text for an iCalendar property.

    Args:
        value: The text.

    Returns:
        The escaped text.
    """
    return value.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\r", "").replace("\n", "\\n")


def calendar_file(context: Context, sender_domain: str = "example.com") -> bytes:
    """Build an iCalendar file for the booking: a new or updated event, or a cancellation.

    Args:
        context: The event.
        sender_domain: Domain used in the event's unique identifier.

    Returns:
        The ``.ics`` bytes, with CRLF line endings.
    """
    cancelled = context.kind == "cancelled"
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    description = f"Booking reference {context.reference}"
    if context.meeting_link and not cancelled:
        description += f". Join: {context.meeting_link}"
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//Booking platform//EN",
        f"METHOD:{'CANCEL' if cancelled else 'PUBLISH'}",
        "BEGIN:VEVENT",
        f"UID:{context.reference}@{sender_domain}",
        f"SEQUENCE:{context.sequence + (1 if cancelled else 0)}",
        f"DTSTAMP:{stamp}",
        f"DTSTART:{context.starts_at.astimezone(UTC):%Y%m%dT%H%M%SZ}",
        f"DTEND:{context.ends_at.astimezone(UTC):%Y%m%dT%H%M%SZ}",
        f"SUMMARY:{_ics_text(context.service_name + ' with ' + context.business_name)}",
        f"DESCRIPTION:{_ics_text(description)}",
        f"STATUS:{'CANCELLED' if cancelled else 'CONFIRMED'}",
        "END:VEVENT",
        "END:VCALENDAR",
    ]
    return ("\r\n".join(lines) + "\r\n").encode("utf-8")


def subject_line(text: str) -> str:
    """Replace control characters, such as a line break in an old stored name, with a space.

    Subjects are built from stored names, and names saved before the text rules may contain them. A mail
    header must never carry one, and the email must still be sent.

    Args:
        text: The subject as built.

    Returns:
        The subject with each control character replaced by a space.
    """
    if not has_controls(text):
        return text
    return "".join(" " if has_controls(char) else char for char in text)


def sender_name(business_name: str) -> str | None:
    """Turn a business's name into the sender name shown on its customers' emails.

    Like subjects, it is built from a stored name that may predate the text rules, so control characters become
    spaces and the email is still sent. Runs of spaces are closed up and the name is cut to the longest allowed.

    Args:
        business_name: The stored name.

    Returns:
        The sender name, or ``None`` when nothing is left, so the configured sender is used.
    """
    cleaned = " ".join(subject_line(business_name).split())[:MAX_SENDER_NAME].strip()
    return cleaned or None


def customer_sender(business_name: str) -> str:
    """Say who sent a customer's email and why.

    Args:
        business_name: The business the booking is with.

    Returns:
        The sender line.
    """
    return f"Sent by {PLATFORM_NAME} for {business_name}, because a booking was made with them."


def business_sender(business_name: str) -> str:
    """Say who sent a business's email and why.

    Args:
        business_name: The business the email is for.

    Returns:
        The sender line.
    """
    return f"Sent by {PLATFORM_NAME} because {business_name} gets its booking emails at this address."


_FONT = "Geist,-apple-system,'Segoe UI',Helvetica,Arial,sans-serif"
_INK = "#1e2a38"
_SOFT = "#4f5c6d"
_BORDER = "#d5dce6"


def _filled(rows: list[tuple[str, str | None]]) -> list[tuple[str, str]]:
    """Leave out the rows that have nothing to show.

    Args:
        rows: Label and value pairs; an optional value may be ``None`` or empty.

    Returns:
        Only the rows with a value.
    """
    return [(label, value) for label, value in rows if value]


def _rows_html(rows: list[tuple[str, str]]) -> str:
    """Render label/value rows as an HTML table, escaping every value.

    Args:
        rows: ``(label, value)`` pairs.

    Returns:
        The table markup.
    """
    cells = "".join(
        f'<tr><td style="padding:10px 16px 10px 0;border-top:1px solid {_BORDER};color:{_SOFT};'
        f'vertical-align:top">{html.escape(label)}</td>'
        f'<td style="padding:10px 0;border-top:1px solid {_BORDER};word-break:break-word">'
        f"<strong>{html.escape(value)}</strong></td></tr>"
        for label, value in rows
    )
    return f'<table width="100%" style="border-collapse:collapse;font-size:15px;line-height:22px">{cells}</table>'


def _page(
    title: str, intro: str, rows: list[tuple[str, str]], link: tuple[str, str] | None, footer: str, sender: str
) -> str:
    """Wrap an email body in simple, readable HTML, with a head that names its character set.

    The layout matches the sign-in emails: a white card on a soft page, with styles on each element and
    tables for the frame and the button, because many mail programs ignore anything else.

    Args:
        title: Heading, also the document's title. Escaped here.
        intro: First paragraph. Escaped here.
        rows: Details. Escaped here.
        link: ``(label, url)`` for one button, or ``None``. Both escaped here.
        footer: Closing line. Escaped here.
        sender: Who sent the email and why, shown last. Escaped here.

    Returns:
        The HTML document.
    """
    button = ""
    if link is not None:
        button = (
            '<table role="presentation" cellpadding="0" cellspacing="0" border="0" style="margin-top:24px"><tr>'
            f'<td bgcolor="{_INK}" style="border-radius:999px">'
            f'<a href="{html.escape(link[1], quote=True)}" style="display:inline-block;padding:13px 26px;'
            'font-size:15px;font-weight:500;color:#ffffff;text-decoration:none">'
            f"{html.escape(link[0])}</a></td></tr></table>"
        )
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        '<meta name="color-scheme" content="light">'
        f"<title>{html.escape(title)}</title></head>"
        '<body style="margin:0;padding:0;background:#f5f7fa">'
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" '
        f'style="background:#f5f7fa;font-family:{_FONT};color:{_INK}"><tr>'
        '<td align="center" style="padding:32px 16px">'
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" '
        'style="max-width:520px;text-align:left">'
        f'<tr><td style="background:#ffffff;border:1px solid {_BORDER};border-radius:20px;padding:32px 28px">'
        '<h1 style="margin:0 0 12px;font-size:24px;line-height:30px;font-weight:600;letter-spacing:-0.02em">'
        f"{html.escape(title)}</h1>"
        f'<p style="margin:0 0 20px;font-size:15px;line-height:24px;color:{_SOFT}">{html.escape(intro)}</p>'
        f"{_rows_html(rows)}{button}"
        f'<p style="margin:24px 0 0;font-size:13px;line-height:20px;color:{_SOFT}">{html.escape(footer)}</p>'
        "</td></tr>"
        f'<tr><td style="padding:16px 4px 0;font-size:12px;line-height:18px;color:{_SOFT}">'
        f"{html.escape(sender)}</td></tr>"
        "</table></td></tr></table></body></html>"
    )


def _text(
    title: str, intro: str, rows: list[tuple[str, str]], link: tuple[str, str] | None, footer: str, sender: str
) -> str:
    """Render the plain-text version of an email.

    Args:
        title: Heading.
        intro: First paragraph.
        rows: Details.
        link: ``(label, url)`` or ``None``.
        footer: Closing line.
        sender: Who sent the email and why, shown last.

    Returns:
        The text body.
    """
    lines = [title, "", intro, ""] + [f"{label}: {value}" for label, value in rows]
    if link is not None:
        lines += ["", f"{link[0]}: {link[1]}"]
    return "\n".join(lines + ["", footer, "", sender]) + "\n"


class InviteContext(BaseModel):
    """What the invitation email to a new staff member needs.

    Attributes:
        business_name: The business that is inviting them.
        invitee_name: The name the owner gave.
        invitee_email: Where the invitation goes.
        join_url: The link that opens the join page. It carries the secret after ``#``, so it is never sent to a
            server in a request.
        expires_at: When the link stops working.
        time_zone: IANA time zone for showing the expiry.
    """

    model_config = STRICT

    business_name: BusinessName
    invitee_name: Annotated[str, StringConstraints(min_length=1, max_length=100)]
    invitee_email: StoredEmail
    join_url: ReturnUrl
    expires_at: AwareDatetime
    time_zone: TimeZoneName


def invitation_message(context: InviteContext) -> Message:
    """Build the email that invites someone to work under a business.

    Args:
        context: The invitation.

    Returns:
        The message.
    """
    local = context.expires_at.astimezone(ZoneInfo(context.time_zone))
    expires = f"{local.day} {local:%B %Y}"
    title = f"{context.business_name} has invited you to join its team"
    intro = f"Hello {context.invitee_name}, you can help run bookings for {sentence_end(context.business_name)}"
    rows = [("Link works until", expires)]
    link = ("Accept the invitation", context.join_url)
    footer = (
        "You will make a password and confirm this email address. If you were not expecting this, ignore this email: "
        "nothing happens unless you open the link."
    )
    return Message(
        to=context.invitee_email,
        subject=subject_line(f"Join {context.business_name} on GritNations"),
        html=_page(title, intro, rows, link, footer, f"Sent by {PLATFORM_NAME}."),
        text=_text(title, intro, rows, link, footer, f"Sent by {PLATFORM_NAME}."),
    )


def customer_message(context: Context, sender_domain: str = "example.com") -> Message:
    """Build the customer's email for an event.

    Args:
        context: The event.
        sender_domain: Domain for the calendar event's identifier, normally the sending domain.

    Returns:
        The message, with a calendar file attached.
    """
    rows = [("Service", context.service_name), ("When", when_text(context)), ("Reference", context.reference)]
    venue = payment_row(context)
    if venue and context.kind != "cancelled":
        rows.append(venue)
    refund = refund_row(context, for_business=False)
    if refund:
        rows.append(refund)
    if context.meeting_link and context.kind != "cancelled":
        rows.append(("Meeting link", context.meeting_link))
    link = ("Manage your booking", context.manage_url) if context.manage_url and context.kind != "cancelled" else None
    if context.kind == "confirmed":
        subject = f"Booking confirmed: {context.service_name} with {context.business_name}"
        title, intro = (
            "You are booked",
            f"Hello {context.customer_name}, your booking with {context.business_name} is confirmed.",
        )
    elif context.kind == "moved":
        subject = f"Booking moved: {context.service_name} with {context.business_name}"
        title, intro = "Your booking has moved", f"Hello {context.customer_name}, your booking now has a new time."
    else:
        subject = f"Booking cancelled: {context.service_name} with {context.business_name}"
        who = "by the business" if context.cancelled_by in ("owner", "staff") else "as you asked"
        title, intro = "Booking cancelled", f"Hello {context.customer_name}, your booking has been cancelled {who}."
    footer = (
        "Use the button to move or cancel. Keep this email private: anyone with the link can change the booking."
        if link
        else f"Questions? Reply to this email to reach {sentence_end(context.business_name)}"
    )
    return Message(
        to=context.customer_email,
        subject=subject_line(subject),
        html=_page(title, intro, rows, link, footer, customer_sender(context.business_name)),
        text=_text(title, intro, rows, link, footer, customer_sender(context.business_name)),
        reply_to=context.contact_email,
        sender_name=sender_name(context.business_name),
        attachments=(
            Attachment(
                filename=f"booking-{context.reference}.ics",
                content=calendar_file(context, sender_domain),
                content_type="text/calendar",
            ),
        ),
    )


def reminder_message(context: Context) -> Message:
    """Build the customer's reminder for an upcoming booking.

    Args:
        context: The booking, loaded as a confirmed booking.

    Returns:
        The message. It has no manage link and no calendar file: the confirmation email carries both.
    """
    rows = [("Service", context.service_name), ("When", when_text(context)), ("Reference", context.reference)]
    venue = payment_row(context)
    if venue:
        rows.append(venue)
    if context.meeting_link:
        rows.append(("Meeting link", context.meeting_link))
    if context.reminder_note:
        rows.append((f"Note from {context.business_name}", context.reminder_note))
    title = context.reminder_heading or "See you soon"
    opening = context.reminder_intro or f"this is a reminder of your booking with {context.business_name}"
    intro = f"Hello {context.customer_name}, {sentence_end(opening)}"
    footer = (
        "To move or cancel, use the link in your confirmation email. "
        f"Questions? Reply to this email to reach {sentence_end(context.business_name)}"
    )
    return Message(
        to=context.customer_email,
        subject=subject_line(f"Reminder: {context.service_name} with {context.business_name}"),
        html=_page(title, intro, rows, None, footer, customer_sender(context.business_name)),
        text=_text(title, intro, rows, None, footer, customer_sender(context.business_name)),
        reply_to=context.contact_email,
        sender_name=sender_name(context.business_name),
    )


def payment_link_message(context: Context, checkout_url: str) -> Message:
    """Build the customer's email asking them to pay for a booking the business added.

    Args:
        context: The booking, while it waits for its payment.
        checkout_url: The checkout link.

    Returns:
        The message.
    """
    rows = [
        ("Service", context.service_name),
        ("When", when_text(context)),
        ("Reference", context.reference),
        ("To pay", money_text(context)),
    ]
    if context.hold_expires_at is not None:
        zone = ZoneInfo(context.time_zone)
        until = context.hold_expires_at.astimezone(zone)
        rows.append(
            (
                "Pay by",
                f"{until:%a} {until.day} {until:%b %Y}, {clock_text(_minutes(until))} "
                f"({zone_label(context.time_zone)})",
            )
        )
    title = "Pay to confirm your booking"
    intro = (
        f"Hello {context.customer_name}, {context.business_name} has booked this for you. "
        "Your time is held until you pay, then you'll get a confirmation email."
    )
    link = ("Pay now", checkout_url)
    footer = (
        "If it isn't paid by then, the time is released. "
        f"Questions? Reply to this email to reach {sentence_end(context.business_name)}"
    )
    return Message(
        to=context.customer_email,
        subject=subject_line(f"Pay to confirm: {context.service_name} with {context.business_name}"),
        html=_page(title, intro, rows, link, footer, customer_sender(context.business_name)),
        text=_text(title, intro, rows, link, footer, customer_sender(context.business_name)),
        reply_to=context.contact_email,
        sender_name=sender_name(context.business_name),
    )


def released_messages(context: Context) -> list[tuple[str, Message]]:
    """Build the emails sent when a payment link was not paid in time and the booking's time was released.

    Args:
        context: The booking.

    Returns:
        ``(role, message)`` for the customer, and for the business when it has a contact email.
    """
    rows = [("Service", context.service_name), ("When", when_text(context)), ("Reference", context.reference)]
    title = "Your booking was not confirmed"
    intro = (
        f"Hello {context.customer_name}, the payment for your booking with {context.business_name} wasn't made in "
        "time, so the time has been released."
    )
    footer = f"To book again, reply to this email to reach {sentence_end(context.business_name)}"
    found = [
        (
            "customer",
            Message(
                to=context.customer_email,
                subject=subject_line(f"Booking not confirmed: {context.service_name} with {context.business_name}"),
                html=_page(title, intro, rows, None, footer, customer_sender(context.business_name)),
                text=_text(title, intro, rows, None, footer, customer_sender(context.business_name)),
                reply_to=context.contact_email,
                sender_name=sender_name(context.business_name),
            ),
        )
    ]
    if context.contact_email:
        details = rows + _filled(
            [
                ("Customer", context.customer_name),
                ("Email", context.customer_email),
                ("Phone", context.customer_phone),
                ("Link sent by", context.payment_link_by),
            ]
        )
        heading = f"Payment link not paid: {context.customer_name}"
        lead = "The payment link wasn't paid in time, so this time is free again. The customer has been told."
        closing = "Reply to this email to contact the customer."
        found.append(
            (
                "owner",
                Message(
                    to=context.contact_email,
                    subject=subject_line(f"Payment link not paid: {context.service_name}, {when_text(context)}"),
                    html=_page(heading, lead, details, None, closing, business_sender(context.business_name)),
                    text=_text(heading, lead, details, None, closing, business_sender(context.business_name)),
                    reply_to=context.customer_email,
                ),
            )
        )
    return found


def late_payment_messages(context: Context, refunded: bool) -> list[tuple[str, Message]]:
    """Build the emails sent when an online payment arrived after its hold ran out and the time was taken.

    Args:
        context: The booking.
        refunded: Whether the payment was refunded automatically.

    Returns:
        ``(role, message)`` for the customer when the payment was refunded, and for the business when it has a
        contact email.
    """
    amount = money_text(context)
    rows = [("Service", context.service_name), ("When", when_text(context)), ("Reference", context.reference)]
    found: list[tuple[str, Message]] = []
    if refunded:
        title = "Your payment has been refunded"
        intro = (
            f"Hello {context.customer_name}, your payment for this booking with {context.business_name} arrived after "
            "the time was booked by someone else, so the booking couldn't be confirmed."
        )
        customer_rows = rows + [("Refund", customer_refund_text(amount))]
        footer = f"To book another time, reply to this email to reach {sentence_end(context.business_name)}"
        found.append(
            (
                "customer",
                Message(
                    to=context.customer_email,
                    subject=subject_line(f"Payment refunded: {context.service_name} with {context.business_name}"),
                    html=_page(title, intro, customer_rows, None, footer, customer_sender(context.business_name)),
                    text=_text(title, intro, customer_rows, None, footer, customer_sender(context.business_name)),
                    reply_to=context.contact_email,
                    sender_name=sender_name(context.business_name),
                ),
            )
        )
    if context.contact_email:
        details = rows + _filled(
            [("Customer", context.customer_name), ("Email", context.customer_email), ("Phone", context.customer_phone)]
        )
        if refunded:
            heading = f"Late payment refunded: {context.customer_name}"
            lead = (
                "This customer paid after their hold ran out, and the time had already been booked by someone else. "
                f"Their payment of {amount} was refunded in full and they have been told. Nothing more to do."
            )
            subject = f"Late payment refunded: {context.service_name}, {when_text(context)}"
        else:
            heading = f"Refund needed: {context.customer_name}"
            lead = (
                "This customer paid after their hold ran out, and the time had already been booked by someone else. "
                f"The automatic refund of {amount} didn't go through. Please refund it in full from your Stripe "
                "dashboard and let the customer know."
            )
            subject = f"Refund needed: {context.service_name}, {when_text(context)}"
        closing = "Reply to this email to contact the customer."
        found.append(
            (
                "owner",
                Message(
                    to=context.contact_email,
                    subject=subject_line(subject),
                    html=_page(heading, lead, details, None, closing, business_sender(context.business_name)),
                    text=_text(heading, lead, details, None, closing, business_sender(context.business_name)),
                    reply_to=context.customer_email,
                ),
            )
        )
    return found


def owner_message(context: Context) -> Message | None:
    """Build the business's email for an event, or ``None`` when none is due.

    Args:
        context: The event.

    Returns:
        The message, or ``None`` when there is no contact email or the owner made the change themselves. A change
        by a staff member is always sent, naming them.
    """
    if not context.contact_email or (context.kind == "cancelled" and context.cancelled_by == "owner"):
        return None
    if context.kind == "confirmed" and context.added_by_owner:
        return None
    verb = {"confirmed": "New booking", "cancelled": "Booking cancelled", "moved": "Booking moved"}[context.kind]
    rows = _filled(
        [
            ("Service", context.service_name),
            ("When", when_text(context)),
            ("Reference", context.reference),
            ("Customer", context.customer_name),
            ("Email", context.customer_email),
            ("Phone", context.customer_phone),
            ("Note", context.customer_note),
        ]
    )
    venue = payment_row(context)
    if venue and context.kind != "cancelled":
        rows.append(venue)
    refund = refund_row(context, for_business=True)
    if refund:
        rows.append(refund)
    if context.kind == "cancelled" and context.cancelled_by == "staff":
        rows.append(("Cancelled by", context.cancelled_by_name or "A staff member"))
    if context.kind == "confirmed" and context.added_by_name:
        rows.append(("Added by", context.added_by_name))
    title = f"{verb}: {context.customer_name}"
    intro = f"{verb} for {sentence_end(context.business_name)}"
    footer = "Reply to this email to contact the customer."
    return Message(
        to=context.contact_email,
        subject=subject_line(f"{verb}: {context.service_name}, {when_text(context)}"),
        html=_page(title, intro, rows, None, footer, business_sender(context.business_name)),
        text=_text(title, intro, rows, None, footer, business_sender(context.business_name)),
        reply_to=context.customer_email,
    )


def site_url_from_environment(environ: Mapping[str, str], name: str = SITE_URL_ENV) -> str | None:
    """Read a public site URL, by default the one manage links point to.

    Args:
        environ: The mapping to read.
        name: The variable to read.

    Returns:
        The URL without a trailing slash, or ``None`` when absent.

    Raises:
        NotifyConfigError: If set but not an ``https://`` URL (``http://localhost`` is allowed for development).
    """
    raw = environ.get(name, "").strip().rstrip("/")
    if not raw:
        return None
    if not _SITE_PATTERN.match(raw):
        raise NotifyConfigError(f"{name} must be an https:// URL such as https://book.example.com.")
    return raw


_CONTEXT_QUERY = (
    "SELECT b.business_id::text, z.name, z.slug, z.time_zone, z.contact_email, "
    "COALESCE(b.meeting_url, z.meeting_link), b.reference, s.name, "
    "b.starts_at, b.ends_at, b.customer_name, b.customer_email, b.customer_phone, b.customer_note, b.cancelled_by, "
    "b.move_count, b.payment_status, b.price_minor, z.currency, z.reminder_note, b.cancelled_by_name, "
    "b.created_by_name, EXISTS (SELECT 1 FROM business_members m WHERE m.business_id = b.business_id "
    "AND m.user_id = b.created_by AND m.role = 'owner'), b.hold_expires_at, b.payment_link_by_name, "
    "z.reminder_heading, z.reminder_intro "
    "FROM bookings b JOIN businesses z ON z.id = b.business_id JOIN services s ON s.id = b.service_id "
    "WHERE b.id = %s"
)


class Notifier:
    """Sends booking emails and records each attempt. Never raises."""

    def __init__(
        self,
        database: Database,
        mailer: Mailer | None,
        site_url: str | CustomerLinks | None,
        sender_domain: str = "example.com",
    ) -> None:
        """Create the notifier. Performs no I/O.

        Args:
            database: The database boundary.
            mailer: The email provider, or ``None`` to record every email as skipped.
            site_url: Where manage links point: a site URL (staging page layout) or customer links. ``None``
                leaves links out.
            sender_domain: Domain for calendar event identifiers, normally the sending domain.
        """
        self._database = database
        self._mailer = mailer
        self._links = as_links(site_url)
        self._sender_domain = sender_domain

    def _context(self, kind: EventKind, booking_id: str, token: str | None) -> tuple[str, Context] | None:
        """Load what the messages need.

        Args:
            kind: The event kind.
            booking_id: The booking.
            token: The manage code, if held.

        Returns:
            ``(business_id, context)``, or ``None`` if the booking is gone.
        """
        with self._database.connection() as connection:
            row: Any = connection.execute(_CONTEXT_QUERY, (booking_id,)).fetchone()
        if row is None:
            return None
        link = self._links.manage(row[2], row[6], token) if self._links and token else None
        context = Context(
            kind=kind,
            business_name=row[1],
            business_slug=row[2],
            time_zone=row[3],
            contact_email=row[4],
            meeting_link=row[5],
            reference=row[6],
            service_name=row[7],
            starts_at=row[8],
            ends_at=row[9],
            customer_name=row[10],
            customer_email=row[11],
            customer_phone=row[12],
            customer_note=row[13],
            cancelled_by=row[14],
            sequence=int(row[15]),
            manage_url=link,
            payment_status=row[16],
            price_minor=int(row[17]),
            currency=str(row[18]).strip(),
            reminder_note=row[19],
            cancelled_by_name=row[20],
            added_by_name=row[21],
            added_by_owner=bool(row[22]),
            hold_expires_at=row[23],
            payment_link_by=row[24],
            reminder_heading=row[25],
            reminder_intro=row[26],
        )
        return str(row[0]), context

    def _record(
        self, business_id: str, booking_id: str | None, kind: str, role: str, status: str, provider_id: str, error: str
    ) -> None:
        """Record one attempt in the email log. Failures to record are logged, not raised.

        Args:
            business_id: The business.
            booking_id: The booking, or ``None`` for an email that concerns no booking.
            kind: The event kind.
            role: ``customer`` or ``owner``.
            status: ``sent``, ``failed`` or ``skipped``.
            provider_id: The provider's message identifier, if sent.
            error: A short status, if failed.
        """
        try:
            with self._database.connection() as connection:
                connection.execute(
                    "INSERT INTO email_log (business_id, booking_id, kind, recipient_role, status, provider_id, error) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s)",
                    (business_id, booking_id, kind, role, status, provider_id or None, error[:200] or None),
                )
        except Exception as exc:  # noqa: BLE001 (recording must never break the caller)
            LOGGER.warning("email log write failed (%s)", type(exc).__name__)
        if role == "customer" and status == "sent":
            self._count_and_warn(business_id)

    def _count_and_warn(self, business_id: str) -> None:
        """Count one sent customer email against the month's cap, and warn the owner if a line was crossed.

        Never raises: counting and warning must not undo or hide an email that has been sent.

        Args:
            business_id: The business.
        """
        try:
            due = count_sent(self._database, business_id)
            if not due:
                return
            with self._database.connection() as connection:
                row: Any = connection.execute(
                    "SELECT name, COALESCE(account_email, contact_email) FROM businesses WHERE id = %s",
                    (business_id,),
                ).fetchone()
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("email count failed (%s)", type(exc).__name__)
            return
        if row is None or not row[1]:
            return
        for warning, sent, limit in due:
            try:
                message = cap_message(
                    CapContext(warning=warning, business_name=row[0], recipient=row[1], sent=sent, limit=limit)
                )
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning("email cap warning not built (%s)", type(exc).__name__)
                continue
            self.owner_notice(business_id, "email_cap_warning" if warning == "near" else "email_cap_reached", message)

    def booking_event(self, kind: EventKind, booking_id: str, manage_token: str | None) -> None:
        """Send the emails for one booking event and record the attempts. Never raises.

        Args:
            kind: ``confirmed``, ``cancelled`` or ``moved``.
            booking_id: The booking.
            manage_token: The manage code, if the caller holds it.
        """
        if kind not in KINDS:
            return
        try:
            loaded = self._context(kind, booking_id, manage_token)
        except (DatabaseUnavailableError, Exception) as exc:  # noqa: BLE001
            LOGGER.warning("email context unavailable (%s)", type(exc).__name__)
            return
        if loaded is None:
            return
        business_id, context = loaded
        try:
            outgoing: list[tuple[str, Message | None]] = [
                ("customer", customer_message(context, self._sender_domain)),
                ("owner", owner_message(context)),
            ]
        except Exception as exc:  # noqa: BLE001 (a refused message must never break the booking change)
            LOGGER.warning("email message refused (%s)", type(exc).__name__)
            return
        for role, message in outgoing:
            if message is None:
                continue
            if self._mailer is None:
                self._record(business_id, booking_id, kind, role, "skipped", "", "email not configured")
                continue
            try:
                provider_id = self._mailer.send(message)
            except MailError as exc:
                LOGGER.warning("email to %s failed: %s", role, exc)
                self._record(business_id, booking_id, kind, role, "failed", "", str(exc))
                continue
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning("email to %s failed (%s)", role, type(exc).__name__)
                self._record(business_id, booking_id, kind, role, "failed", "", type(exc).__name__)
                continue
            self._record(business_id, booking_id, kind, role, "sent", provider_id, "")

    def _deliver(
        self, business_id: str, booking_id: str | None, kind: str, role: str, message: Message
    ) -> ReminderOutcome:
        """Send one message about a booking and record the attempt. Never raises.

        Args:
            business_id: The business.
            booking_id: The booking, or ``None`` for an email that concerns no booking.
            kind: The email's kind, a value of ``email_log.kind``.
            role: ``customer`` or ``owner``.
            message: The email.

        Returns:
            ``sent``, ``skipped`` when email is not configured, or ``failed``.
        """
        if self._mailer is None:
            self._record(business_id, booking_id, kind, role, "skipped", "", "email not configured")
            return "skipped"
        try:
            provider_id = self._mailer.send(message)
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("%s email to %s failed (%s)", kind, role, type(exc).__name__)
            reason = str(exc) if isinstance(exc, MailError) else type(exc).__name__
            self._record(business_id, booking_id, kind, role, "failed", "", reason)
            return "failed"
        self._record(business_id, booking_id, kind, role, "sent", provider_id, "")
        return "sent"

    def payment_link(self, booking_id: str, checkout_url: str) -> None:
        """Email the customer the link to pay for a booking the business added, and record the attempt. Never raises.

        Args:
            booking_id: The booking.
            checkout_url: The checkout link. It is not stored, so it can only be sent now.
        """
        try:
            loaded = self._context("confirmed", booking_id, None)
            if loaded is None:
                return
            business_id, context = loaded
            message = payment_link_message(context, checkout_url)
        except Exception as exc:  # noqa: BLE001 (a failed email must never undo the booking)
            LOGGER.warning("payment link email not built (%s)", type(exc).__name__)
            return
        self._deliver(business_id, booking_id, "payment_link", "customer", message)

    def hold_released(self, booking_id: str) -> ReminderOutcome:
        """Tell the customer and the business that an unpaid payment link's hold was released. Never raises.

        Args:
            booking_id: The booking.

        Returns:
            The customer email's outcome: ``sent``, ``skipped`` or ``failed``; or ``dropped`` when the booking is gone.
        """
        try:
            loaded = self._context("cancelled", booking_id, None)
            if loaded is None:
                return "dropped"
            business_id, context = loaded
            messages = released_messages(context)
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("hold released email not built (%s)", type(exc).__name__)
            return "failed"
        outcome: ReminderOutcome = "failed"
        for role, message in messages:
            result = self._deliver(business_id, booking_id, "hold_released", role, message)
            if role == "customer":
                outcome = result
        return outcome

    def late_payment(self, booking_id: str, refunded: bool) -> None:
        """Tell both sides about a payment that arrived after its time was taken, and record the attempts. Never raises.

        Args:
            booking_id: The booking.
            refunded: Whether the payment was refunded automatically. When it was not, only the business is told.
        """
        try:
            loaded = self._context("cancelled", booking_id, None)
            if loaded is None:
                return
            business_id, context = loaded
            messages = late_payment_messages(context, refunded)
        except Exception as exc:  # noqa: BLE001 (a failed email must never undo the payment)
            LOGGER.warning("late payment email not built (%s)", type(exc).__name__)
            return
        for role, message in messages:
            self._deliver(business_id, booking_id, "late_payment", role, message)

    def reminder(self, booking_id: str, kind: ReminderKind = "reminder") -> ReminderOutcome:
        """Send one booking's reminder to its customer and record the attempt. Never raises.

        Args:
            booking_id: The booking.
            kind: Which reminder this is, for the email log.

        Returns:
            ``sent``; ``skipped`` when email is not configured; ``failed`` when the booking could not be read, its
            message could not be built from what is stored, or the provider refused the email, so a later run may
            try again (the stored details may be corrected meanwhile); or ``dropped`` when the booking is gone.
        """
        try:
            loaded = self._context("confirmed", booking_id, None)
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("reminder context unavailable (%s)", type(exc).__name__)
            return "failed"
        if loaded is None:
            return "dropped"
        business_id, context = loaded
        try:
            message = reminder_message(context)
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("reminder message refused (%s)", type(exc).__name__)
            self._record(business_id, booking_id, kind, "customer", "failed", "", "message refused")
            return "failed"
        if self._mailer is None:
            self._record(business_id, booking_id, kind, "customer", "skipped", "", "email not configured")
            return "skipped"
        try:
            provider_id = self._mailer.send(message)
        except MailError as exc:
            LOGGER.warning("reminder email failed: %s", exc)
            self._record(business_id, booking_id, kind, "customer", "failed", "", str(exc))
            return "failed"
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("reminder email failed (%s)", type(exc).__name__)
            self._record(business_id, booking_id, kind, "customer", "failed", "", type(exc).__name__)
            return "failed"
        self._record(business_id, booking_id, kind, "customer", "sent", provider_id, "")
        return "sent"

    def sample_reminder(
        self, business_id: str, to: str, note: str | None, heading: str | None = None, intro: str | None = None
    ) -> Message | None:
        """Build the reminder a customer would get, for a made-up booking, using the given wording.

        The booking is invented (a sample customer, the business's first active service, tomorrow at this time) and
        is never stored. Everything else is read from the business as it is now.

        Args:
            business_id: The business.
            to: Where the message is addressed.
            note: The note to show, typed but not necessarily saved, or ``None`` for no note.
            heading: The heading to show, or ``None`` for the standard one.
            intro: The opening message to show, or ``None`` for the standard one.

        Returns:
            The message, or ``None`` when the business is gone.
        """
        with self._database.connection() as connection:
            row: Any = connection.execute(
                "SELECT z.name, z.slug, z.time_zone, z.contact_email, z.meeting_link, z.currency, "
                "(SELECT s.name FROM services s WHERE s.business_id = z.id AND s.active ORDER BY s.sort_order, s.name LIMIT 1) "
                "FROM businesses z WHERE z.id = %s",
                (business_id,),
            ).fetchone()
        if row is None:
            return None
        start = datetime.now(UTC).replace(minute=0, second=0, microsecond=0) + timedelta(days=1)
        context = Context(
            kind="confirmed",
            business_name=row[0],
            business_slug=row[1],
            time_zone=row[2],
            contact_email=row[3],
            meeting_link=row[4],
            reference="SAMPLE0000",
            service_name=row[6] or SAMPLE_SERVICE_NAME,
            starts_at=start,
            ends_at=start + timedelta(hours=1),
            customer_name=SAMPLE_CUSTOMER_NAME,
            customer_email=to,
            customer_phone=None,
            customer_note=None,
            cancelled_by=None,
            sequence=0,
            manage_url=None,
            currency=str(row[5]).strip(),
            reminder_note=note or None,
            reminder_heading=heading or None,
            reminder_intro=intro or None,
        )
        return reminder_message(context)

    def send_reminder_test(
        self, business_id: str, to: str, note: str | None, heading: str | None = None, intro: str | None = None
    ) -> ReminderOutcome:
        """Send the sample reminder to one address and record it. Never raises.

        Args:
            business_id: The business.
            to: The owner's own sign-in address; the caller decides it, never the request body.
            note: The note to show, or ``None``.
            heading: The heading to show, or ``None`` for the standard one.
            intro: The opening message to show, or ``None`` for the standard one.

        Returns:
            ``sent``, ``skipped`` when email is not configured, ``failed``, or ``dropped`` when the business is
            gone or the message could not be built.
        """
        try:
            message = self.sample_reminder(business_id, to, note, heading, intro)
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("test reminder not built (%s)", type(exc).__name__)
            return "dropped"
        if message is None:
            return "dropped"
        return self._deliver(business_id, None, REMINDER_TEST_KIND, "owner", message)

    def payments_changed(self, business_id: str, ready: bool, payments_page: str) -> None:
        """Tell the owner that the business's card payments stopped or started. Never raises.

        The email goes to the owner's sign-in address, or to the business's contact email when none was recorded.
        With neither, nothing is sent.

        Args:
            business_id: The business.
            ready: ``True`` when card payments started, ``False`` when they stopped.
            payments_page: The owner's Payments page, for the button.
        """
        kind = "payments_started" if ready else "payments_stopped"
        try:
            with self._database.connection() as connection:
                row: Any = connection.execute(
                    "SELECT name, COALESCE(account_email, contact_email), pay_online, pay_at_venue "
                    "FROM businesses WHERE id = %s",
                    (business_id,),
                ).fetchone()
            if row is None or not row[1]:
                return
            message = payments_change_message(
                PaymentsChangeContext(
                    ready=ready,
                    business_name=row[0],
                    recipient=row[1],
                    pay_online=row[2],
                    pay_at_venue=row[3],
                    payments_page=payments_page,
                )
            )
        except Exception as exc:  # noqa: BLE001 (the readiness change stands; only the email is lost)
            LOGGER.warning("%s email could not be built (%s)", kind, type(exc).__name__)
            return
        self.owner_notice(business_id, kind, message)

    def owner_notice(self, business_id: str, kind: str, message: Message, role: str = "owner") -> ReminderOutcome:
        """Send an email that concerns no booking, and record the attempt. Never raises.

        Args:
            business_id: The business.
            kind: The email's kind, a value of ``email_log.kind``.
            message: The email.
            role: Who it goes to, a value of ``email_log.recipient_role``: ``owner``, or ``staff`` for someone
                being invited.

        Returns:
            ``sent``; ``skipped`` when email is not configured; or ``failed`` when the provider refused it.
        """
        if self._mailer is None:
            self._record(business_id, None, kind, role, "skipped", "", "email not configured")
            return "skipped"
        try:
            provider_id = self._mailer.send(message)
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("%s email failed (%s)", role, type(exc).__name__)
            reason = str(exc) if isinstance(exc, MailError) else type(exc).__name__
            self._record(business_id, None, kind, role, "failed", "", reason)
            return "failed"
        self._record(business_id, None, kind, role, "sent", provider_id, "")
        return "sent"
