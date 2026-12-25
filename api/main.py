"""FastAPI application: composition and routing for the platform API.

Routes:
    * ``GET /health``: process liveness. No I/O.
    * ``GET /health/ready``: infrastructure readiness. Coarse status only.
    * ``GET /metrics``: operational metrics. Open outside production, protected or absent in production.
    * ``POST /payments/{provider}/checkout`` and ``POST /payments/{provider}/webhook``: the
      provider-neutral payment boundary. No provider is live. Stripe, when configured in test mode,
      receives its notifications here; a verified one is recorded against its booking.
    * ``/businesses/{business}/...``: public booking routes, defined in ``api.booking``.
    * ``/owner/...``: signed-in owner routes, defined in ``api.owner``.
    * ``/businesses/{business}/bookings/{reference}/...``: manage-link routes, defined in ``api.manage``.
    * ``GET /internal/email-caps`` and ``PUT /internal/email-caps/{plan}``: read and set each plan's monthly customer
      email cap. They need ``Authorization: Bearer <PLATFORM_ADMIN_TOKEN>`` and answer 404 when it is not set.
    * ``POST /internal/reminders/run``: sends the reminder and trial emails that are due, and releases unpaid payment
      links, telling the customer and the business. Called by a clock outside the API with
      ``Authorization: Bearer <REMINDERS_TOKEN>``. It answers 404 and does nothing when that token is not set. Like
      ``/metrics``, it is still listed in the development OpenAPI document.

This module contains no SQL, no payment-provider implementation and no business logic. It delegates to
``postgres`` for the database, to ``payments`` for providers and to ``booking`` for bookings.

Environment variables read:
    * ``APP_ENV``: ``production`` (the default), ``development`` or ``test``.
    * ``METRICS_TOKEN``: the bearer token that unlocks ``/metrics`` in production. A secret.
    * ``DATABASE_URL`` and ``DATABASE_POOL_MAX_SIZE``: read by ``postgres``.
    * ``SUPABASE_URL``: read by ``api.auth`` to verify owner sign-in tokens.
    * ``RESEND_API_KEY`` and ``EMAIL_FROM``: read by ``mail``. ``PUBLIC_SITE_URL``: read by ``booking.notify``.
    * ``BOOKING_PAGES_URL``: optional. Where the product pages are served; when set, customer manage links
      and checkout returns point there instead of ``PUBLIC_SITE_URL``. It needs ``PUBLIC_SITE_URL`` as well.
    * ``STRIPE_SECRET_KEY`` and ``STRIPE_WEBHOOK_SECRET``: read by ``payments.stripe``. Secrets. Paid
      services can be booked only when both are set. With them ``PUBLIC_SITE_URL`` is required: without it the API
      does not start, because it could not process the notifications Stripe sends.
    * ``STRIPE_BILLING_WEBHOOK_SECRET``: read by ``payments.stripe``. A secret. Paid plans can be chosen only
      when it is set as well.
    * ``PLATFORM_ADMIN_TOKEN``: the bearer token for the email cap routes. A secret, at least 32 characters.
    * ``REMINDERS_TOKEN``: the bearer token the clock sends to run reminders. A secret, at least 32 characters.
    * ``ALERT_EMAIL``: optional. Where error alerts are emailed, through the same mailer; read by
      ``api.alerts``. Without it no alerts are sent.

Constraints:
    * Importing this module and calling :func:`create_api` perform no network I/O.
    * Website reachability is not part of liveness or readiness.
"""

import hmac
import logging
import os
import urllib.parse
from collections.abc import Awaitable, Callable, Mapping
from typing import Annotated, Protocol

