"""A booking's own meeting link, against a real database."""

import os

import psycopg
import pytest
from test_manage_postgres import URL_ENV, World, book, world  # noqa: F401

from booking.notify import Notifier
from mail import Message

pytestmark = pytest.mark.skipif(not os.environ.get(URL_ENV), reason=f"{URL_ENV} is not set")

BUSINESS_LINK = "https://meet.example.com/room"
OWN_LINK = "https://meet.example.com/own-booking"


def booked_with_links(world: World, own: str | None) -> tuple[str, str]:  # noqa: F811
    """Give the business a link, book the hour service and optionally give the booking its own link.

    Args:
        world: The test business.
        own: The booking's own link, or ``None``.

    Returns:
        ``(booking_id, manage_token)``.
    """
    with world.database.connection() as connection:
        connection.execute("UPDATE businesses SET meeting_link = %s WHERE slug = %s", (BUSINESS_LINK, world.slug))
    reference, token = book(world)
    with world.database.connection() as connection:
        row = connection.execute(
            "UPDATE bookings b SET meeting_url = %s FROM businesses z WHERE z.id = b.business_id AND z.slug = %s "
            "AND b.reference = %s RETURNING b.id",
            (own, world.slug, reference),
        ).fetchone()
    assert row is not None
    world.mailer.sent.clear()
    return str(row[0]), token


def customer_email(world: World) -> Message:  # noqa: F811
    """Return the one email sent to the customer.

    Args:
        world: The test business.

    Returns:
        The message.
    """
    return next(message for message in world.mailer.sent if message.to == "pat@example.com")


def calendar_text(message: Message) -> str:
    """Return the attached calendar file with its folded lines joined.

    Args:
        message: The email.

    Returns:
        The calendar text.
    """
    return message.attachments[0].content.decode("utf-8").replace("\r\n ", "")


def test_a_booking_without_its_own_link_uses_the_business_link(world: World) -> None:  # noqa: F811
    """Existing behaviour is unchanged."""
    booking, token = booked_with_links(world, None)
    Notifier(world.database, world.mailer, "https://book.example.com").booking_event("confirmed", booking, token)
    message = customer_email(world)
    assert BUSINESS_LINK in message.text
    assert f"Join: {BUSINESS_LINK}" in calendar_text(message)


def test_a_booking_with_its_own_link_never_shows_the_business_link(world: World) -> None:  # noqa: F811
    """The booking's own link goes in the confirmation, the calendar file and the reminder."""
    booking, token = booked_with_links(world, OWN_LINK)
    notifier = Notifier(world.database, world.mailer, "https://book.example.com")
    notifier.booking_event("confirmed", booking, token)
    message = customer_email(world)
    assert OWN_LINK in message.text and OWN_LINK in message.html
    assert f"Join: {OWN_LINK}" in calendar_text(message)
    assert BUSINESS_LINK not in message.text + message.html + calendar_text(message)

    world.mailer.sent.clear()
    notifier.reminder(booking)
    reminder = customer_email(world)
    assert OWN_LINK in reminder.text
    assert BUSINESS_LINK not in reminder.text + reminder.html


@pytest.mark.parametrize("link", ["http://meet.example.com/x", "https://meet.example.com/" + "a" * 500])
def test_the_database_refuses_an_unsafe_booking_link(world: World, link: str) -> None:  # noqa: F811
    """Only an https link of at most 500 characters is stored."""
    reference, _ = book(world)
    with pytest.raises(psycopg.errors.CheckViolation):
        with world.database.connection() as connection:
            connection.execute("UPDATE bookings SET meeting_url = %s WHERE reference = %s", (link, reference))
