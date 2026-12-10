"""A booking's own meeting link, against a real database."""

import os

import psycopg
import pytest
from test_manage_postgres import URL_ENV, World, book, world  # noqa: F401

pytestmark = pytest.mark.skipif(not os.environ.get(URL_ENV), reason=f"{URL_ENV} is not set")


@pytest.mark.parametrize("link", ["http://meet.example.com/x", "https://meet.example.com/" + "a" * 500])
def test_the_database_refuses_an_unsafe_booking_link(world: World, link: str) -> None:  # noqa: F811
    """Only an https link of at most 500 characters is stored."""
    reference, _ = book(world)
    with pytest.raises(psycopg.errors.CheckViolation):
        with world.database.connection() as connection:
            connection.execute("UPDATE bookings SET meeting_url = %s WHERE reference = %s", (link, reference))
