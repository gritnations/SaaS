"""Tests for the error alert emails in :mod:`api.alerts`."""

import logging
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import pytest

from api.alerts import (
    DAILY_CAP,
    REPEAT_SECONDS,
    RETRY_SECONDS,
    AlertConfigError,
    AlertHandler,
    alert_address,
    install_alerts,
)
from api.main import create_api
from mail import Mailer, MailError, Message

TO = "alerts@example.com"


class FakeMailer:
    """Records the messages it is asked to send, and can fail.

    Attributes:
        sent: Every message sent.
        fail: Whether sending raises :class:`MailError`.
    """

    def __init__(self, fail: bool = False) -> None:
        """Create the fake.

        Args:
            fail: Whether sending fails.
        """
        self.sent: list[Message] = []
        self.fail = fail

    def send(self, message: Message) -> str:
        """Record a message, or fail.

        Args:
            message: The email.

        Returns:
            A fixed identifier.

        Raises:
            MailError: If :attr:`fail` is set.
        """
        if self.fail:
            raise MailError("provider unreachable (URLError)")
        self.sent.append(message)
        return "id"


class Clock:
    """A clock the test moves by hand.

    Attributes:
        now: The current time.
    """

    def __init__(self) -> None:
        """Start at a fixed time."""
        self.now = datetime(2026, 12, 4, 9, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        """Give the current time.

        Returns:
            :attr:`now`.
        """
        return self.now


@pytest.fixture
def logger() -> Iterator[logging.Logger]:
    """Give a logger that reaches only the handlers a test attaches to it.

    Yields:
        The logger.
    """
    log = logging.getLogger("tests.alerts")
    log.propagate = False
    yield log
    log.handlers.clear()
    log.propagate = True


def attach(log: logging.Logger, mailer: FakeMailer, clock: Clock) -> AlertHandler:
    """Attach an alert handler to a logger.

    Args:
        log: The logger.
        mailer: The fake mailer.
        clock: The clock.

    Returns:
        The handler.
    """
    handler = AlertHandler(mailer, TO, "test", clock)
    log.addHandler(handler)
    return handler


def test_an_error_is_emailed_with_its_message_and_no_traceback(logger: logging.Logger) -> None:
    """An error becomes one email naming the source, the logger and the message; the traceback stays out."""
    mailer = FakeMailer()
    attach(logger, mailer, Clock())
    try:
        raise ValueError("secret detail in the exception")
    except ValueError:
        logger.exception("payment amount or currency does not match reference=%s", "ABC123")
    assert len(mailer.sent) == 1
    message = mailer.sent[0]
    assert message.to == TO
    assert message.subject == "[test] Error: tests.alerts"
    assert "payment amount or currency does not match reference=ABC123" in message.text
    assert "secret detail" not in message.text and "Traceback" not in message.text


def test_warnings_are_not_emailed(logger: logging.Logger) -> None:
    """Only error-level records send an alert."""
    mailer = FakeMailer()
    attach(logger, mailer, Clock())
    logger.warning("email to customer failed")
    assert mailer.sent == []


def test_the_same_error_is_held_back_within_the_repeat_window(logger: logging.Logger) -> None:
    """A repeat of the same template within the window sends nothing; after it, it sends again. A different
    error is not held back."""
    mailer, clock = FakeMailer(), Clock()
    attach(logger, mailer, clock)
    logger.error("stripe %s failed", "create account")
    logger.error("stripe %s failed", "retrieve account")
    assert len(mailer.sent) == 1
    logger.error("database is not configured")
    assert len(mailer.sent) == 2
    clock.now += timedelta(seconds=REPEAT_SECONDS)
    logger.error("stripe %s failed", "create account")
    assert len(mailer.sent) == 3


def test_no_more_than_the_daily_cap_is_sent(logger: logging.Logger) -> None:
    """Distinct errors stop at the cap for the day and start again the next UTC day."""
    mailer, clock = FakeMailer(), Clock()
    attach(logger, mailer, clock)
    for number in range(DAILY_CAP + 5):
        logger.error(f"error number {number}")
    assert len(mailer.sent) == DAILY_CAP
    clock.now += timedelta(days=1)
    logger.error("a new day")
    assert len(mailer.sent) == DAILY_CAP + 1


def test_a_send_failure_is_swallowed(logger: logging.Logger) -> None:
    """When the mailer fails, logging the error neither raises nor logs anything further."""
    mailer = FakeMailer(fail=True)
    attach(logger, mailer, Clock())
    logger.error("database is not configured")
    assert mailer.sent == []


def test_a_failed_send_tries_again_after_the_retry_wait(logger: logging.Logger) -> None:
    """After a failed send the same error waits only the retry time, not the full repeat window."""
    mailer, clock = FakeMailer(fail=True), Clock()
    attach(logger, mailer, clock)
    logger.error("database is not configured")
    mailer.fail = False
    clock.now += timedelta(seconds=RETRY_SECONDS - 1)
    logger.error("database is not configured")
    assert mailer.sent == []
    clock.now += timedelta(seconds=1)
    logger.error("database is not configured")
    assert len(mailer.sent) == 1
    logger.error("database is not configured")
    assert len(mailer.sent) == 1


def test_the_alert_address_is_optional_and_checked() -> None:
    """No address means no alerts; a value that is not an address is refused at start-up."""
    assert alert_address({}) is None
    assert alert_address({"ALERT_EMAIL": f" {TO} "}) == TO
    with pytest.raises(AlertConfigError):
        alert_address({"ALERT_EMAIL": "not an address"})


def test_installing_twice_leaves_one_handler_and_removing_works() -> None:
    """Each install replaces the previous handler; without an address or a mailer, none is left."""
    root = logging.getLogger()
    mailer = FakeMailer()

    def factory(environ: object, timeout: float) -> Mailer:
        """Give the fake mailer.

        Args:
            environ: Unused.
            timeout: Unused.

        Returns:
            The fake.
        """
        return mailer

    try:
        install_alerts({"ALERT_EMAIL": TO}, "test", factory)
        install_alerts({"ALERT_EMAIL": TO}, "test", factory)
        assert sum(isinstance(h, AlertHandler) for h in root.handlers) == 1
        assert install_alerts({"ALERT_EMAIL": TO}, "test", lambda environ, timeout: None) is None
        assert not any(isinstance(h, AlertHandler) for h in root.handlers)
        install_alerts({"ALERT_EMAIL": TO}, "test", factory)
        assert install_alerts({}, "test", factory) is None
        assert not any(isinstance(h, AlertHandler) for h in root.handlers)
    finally:
        for handler in [h for h in root.handlers if isinstance(h, AlertHandler)]:
            root.removeHandler(handler)


def test_the_api_installs_alerts_only_when_configured() -> None:
    """Building the API with an address and a mail key installs one handler; without the address it removes
    it. Nothing is sent while building."""
    root = logging.getLogger()
    environ = {
        "APP_ENV": "test",
        "ALERT_EMAIL": TO,
        "RESEND_API_KEY": "re_test_placeholder",
        "EMAIL_FROM": "Alerts <alerts@mail.example.com>",
        "PUBLIC_SITE_URL": "https://book.example.com",
    }
    try:
        create_api(environ)
        handlers = [h for h in root.handlers if isinstance(h, AlertHandler)]
        assert len(handlers) == 1
        create_api({"APP_ENV": "test"})
        assert not any(isinstance(h, AlertHandler) for h in root.handlers)
        with pytest.raises(AlertConfigError):
            create_api({"APP_ENV": "test", "ALERT_EMAIL": "nope"})
    finally:
        for handler in [h for h in root.handlers if isinstance(h, AlertHandler)]:
            root.removeHandler(handler)
