"""The monthly cap on customer emails, per plan.

Every customer email that is sent counts against its business for the calendar month (UTC). The platform owner sets
the cap for each plan. A business's limit is the cap of the plan it is on, or of the plan it is trying while a trial
runs. Reaching 80 percent, and reaching the limit, each send the business's owner one warning a month. Only
reminders stop at the limit (:data:`UNDER_CAP_SQL`, used by ``booking.reminders``); every other email is always sent.
"""

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from contracts import Plan
from postgres import Database, set_business

NEAR_PERCENT = 80
"""The share of the limit, in percent, at which the owner is first warned."""

LIMIT_SQL = (
    "(SELECT c.monthly_limit FROM email_caps c WHERE c.plan = "
    "CASE WHEN z.plan = 'free' AND z.trial_plan IS NOT NULL AND z.trial_ends_at > now() THEN z.trial_plan "
    "ELSE z.plan END)"
)
"""SQL for a business's limit, for a row of ``businesses`` named ``z``. ``NULL`` when its plan has no cap row."""

UNDER_CAP_SQL = (
    "NOT COALESCE(COALESCE((SELECT u.sent FROM email_usage u WHERE u.business_id = z.id "
    "AND u.month = date_trunc('month', now() AT TIME ZONE 'UTC')::date), 0) "
    f">= {LIMIT_SQL}, false)"
)
"""SQL that is true while a business (``z``) has not used up this month's emails. Used to hold reminders back.

A business with no usage row has sent nothing, so a cap of 0 holds it too. A plan with no cap row holds nothing.
"""

_COUNT = (
    "INSERT INTO email_usage (business_id, month, sent) "
    "VALUES (%s, date_trunc('month', now() AT TIME ZONE 'UTC')::date, 1) "
    "ON CONFLICT (business_id, month) DO UPDATE SET sent = email_usage.sent + 1 "
    f"RETURNING sent, (SELECT {LIMIT_SQL} FROM businesses z WHERE z.id = email_usage.business_id)"
)
"""Count one email and read back the month's total and the business's limit."""

Crossing = Literal["near", "reached"]
"""A warning an owner is due: ``near`` at 80 percent, ``reached`` at the limit."""


class CapLimit(BaseModel):
    """One plan's cap.

    Attributes:
        plan: The plan.
        monthly_limit: Customer emails a business on it may send in a month.
    """

    model_config = ConfigDict(extra="forbid")

    plan: Plan
    monthly_limit: int = Field(ge=0, le=1_000_000)


class EmailUsage(BaseModel):
    """What a business has used of this month's customer emails.

    Attributes:
        sent: Customer emails sent this calendar month (UTC).
        limit: The month's limit, or ``None`` when its plan has no cap.
        state: ``ok``, ``near`` from 80 percent, or ``reached`` once reminders are held back.
        held: Day reminders due now that are being held back by the limit. ``0`` unless the state is ``reached``.
    """

    model_config = ConfigDict(extra="forbid")

    sent: int = Field(ge=0)
    limit: int | None
    state: Literal["ok", "near", "reached"]
    held: int = Field(default=0, ge=0)


HELD_LEAD_HOURS = 24
"""How long before the start the day reminder is due. Equals ``booking.reminders.REMINDER_LEAD`` (a test checks)."""

HELD_MAX_ATTEMPTS = 3
"""Equals ``booking.reminders.MAX_ATTEMPTS`` (a test checks)."""

_HELD = (
    "SELECT count(*) FROM bookings b JOIN businesses z ON z.id = b.business_id "
    "WHERE b.business_id = %s AND z.reminder_day_enabled AND b.status = 'confirmed' AND b.starts_at > now() "
    f"AND b.starts_at <= now() + interval '{HELD_LEAD_HOURS} hours' "
    f"AND b.starts_at - interval '{HELD_LEAD_HOURS} hours' >= COALESCE(b.moved_at, b.created_at) "
    f"AND b.reminder_starts_at IS DISTINCT FROM b.starts_at AND b.reminder_attempts < {HELD_MAX_ATTEMPTS}"
)
"""Count the day reminders that are due now and would be sent but for the limit. Reads only."""

