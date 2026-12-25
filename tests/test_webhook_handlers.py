"""Tests for what a verified Stripe notification gets when the service that must process it is missing, and for the
start-up check that prevents the configuration which caused it. No network and no database server: notifications are
synthetic and signed here.

What these tests establish: the API does not start with the Stripe settings and no usable site URL, and still starts
with payments switched off; a verified booking payment, subscription or account notification with no service to
process it answers 503, so Stripe sends it again, and leaves one error line that carries nothing from the
notification; a processed notification and a repeat that changes nothing both answer 202; a wrong signature is
refused before any service is looked for; and a temporary failure answers 503. They do not establish what the
services do with a notification: that is covered by the database tests of each service, and by
``test_webhook_handlers_postgres.py`` for a booking payment.
"""

import logging
from typing import Any

import pytest
from fastapi.testclient import TestClient
from helpers import ORIGIN, TRUSTED_HOST, FakeDatabase
from test_billing_api import FakeBilling
from test_payments_api import FakePayments
from test_stripe import ACCOUNT, PAID_SESSION, SECRET, account_event, event, sign
from test_stripe_billing import BILLING_SECRET, BUSINESS, SUBSCRIBED, platform_event

from api.main import ApiConfigError, create_api
from booking.notify import NotifyConfigError
from booking.payments import PaymentService
from main import create_app
from payments.base import PaymentEvent, ProviderNotSettledError, ProviderUnavailableError
from payments.stripe import StripeConfigError
from postgres import DatabaseUnavailableError

BASE = {"APP_ENV": "test", "ALLOWED_HOSTS": TRUSTED_HOST, "CORS_ALLOWED_ORIGINS": ORIGIN}
SITE = {"PUBLIC_SITE_URL": "https://book.example.com"}
KEY = "sk_test_placeholder"
STRIPE = {"STRIPE_SECRET_KEY": KEY, "STRIPE_WEBHOOK_SECRET": SECRET}
BILLING = {"STRIPE_BILLING_WEBHOOK_SECRET": BILLING_SECRET}
ROUTE = "/payments/stripe/webhook"

BOOKING_NOTICE = (event("checkout.session.completed", PAID_SESSION), SECRET, "BookingPaymentEvent")
SUBSCRIPTION_NOTICE = (
    platform_event("checkout.session.completed", SUBSCRIBED),
    BILLING_SECRET,
    "SubscriptionEvent",
)
ACCOUNT_NOTICE = (account_event(), SECRET, "AccountEvent")
NOTICES = [
    pytest.param(*BOOKING_NOTICE, id="booking-payment"),
    pytest.param(*SUBSCRIPTION_NOTICE, id="subscription"),
    pytest.param(*ACCOUNT_NOTICE, id="account"),
]


class RepeatPayments(FakePayments):
    """A payment service that has already applied the notification, so it changes nothing."""

    def record(self, event: PaymentEvent) -> bool:
        """Record the call and report that nothing changed.

        Args:
            event: The verified event.

        Returns:
            ``False``.
        """
        super().record(event)
        return False

    def refresh_account(self, event: PaymentEvent) -> bool:
        """Record the call and report that nothing changed.

        Args:
            event: The verified event.

        Returns:
            ``False``.
        """
        super().refresh_account(event)
        return False


class RepeatBilling(FakeBilling):
    """A billing service that has already applied the notification, so it changes nothing."""

    def record(self, event: PaymentEvent) -> bool:
        """Record the call and report that nothing changed.

        Args:
            event: The verified event.

        Returns:
            ``False``.
        """
        super().record(event)
        return False


def client(payments: FakePayments | None = None, billing: FakeBilling | None = None) -> TestClient:
    """Build the full application with complete Stripe settings and no real database.

    Args:
        payments: The payment service, or ``None`` for none.
        billing: The billing service, or ``None`` for none.

    Returns:
        A client that reports server errors as responses.
    """
    environ = {**BASE, **SITE, **STRIPE, **BILLING}
    api = create_api(environ, database=FakeDatabase(), payments=payments, billing=billing)
    return TestClient(create_app(environ, api=api), raise_server_exceptions=False)


@pytest.mark.parametrize("site", [{}, {"PUBLIC_SITE_URL": ""}, {"PUBLIC_SITE_URL": "   "}])
@pytest.mark.parametrize("billing", [{}, BILLING])
def test_stripe_settings_without_the_site_url_stop_the_api_from_starting(
    site: dict[str, str], billing: dict[str, str]
) -> None:
    """An absent or blank site URL is refused, with or without plan billing, and no secret is in the message."""
    with pytest.raises(ApiConfigError, match="PUBLIC_SITE_URL") as refused:
        create_api({**BASE, **STRIPE, **billing, **site}, database=FakeDatabase())
    assert not any(secret in str(refused.value) for secret in (KEY, SECRET, BILLING_SECRET))