from fastapi import FastAPI, Header, HTTPException, Path, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from api import google as google_routes
from api import look as look_routes
from api import manage as manage_routes
from api import owner as owner_routes
from api import team as team_routes
from api.alerts import install_alerts
from api.auth import TokenVerifier, verifier_from_environment
from api.booking import build_router
from api.metrics import Metrics
from booking.billing import BillingBackend, BillingService
from booking.caps import CapLimit, CapService
from booking.google import GoogleConnectionService, google_from_environment
from booking.links import PAGES_URL_ENV, CustomerLinks
from booking.look import LookService
from booking.manage import ManageService
from booking.notify import SITE_URL_ENV, Notifier, site_url_from_environment
from booking.owner import OwnerService
from booking.payments import PaymentsBackend, PaymentService
from booking.reminders import ReminderService, RunResult
from booking.service import BookingBackend, BookingService
from booking.team import TeamService
from booking.trials import TrialNoticeService, TrialRunResult
from contracts import Plan
from mail import mailer_from_environment, sender_domain
from payments.base import (
    ORDER_REFERENCE_PATTERN,
    AccountEvent,
    BookingPaymentEvent,
    PaymentEvent,
    PaymentProvider,
    PaymentRegistry,
    ProviderNotLiveError,
    ProviderUnavailableError,
    SubscriptionEvent,
    UnknownProviderError,
    WebhookRejectedError,
)
from payments.paymob import PaymobProvider
from payments.stripe import stripe_from_environment
from payments.stub import StubProvider
from postgres import Database, DatabaseConfigError, DatabaseSettings, DatabaseUnavailableError

LOGGER = logging.getLogger(__name__)

API_VERSION = "0.1.0"
APP_ENV_VAR = "APP_ENV"
METRICS_TOKEN_ENV = "METRICS_TOKEN"
REMINDERS_TOKEN_ENV = "REMINDERS_TOKEN"
ADMIN_TOKEN_ENV = "PLATFORM_ADMIN_TOKEN"
ENVIRONMENTS = ("production", "development", "test")
MIN_METRICS_TOKEN_LENGTH = 32
METRICS_MEDIA_TYPE = "text/plain; version=0.0.4; charset=utf-8"

ProviderName = Annotated[str, Path(pattern=r"^[a-z0-9_-]{1,32}$")]
"""A provider name as it appears in a request path."""


class ApiConfigError(RuntimeError):
    """Raised when the API configuration is invalid. The message never contains a secret value."""


class ReadinessProbe(Protocol):
    """What the API needs from the database boundary: a health answer and a way to release it."""

    def is_healthy(self) -> bool:
        """Report whether the dependency is usable.

        Returns:
            ``True`` if it is usable.
        """
        ...

    def close(self) -> None:
        """Release the dependency's resources."""
        ...


class ReminderBackend(Protocol):
    """What the reminder route needs: a way to send the reminders that are due."""

    def run(self) -> RunResult:
        """Send the reminders that are due now.

        Returns:
            Counts of what the run did.
        """
        ...


class TrialBackend(Protocol):
    """What the reminder route needs from the trial emails. Tests substitute a fake."""

    def run(self) -> TrialRunResult:
        """See :meth:`booking.trials.TrialNoticeService.run`.

        Returns:
            Counts of what the run did.
        """
        ...


class ReminderRunOut(RunResult):
    """The answer to a run: the reminder counts, and the trial email counts.

    Attributes:
        trials: What happened to the trial emails, or ``None`` when they did not run.
    """

    trials: TrialRunResult | None = None


class CapBody(BaseModel):
    """A new monthly cap for one plan.

    Attributes:
        monthly_limit: Customer emails a business on the plan may send in a calendar month, 0 to 1,000,000.
    """

    model_config = ConfigDict(extra="forbid")

    monthly_limit: Annotated[int, Field(strict=True, ge=0, le=1_000_000)]


class StatusOut(BaseModel):
    """A coarse status answer.

    Attributes:
        status: ``"ok"``, ``"ready"`` or ``"not_ready"``. Never a reason.
    """

    status: str


class CheckoutBody(BaseModel):
    """The body of a checkout request.

    It carries an order reference and nothing else. An amount sent by a caller is refused, because the
    price is decided on the server.

    Attributes:
        order_reference: 6 to 64 letters, digits, hyphens or underscores.
    """

    model_config = ConfigDict(extra="forbid")

    order_reference: Annotated[str, StringConstraints(pattern=ORDER_REFERENCE_PATTERN)]


class CheckoutOut(BaseModel):
    """The answer to a checkout request.

    Attributes:
        provider: The provider that produced the session.
        order_reference: The order the session is for.
        checkout_url: Where to send the payer, or ``None``.
        live: ``True`` only when real money can move.
    """

    provider: str
    order_reference: str
    checkout_url: str | None
    live: bool