_USAGE = (
    "SELECT COALESCE((SELECT u.sent FROM email_usage u WHERE u.business_id = z.id "
    "AND u.month = date_trunc('month', now() AT TIME ZONE 'UTC')::date), 0), "
    f"{LIMIT_SQL} FROM businesses z WHERE z.id = %s"
)
"""Read this month's count and the business's limit, changing nothing."""


def read_usage(connection: Any, business_id: str) -> EmailUsage:
    """Read what a business has used of this month's customer emails.

    Args:
        connection: An open database connection.
        business_id: The business.

    Returns:
        The count, the limit and where the count stands against it.
    """
    row: Any = connection.execute(_USAGE, (business_id,)).fetchone()
    sent, limit = int(row[0]), None if row[1] is None else int(row[1])
    state: Literal["ok", "near", "reached"] = "ok"
    if limit is not None and sent >= limit:
        state = "reached"
    elif limit is not None and sent * 100 >= limit * NEAR_PERCENT:
        state = "near"
    held = 0
    if state == "reached":
        held = int(connection.execute(_HELD, (business_id,)).fetchone()[0])
    return EmailUsage(sent=sent, limit=limit, state=state, held=held)


class CapService:
    """Reads and changes the caps, and counts sent emails."""

    def __init__(self, database: Database) -> None:
        """Create the service. Performs no I/O.

        Args:
            database: The database boundary.
        """
        self._database = database

    def limits(self) -> list[CapLimit]:
        """List every plan's cap.

        Returns:
            The caps, in plan order.

        Raises:
            postgres.DatabaseUnavailableError: If the database cannot be reached.
        """
        with self._database.connection() as connection:
            rows = connection.execute(
                "SELECT plan, monthly_limit FROM email_caps ORDER BY CASE plan WHEN 'free' THEN 0 WHEN 'starter' "
                "THEN 1 ELSE 2 END"
            ).fetchall()
        return [CapLimit(plan=row[0], monthly_limit=row[1]) for row in rows]

    def set_limit(self, plan: Plan, monthly_limit: int) -> CapLimit:
        """Change one plan's cap. It applies from the next email sent.

        Args:
            plan: The plan.
            monthly_limit: The new cap.

        Returns:
            The cap as stored.

        Raises:
            postgres.DatabaseUnavailableError: If the database cannot be reached.
        """
        checked = CapLimit(plan=plan, monthly_limit=monthly_limit)
        with self._database.connection() as connection:
            connection.execute(
                "UPDATE email_caps SET monthly_limit = %s, updated_at = now() WHERE plan = %s",
                (checked.monthly_limit, checked.plan),
            )
        return checked


def count_sent(database: Database, business_id: str) -> list[tuple[Crossing, int, int]]:
    """Count one sent customer email, and work out which warnings are newly due.

    A warning is returned once a month: the flag is set in the same step that returns it, so two emails sent at the
    same moment cannot both bring it back.

    Args:
        database: The database boundary.
        business_id: The business.

    Returns:
        ``(warning, sent, limit)`` for each new warning, ``near`` before ``reached``. Empty when the business has no
        limit or has not crossed a line.

    Raises:
        postgres.DatabaseUnavailableError: If the database cannot be reached.
    """
    due: list[tuple[Crossing, int, int]] = []
    with database.connection() as connection:
        set_business(connection, business_id)
        row: Any = connection.execute(_COUNT, (business_id,)).fetchone()
        sent, limit = int(row[0]), row[1]
        if limit is None:
            return due
        month = "date_trunc('month', now() AT TIME ZONE 'UTC')::date"
        for name, column, crossed in (
            ("near", "warned_near", sent * 100 >= int(limit) * NEAR_PERCENT),
            ("reached", "warned_reached", sent >= int(limit)),
        ):
            if not crossed:
                continue
            flagged = connection.execute(
                f"UPDATE email_usage SET {column} = true WHERE business_id = %s AND month = {month} "
                f"AND NOT {column} RETURNING 1",
                (business_id,),
            ).fetchone()
            if flagged is not None:
                due.append((name, sent, int(limit)))  # type: ignore[arg-type]
    return due