def test_stripe_settings_with_an_unusable_site_url_stop_the_api_from_starting() -> None:
    """A site URL that is set but malformed is refused too, not treated as present."""
    with pytest.raises(NotifyConfigError):
        create_api({**BASE, **STRIPE, "PUBLIC_SITE_URL": "http://book.example.com"}, database=FakeDatabase())


def test_half_of_the_stripe_settings_still_stop_the_api_from_starting() -> None:
    """The existing check on incomplete Stripe settings is unchanged by the site URL check."""
    with pytest.raises(StripeConfigError):
        create_api({**BASE, "STRIPE_SECRET_KEY": KEY}, database=FakeDatabase())


@pytest.mark.parametrize("settings", [{}, SITE, {"STRIPE_SECRET_KEY": "", "STRIPE_WEBHOOK_SECRET": " "}])
def test_the_api_still_starts_with_payments_switched_off(settings: dict[str, str]) -> None:
    """With no Stripe settings the site URL is not required, and the Stripe route does not exist."""
    environ = {**BASE, **settings}
    api = TestClient(create_app(environ, api=create_api(environ, database=FakeDatabase())))
    body, secret, _ = BOOKING_NOTICE
    assert api.get("/health").status_code == 200
    assert api.post(ROUTE, content=body, headers=sign(body, secret)).status_code == 404


def test_the_api_still_starts_with_card_payments_and_no_plan_billing() -> None:
    """The plan billing secret stays optional: booking payments are processed without it."""
    environ = {**BASE, **SITE, **STRIPE}
    payments = FakePayments()
    api = TestClient(create_app(environ, api=create_api(environ, database=FakeDatabase(), payments=payments)))
    body, secret, _ = BOOKING_NOTICE
    assert api.post(ROUTE, content=body, headers=sign(body, secret)).status_code == 202
    assert [name for name, _ in payments.calls] == ["record"]


@pytest.mark.parametrize(("body", "secret", "kind"), NOTICES)
def test_a_verified_notification_with_no_handler_is_retried_not_accepted(
    body: bytes, secret: str, kind: str, caplog: pytest.LogCaptureFixture
) -> None:
    """The answer is 503 with a fixed message; one error names the kind, and nothing from the notification is logged."""
    headers = sign(body, secret)
    with caplog.at_level(logging.DEBUG):
        response = client().post(ROUTE, content=body, headers=headers)
    assert (response.status_code, response.json()) == (503, {"detail": "Try again later."})
    errors = [record.getMessage() for record in caplog.records if record.levelno >= logging.ERROR]
    assert errors == [f"payment notification has no handler provider=stripe kind={kind} live=False"]
    assert "payment notification accepted" not in caplog.text
    contents = (
        ACCOUNT,
        BUSINESS,
        "evt_",
        "cs_test",
        "pi_test",
        "sub_test",
        "cus_test",
        str(PAID_SESSION["client_reference_id"]),
    )
    credentials = (KEY, SECRET, BILLING_SECRET, headers["stripe-signature"])
    assert [value for value in (*contents, *credentials) if value in caplog.text] == []


@pytest.mark.parametrize(
    ("notice", "payments", "billing"),
    [
        pytest.param(SUBSCRIPTION_NOTICE, FakePayments(), None, id="subscription-without-billing"),
        pytest.param(BOOKING_NOTICE, None, FakeBilling(), id="booking-payment-without-payments"),
        pytest.param(ACCOUNT_NOTICE, None, FakeBilling(), id="account-without-payments"),
    ],
)
def test_the_other_service_does_not_stand_in_for_the_missing_one(
    notice: tuple[bytes, str, str], payments: FakePayments | None, billing: FakeBilling | None
) -> None:
    """Each kind needs its own service: having only the other one still answers 503 and does not call it."""
    body, secret, _ = notice
    assert client(payments, billing).post(ROUTE, content=body, headers=sign(body, secret)).status_code == 503
    present: Any = payments or billing
    assert present.calls == []


@pytest.mark.parametrize(("body", "secret", "kind"), NOTICES)
def test_a_processed_notification_is_accepted(body: bytes, secret: str, kind: str) -> None:
    """With its service present, each kind reaches that service once and answers 202 with ``recorded`` true."""
    payments, billing = FakePayments(), FakeBilling()
    response = client(payments, billing).post(ROUTE, content=body, headers=sign(body, secret))
    assert (response.status_code, response.json()["recorded"]) == (202, True)
    assert [type(args[0]).__name__ for _, args in payments.calls + billing.calls] == [kind]


