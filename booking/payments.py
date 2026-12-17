"""Online payments for bookings: each business's payment account, and the effect of verified payment events.

Trust path: ``api -> booking.payments -> postgres.Database -> PostgreSQL``, with the provider reached
through ``payments.base.AccountPayments``.

A payment event reaches :meth:`PaymentService.record` only after the provider adapter has verified its
signature. Even then it confirms a booking only when everything in it matches the database: the checkout,
the booking reference, the business's payment account, the amount and the currency. Recording is
idempotent, so a repeated notification changes nothing.

State transitions of a paid booking:
    * ``pending_payment`` + paid -> ``confirmed`` (payment ``paid``), and the confirmation emails are sent
      with a new manage link.
    * ``expired`` + paid -> ``confirmed`` if the time is still free; otherwise it stays ``expired``, the payment is
      refunded in full at once, after the change is saved, and its payment becomes ``refunded``. The customer and the
      business are emailed. If the refund fails, the payment stays ``paid``, the booking is listed to the owner, the
      failure is logged as an error and the business is emailed to refund it from their provider dashboard.
    * ``pending_payment`` + expired or failed -> ``expired``, releasing the time.

Whether a business's payment account can take payments (``businesses.payments_enabled``) is read from the provider
when the owner opens the Payments page and when the provider says the account changed. The business row is locked
while the provider is asked, so two refreshes are applied one after the other. When the stored value changes, and
only then, the owner is emailed once: card payments stopped, or started. The owner's choice to offer online payment
is never changed by this; online payment is offered only while the account is ready.

Online payments need a plan that includes them (:func:`booking.service.online_payments_allowed`; every
plan, for now). When the plan rule is switched on, without
one, a business cannot connect a payment account or switch online payment on, and an existing choice stops
counting until the plan includes it again.
"""

import logging
import secrets
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated, Any, NamedTuple, Protocol, get_args

import psycopg
from psycopg import errors
from pydantic import BaseModel, StringConstraints

from booking.refunds import RefundUnavailableError, refund_paid_booking
from booking.service import (
    MANAGE_TOKEN_BYTES,
    BookingError,
    BookingNotifier,
    NotFoundError,
    hash_token,
    online_payments_allowed,
)
from contracts import STRICT, ProviderName
from payments.base import (
    AccountEvent,
    AccountPayments,
    BookingPaymentEvent,
    BookingRefunds,
    ProviderNotSettledError,
    ProviderUnavailableError,
    SubscriptionEvent,
)
from postgres import Database, DatabaseUnavailableError, set_business

LOGGER = logging.getLogger(__name__)

MAX_EVENT_ID = 255
"""The longest provider event identifier that is recorded; the table refuses longer ones."""


def first_delivery(connection: psycopg.Connection[Any], event: BookingPaymentEvent | SubscriptionEvent) -> bool:
    """Record that the provider's event is being applied, unless it was applied before.

    Call this inside a savepoint, in the same transaction as the change the event causes, and roll the savepoint
    back when nothing changed, so that only an event that changed a booking or a plan is recorded.

    Args:
        connection: An open connection, inside the transaction that applies the event.
        event: The verified event.

    Returns:
        ``False`` when this provider event identifier was recorded before, so the event must be ignored.
        ``True`` when it is new, and also when the event has no usable identifier, in which case the
        booking's or business's own state is the only guard.
    """
    if not event.event_id or len(event.event_id) > MAX_EVENT_ID:
        return True
    result = connection.execute(
        "INSERT INTO payment_events (provider, event_id) VALUES (%s, %s) ON CONFLICT DO NOTHING",
        (event.provider, event.event_id),
    )
    if result.rowcount != 1:
        LOGGER.info("payment event already processed provider=%s", event.provider)
        return False
    return True


_BOOKING_QUERY = (
    "SELECT b.id::text, b.reference, b.status, b.payment_status, b.price_minor, z.currency, z.payment_account_id "
    "FROM bookings b JOIN businesses z ON z.id = b.business_id "
)


