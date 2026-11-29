"""Emails to a business's owner about its trial: that it started, that it is ending, and that it has ended.

The clock that runs the reminders calls this too. Each run:

1. claims the emails that are due, in one statement per kind that never claims the same email twice, even when two
   runs overlap;
2. builds and sends each through :class:`booking.notify.Notifier`, and records when the email provider accepted it;
3. clears the claim of each one whose send failed, so a later run tries again, up to :data:`MAX_ATTEMPTS`.

Only a business on the free plan with a trial is written to; one that has taken a paid plan hears nothing more.
    * ``started``: while the trial runs, in the first day after the business was created.
    * ``ending``: while the trial runs and ends within :data:`ENDING_LEAD`.
    * ``ended``: from the end of the trial, for :data:`ENDED_WINDOW`, so that a long outage does not send old news.

The email goes to the owner's sign-in address, or to the business's contact email when none was recorded.

Delivery is at most once: a run that stops after claiming and before sending leaves that email unsent.
"""

import logging
from datetime import timedelta
from typing import Any, get_args

from pydantic import BaseModel, ConfigDict

from booking.notify import Notifier, TrialContext, TrialNotice, trial_message
from booking.owner import PLAN_PRICES
from postgres import Database

LOGGER = logging.getLogger(__name__)

STARTED_WINDOW = timedelta(hours=24)
"""How long after a business is created its "started" email may still be sent."""

ENDING_LEAD = timedelta(days=3)
"""How long before the end of a trial the "ending" email is sent."""

ENDED_WINDOW = timedelta(days=3)
"""How long after the end of a trial the "ended" email may still be sent."""

MAX_ATTEMPTS = 3
"""Sends tried for one email before it is left alone."""

BATCH_SIZE = 50
"""The most emails one run claims. Any left over are claimed by the next run."""

_DUE: dict[TrialNotice, str] = {
    "ended": "z.trial_ends_at <= now() AND z.trial_ends_at > now() - %(ended)s",
    "ending": "z.trial_ends_at > now() AND z.trial_ends_at <= now() + %(ending)s",
    "started": "z.trial_ends_at > now() AND z.created_at > now() - %(started)s",
}

_CLAIM: dict[TrialNotice, str] = {
    kind: (
        "INSERT INTO trial_notices (business_id, kind, claimed_at, attempts) "
        f"SELECT z.id, '{kind}', now(), 1 FROM businesses z "
        f"WHERE z.plan = 'free' AND z.trial_plan IS NOT NULL AND {due} "
        "AND NOT EXISTS (SELECT 1 FROM trial_notices n WHERE n.business_id = z.id "
        f"AND n.kind = '{kind}' AND (n.claimed_at IS NOT NULL OR n.attempts >= %(attempts)s)) "
        "ORDER BY z.trial_ends_at LIMIT %(limit)s "
        "ON CONFLICT (business_id, kind) DO UPDATE SET claimed_at = now(), attempts = trial_notices.attempts + 1 "
        "WHERE trial_notices.claimed_at IS NULL AND trial_notices.attempts < %(attempts)s "
        "RETURNING business_id::text"
    )
    for kind, due in _DUE.items()
}

_LOAD = (
    "SELECT name, time_zone, trial_plan, trial_ends_at, COALESCE(account_email, contact_email) FROM businesses "
    "WHERE id = %s AND plan = 'free' AND trial_plan IS NOT NULL AND trial_ends_at IS NOT NULL"
)

_SENT = "UPDATE trial_notices SET sent_at = now() WHERE business_id = %s AND kind = %s"
_RELEASE = "UPDATE trial_notices SET claimed_at = NULL WHERE business_id = %s AND kind = %s"


class TrialRunResult(BaseModel):
    """What one run of the trial emails did.

    Attributes:
        claimed: Emails claimed by this run.
        sent: Emails the provider accepted.
        skipped: Emails with no address to go to, or recorded as skipped because email is not configured.
        failed: Emails that failed and will be tried again, up to the attempt limit.
        dropped: Businesses that took a paid plan or went away before the send.
    """

    model_config = ConfigDict(extra="forbid")

    claimed: int = 0
    sent: int = 0
    skipped: int = 0
    failed: int = 0
    dropped: int = 0


class TrialNoticeService:
    """Claims due trial emails and sends them."""

    def __init__(self, database: Database, notifier: Notifier, owner_site: str | None) -> None:
        """Create the service. Performs no I/O.

        Args:
            database: The database boundary.
            notifier: Sends and records the emails.
            owner_site: Where the owner pages are, without a trailing slash, for the button to the Plan page.
                ``None`` leaves the button out.
        """
        self._database = database
        self._notifier = notifier
        self._owner_site = owner_site

    def run(self) -> TrialRunResult:
        """Send the trial emails that are due now, the most pressing kind first.

        Returns:
            Counts of what this run did.

        Raises:
            postgres.DatabaseUnavailableError: If the database cannot be reached to claim emails. Nothing is sent.
        """
        claimed: list[tuple[TrialNotice, str]] = []
        with self._database.connection() as connection:
            for kind in get_args(TrialNotice):
                rows = connection.execute(
                    _CLAIM[kind],
                    {
                        "started": STARTED_WINDOW,
                        "ending": ENDING_LEAD,
                        "ended": ENDED_WINDOW,
                        "attempts": MAX_ATTEMPTS,
                        "limit": BATCH_SIZE - len(claimed),
                    },
                ).fetchall()
                claimed += [(kind, str(row[0])) for row in rows]
        result = TrialRunResult(claimed=len(claimed))
        for kind, business_id in claimed:
            outcome = self._send(kind, business_id)
            setattr(result, outcome, getattr(result, outcome) + 1)
            if outcome == "sent":
                self._update(_SENT, "record", business_id, kind)
            elif outcome == "failed":
                self._update(_RELEASE, "release", business_id, kind)
        return result

    def _send(self, kind: TrialNotice, business_id: str) -> str:
        """Build and send one claimed email. Never raises.

        Args:
            kind: Which email.
            business_id: The business.

        Returns:
            ``sent``, ``skipped``, ``failed`` or ``dropped``.
        """
        try:
            with self._database.connection() as connection:
                row: Any = connection.execute(_LOAD, (business_id,)).fetchone()
            if row is None:
                return "dropped"
            name, time_zone, plan, ends_at, address = row
            if not address:
                return "skipped"
            plan_name, minor = PLAN_PRICES[plan]
            message = trial_message(
                TrialContext(
                    kind=kind,
                    business_name=name,
                    time_zone=time_zone,
                    plan=plan,
                    plan_name=plan_name,
                    price=f"£{minor / 100:.2f}".removesuffix(".00"),
                    ends_at=ends_at,
                    recipient=address,
                    owner_site=self._owner_site,
                )
            )
        except Exception as exc:  # noqa: BLE001 (stored details may be corrected before a later run)
            LOGGER.warning("trial email could not be built (%s)", type(exc).__name__)
            return "failed"
        return self._notifier.owner_notice(business_id, f"trial_{kind}", message)

    def _update(self, statement: str, purpose: str, business_id: str, kind: str) -> None:
        """Record a send, or clear a claim after a failed one. A failure here is not raised.

        Args:
            statement: :data:`_SENT` or :data:`_RELEASE`.
            purpose: ``record`` or ``release``, for the log.
            business_id: The business.
            kind: Which email.
        """
        try:
            with self._database.connection() as connection:
                connection.execute(statement, (business_id, kind))
        except Exception as exc:  # noqa: BLE001 (the email stays claimed and is not tried again)
            LOGGER.warning("trial email claim %s failed (%s)", purpose, type(exc).__name__)
