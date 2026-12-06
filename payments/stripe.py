"""Stripe adapter: each business takes card payments into its own Stripe account.

The business is the seller. Its customers pay it directly through a Stripe-hosted checkout created on the
business's own account. Stripe charges its fees to the business and Stripe is responsible for losses on
that account. The platform holds no money and takes no fee.

Separately, the platform bills each business for its plan: a monthly subscription on the platform's own
Stripe account, started from a :class:`payments.base.SubscriptionOrder` built on the server.

What this adapter does:
    * creates a business's account and the link where the business completes its sign-up with Stripe;
    * asks Stripe whether an account can take card payments;
    * creates a hosted checkout from a :class:`payments.base.CheckoutOrder` built on the server;
    * creates a subscription checkout and a customer-portal link for a business's plan;
    * verifies the signature of every notification before reading it. Notifications from businesses'
      accounts and from the platform's own account come from two webhook destinations with two secrets; each
      secret is trusted only for its own kind of notification.

What it does not do: it stores nothing and decides nothing about bookings. ``booking.payments`` records
verified events, checks the amount, currency and account against the database and moves the booking on.

Secrets: the API key and the webhook signing secret are read from the environment, are never logged and
never leave the server. Only test-mode keys are accepted until live payments are approved.
"""

import logging
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal, cast

import stripe
from pydantic import ValidationError

from payments.base import (
    AccountEvent,
    BillingInvoice,
    BookingPaymentEvent,
    CancellationQuote,
    CheckoutOrder,
    CheckoutSession,
    HostedCheckout,
    IgnoredEvent,
    PaymentEvent,
    ProviderNotLiveError,
    ProviderUnavailableError,
    SubscriptionEvent,
    SubscriptionOrder,
    SubscriptionState,
    WebhookRejectedError,
)

LOGGER = logging.getLogger(__name__)

SECRET_KEY_ENV = "STRIPE_SECRET_KEY"
WEBHOOK_SECRET_ENV = "STRIPE_WEBHOOK_SECRET"
BILLING_WEBHOOK_SECRET_ENV = "STRIPE_BILLING_WEBHOOK_SECRET"
TEST_KEY_PREFIXES = ("sk_test_", "rk_test_")
"""Accepted API key prefixes. Live keys are refused until live payments are approved."""

COUNTRY_BY_CURRENCY = {"GBP": "gb"}
"""The country a new account is created in, by the business's currency. Others are asked during sign-up."""

_PAID_EVENTS = ("checkout.session.completed", "checkout.session.async_payment_succeeded")
_SUBSCRIPTION_STATUS: dict[str, Literal["subscription_active", "subscription_past_due", "subscription_ended"]] = {
    "active": "subscription_active",
    "past_due": "subscription_past_due",
    "unpaid": "subscription_past_due",
    "canceled": "subscription_ended",
    "incomplete_expired": "subscription_ended",
}
"""How a Stripe subscription status maps to the boundary's statuses. Others need no action."""
_INVOICE_STATUSES = ("paid", "open", "void", "uncollectible")
"""The invoice statuses shown to a business. Drafts are left out."""


class StripeConfigError(RuntimeError):
    """Raised when the Stripe settings are present but unusable. The message never contains a secret."""


def _text(value: object) -> str | None:
    """Return a value as text when it is a non-empty string.

    Args:
        value: Any value read from a Stripe object.

    Returns:
        The string, or ``None``.
    """
    return value if isinstance(value, str) and value else None


def _card_payments_claim(event: Any) -> bool | None:
    """Read what an ``account.updated`` event itself says about the account's card payments.

    The answer never sets readiness. It only tells the service that Stripe's answer, asked when the event is applied,
    is expected to agree.

    Args:
        event: The verified ``account.updated`` event.

    Returns:
        ``True`` when the event reports the card payments capability active, ``False`` when it reports any other
        state, ``None`` when the event does not carry the capability.
    """
    data: Any = getattr(getattr(event, "data", None), "object", None)
    account: dict[str, Any] = data.to_dict() if hasattr(data, "to_dict") else {}
    capabilities = account.get("capabilities")
    state = capabilities.get("card_payments") if isinstance(capabilities, dict) else None
    return None if not isinstance(state, str) else state == "active"


