"""Tests for a booking payment notification through the webhook route, against a real PostgreSQL database.

Skipped unless ``BOOKING_TEST_DATABASE_URL`` is set. The tests connect as the database owner and share one transaction
with the payment service, so nothing is committed and everything is rolled back afterwards. Notifications are
synthetic and signed here; Stripe is never called.

What these tests establish: a verified payment notification with no service to process it answers 503 and changes
nothing in the database, and the same notification sent again once the service is there confirms the booking; a
repeat after that answers 202 and changes nothing; and when the database cannot be reached the answer is 503. They do
not establish that Stripe sends a notification again, or for how long, and they do not run under the API's own login.
"""

import os
from typing import cast

import pytest
from fastapi.testclient import TestClient
from helpers import ORIGIN, TRUSTED_HOST, FakeDatabase
from test_app_api_role_postgres import owner_connection  # noqa: F401
from test_manage_postgres import URL_ENV
from test_payment_conflict_postgres import Setup, setup  # noqa: F401
from test_payment_events_postgres import events, stored  # noqa: F401
from test_stripe import SECRET, event, sign

from api.main import create_api
from booking.payments import PaymentService
from main import create_app
from payments.base import AccountPayments
from postgres import Database, DatabaseSettings

pytestmark = pytest.mark.skipif(not os.environ.get(URL_ENV), reason=f"{URL_ENV} is not set")

SITE = "https://book.example.com"
WAITING = ("pending_payment", "awaiting", None)
CONFIRMED = ("confirmed", "paid", "pi_route_1")


def post(body: bytes, payments: PaymentService | None) -> tuple[int, bool | None]:
    """Send a signed notification to the full application.

    Args:
        body: The notification.
        payments: The payment service, or ``None`` for none.

    Returns:
        The status code, and ``recorded`` when the notification was accepted.
    """
    environ = {
        "APP_ENV": "test",
        "ALLOWED_HOSTS": TRUSTED_HOST,
        "CORS_ALLOWED_ORIGINS": ORIGIN,
        "PUBLIC_SITE_URL": SITE,
        "STRIPE_SECRET_KEY": "sk_test_placeholder",
        "STRIPE_WEBHOOK_SECRET": SECRET,
    }
    api = create_api(environ, database=FakeDatabase(), payments=payments)
    client = TestClient(create_app(environ, api=api), raise_server_exceptions=False)
    response = client.post("/payments/stripe/webhook", content=body, headers=sign(body))
    return response.status_code, response.json().get("recorded")


def paid_notice(setup: Setup) -> bytes:  # noqa: F811
    """Build the notification that the waiting booking was paid.

    Args:
        setup: The setup holding the waiting booking.

    Returns:
        The body. Its event identifier is ``evt_test_1``.
    """
    session = {
        "id": f"cs_test_{setup.waiting}",
        "client_reference_id": setup.waiting,
        "payment_status": "paid",
        "amount_total": 2500,
        "currency": "gbp",
        "payment_intent": "pi_route_1",
    }
    return event("checkout.session.completed", session, account=setup.account)


def test_a_payment_refused_for_want_of_a_handler_is_applied_when_it_is_sent_again(events: Setup) -> None:  # noqa: F811
    """503 leaves the booking and the event record untouched; the same notification later confirms it, once."""
    body = paid_notice(events)
    assert post(body, None) == (503, None)
    assert events.state() == WAITING
    assert stored(events, "evt_test_1") == 0
    assert post(body, events.service) == (202, True)
    assert events.state() == CONFIRMED
    assert stored(events, "evt_test_1") == 1
    assert post(body, events.service) == (202, False)
    assert events.state() == CONFIRMED
    assert stored(events, "evt_test_1") == 1


def test_a_payment_is_retried_when_the_database_cannot_be_reached_then_applied(events: Setup) -> None:  # noqa: F811
    """A real failed connection answers 503; the same notification is applied once the database answers."""
    body = paid_notice(events)
    settings = DatabaseSettings.from_env(
        {"DATABASE_URL": "postgresql://nobody:unused@127.0.0.1:1/none?sslmode=require"}
    )
    database = Database(settings)
    try:
        unreachable = PaymentService(database, cast(AccountPayments, None), SITE)
        assert post(body, unreachable) == (503, None)
    finally:
        database.close()
    assert events.state() == WAITING
    assert stored(events, "evt_test_1") == 0
    assert post(body, events.service) == (202, True)
    assert events.state() == CONFIRMED