class PaymentNotifier(BookingNotifier, Protocol):
    """What the payment service needs to announce a change. It must never raise."""

    def late_payment(self, booking_id: str, refunded: bool) -> None:
        """Tell the customer and the business about a payment that arrived after its time was taken.

        Args:
            booking_id: The booking's internal identifier.
            refunded: Whether the payment was refunded automatically. When it was not, only the business is told.
        """
        ...

    def payments_changed(self, business_id: str, ready: bool, payments_page: str) -> None:
        """Tell the business's owner that its card payments stopped or started.

        Args:
            business_id: The business.
            ready: ``True`` when card payments started, ``False`` when they stopped.
            payments_page: The owner's Payments page, for the email's button.
        """
        ...


class PlanRequiredError(BookingError):
    """The change needs a plan that includes online payments."""


class InvalidOptionsError(BookingError):
    """The payment options asked for are not allowed, such as offering no way to pay."""


class PaymentSettings(BaseModel):
    """A business's payment set-up, as its owner sees it.

    Attributes:
        provider: The payment provider's name.
        connected: The business has a payment account with the provider.
        enabled: The account can take payments.
        online_allowed: The business's plan, or its trial, includes online payments.
        pay_online: The business offers online payment.
        pay_at_venue: The business offers payment at the venue.
    """

    model_config = STRICT

    provider: Annotated[str, StringConstraints(pattern="^(" + "|".join(get_args(ProviderName)) + ")$")]
    connected: bool
    enabled: bool
    online_allowed: bool = False
    pay_online: bool = False
    pay_at_venue: bool = True


@dataclass(frozen=True)
class _PaymentRow:
    """The payment fields of a business, loaded for one operation.

    Attributes:
        id: Internal identifier.
        name: Display name.
        currency: ISO 4217 code.
        contact_email: Contact email, or ``None``.
        payment_account_id: The provider account, or ``None``.
        payments_enabled: The account can take payments.
        plan: The plan.
        trial_ends_at: When the trial ends, or ``None``.
        pay_online: The business offers online payment.
        pay_at_venue: The business offers payment at the venue.
    """

    id: str
    name: str
    currency: str
    contact_email: str | None
    payment_account_id: str | None
    payments_enabled: bool
    plan: str
    trial_ends_at: datetime | None
    pay_online: bool
    pay_at_venue: bool

    @property
    def online_allowed(self) -> bool:
        """Whether the plan, or the trial, includes online payments now.

        Returns:
            ``True`` when it does.
        """
        return online_payments_allowed(self.plan, self.trial_ends_at, datetime.now(UTC))


class PaymentsBackend(Protocol):
    """What the API needs from the payment service. Tests substitute a fake."""

    def settings(self, account: str, slug: str) -> PaymentSettings:
        """See :meth:`PaymentService.settings`.

        Args:
            account: The verified account identifier.
            slug: The business's public identifier.

        Returns:
            The payment set-up.
        """
        ...

    def connect(self, account: str, slug: str) -> str:
        """See :meth:`PaymentService.connect`.

        Args:
            account: The verified account identifier.
            slug: The business's public identifier.

        Returns:
            The provider's sign-up link.
        """
        ...

    def set_options(
        self, account: str, slug: str, pay_online: bool | None, pay_at_venue: bool | None
    ) -> PaymentSettings:
        """See :meth:`PaymentService.set_options`.

        Args:
            account: The verified account identifier.
            slug: The business's public identifier.
            pay_online: Offer online payment, or ``None`` to leave it.
            pay_at_venue: Offer payment at the venue, or ``None`` to leave it.

        Returns:
            The payment set-up.
        """
        ...

    def record(self, event: BookingPaymentEvent) -> bool:
        """See :meth:`PaymentService.record`.

        Args:
            event: A verified payment event.

        Returns:
            Whether a booking changed.
        """
        ...

    def refresh_account(self, event: AccountEvent) -> bool:
        """See :meth:`PaymentService.refresh_account`.

        Args:
            event: A verified account event.

        Returns:
            Whether the business's readiness changed.
        """
        ...


class _Refreshed(NamedTuple):
    """The outcome of asking the provider whether a payment account can take payments.

    Attributes:
        ready: Whether the account can take payments now.
        changed: Whether that changed the stored value.
        known: Whether the account belongs to a business.
    """

    ready: bool
    changed: bool
    known: bool


