"""Tests for the held-reminders count in the email usage answer, with a stand-in connection and no database.

What these tests establish: the count is asked for only once a business has reached its limit, its figure is passed
through, and the hours and attempts the count uses are the ones the reminder run uses. What they do not establish:
that the count's SQL returns the right rows; ``test_reminders_postgres.py`` covers that on a real database.
"""

from typing import Any

from booking import reminders
from booking.caps import HELD_LEAD_HOURS, HELD_MAX_ATTEMPTS, EmailUsage, read_usage


class Row:
    """A fetched row.

    Attributes:
        row: The values.
    """

    def __init__(self, row: tuple[Any, ...]) -> None:
        """Hold the row.

        Args:
            row: The values.
        """
        self.row = row

    def fetchone(self) -> tuple[Any, ...]:
        """Return the row.

        Returns:
            The values.
        """
        return self.row


class Connection:
    """Answers the usage read, then the held count, and remembers what was asked.

    Attributes:
        statements: The SQL of each call.
    """

    def __init__(self, sent: int, limit: int | None, held: int) -> None:
        """Create the stand-in.

        Args:
            sent: This month's count.
            limit: The limit.
            held: What the held count returns.
        """
        self.usage = (sent, limit)
        self.held = (held,)
        self.statements: list[str] = []

    def execute(self, sql: str, params: tuple[Any, ...]) -> Row:
        """Answer one statement.

        Args:
            sql: The SQL.
            params: Unused.

        Returns:
            The row for the usage read or the held count.
        """
        self.statements.append(sql)
        return Row(self.held if sql.startswith("SELECT count(*)") else self.usage)


def test_held_is_counted_only_at_the_limit() -> None:
    """Below the limit nothing is held and the count is not asked for; at the limit its figure is passed through."""
    for sent, state in ((0, "ok"), (80, "near")):
        connection = Connection(sent, 100, held=9)
        usage = read_usage(connection, "business-id")
        assert (usage.state, usage.held) == (state, 0)
        assert len(connection.statements) == 1
    connection = Connection(100, 100, held=3)
    assert read_usage(connection, "business-id") == EmailUsage(sent=100, limit=100, state="reached", held=3)
    assert len(connection.statements) == 2 and connection.statements[1].startswith("SELECT count(*)")


def test_a_plan_with_no_cap_holds_nothing() -> None:
    """With no limit the state is ok and no count is asked for."""
    connection = Connection(500, None, held=7)
    assert read_usage(connection, "business-id") == EmailUsage(sent=500, limit=None, state="ok", held=0)
    assert len(connection.statements) == 1


def test_the_held_count_uses_the_reminder_runs_lead_and_attempts() -> None:
    """The count and the run agree on how early the day reminder is due and how many tries it gets."""
    assert reminders.REMINDER_LEAD.total_seconds() == HELD_LEAD_HOURS * 3600
    assert reminders.MAX_ATTEMPTS == HELD_MAX_ATTEMPTS
