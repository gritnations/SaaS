"""Tests for the wording of the trial emails. No database is needed.

What these tests establish: each of the three emails names the plan, the end of the trial in the business's time zone
and the way to keep the plan; the button leads to the owner's Plan page and is left out without an address for it; and
a business name is escaped in the HTML.
"""

from datetime import UTC, datetime

import pytest

from booking.notify import TrialContext, TrialNotice, trial_message


def context(kind: TrialNotice, **changes: object) -> TrialContext:
    """Build the details of one email.

    Args:
        kind: Which email.
        **changes: Fields to replace.

    Returns:
        The details.
    """
    values: dict[str, object] = {
        "kind": kind,
        "business_name": "Sample <b>Salon</b>",
        "time_zone": "Asia/Dubai",
        "plan": "pro",
        "plan_name": "Pro",
        "price": "£29",
        "ends_at": datetime(2026, 12, 14, 22, 30, tzinfo=UTC),
        "recipient": "owner@example.com",
        "owner_site": "https://owners.example.com",
    }
    values.update(changes)
    return TrialContext(**values)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("kind", "subject"),
    [
        ("started", "Your Pro trial has started"),
        ("ending", "Your Pro trial ends on 15 December"),
        ("ended", "Your Pro trial has ended"),
    ],
)
def test_each_email_names_the_plan_the_date_and_how_to_keep_it(kind: TrialNotice, subject: str) -> None:
    """The date is the business's local one: 22:30 UTC on 14 December is 02:30 on the 15th in Dubai."""
    message = trial_message(context(kind))
    assert (message.to, message.subject, message.reply_to) == ("owner@example.com", subject, None)
    assert message.sender_name is None, "trial emails come from the platform"
    assert "15 December 2026 at 2:30 am" in message.text
    assert "Choose Pro on your Plan page, £29 a month" in message.text
    assert "https://owners.example.com/app/plan/" in message.text
    assert "Free plan" in message.text
    assert "<b>Salon</b>" not in message.html
    assert message.attachments == ()


def test_what_each_plan_includes_is_in_the_first_email() -> None:
    """Starter and Pro list different things."""
    starter = trial_message(context("started", plan="starter", plan_name="Starter", price="£9")).text
    pro = trial_message(context("started")).text
    assert "Card payments" in starter and "website button" not in starter
    assert "website button" in pro
    assert "team access" in pro and "team access" not in starter


@pytest.mark.parametrize("kind", ["ending", "ended"])
def test_only_a_pro_trial_is_told_that_team_access_switches_off(kind: TrialNotice) -> None:
    """Staff accounts are part of Pro, so only its trial loses them; both trials lose the other two."""
    starter = trial_message(context(kind, plan="starter", plan_name="Starter", price="£9")).text
    pro = trial_message(context(kind)).text
    assert "team access" in pro and "team access" not in starter
    for text in (starter, pro):
        assert "arlier reminder" in text and "your own page design" in text


def test_the_button_is_left_out_without_an_owner_site() -> None:
    """With no address for the owner pages there is no link."""
    assert "/app/plan/" not in trial_message(context("ending", owner_site=None)).html


def test_choosing_early_is_said_to_charge_at_once_until_the_trial_ends() -> None:
    """While a trial runs the owner is told that choosing a plan starts payment; afterwards that line is not needed."""
    assert "starts payment straight away" in trial_message(context("ending")).text
    assert "starts payment straight away" not in trial_message(context("ended")).text