class PaymentService:
    """Payment accounts and payment events, backed by PostgreSQL and one payment provider."""

    def __init__(
        self,
        database: Database,
        provider: AccountPayments,
        site_url: str,
        notifier: PaymentNotifier | None = None,
        refunds: Mapping[str, BookingRefunds] | None = None,
    ) -> None:
        """Create the service. Performs no I/O.

        Args:
            database: The database boundary.
            provider: The payment provider.
            site_url: The public site, without a trailing slash, that the provider sends owners back to.
            notifier: Sends the confirmation emails once a booking is paid. ``None`` sends nothing.
            refunds: Refund adapters by gateway name, for a payment that arrived after its time was taken. ``None``
                means none, so such a payment is left for the owner to refund.
        """
        self._database = database
        self._provider = provider
        self._site_url = site_url
        self._notifier = notifier
        self._refunds = refunds

    @staticmethod
    def _member_business(
        connection: psycopg.Connection[Any], account: str, slug: str, lock: bool = False
    ) -> _PaymentRow:
        """Load the payment fields of a business the account manages.

        Args:
            connection: An open connection.
            account: The verified account identifier.
            slug: The business's public identifier.
            lock: Lock the business row until the transaction ends.

        Returns:
            The business's payment fields.

        Raises:
            NotFoundError: If the business does not exist or the account does not manage it.
        """
        found: Any = connection.execute("SELECT app_private.business_id_for_member(%s, %s)", (slug, account)).fetchone()
        if found[0] is None:
            raise NotFoundError("Business not found.")
        set_business(connection, str(found[0]))
        row = connection.execute(
            "SELECT b.id::text, b.name, b.currency, b.contact_email, b.payment_account_id, b.payments_enabled, "
            "b.plan, b.trial_ends_at, b.pay_online, b.pay_at_venue "
            "FROM businesses b JOIN business_members m ON m.business_id = b.id "
            "WHERE b.slug = %s AND m.user_id = %s AND m.role = 'owner'" + (" FOR UPDATE OF b" if lock else ""),
            (slug, account),
        ).fetchone()
        if row is None:
            raise NotFoundError("Business not found.")
        return _PaymentRow(*row)

    def settings(self, account: str, slug: str) -> PaymentSettings:
        """Get the business's payment set-up, asking the provider whether a connected account is ready.

        When the provider cannot be reached, the last known state is returned.

        Args:
            account: The verified account identifier.
            slug: The business's public identifier.

        Returns:
            The payment set-up.

        Raises:
            NotFoundError: If the account does not manage the business.
            postgres.DatabaseUnavailableError: If the database cannot be reached.
        """
        with self._database.connection() as connection:
            business = self._member_business(connection, account, slug)
        ready = business.payments_enabled
        if business.payment_account_id is not None:
            try:
                ready = self._refresh(business.payment_account_id, business.id).ready
            except ProviderUnavailableError:
                ready = business.payments_enabled
        return self._settings_of(business, ready)

    def _refresh(self, account_id: str, business_id: str | None = None) -> _Refreshed:
        """Ask the provider whether the account can take payments, save the answer and email the owner on a change.

        The business row is locked while the provider is asked, so concurrent refreshes are applied one after the
        other, each with a fresh answer, and only the one that changes the stored value sends an email. The email is
        sent after the change is committed.

        Args:
            account_id: The business's payment account.
            business_id: The business the caller has already resolved, named for the transaction before its row is
                read. ``None`` when only the account is known, as for a provider's account notice.

        Returns:
            Whether the account can take payments now, whether that changed the stored value, and whether it belongs
            to a business. An account that belongs to no business is ``ready=False, changed=False, known=False``;
            the provider is not asked.

        Raises:
            payments.base.ProviderUnavailableError: If the provider could not be asked. Nothing changes.
            postgres.DatabaseUnavailableError: If the database cannot be reached.
        """
        changed: str | None = None
        with self._database.connection() as connection:
            with connection.transaction():
                if business_id is not None:
                    set_business(connection, business_id)
                row = connection.execute(
                    "SELECT id::text, payments_enabled FROM businesses WHERE payment_account_id = %s FOR UPDATE",
                    (account_id,),
                ).fetchone()
                if row is None:
                    return _Refreshed(ready=False, changed=False, known=False)
                business_id, before = str(row[0]), bool(row[1])
                ready = self._provider.can_take_payments(account_id)
                if ready != before:
                    connection.execute(
                        "UPDATE businesses SET payments_enabled = %s WHERE id = %s", (ready, business_id)
                    )
                    changed = business_id
        if changed is not None:
            LOGGER.info("payment account readiness changed ready=%s", ready)
            if self._notifier is not None:
                self._notifier.payments_changed(changed, ready, f"{self._site_url}/app/payments/")
        return _Refreshed(ready=ready, changed=changed is not None, known=True)

    def refresh_account(self, event: AccountEvent) -> bool:
        """Refresh a business's readiness after the provider said its payment account changed.

        The event names the account: the account's state is read from the provider now. An account that
        belongs to no business is ignored, and a repeat finds nothing to change. When the event says card payments
        are active but the provider's answer, asked now, still says they are not, nothing is saved and the event is
        sent again: the provider's answer can trail its event by a few seconds, and no later event may follow.

        Args:
            event: A verified account event.

        Returns:
            ``True`` when the business's readiness changed.

        Raises:
            payments.base.ProviderNotSettledError: If the event says card payments are active and the provider's
                answer says they are not, so it sends the event again.
            payments.base.ProviderUnavailableError: If the provider could not be asked, so it sends the event again.
            postgres.DatabaseUnavailableError: If the database cannot be reached, so the provider sends it again.
        """
        result = self._refresh(event.account_id)
        LOGGER.info(
            "payment account event checked known=%s event_says_active=%s ready=%s changed=%s",
            result.known,
            event.card_payments_active,
            result.ready,
            result.changed,
        )
        if result.known and event.card_payments_active and not result.ready:
            raise ProviderNotSettledError("The account is not yet active when asked.")
        return result.changed

    def _settings_of(
        self, business: _PaymentRow, ready: bool, pay_online: bool | None = None, pay_at_venue: bool | None = None
    ) -> PaymentSettings:
        """Describe a business's payment set-up.

        Args:
            business: The business.
            ready: Whether its payment account can take payments.
            pay_online: The online choice, when it has just changed.
            pay_at_venue: The venue choice, when it has just changed.

        Returns:
            The set-up.
        """
        return PaymentSettings(
            provider=self._provider.name,
            connected=business.payment_account_id is not None,
            enabled=ready,
            online_allowed=business.online_allowed,
            pay_online=business.pay_online if pay_online is None else pay_online,
            pay_at_venue=business.pay_at_venue if pay_at_venue is None else pay_at_venue,
        )

    def set_options(
        self, account: str, slug: str, pay_online: bool | None, pay_at_venue: bool | None
    ) -> PaymentSettings:
        """Choose how the business's customers pay for paid services.

        Args:
            account: The verified account identifier.
            slug: The business's public identifier.
            pay_online: Offer online payment, or ``None`` to leave it.
            pay_at_venue: Offer payment at the venue, or ``None`` to leave it.

        Returns:
            The payment set-up.

        Raises:
            NotFoundError: If the account does not manage the business.
            PlanRequiredError: If online payment is switched on without a plan that includes it.
            InvalidOptionsError: If online payment is switched on before the payment account is ready, or no
                way to pay would be left.
        """
        with self._database.connection() as connection:
            business = self._member_business(connection, account, slug, lock=True)
            online = business.pay_online if pay_online is None else pay_online
            venue = business.pay_at_venue if pay_at_venue is None else pay_at_venue
            if pay_online and not business.online_allowed:
                raise PlanRequiredError("Online payments come with the Starter and Pro plans.")
            if pay_online and not business.payments_enabled:
                raise InvalidOptionsError("Finish connecting Stripe before switching online payments on.")
            if not online and not venue:
                raise InvalidOptionsError("Keep at least one way for customers to pay.")
            connection.execute(
                "UPDATE businesses SET pay_online = %s, pay_at_venue = %s WHERE id = %s", (online, venue, business.id)
            )
        return self._settings_of(business, business.payments_enabled, online, venue)

    def connect(self, account: str, slug: str) -> str:
        """Give the business a payment account if it has none, and a link to complete its sign-up there.

        The business row is locked while the account is created, so two clicks never create two accounts.

        Args:
            account: The verified account identifier.
            slug: The business's public identifier.

        Returns:
            The provider's single-use sign-up link.

        Raises:
            NotFoundError: If the account does not manage the business.
            PlanRequiredError: If the business's plan does not include online payments.
            payments.base.ProviderUnavailableError: If the provider could not be reached.
            postgres.DatabaseUnavailableError: If the database cannot be reached.
        """
        with self._database.connection() as connection:
            business = self._member_business(connection, account, slug, lock=True)
            if not business.online_allowed:
                raise PlanRequiredError("Online payments come with the Starter and Pro plans.")
            payment_account = business.payment_account_id
            if payment_account is None:
                payment_account = self._provider.create_account(
                    business.name, business.contact_email, business.currency
                )
                connection.execute(
                    "UPDATE businesses SET payment_account_id = %s WHERE id = %s", (payment_account, business.id)
                )
                LOGGER.info("payment account created business=%s", slug)
        return self._provider.onboarding_url(
            payment_account, f"{self._site_url}/#payments=done", f"{self._site_url}/#payments=retry"
        )

    def _record_refund(self, event: BookingPaymentEvent) -> bool:
        """Mark a booking refunded when its payment was refunded in full outside the product.

        The booking's own status is not touched: a refunded payment does not cancel the appointment. A booking
        that is not paid, or whose payment, account or gateway does not match, is left alone.

        Args:
            event: A verified refund event, with the payment and the account it came from.

        Returns:
            ``True`` when a booking changed.

        Raises:
            postgres.DatabaseUnavailableError: If the database cannot be reached, so the provider retries.
        """
        if not event.payment_id or not event.account_id:
            return False
        with self._database.connection() as connection:
            with connection.transaction():
                if not first_delivery(connection, event):
                    return False
                result = connection.execute(
                    "UPDATE bookings b SET payment_status = 'refunded' FROM businesses z "
                    "WHERE z.id = b.business_id AND b.payment_id = %s AND z.payment_account_id = %s "
                    "AND b.payment_provider = %s AND b.payment_status = 'paid'",
                    (event.payment_id, event.account_id, event.provider),
                )
                if result.rowcount != 1:
                    raise psycopg.Rollback
        if result.rowcount == 1:
            LOGGER.info("booking payment refunded in full outside the product provider=%s", event.provider)
        return result.rowcount == 1

    def record(self, event: BookingPaymentEvent) -> bool:
        """Apply a verified payment event to its booking.

        Args:
            event: An event whose signature the provider adapter has verified.

        Returns:
            ``True`` when a booking changed, ``False`` when the event needed nothing or did not match, including
            a payment or checkout that conflicts with an existing booking (logged as an error for review), and
            a provider event identifier that was already recorded. An event that changed a booking is recorded.

        Raises:
            postgres.DatabaseUnavailableError: If the database cannot be reached, so the provider retries.
        """
        if event.status == "refunded":
            return self._record_refund(event)
        if not event.checkout_id:
            return False
        token: str | None = None
        late = False
        with self._database.connection() as connection:
            row = connection.execute(
                _BOOKING_QUERY + "WHERE b.checkout_id = %s FOR UPDATE OF b", (event.checkout_id,)
            ).fetchone()
            if row is None and event.order_reference:
                # The notification can, in principle, overtake the storing of the checkout identifier.
                row = connection.execute(
                    _BOOKING_QUERY + "WHERE b.reference = %s AND b.checkout_id IS NULL FOR UPDATE OF b",
                    (event.order_reference,),
                ).fetchone()
            if row is None:
                LOGGER.warning("payment event for an unknown checkout provider=%s", event.provider)
                return False
            booking_id, reference, status, payment_status, price, currency, payment_account = row
            if event.order_reference != reference or event.account_id != payment_account:
                LOGGER.error("payment event does not match its booking reference=%s", reference)
                return False
            if event.status != "paid":
                with connection.transaction():
                    if not first_delivery(connection, event):
                        return False
                    result = connection.execute(
                        "UPDATE bookings SET status = 'expired', checkout_id = %s "
                        "WHERE id = %s AND status = 'pending_payment'",
                        (event.checkout_id, booking_id),
                    )
                    if result.rowcount != 1:
                        raise psycopg.Rollback
                return result.rowcount == 1
            if event.amount_minor != price or event.currency != currency:
                LOGGER.error("payment amount or currency does not match reference=%s", reference)
                return False
            if payment_status in ("paid", "refunded") or status not in ("pending_payment", "expired"):
                # A late payment that was refunded stays expired with payment refunded: a repeat must not refund again.
                return False
            token = secrets.token_hex(MANAGE_TOKEN_BYTES)
            try:
                with connection.transaction():
                    if not first_delivery(connection, event):
                        return False
                    connection.execute(
                        "UPDATE bookings SET status = 'confirmed', payment_status = 'paid', checkout_id = %s, "
                        "payment_id = %s, payment_provider = %s, manage_token_hash = %s WHERE id = %s",
                        (event.checkout_id, event.payment_id, event.provider, hash_token(token), booking_id),
                    )
            except errors.ExclusionViolation:
                try:
                    with connection.transaction():
                        if not first_delivery(connection, event):
                            return False
                        connection.execute(
                            "UPDATE bookings SET payment_status = 'paid', checkout_id = %s, payment_id = %s, "
                            "payment_provider = %s WHERE id = %s",
                            (event.checkout_id, event.payment_id, event.provider, booking_id),
                        )
                except errors.UniqueViolation as conflict:
                    LOGGER.error(
                        "payment conflicts with an existing booking: needs review reference=%s provider=%s constraint=%s",
                        reference,
                        event.provider,
                        conflict.diag.constraint_name,
                    )
                    return False
                late = True
            except errors.UniqueViolation as conflict:
                # The savepoint is already rolled back. Retrying cannot succeed, so answer "nothing changed".
                LOGGER.error(
                    "payment conflicts with an existing booking: needs review reference=%s provider=%s constraint=%s",
                    reference,
                    event.provider,
                    conflict.diag.constraint_name,
                )
                return False
        if late:
            self._refund_late_payment(booking_id, reference, event)
            return True
        LOGGER.info("booking paid and confirmed reference=%s", reference)
        if self._notifier is not None:
            self._notifier.booking_event("confirmed", booking_id, token)
        return True

    def _refund_late_payment(self, booking_id: str, reference: str, event: BookingPaymentEvent) -> None:
        """Refund in full a payment that arrived after its booking's time was taken, and tell both sides.

        Called after the payment is saved, so a failed refund never undoes it. A refund that fails is logged as an
        error and left to the business; the booking stays listed to the owner with its payment ``paid``.

        Args:
            booking_id: The booking.
            reference: The booking reference, recorded on the refund.
            event: The verified paid event, with the gateway, account and payment.
        """
        try:
            refund_paid_booking(self._refunds, event.provider, event.account_id, event.payment_id, reference)
        except (RefundUnavailableError, ProviderUnavailableError) as exc:
            LOGGER.error(
                "payment arrived after the hold ran out and the time was taken; automatic refund failed (%s): "
                "refund it in the provider dashboard reference=%s",
                type(exc).__name__,
                reference,
            )
            refunded = False
        else:
            refunded = True
            LOGGER.info("payment arrived after the time was taken and was refunded in full reference=%s", reference)
            try:
                with self._database.connection() as connection:
                    connection.execute(
                        "UPDATE bookings SET payment_status = 'refunded' "
                        "WHERE id = %s AND status = 'expired' AND payment_status = 'paid'",
                        (booking_id,),
                    )
            except DatabaseUnavailableError:
                # The provider's refund notification marks it refunded later.
                LOGGER.warning("late payment refunded but not yet marked refunded reference=%s", reference)
        if self._notifier is not None:
            self._notifier.late_payment(booking_id, refunded)
