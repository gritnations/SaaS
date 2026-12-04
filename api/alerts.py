"""Email the team when the platform logs an error.

A logging handler on the root logger turns each error-level record into a short email to one address, set by
``ALERT_EMAIL``. Without it, or without a mailer, nothing is installed. The same error (the same logger and
message template) is emailed at most once per :data:`REPEAT_SECONDS`, and at most :data:`DAILY_CAP` alerts go
out per UTC day. An alert that fails to send still counts towards the day, but the same error may try again after
:data:`RETRY_SECONDS`, so a short mail outage neither loses the alert for long nor slows every failing request. Both limits are kept in memory, so each running copy of the server counts its own.

The email carries the logger name, the formatted message, the time and where it came from. Log messages in the
platform are written without secrets or customer details, and the traceback is never included. Sending is
synchronous with a short timeout, so the alert is not lost when a serverless instance is frozen after the
response. A failure to send is swallowed: an alert never breaks the request that logged the error, and never
logs an error of its own.
"""

import html
import logging
import threading
from collections.abc import Callable, Mapping
from datetime import UTC, date, datetime, timedelta

from pydantic import TypeAdapter, ValidationError

from mail import Address, Mailer, MailError, Message

ALERT_EMAIL_ENV = "ALERT_EMAIL"
"""The environment variable holding the address alerts go to."""

REPEAT_SECONDS = 30 * 60
"""The shortest time between two alerts for the same error."""

RETRY_SECONDS = 5 * 60
"""The shortest time before the same error tries again after its alert failed to send."""

DAILY_CAP = 20
"""The most alerts sent per UTC day by one running copy of the server."""

ALERT_TIMEOUT_SECONDS = 4.0
"""Network timeout for sending one alert."""

_ADDRESS: TypeAdapter[str] = TypeAdapter(Address)


class AlertConfigError(RuntimeError):
    """``ALERT_EMAIL`` is set but is not an email address."""


def alert_address(environ: Mapping[str, str]) -> str | None:
    """Read the alert address.

    Args:
        environ: The mapping to read.

    Returns:
        The address, or ``None`` when ``ALERT_EMAIL`` is not set.

    Raises:
        AlertConfigError: If it is set but is not an address.
    """
    value = environ.get(ALERT_EMAIL_ENV, "").strip()
    if not value:
        return None
    try:
        return _ADDRESS.validate_python(value)
    except ValidationError:
        raise AlertConfigError(f"{ALERT_EMAIL_ENV} must be an email address.") from None


class AlertHandler(logging.Handler):
    """A logging handler that emails error records, with a repeat window and a daily cap."""

    def __init__(
        self,
        mailer: Mailer,
        to: str,
        source: str,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        """Create the handler. Performs no I/O.

        Args:
            mailer: Sends the alert emails.
            to: The address alerts go to.
            source: Where the server runs, shown in each alert, for example ``production``.
            clock: The current time, replaceable in tests.
        """
        super().__init__(level=logging.ERROR)
        self._mailer = mailer
        self._to = to
        self._source = source
        self._clock = clock
        self._last_sent: dict[tuple[str, str], datetime] = {}
        self._day: date | None = None
        self._sent_today = 0
        self._guard = threading.Lock()
        self._local = threading.local()

    def _allowed(self, key: tuple[str, str], now: datetime) -> bool:
        """Decide whether an alert may go out now, and count it if so.

        Args:
            key: The error's logger name and message template.
            now: The current time.

        Returns:
            ``True`` when neither the repeat window nor the daily cap holds it back.
        """
        with self._guard:
            if self._day != now.date():
                self._day, self._sent_today = now.date(), 0
            last = self._last_sent.get(key)
            if last is not None and (now - last).total_seconds() < REPEAT_SECONDS:
                return False
            if self._sent_today >= DAILY_CAP:
                return False
            self._last_sent[key] = now
            self._sent_today += 1
            return True

    def _retry_sooner(self, key: tuple[str, str], failed_at: datetime) -> None:
        """Let an error whose alert failed to send try again after :data:`RETRY_SECONDS`.

        The attempt still counts towards the day's cap.

        Args:
            key: The error's logger name and message template.
            failed_at: When the attempt was made.
        """
        with self._guard:
            self._last_sent[key] = failed_at - timedelta(seconds=REPEAT_SECONDS - RETRY_SECONDS)

    def emit(self, record: logging.LogRecord) -> None:
        """Email the record if the limits allow it. Never raises and never logs.

        Args:
            record: The log record.
        """
        if getattr(self._local, "sending", False):
            return
        self._local.sending = True
        try:
            now = self._clock()
            if not self._allowed((record.name, str(record.msg)), now):
                return
            try:
                text = record.getMessage()
            except (TypeError, ValueError):
                text = str(record.msg)
            text = text[:2000]
            when = now.strftime("%Y-%m-%d %H:%M:%S UTC")
            body = f"Where: {self._source}\nWhen: {when}\nLogger: {record.name}\n\n{text}\n"
            message = Message(
                to=self._to,
                subject=f"[{self._source}] Error: {record.name}",
                html=f"<pre>{html.escape(body)}</pre>",
                text=body,
            )
            self._mailer.send(message)
        except (MailError, ValidationError, OSError):
            self._retry_sooner((record.name, str(record.msg)), now)
        finally:
            self._local.sending = False


def install_alerts(
    environ: Mapping[str, str], source: str, mailer_factory: Callable[[Mapping[str, str], float], Mailer | None]
) -> AlertHandler | None:
    """Replace any alert handler on the root logger with one built from the environment.

    Calling it again, as each app build does, never leaves two handlers in place.

    Args:
        environ: The mapping to read.
        source: Where the server runs, shown in each alert.
        mailer_factory: Builds the mailer from the environment with a timeout, or gives ``None``.

    Returns:
        The installed handler, or ``None`` when ``ALERT_EMAIL`` or the mailer is not configured.

    Raises:
        AlertConfigError: If ``ALERT_EMAIL`` is set but is not an address.
    """
    root = logging.getLogger()
    for handler in [h for h in root.handlers if isinstance(h, AlertHandler)]:
        root.removeHandler(handler)
    to = alert_address(environ)
    if to is None:
        return None
    mailer = mailer_factory(environ, ALERT_TIMEOUT_SECONDS)
    if mailer is None:
        return None
    handler = AlertHandler(mailer, to, source)
    root.addHandler(handler)
    return handler