class WebhookOut(BaseModel):
    """The answer to a provider notification.

    Attributes:
        accepted: The notification was parsed and trusted by the provider adapter.
        provider: The provider that parsed it.
        live: ``True`` only when the notification describes real money.
        recorded: Whether a booking, a plan or a business's payment readiness changed because of it.
    """

    accepted: bool
    provider: str
    live: bool
    recorded: bool = False


def resolve_environment(environ: Mapping[str, str]) -> str:
    """Read and validate ``APP_ENV``.

    Args:
        environ: The mapping to read.

    Returns:
        ``"production"``, ``"development"`` or ``"test"``. An absent or empty value means
        ``"production"``, so that a missing setting can never loosen security.

    Raises:
        ApiConfigError: If the value is anything else.
    """
    value = environ.get(APP_ENV_VAR, "").strip().lower() or "production"
    if value not in ENVIRONMENTS:
        raise ApiConfigError(f"{APP_ENV_VAR} must be one of: {', '.join(ENVIRONMENTS)}.")
    return value


def resolve_metrics_token(environ: Mapping[str, str], name: str = METRICS_TOKEN_ENV) -> str | None:
    """Read and validate a bearer token, by default ``METRICS_TOKEN``.

    Args:
        environ: The mapping to read.
        name: The variable to read.

    Returns:
        The token with surrounding whitespace removed, or ``None`` if absent or blank.

    Raises:
        ApiConfigError: If a nonblank token is shorter than 32 characters after trimming.
    """
    token = environ.get(name, "").strip()
    if not token:
        return None
    if len(token) < MIN_METRICS_TOKEN_LENGTH:
        raise ApiConfigError(f"{name} must be at least {MIN_METRICS_TOKEN_LENGTH} characters.")
    return token


def bearer_matches(authorization: str | None, token: str) -> bool:
    """Compare a request's bearer token with the expected one in constant time.

    Args:
        authorization: The ``Authorization`` request header, if any.
        token: The expected token.

    Returns:
        ``True`` only when the header is ``Bearer <token>``.
    """
    supplied = authorization[7:] if authorization and authorization.startswith("Bearer ") else ""
    return hmac.compare_digest(supplied.encode(), token.encode())


def build_registry(environment: str, extra: list[PaymentProvider] | None = None) -> PaymentRegistry:
    """Choose the payment providers for an environment.

    Args:
        environment: The value returned by :func:`resolve_environment`.
        extra: Configured providers that verify their notifications, such as Stripe.

    Returns:
        A registry holding Paymob everywhere, the extra providers, and the stub only outside production.
        The stub accepts unsigned notifications, so it is never registered in production.
    """
    providers: list[PaymentProvider] = [PaymobProvider(), *(extra or [])]
    if environment != "production":
        providers.append(StubProvider())
    return PaymentRegistry(providers)


def database_from_environment(environ: Mapping[str, str]) -> Database | None:
    """Build the database boundary, or report that it is not configured.

    A missing or unsafe configuration does not stop the API from starting. Liveness stays up and
    readiness reports ``not_ready``. The API must be rebuilt after correcting the configuration.

    Args:
        environ: The mapping to read.

    Returns:
        The database boundary, or ``None`` if its configuration is absent or unsafe. No connection is
        opened here.
    """
    try:
        return Database(DatabaseSettings.from_env(environ))
    except DatabaseConfigError as exc:
        LOGGER.error("database is not configured: %s", exc)
        return None