@pytest.mark.parametrize(("body", "secret", "kind"), NOTICES)
def test_a_repeat_that_changes_nothing_is_accepted_not_retried(
    body: bytes, secret: str, kind: str, caplog: pytest.LogCaptureFixture
) -> None:
    """``recorded`` false from a service that is present is an answer, not a failure: 202, and no error is logged."""
    payments, billing = RepeatPayments(), RepeatBilling()
    api = client(payments, billing)
    with caplog.at_level(logging.INFO):
        answers = [api.post(ROUTE, content=body, headers=sign(body, secret)) for _ in range(2)]
    assert [(answer.status_code, answer.json()["recorded"]) for answer in answers] == [(202, False)] * 2
    assert [type(args[0]).__name__ for _, args in payments.calls + billing.calls] == [kind] * 2
    assert [record for record in caplog.records if record.levelno >= logging.ERROR] == []


def test_a_notification_that_needs_no_action_is_accepted_without_a_handler() -> None:
    """A verified notification that asks for nothing needs no service, so it is not retried."""
    body = event("checkout.session.completed", {**PAID_SESSION, "payment_status": "unpaid"})
    response = client().post(ROUTE, content=body, headers=sign(body))
    assert (response.status_code, response.json()["recorded"]) == (202, False)


@pytest.mark.parametrize("handlers", [True, False])
@pytest.mark.parametrize(("body", "secret", "kind"), NOTICES)
def test_a_wrong_signature_is_refused_whether_or_not_a_handler_exists(
    body: bytes, secret: str, kind: str, handlers: bool
) -> None:
    """An unverified notification is a 400, never a retry, and reaches no service."""
    payments, billing = (FakePayments(), FakeBilling()) if handlers else (None, None)
    response = client(payments, billing).post(ROUTE, content=body, headers=sign(body, "whsec_other"))
    assert response.status_code == 400
    if payments is not None and billing is not None:
        assert payments.calls + billing.calls == []


@pytest.mark.parametrize(
    "failure",
    [
        DatabaseUnavailableError("down"),
        ProviderUnavailableError("down"),
        ProviderNotSettledError("not yet"),
    ],
)
@pytest.mark.parametrize(("body", "secret", "kind"), NOTICES)
def test_a_temporary_failure_in_the_handler_is_retried(body: bytes, secret: str, kind: str, failure: Exception) -> None:
    """A database or provider failure while processing answers 503, for every kind."""
    api = client(FakePayments(failure), FakeBilling(failure))
    assert api.post(ROUTE, content=body, headers=sign(body, secret)).status_code == 503


def test_without_a_database_the_real_wiring_retries_every_kind() -> None:
    """With complete Stripe settings and no ``DATABASE_URL`` nothing can be processed, so every kind answers 503."""
    environ = {**BASE, **SITE, **STRIPE, **BILLING}
    api = TestClient(create_app(environ, api=create_api(environ)))
    for body, secret, _ in (BOOKING_NOTICE, SUBSCRIPTION_NOTICE, ACCOUNT_NOTICE):
        assert api.post(ROUTE, content=body, headers=sign(body, secret)).status_code == 503


def test_with_a_database_the_real_wiring_has_a_handler_for_every_kind(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Complete settings build both services, so no kind is left without one. The services' own work is replaced."""
    seen: list[str] = []

    def note(_: object, event: PaymentEvent) -> bool:
        """Note the kind of notification a service was given.

        Args:
            _: The service.
            event: The verified event.

        Returns:
            ``True``.
        """
        seen.append(type(event).__name__)
        return True

    monkeypatch.setattr(PaymentService, "record", note)
    monkeypatch.setattr(PaymentService, "refresh_account", note)
    monkeypatch.setattr("booking.billing.BillingService.record", note)
    unused = "postgresql://nobody:unused@127.0.0.1:1/none?sslmode=require"
    environ = {**BASE, **SITE, **STRIPE, **BILLING, "DATABASE_URL": unused}
    api = TestClient(create_app(environ, api=create_api(environ)))
    for body, secret, _ in (BOOKING_NOTICE, SUBSCRIPTION_NOTICE, ACCOUNT_NOTICE):
        assert api.post(ROUTE, content=body, headers=sign(body, secret)).status_code == 202
    assert seen == ["BookingPaymentEvent", "SubscriptionEvent", "AccountEvent"]
    assert "no handler" not in caplog.text