@dataclass(frozen=True)
class _LastPayment:
    """What a business last paid for its plan, as read from Stripe for one cancellation.

    Attributes:
        ended: Whether Stripe has already ended the subscription.
        quote: The refund for the unused share of the paid period.
        target: The payment the refund is made against, or ``None`` when nothing is to be refunded.
    """

    ended: bool
    quote: CancellationQuote
    target: dict[str, str] | None


class StripeProvider:
    """The Stripe implementation of :class:`payments.base.PaymentProvider`, :class:`payments.base.AccountPayments`
    and :class:`payments.base.SubscriptionBilling`.

    Attributes:
        name: ``"stripe"``, used in API paths.
        live: ``False``: only test-mode keys are accepted.
    """

    name: str = "stripe"
    live: bool = False

    def __init__(
        self, client: stripe.StripeClient, webhook_secret: str, billing_webhook_secret: str | None = None
    ) -> None:
        """Create the adapter. Performs no I/O.

        Args:
            client: The Stripe client, holding the API key.
            webhook_secret: The signing secret of the destination for events from businesses' accounts.
            billing_webhook_secret: The signing secret of the destination for events from the platform's own
                account, which carries plan subscriptions. ``None`` means plans cannot be billed.
        """
        self._client = client
        self._webhook_secret = webhook_secret
        self._billing_webhook_secret = billing_webhook_secret
        self._prices: dict[str, str] = {}

    @property
    def bills_plans(self) -> bool:
        """Whether plan subscriptions can be billed: their notifications can be verified.

        Returns:
            ``True`` when the billing webhook secret is configured.
        """
        return self._billing_webhook_secret is not None

    def _plan_price(self, order: SubscriptionOrder) -> str:
        """Find, or create once, the monthly Stripe price for a plan at its current amount.

        The lookup key includes the amount and currency, so a changed price in code gets a new Stripe price.

        Args:
            order: The subscription order.

        Returns:
            The price identifier.

        Raises:
            stripe.StripeError: If Stripe refused or could not be reached.
        """
        key = f"gn_plan_{order.plan}_monthly_{order.currency.lower()}_{order.amount_minor}"
        if key in self._prices:
            return self._prices[key]
        found = self._client.v1.prices.list({"lookup_keys": [key], "active": True, "limit": 1})
        if found.data:
            price_id = str(found.data[0].id)
        else:
            created = self._client.v1.prices.create(
                {
                    "currency": order.currency.lower(),
                    "unit_amount": order.amount_minor,
                    "recurring": {"interval": "month"},
                    "lookup_key": key,
                    "product_data": {"name": f"{order.plan_name} plan"},
                    "metadata": {"plan": order.plan},
                }
            )
            price_id = str(created.id)
        self._prices[key] = price_id
        return price_id

    def start_subscription(self, order: SubscriptionOrder) -> HostedCheckout:
        """Create a Stripe-hosted checkout that starts the business's monthly plan subscription.

        Args:
            order: The order, built on the server.

        Returns:
            The checkout.

        Raises:
            ProviderUnavailableError: If Stripe refused, could not be reached or returned no URL.
        """
        marks = {"business_id": order.business_id, "plan": order.plan}
        try:
            params: dict[str, Any] = {
                "mode": "subscription",
                "line_items": [{"price": self._plan_price(order), "quantity": 1}],
                "client_reference_id": order.business_id,
                "metadata": marks,
                "subscription_data": {"metadata": marks},
                "success_url": order.success_url,
                "cancel_url": order.cancel_url,
            }
            if order.customer_id:
                params["customer"] = order.customer_id
            elif order.customer_email:
                params["customer_email"] = order.customer_email
            session = self._client.v1.checkout.sessions.create(params)  # type: ignore[arg-type]
        except stripe.StripeError as exc:
            raise self._unavailable("start subscription", exc) from None
        if not session.url:
            raise ProviderUnavailableError("Stripe returned a checkout without a URL.")
        return HostedCheckout(checkout_id=str(session.id), checkout_url=str(session.url))

    def billing_portal_url(self, customer_id: str, return_url: str) -> str:
        """Get a single-use link to Stripe's customer portal for the business's plan.

        Args:
            customer_id: The business's Stripe customer.
            return_url: Where Stripe sends the owner afterwards.

        Returns:
            The link.

        Raises:
            ProviderUnavailableError: If Stripe refused or could not be reached.
        """
        try:
            portal = self._client.v1.billing_portal.sessions.create({"customer": customer_id, "return_url": return_url})
        except stripe.StripeError as exc:
            raise self._unavailable("open billing portal", exc) from None
        return str(portal.url)

    def list_invoices(self, customer_id: str, limit: int) -> list[BillingInvoice]:
        """Read the business's plan invoices from Stripe, newest first, leaving out drafts.

        An invoice in an unexpected shape is left out and logged without its contents.

        Args:
            customer_id: The business's Stripe customer.
            limit: The most invoices to read.

        Returns:
            The invoices.

        Raises:
            ProviderUnavailableError: If Stripe refused or could not be reached.
        """
        try:
            page: Any = self._client.v1.invoices.list({"customer": customer_id, "limit": limit})
        except stripe.StripeError as exc:
            raise self._unavailable("list invoices", exc) from None
        invoices: list[BillingInvoice] = []
        for item in page.data:
            status = getattr(item, "status", None)
            if status not in _INVOICE_STATUSES:
                continue
            try:
                invoices.append(
                    BillingInvoice(
                        number=_text(getattr(item, "number", None)),
                        created=datetime.fromtimestamp(int(item.created), UTC),
                        amount_minor=int(item.total),
                        currency=str(item.currency).upper(),
                        status=status,
                        page_url=_text(getattr(item, "hosted_invoice_url", None)),
                        pdf_url=_text(getattr(item, "invoice_pdf", None)),
                    )
                )
            except (AttributeError, TypeError, ValueError, ValidationError):
                LOGGER.warning("stripe list invoices: skipped an invoice in an unexpected shape")
        return invoices

    @staticmethod
    def _text_id(value: object) -> str | None:
        """Read an identifier that Stripe returns either as text or as an expanded object.

        Args:
            value: The field.

        Returns:
            The identifier, or ``None``.
        """
        if isinstance(value, str) and value:
            return value
        return _text(getattr(value, "id", None))

    def _last_payment(self, subscription_id: str, now: datetime) -> _LastPayment:
        """Read what the business last paid for its plan, and how much of that period is unused.

        Args:
            subscription_id: The business's subscription.
            now: The moment of cancellation.

        Returns:
            The last payment, the share of it to refund and the payment to refund it from.

        Raises:
            ProviderUnavailableError: If Stripe refused or could not be reached.
        """
        try:
            subscription: Any = self._client.v1.subscriptions.retrieve(
                subscription_id, {"expand": ["latest_invoice.payments"]}
            )
        except stripe.StripeError as exc:
            raise self._unavailable("read the subscription", exc) from None
        invoice = getattr(subscription, "latest_invoice", None)
        currency = (_text(getattr(invoice, "currency", None)) or "gbp").upper()
        if getattr(subscription, "status", None) == "canceled":
            return _LastPayment(True, CancellationQuote(refund_minor=0, currency=currency, unused_days=0), None)
        paid = getattr(invoice, "amount_paid", 0) if getattr(invoice, "status", None) == "paid" else 0
        paid = paid if isinstance(paid, int) and paid > 0 else 0
        periods = getattr(getattr(subscription, "items", None), "data", None) or [None]
        start, end = getattr(periods[0], "current_period_start", None), getattr(periods[0], "current_period_end", None)
        if isinstance(start, int) and isinstance(end, int) and end > start:
            length = end - start
            remaining = min(max(end - int(now.timestamp()), 0), length)
            refund = paid * remaining // length
        else:
            length = remaining = refund = 0
        return _LastPayment(
            False,
            CancellationQuote(refund_minor=refund, currency=currency, unused_days=remaining // 86400),
            self._refund_target(invoice) if refund > 0 else None,
        )

    def _refund_target(self, invoice: object) -> dict[str, str] | None:
        """Find the payment on an invoice that a refund is made against.

        Args:
            invoice: The expanded latest invoice.

        Returns:
            ``{"payment_intent": id}`` or ``{"charge": id}``, or ``None`` when no paid payment is found.
        """
        for item in getattr(getattr(invoice, "payments", None), "data", None) or []:
            if getattr(item, "status", None) != "paid":
                continue
            payment = getattr(item, "payment", None)
            kind = getattr(payment, "type", None)
            intent = self._text_id(getattr(payment, "payment_intent", None))
            charge = self._text_id(getattr(payment, "charge", None))
            if kind == "payment_intent" and intent:
                return {"payment_intent": intent}
            if kind == "charge" and charge:
                return {"charge": charge}
        return None

    def quote_cancellation(self, subscription_id: str, now: datetime) -> CancellationQuote:
        """Work out what cancelling now would refund, without changing anything.

        Args:
            subscription_id: The business's subscription.
            now: The moment of cancellation.

        Returns:
            The quote.

        Raises:
            ProviderUnavailableError: If Stripe refused or could not be reached.
        """
        return self._last_payment(subscription_id, now).quote

    def cancel_with_refund(self, subscription_id: str, now: datetime) -> CancellationQuote:
        """Refund the unused part of the last paid period, once, then cancel the subscription at once.

        Args:
            subscription_id: The business's subscription.
            now: The moment of cancellation.

        Returns:
            What was refunded.

        Raises:
            ProviderUnavailableError: If the refund or the cancellation failed. A failed refund leaves the
                subscription running; a failed cancellation after a refund can be retried safely.
        """
        last = self._last_payment(subscription_id, now)
        if last.ended:
            return last.quote
        refunded = last.quote
        if last.quote.refund_minor > 0:
            if last.target is None:
                LOGGER.error("stripe cancel found no paid payment to refund subscription=%s", subscription_id)
                raise ProviderUnavailableError("Stripe could not find the payment to refund.")
            refunded = self._refund_once(subscription_id, last)
        try:
            self._client.v1.subscriptions.cancel(subscription_id, {"prorate": False, "invoice_now": False})
        except stripe.StripeError as exc:
            raise self._unavailable("cancel the subscription", exc) from None
        LOGGER.info("stripe plan cancelled subscription=%s refund=%s", subscription_id, refunded.refund_minor)
        return refunded

    def subscription_state(self, subscription_id: str) -> SubscriptionState:
        """Read the subscription's current status, business, plan and end date from Stripe.

        A notification can arrive late or out of order, so billing acts on this rather than on the
        notification itself.

        Args:
            subscription_id: The subscription a verified notification named.

        Returns:
            The state now. A subscription Stripe does not know, or one with a field that does not fit, is
            reported with no status, so nothing changes.

        Raises:
            ProviderUnavailableError: If Stripe refused for another reason or could not be reached.
        """
        try:
            subscription: Any = self._client.v1.subscriptions.retrieve(subscription_id)
        except stripe.InvalidRequestError as exc:
            if getattr(exc, "http_status", None) != 404:
                raise self._unavailable("read the subscription", exc) from None
            LOGGER.warning("stripe subscription not found provider=%s", self.name)
            return SubscriptionState(status=None)
        except stripe.StripeError as exc:
            raise self._unavailable("read the subscription", exc) from None
        item: dict[str, Any] = subscription.to_dict() if hasattr(subscription, "to_dict") else {}
        raw_marks = item.get("metadata")
        marks: dict[str, Any] = raw_marks if isinstance(raw_marks, dict) else {}
        try:
            business: uuid.UUID | None = uuid.UUID(_text(marks.get("business_id")) or "")
        except ValueError:
            business = None
        try:
            return SubscriptionState(
                status=_SUBSCRIPTION_STATUS.get(str(item.get("status"))),
                business_id=business,
                plan=_text(marks.get("plan")),
                ends_at=self._subscription_end(item),
            )
        except ValidationError as exc:
            LOGGER.warning(
                "stripe subscription field does not fit fields=%s",
                sorted({str(error["loc"][0]) for error in exc.errors() if error["loc"]}),
            )
            return SubscriptionState(status=None)

    def _refund_once(self, subscription_id: str, last: _LastPayment) -> CancellationQuote:
        """Refund the quoted amount unless this subscription's cancellation refund already exists.

        Args:
            subscription_id: The business's subscription, recorded on the refund.
            last: The last payment, with the payment to refund against.

        Returns:
            The refund, new or found.

        Raises:
            ProviderUnavailableError: If Stripe refused or could not be reached.
        """
        target = last.target or {}
        try:
            listing = self._client.v1.refunds.list(cast(Any, {**target, "limit": 20}))
            for existing in listing.data:
                if getattr(existing.metadata, "plan_cancel", None) == subscription_id:
                    return CancellationQuote(
                        refund_minor=int(existing.amount),
                        currency=last.quote.currency,
                        unused_days=last.quote.unused_days,
                    )
            refund: Any = {**target, "amount": last.quote.refund_minor, "metadata": {"plan_cancel": subscription_id}}
            self._client.v1.refunds.create(refund, {"idempotency_key": f"plan-cancel-{subscription_id}"})
        except stripe.StripeError as exc:
            raise self._unavailable("refund the plan", exc) from None
        return last.quote

    def refund_booking(self, account_id: str, payment_id: str, reference: str) -> None:
        """Refund a booking's payment in full on the business's account. A booking is never refunded twice.

        An existing refund for the booking is found first; the request is also idempotent per reference.

        Args:
            account_id: The business's payment account, where the payment was taken.
            payment_id: The payment (a Stripe PaymentIntent) to refund.
            reference: The booking reference, recorded on the refund.

        Raises:
            ProviderUnavailableError: If Stripe refused or could not be reached.
        """
        options: Any = {"stripe_account": account_id}
        try:
            listing = self._client.v1.refunds.list({"payment_intent": payment_id, "limit": 20}, options)
            for existing in listing.data:
                if getattr(existing.metadata, "booking_reference", None) == reference:
                    return
            self._client.v1.refunds.create(
                {"payment_intent": payment_id, "metadata": {"booking_reference": reference}},
                {"stripe_account": account_id, "idempotency_key": f"booking-refund-{reference}"},
            )
        except stripe.StripeError as exc:
            raise self._unavailable("refund the booking", exc) from None
        LOGGER.info("stripe booking refunded reference=%s", reference)

    def create_checkout(self, order_reference: str) -> CheckoutSession:
        """Refuse a checkout started from a bare order reference.

        A Stripe checkout needs an amount, a currency and the business's account, which only the booking
        layer can supply. It is started through :meth:`start_checkout` when a paid booking is made.

        Args:
            order_reference: Unused.

        Returns:
            Never returns.

        Raises:
            ProviderNotLiveError: Always.
        """
        raise ProviderNotLiveError(self.name)

    def create_account(self, business_name: str, contact_email: str | None, currency: str) -> str:
        """Create a Stripe account for a business: full Stripe Dashboard, Stripe collects its fees from the
        business and is responsible for losses, card payments requested.

        Args:
            business_name: Shown to the business during sign-up with Stripe.
            contact_email: The business's contact email, if known.
            currency: The business's upper-case ISO 4217 currency.

        Returns:
            The account identifier.

        Raises:
            ProviderUnavailableError: If Stripe refused or could not be reached.
        """
        params: dict[str, Any] = {
            "display_name": business_name,
            "dashboard": "full",
            "defaults": {
                "currency": currency.lower(),
                "responsibilities": {"fees_collector": "stripe", "losses_collector": "stripe"},
            },
            "configuration": {"merchant": {"capabilities": {"card_payments": {"requested": True}}}},
        }
        if contact_email:
            params["contact_email"] = contact_email
        country = COUNTRY_BY_CURRENCY.get(currency.upper())
        if country is not None:
            params["identity"] = {"country": country}
        try:
            account = self._client.v2.core.accounts.create(params)  # type: ignore[arg-type]
        except stripe.StripeError as exc:
            raise self._unavailable("create account", exc) from None
        return str(account.id)

    def rename_account(self, account_id: str, business_name: str) -> None:
        """Set the account's display name, which Stripe's payment page shows for a direct charge.

        Only the display name changes. The statement descriptor, which has stricter rules, is left to the
        business in its Stripe Dashboard.

        Args:
            account_id: The account.
            business_name: The business's name, 1 to 120 characters, as for :meth:`create_account`.

        Raises:
            ProviderUnavailableError: If Stripe refused or could not be reached.
        """
        try:
            self._client.v2.core.accounts.update(account_id, {"display_name": business_name})
        except stripe.StripeError as exc:
            raise self._unavailable("rename account", exc) from None

    def onboarding_url(self, account_id: str, return_url: str, refresh_url: str) -> str:
        """Get a single-use Stripe sign-up link for the account.

        Args:
            account_id: The account.
            return_url: Where Stripe sends the business afterwards.
            refresh_url: Where Stripe sends the business if the link has expired.

        Returns:
            The link.

        Raises:
            ProviderUnavailableError: If Stripe refused or could not be reached.
        """
        try:
            link = self._client.v2.core.account_links.create(
                {
                    "account": account_id,
                    "use_case": {
                        "type": "account_onboarding",
                        "account_onboarding": {
                            "configurations": ["merchant"],
                            "refresh_url": refresh_url,
                            "return_url": return_url,
                        },
                    },
                }
            )
        except stripe.StripeError as exc:
            raise self._unavailable("create onboarding link", exc) from None
        return str(link.url)

    def can_take_payments(self, account_id: str) -> bool:
        """Ask Stripe whether the account's card payments capability is active.

        Args:
            account_id: The account.

        Returns:
            ``True`` when card payments are active.

        Raises:
            ProviderUnavailableError: If Stripe refused or could not be reached.
        """
        try:
            account = self._client.v2.core.accounts.retrieve(account_id, {"include": ["configuration.merchant"]})
        except stripe.StripeError as exc:
            raise self._unavailable("retrieve account", exc) from None
        merchant = getattr(account.configuration, "merchant", None) if account.configuration else None
        capabilities = getattr(merchant, "capabilities", None)
        card_payments = getattr(capabilities, "card_payments", None)
        return getattr(card_payments, "status", None) == "active"

    def start_checkout(self, order: CheckoutOrder) -> HostedCheckout:
        """Create a Stripe-hosted checkout on the business's account (a direct charge).

        The request is idempotent per booking reference, so a retry never creates a second checkout.

        Args:
            order: The order, built on the server.

        Returns:
            The checkout.

        Raises:
            ProviderUnavailableError: If Stripe refused, could not be reached or returned no URL.
        """
        try:
            session = self._client.v1.checkout.sessions.create(
                {
                    "mode": "payment",
                    "line_items": [
                        {
                            "quantity": 1,
                            "price_data": {
                                "currency": order.currency.lower(),
                                "unit_amount": order.amount_minor,
                                "product_data": {"name": order.description},
                            },
                        }
                    ],
                    "client_reference_id": order.reference,
                    "metadata": {"booking_reference": order.reference},
                    "payment_intent_data": {"metadata": {"booking_reference": order.reference}},
                    "customer_email": order.customer_email,
                    "success_url": order.success_url,
                    "cancel_url": order.cancel_url,
                    "expires_at": int(order.expires_at.timestamp()),
                },
                {"stripe_account": order.account_id, "idempotency_key": f"booking-checkout-{order.reference}"},
            )
        except stripe.StripeError as exc:
            raise self._unavailable("create checkout", exc) from None
        if not session.url:
            raise ProviderUnavailableError("Stripe returned a checkout without a URL.")
        return HostedCheckout(checkout_id=str(session.id), checkout_url=str(session.url))

    def parse_webhook(self, headers: Mapping[str, str], body: bytes) -> PaymentEvent:
        """Verify a Stripe notification's signature and read the checkout outcome, or the account change, from it.

        ``account.updated`` from a business's account is reported as :class:`payments.base.AccountEvent`, naming
        only the account; the account's state is read from Stripe when the event is applied.

        Args:
            headers: The request headers, with lowercase names. ``stripe-signature`` is required.
            body: The raw request body, exactly as received.

        Returns:
            The event. Notifications that need no action, or that lack what their outcome needs, are returned as
            :class:`payments.base.IgnoredEvent`.

        Raises:
            WebhookRejectedError: If the signature is missing, wrong or too old, or the body is malformed.
        """
        signature = headers.get("stripe-signature")
        secrets = [(self._webhook_secret, True)]
        if self._billing_webhook_secret is not None:
            secrets.append((self._billing_webhook_secret, False))
        event = None
        for secret, from_businesses in secrets:
            try:
                event = self._client.construct_event(body, signature, secret)
            except (stripe.SignatureVerificationError, ValueError):
                continue
            break
        if event is None:
            raise WebhookRejectedError("signature or body rejected")
        live = bool(event.livemode)
        account_id = _text(getattr(event, "account", None))
        if (account_id is not None) != from_businesses:
            # Each destination's secret is trusted only for its own kind of notification.
            return IgnoredEvent(provider="stripe", live=live)
        if not from_businesses:
            return self._subscription_event(event, live)
        if event.type == "charge.refunded":
            return self._refund_event(event, live, account_id)
        if event.type == "account.updated":
            return self._checked(
                AccountEvent,
                live,
                account_id=account_id,
                event_id=_text(getattr(event, "id", None)),
                card_payments_active=_card_payments_claim(event),
            )
        if event.type not in (*_PAID_EVENTS, "checkout.session.async_payment_failed", "checkout.session.expired"):
            return IgnoredEvent(provider="stripe", live=live)
        data = event.data.object
        session: dict[str, Any] = data.to_dict() if hasattr(data, "to_dict") else {}
        reference = _text(session.get("client_reference_id"))
        if event.type in _PAID_EVENTS:
            if session.get("payment_status") != "paid":
                return IgnoredEvent(provider="stripe", live=live)
            status = "paid"
        elif event.type == "checkout.session.expired":
            status = "expired"
        else:
            status = "failed"
        amount = session.get("amount_total")
        currency = _text(session.get("currency"))
        payment = session.get("payment_intent")
        return self._checked(
            BookingPaymentEvent,
            live,
            order_reference=reference,
            status=status,
            checkout_id=_text(session.get("id")),
            account_id=account_id,
            amount_minor=amount if isinstance(amount, int) else None,
            currency=currency.upper() if currency else None,
            payment_id=_text(payment) or (_text(payment.get("id")) if isinstance(payment, dict) else None),
            event_id=_text(getattr(event, "id", None)),
        )

    def _refund_event(self, event: Any, live: bool, account_id: str | None) -> PaymentEvent:
        """Read a refund from a verified notification from a business's account.

        Only a payment refunded in full is reported as ``"refunded"``; a partial refund needs no action.

        Args:
            event: The verified event.
            live: Whether it describes real money.
            account_id: The business's payment account it came from.

        Returns:
            The event, or an ignored one when the payment is not fully refunded.
        """
        data = event.data.object
        charge: dict[str, Any] = data.to_dict() if hasattr(data, "to_dict") else {}
        amount, refunded = charge.get("amount"), charge.get("amount_refunded")
        payment = _text(charge.get("payment_intent"))
        full = charge.get("refunded") is True and isinstance(amount, int) and amount > 0 and refunded == amount
        if not full or payment is None:
            return IgnoredEvent(provider="stripe", live=live)
        currency = _text(charge.get("currency"))
        return self._checked(
            BookingPaymentEvent,
            live,
            status="refunded",
            account_id=account_id,
            amount_minor=amount,
            currency=currency.upper() if currency else None,
            payment_id=payment,
            event_id=_text(getattr(event, "id", None)),
        )

    def _subscription_event(self, event: Any, live: bool) -> PaymentEvent:
        """Read a plan subscription outcome from a verified notification from the platform's own account.

        Args:
            event: The verified event.
            live: Whether it describes real money.

        Returns:
            The event, or an ignored one when it needs no action or does not name a business and a
            subscription.
        """
        data = event.data.object
        item: dict[str, Any] = data.to_dict() if hasattr(data, "to_dict") else {}
        raw_marks = item.get("metadata")
        marks: dict[str, Any] = raw_marks if isinstance(raw_marks, dict) else {}
        status: str | None = None
        ends_at: datetime | None = None
        ends_known = False
        if event.type == "checkout.session.completed" and item.get("mode") == "subscription":
            if item.get("payment_status") in ("paid", "no_payment_required"):
                status = "subscription_active"
            subscription, customer = item.get("subscription"), item.get("customer")
            reference = _text(item.get("client_reference_id")) or _text(marks.get("business_id"))
        elif event.type in ("customer.subscription.created", "customer.subscription.updated"):
            status = _SUBSCRIPTION_STATUS.get(str(item.get("status")))
            subscription, customer = item.get("id"), item.get("customer")
            reference = _text(marks.get("business_id"))
            ends_at, ends_known = self._subscription_end(item), True
        elif event.type == "customer.subscription.deleted":
            status = "subscription_ended"
            subscription, customer = item.get("id"), item.get("customer")
            reference = _text(marks.get("business_id"))
        else:
            return IgnoredEvent(provider="stripe", live=live)
        if status is None:
            return IgnoredEvent(provider="stripe", live=live)
        try:
            business_id = uuid.UUID(reference or "")
        except ValueError:
            LOGGER.warning("subscription event without a business provider=%s", self.name)
            return IgnoredEvent(provider="stripe", live=live)
        return self._checked(
            SubscriptionEvent,
            live,
            status=status,
            business_id=business_id,
            subscription_id=_text(subscription)
            or (_text(subscription.get("id")) if isinstance(subscription, dict) else None),
            customer_id=_text(customer) or (_text(customer.get("id")) if isinstance(customer, dict) else None),
            plan=_text(marks.get("plan")),
            ends_at=ends_at,
            ends_known=ends_known,
            event_id=_text(getattr(event, "id", None)),
        )

    def _checked(
        self,
        kind: type[BookingPaymentEvent] | type[SubscriptionEvent] | type[AccountEvent],
        live: bool,
        **fields: Any,
    ) -> PaymentEvent:
        """Build a verified event, or an ignored one when the notification lacks or misshapes a field it needs.

        The notification's signature has already been verified, so it is still answered as accepted. Only the
        names of the fields that did not fit are logged, never their values.

        Args:
            kind: The record to build.
            live: Whether the event describes real money.
            **fields: The values read from the notification.

        Returns:
            The event, or an ignored one.
        """
        try:
            return kind(provider="stripe", live=live, **fields)
        except ValidationError as exc:
            names = sorted({str(error["loc"][0]) for error in exc.errors() if error["loc"]})
            LOGGER.warning("stripe notification ignored: fields do not fit kind=%s fields=%s", kind.__name__, names)
            return IgnoredEvent(provider="stripe", live=live)

    @staticmethod
    def _subscription_end(item: dict[str, Any]) -> datetime | None:
        """Read when a cancelled subscription will end.

        Args:
            item: The subscription object.

        Returns:
            ``cancel_at``, or the current period's end when it is set to cancel at period end, or ``None``.
        """
        moment = item.get("cancel_at")
        if not isinstance(moment, int) and item.get("cancel_at_period_end"):
            raw_items = item.get("items")
            items: dict[str, Any] = raw_items if isinstance(raw_items, dict) else {}
            data = items.get("data")
            first = data[0] if isinstance(data, list) and data and isinstance(data[0], dict) else {}
            moment = item.get("current_period_end") or first.get("current_period_end")
        return datetime.fromtimestamp(moment, UTC) if isinstance(moment, int) else None

    @staticmethod
    def _unavailable(action: str, exc: stripe.StripeError) -> ProviderUnavailableError:
        """Log a Stripe failure without any secret and turn it into the boundary's error.

        Args:
            action: What was being attempted.
            exc: The Stripe error.

        Returns:
            The error to raise.
        """
        LOGGER.error("stripe %s failed: %s code=%s", action, type(exc).__name__, getattr(exc, "code", None))
        return ProviderUnavailableError(f"Stripe could not {action}.")


def stripe_from_environment(environ: Mapping[str, str]) -> StripeProvider | None:
    """Build the Stripe adapter from the environment, or report that it is not configured.

    Args:
        environ: The mapping to read.

    Returns:
        The adapter, or ``None`` when neither required setting is present. ``STRIPE_BILLING_WEBHOOK_SECRET``
        is optional; without it plans cannot be billed.

    Raises:
        StripeConfigError: If only one required setting is present, the key is not a test-mode key, or a
            webhook secret has the wrong shape.
    """
    key = environ.get(SECRET_KEY_ENV, "").strip()
    secret = environ.get(WEBHOOK_SECRET_ENV, "").strip()
    billing = environ.get(BILLING_WEBHOOK_SECRET_ENV, "").strip() or None
    if not key and not secret:
        return None
    if not key or not secret:
        raise StripeConfigError(f"{SECRET_KEY_ENV} and {WEBHOOK_SECRET_ENV} must be set together.")
    if not key.startswith(TEST_KEY_PREFIXES):
        raise StripeConfigError(f"{SECRET_KEY_ENV} must be a test-mode key until live payments are approved.")
    if not secret.startswith("whsec_"):
        raise StripeConfigError(f"{WEBHOOK_SECRET_ENV} must be a webhook signing secret.")
    if billing is not None and (not billing.startswith("whsec_") or billing == secret):
        raise StripeConfigError(f"{BILLING_WEBHOOK_SECRET_ENV} must be the platform destination's own signing secret.")
    if billing is not None and not key:
        raise StripeConfigError(f"{BILLING_WEBHOOK_SECRET_ENV} needs {SECRET_KEY_ENV}.")
    return StripeProvider(stripe.StripeClient(key, max_network_retries=2), secret, billing)