def create_api(
    environ: Mapping[str, str] | None = None,
    database: ReadinessProbe | None = None,
    bookings: BookingBackend | None = None,
    owners: owner_routes.OwnerBackend | None = None,
    verifier: TokenVerifier | None = None,
    manage: manage_routes.ManageBackend | None = None,
    payments: PaymentsBackend | None = None,
    billing: BillingBackend | None = None,
    reminders: ReminderBackend | None = None,
    looks: look_routes.LookBackend | None = None,
    teams: team_routes.TeamBackend | None = None,
    trials: TrialBackend | None = None,
    caps: CapService | None = None,
    google: google_routes.GoogleBackend | None = None,
) -> FastAPI:
    """Build the API application.

    Args:
        environ: The configuration mapping. ``None`` means the process environment.
        database: The database boundary to use. ``None`` means build it from ``environ``.
        bookings: The booking service to use. ``None`` means build it on the database boundary when
            that is a real :class:`postgres.Database`; otherwise the booking routes answer 503.
        owners: The owner service to use. ``None`` means build it the same way as ``bookings``.
        verifier: The sign-in token verifier. ``None`` means build it from ``SUPABASE_URL``; without
            that variable the owner routes answer 503.
        manage: The manage-link service. ``None`` means build it the same way as ``bookings``.
        payments: The payment service. ``None`` means build it from the Stripe settings and
            ``PUBLIC_SITE_URL`` on a real database; without them online payments are not offered.
        billing: The plan billing service. ``None`` means build it the same way, when the billing webhook
            secret is also set; without it paid plans are not offered.
        reminders: The reminder service. ``None`` means build it on a real database. The route exists only
            when ``REMINDERS_TOKEN`` is set.
        looks: The booking page look service. ``None`` means build it on a real database; without one the look
            routes answer 503.
        teams: The team service. ``None`` means build it on a real database; without one the team routes answer 503.
        caps: The email cap service. ``None`` means build it on a real database. The routes exist only when
            ``PLATFORM_ADMIN_TOKEN`` is set.
        google: The Google connection service. ``None`` means build it on a real database; without the Google
            settings and ``PUBLIC_SITE_URL`` it reports that connecting is unavailable.

    Returns:
        The FastAPI application. The database boundary, or ``None``, is stored on
        ``app.state.database`` so that the root application can close it at shutdown.

    Raises:
        ApiConfigError: If ``APP_ENV``, ``METRICS_TOKEN`` or ``REMINDERS_TOKEN`` is invalid, or
            ``BOOKING_PAGES_URL`` is set without ``PUBLIC_SITE_URL``: payment notifications are recorded only when
            ``PUBLIC_SITE_URL`` is set, so customers could otherwise pay for bookings that are never confirmed.
            For the same reason, if the Stripe settings are present without ``PUBLIC_SITE_URL``.
        booking.notify.NotifyConfigError: If ``BOOKING_PAGES_URL`` is set and ``PUBLIC_SITE_URL`` is not an
            ``https://`` URL.
        api.auth.AuthConfigError: If ``SUPABASE_URL`` is set but invalid.
        mail.MailConfigError: If ``RESEND_API_KEY`` is set without a valid ``EMAIL_FROM``.
        booking.notify.NotifyConfigError: If ``PUBLIC_SITE_URL`` is set but invalid.
        api.alerts.AlertConfigError: If ``ALERT_EMAIL`` is set but is not an email address.
        payments.stripe.StripeConfigError: If the Stripe settings are incomplete, live or malformed.
        booking.google.GoogleConfigError: If the Google settings are incomplete or a key is malformed.
    """
    env = os.environ if environ is None else environ
    environment = resolve_environment(env)
    site_host = urllib.parse.urlparse(env.get(SITE_URL_ENV, "").strip()).hostname
    install_alerts(env, f"{environment} {site_host}" if site_host else environment, mailer_from_environment)
    metrics_token = resolve_metrics_token(env)
    reminders_token = resolve_metrics_token(env, REMINDERS_TOKEN_ENV)
    admin_token = resolve_metrics_token(env, ADMIN_TOKEN_ENV)
    if env.get(PAGES_URL_ENV, "").strip() and site_url_from_environment(env) is None:
        raise ApiConfigError(f"{PAGES_URL_ENV} needs {SITE_URL_ENV} to be set as well.")
    stripe_provider = stripe_from_environment(env)
    if stripe_provider is not None and site_url_from_environment(env) is None:
        raise ApiConfigError(f"The Stripe settings need {SITE_URL_ENV} to be set as well.")
    google_setup = google_from_environment(env)
    registry = build_registry(environment, [stripe_provider] if stripe_provider is not None else None)
    probe = database if database is not None else database_from_environment(env)
    metrics = Metrics(API_VERSION)

    api = FastAPI(
        title="Platform API",
        version=API_VERSION,
        docs_url=None,
        redoc_url=None,
        openapi_url="/openapi.json" if environment == "development" else None,
    )
    api.state.database = probe
    api.state.environment = environment
    if isinstance(probe, Database):
        site_url = site_url_from_environment(env)
        pages_url = site_url_from_environment(env, PAGES_URL_ENV)
        links = CustomerLinks(base=pages_url, pages=True) if pages_url else site_url
        notifier = Notifier(probe, mailer_from_environment(env), links, sender_domain(env))
        refunds = {stripe_provider.name: stripe_provider} if stripe_provider is not None else {}
        if bookings is None:
            bookings = BookingService(probe, notifier=notifier, payments=stripe_provider, site_url=links)
        if payments is None and stripe_provider is not None and site_url is not None:
            payments = PaymentService(probe, stripe_provider, site_url, notifier=notifier, refunds=refunds)
        if billing is None and stripe_provider is not None and stripe_provider.bills_plans and site_url is not None:
            billing = BillingService(probe, stripe_provider, site_url)
        if owners is None:
            owners = OwnerService(probe, notifier=notifier, refunds=refunds, payments=stripe_provider, site_url=links)
        if manage is None:
            manage = ManageService(probe, notifier=notifier, refunds=refunds)
        if reminders is None:
            reminders = ReminderService(probe, notifier)
        if trials is None:
            trials = TrialNoticeService(probe, notifier, site_url)
        if looks is None:
            looks = LookService(probe)
        if teams is None:
            teams = TeamService(probe, notifier, site_url)
        if caps is None:
            caps = CapService(probe)
        if google is None:
            google = GoogleConnectionService(probe, google_setup, site_url)
    if verifier is None:
        verifier = verifier_from_environment(env)
    api.include_router(build_router(lambda: bookings))
    api.include_router(
        owner_routes.build_router(
            lambda: verifier,
            lambda: owners,
            lambda: payments,
            lambda: billing,
            lambda: looks,
            lambda: teams,
            lambda: google,
        )
    )
    api.include_router(look_routes.build_public_router(lambda: looks))
    api.include_router(manage_routes.build_router(lambda: manage))

    @api.middleware("http")
    async def count_responses(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        """Count responses returned by the next handler for ``/metrics``.

        Exceptions from the next handler propagate without incrementing the counter.

        Args:
            request: The incoming request.
            call_next: The next handler in the chain.

        Returns:
            The response, unchanged.
        """
        response = await call_next(request)
        metrics.record_response(response.status_code)
        return response

    @api.exception_handler(RequestValidationError)
    async def on_invalid_request(request: Request, exc: RequestValidationError) -> JSONResponse:
        """Answer an invalid request without echoing what was sent.

        Args:
            request: The incoming request.
            exc: The validation failure.

        Returns:
            A 422 response naming each field and the kind of problem, never the submitted value.
        """
        problems = [
            {
                "field": ".".join(str(part) for part in error["loc"][1:])[:64],
                "problem": str(error["type"]),
            }
            for error in exc.errors()[:10]
        ]
        return JSONResponse(
            {"detail": "The request is not valid.", "problems": problems},
            status_code=422,
        )

    def provider_for(name: str) -> PaymentProvider:
        """Look up a provider, turning an unknown name into a 404.

        Args:
            name: The provider name from the request path.

        Returns:
            The registered adapter.

        Raises:
            HTTPException: 404 if no provider has that name in this environment.
        """
        try:
            return registry.get(name)
        except UnknownProviderError:
            raise HTTPException(status_code=404, detail="Unknown payment provider.") from None

    def no_handler(event: PaymentEvent) -> HTTPException:
        """Log that a verified notification has nothing to process it, and build the answer that gets it sent again.

        The log line names the provider and the kind of notification, and nothing from its contents.

        Args:
            event: The verified notification.

        Returns:
            A 503, so that the provider keeps the notification and retries.
        """
        LOGGER.error(
            "payment notification has no handler provider=%s kind=%s live=%s",
            event.provider,
            type(event).__name__,
            event.live,
        )
        return HTTPException(status_code=503, detail="Try again later.")

    @api.get("/health", response_model=StatusOut)
    def health() -> StatusOut:
        """Report process liveness.

        Returns:
            ``{"status": "ok"}``. It touches no database, no provider and no website.
        """
        return StatusOut(status="ok")

    @api.get("/health/ready", response_model=StatusOut)
    def ready(response: Response) -> StatusOut:
        """Report whether required infrastructure is usable.

        Args:
            response: Used to set the 503 status when not ready.

        Returns:
            ``{"status": "ready"}`` with 200 if the probe reports healthy, or
            ``{"status": "not_ready"}`` with 503 if it is absent or reports unhealthy.

        Raises:
            Exception: Errors from the probe propagate to the application error handler.
        """
        if probe is not None and probe.is_healthy():
            return StatusOut(status="ready")
        response.status_code = 503
        return StatusOut(status="not_ready")

    @api.get("/metrics", response_class=PlainTextResponse)
    def metrics_endpoint(
        authorization: Annotated[str | None, Header()] = None,
    ) -> PlainTextResponse:
        """Expose operational metrics.

        Outside production the endpoint is open. In production it does not exist unless
        ``METRICS_TOKEN`` is set, and then it requires ``Authorization: Bearer <token>``.

        Args:
            authorization: The ``Authorization`` request header, if any.

        Returns:
            The metrics in Prometheus text format.

        Raises:
            HTTPException: 404 in production with no token configured. 401 when the token is missing
                or wrong.
        """
        if environment == "production":
            if metrics_token is None:
                raise HTTPException(status_code=404, detail="Not Found")
            if not bearer_matches(authorization, metrics_token):
                raise HTTPException(
                    status_code=401,
                    detail="Unauthorized",
                    headers={"WWW-Authenticate": "Bearer"},
                )
        return PlainTextResponse(metrics.render(), media_type=METRICS_MEDIA_TYPE)

    @api.post("/internal/reminders/run", response_model=ReminderRunOut)
    def run_reminders(authorization: Annotated[str | None, Header()] = None) -> ReminderRunOut:
        """Send the reminder emails that are due, release unpaid payment links, then send the trial emails.

        Args:
            authorization: The ``Authorization`` request header, if any.

        Returns:
            Counts of what the run did. A failure of the trial emails is logged and does not fail the run.

        Raises:
            HTTPException: 404 when ``REMINDERS_TOKEN`` is not set. 401 when the token is missing or wrong.
                503 when there is no database, or it cannot be reached.
        """
        if reminders_token is None:
            raise HTTPException(status_code=404, detail="Not Found")
        if not bearer_matches(authorization, reminders_token):
            raise HTTPException(status_code=401, detail="Unauthorized", headers={"WWW-Authenticate": "Bearer"})
        if reminders is None:
            raise HTTPException(status_code=503, detail="Try again later.")
        try:
            reminded = reminders.run()
        except DatabaseUnavailableError:
            raise HTTPException(status_code=503, detail="Try again later.") from None
        told: TrialRunResult | None = None
        if trials is not None:
            try:
                told = trials.run()
            except Exception as exc:  # noqa: BLE001 (the reminders have run; the next run tries the trial emails again)
                LOGGER.warning("trial email run failed (%s)", type(exc).__name__)
        return ReminderRunOut(**reminded.model_dump(), trials=told)

    def check_admin(authorization: str | None) -> CapService:
        """Let a request through only if it carries the platform-admin token, and return the cap service.

        Args:
            authorization: The ``Authorization`` request header, if any.

        Returns:
            The cap service.

        Raises:
            HTTPException: 404 when ``PLATFORM_ADMIN_TOKEN`` is not set. 401 when the token is missing or wrong.
                503 when there is no database.
        """
        if admin_token is None:
            raise HTTPException(status_code=404, detail="Not Found")
        if not bearer_matches(authorization, admin_token):
            raise HTTPException(status_code=401, detail="Unauthorized", headers={"WWW-Authenticate": "Bearer"})
        if caps is None:
            raise HTTPException(status_code=503, detail="Try again later.")
        return caps

    @api.get("/internal/email-caps", response_model=list[CapLimit])
    def get_email_caps(authorization: Annotated[str | None, Header()] = None) -> list[CapLimit]:
        """List the monthly customer email cap of each plan.

        Args:
            authorization: The ``Authorization`` request header, if any.

        Returns:
            The caps.

        Raises:
            HTTPException: See :func:`check_admin`; 503 when the database cannot be reached.
        """
        service = check_admin(authorization)
        try:
            return service.limits()
        except DatabaseUnavailableError:
            raise HTTPException(status_code=503, detail="Try again later.") from None

    @api.put("/internal/email-caps/{plan}", response_model=CapLimit)
    def put_email_cap(plan: Plan, body: CapBody, authorization: Annotated[str | None, Header()] = None) -> CapLimit:
        """Set the monthly customer email cap of one plan. It applies from the next email sent.

        Args:
            plan: ``free``, ``starter`` or ``pro``.
            body: The new cap.
            authorization: The ``Authorization`` request header, if any.

        Returns:
            The cap as stored.

        Raises:
            HTTPException: See :func:`check_admin`; 503 when the database cannot be reached.
        """
        service = check_admin(authorization)
        try:
            return service.set_limit(plan, body.monthly_limit)
        except DatabaseUnavailableError:
            raise HTTPException(status_code=503, detail="Try again later.") from None

    @api.post("/payments/{provider}/checkout", response_model=CheckoutOut)
    def checkout(provider: ProviderName, body: CheckoutBody) -> CheckoutOut:
        """Start a checkout through a provider.

        Args:
            provider: The provider name from the path.
            body: The order reference. No amount is accepted.

        Returns:
            The provider's checkout session.

        Raises:
            HTTPException: 404 for an unknown provider. 501 when the provider is not live.
        """
        adapter = provider_for(provider)
        try:
            session = adapter.create_checkout(body.order_reference)
        except ProviderNotLiveError:
            raise HTTPException(status_code=501, detail="This payment provider is not live.") from None
        return CheckoutOut(
            provider=session.provider,
            order_reference=session.order_reference,
            checkout_url=session.checkout_url,
            live=session.live,
        )

    @api.post(
        "/payments/{provider}/webhook",
        response_model=WebhookOut,
        status_code=202,
    )
    async def webhook(provider: ProviderName, request: Request) -> WebhookOut:
        """Receive a provider notification and hand it to the provider adapter.

        Args:
            provider: The provider name from the path.
            request: The raw request. The adapter receives the exact bytes and the headers.

        Returns:
            Confirmation that the adapter accepted the notification, and whether a booking changed.

        Raises:
            HTTPException: 404 for an unknown provider. 501 when the provider is not live. 400 when the
               adapter rejects the notification. 503 when the database is unreachable, the provider cannot be
               asked for a subscription's or a payment account's current state, or a verified Stripe notification
               has no service to process it, so the provider retries.
        """
        adapter = provider_for(provider)
        headers = {name.lower(): value for name, value in request.headers.items()}
        try:
            event = adapter.parse_webhook(headers, await request.body())
        except ProviderNotLiveError:
            raise HTTPException(status_code=501, detail="This payment provider is not live.") from None
        except WebhookRejectedError:
            raise HTTPException(status_code=400, detail="Webhook rejected.") from None
        recorded = False
        is_stripe = stripe_provider is not None and event.provider == stripe_provider.name
        try:
            if is_stripe and isinstance(event, SubscriptionEvent):
                if billing is None:
                    raise no_handler(event)
                recorded = billing.record(event)
            elif is_stripe and isinstance(event, BookingPaymentEvent):
                if payments is None:
                    raise no_handler(event)
                recorded = payments.record(event)
            elif is_stripe and isinstance(event, AccountEvent):
                if payments is None:
                    raise no_handler(event)
                recorded = payments.refresh_account(event)
        except (DatabaseUnavailableError, ProviderUnavailableError):
            raise HTTPException(status_code=503, detail="Try again later.") from None
        LOGGER.info(
            "payment notification accepted provider=%s live=%s status=%s recorded=%s",
            event.provider,
            event.live,
            event.status,
            recorded,
        )
        return WebhookOut(accepted=True, provider=event.provider, live=event.live, recorded=recorded)

    return api
