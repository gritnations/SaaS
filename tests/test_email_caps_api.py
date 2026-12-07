"""Tests for the email cap routes, with a fake cap service and no database.

What these tests establish: the routes answer 404 without ``PLATFORM_ADMIN_TOKEN`` and 401 for a missing or wrong
token, and the reminder token does not open them; with the right token they list and change a plan's cap; a cap that
is negative, too large, not a whole number, or sent with extra fields, and a plan that does not exist, are refused
before the service is called; they answer 503 when there is no database or it cannot be reached; and a short token
stops the API from starting.
"""

from typing import Any

import pytest
from fastapi.testclient import TestClient
from helpers import ORIGIN, TRUSTED_HOST

from api.main import ApiConfigError, create_api
from booking.caps import CapLimit, CapService
from contracts import Plan
from main import create_app
from postgres import DatabaseUnavailableError

TOKEN = "a" * 40
OTHER = "r" * 40
PATH = "/internal/email-caps"
GOOD = {"Authorization": f"Bearer {TOKEN}"}


class FakeCaps:
    """Records changes and answers from fixed caps, or fails on demand.

    Attributes:
        calls: ``(plan, limit)`` for each change.
        fail: When ``True``, every call raises :class:`postgres.DatabaseUnavailableError`.
    """

    def __init__(self) -> None:
        """Create the fake."""
        self.calls: list[tuple[Plan, int]] = []
        self.fail = False

    def limits(self) -> list[CapLimit]:
        """List fixed caps.

        Returns:
            The caps.

        Raises:
            DatabaseUnavailableError: When :attr:`fail` is set.
        """
        if self.fail:
            raise DatabaseUnavailableError("The database is unavailable.")
        return [CapLimit(plan="free", monthly_limit=100), CapLimit(plan="pro", monthly_limit=2000)]

    def set_limit(self, plan: Plan, monthly_limit: int) -> CapLimit:
        """Record a change.

        Args:
            plan: The plan.
            monthly_limit: The new cap.

        Returns:
            The cap.

        Raises:
            DatabaseUnavailableError: When :attr:`fail` is set.
        """
        if self.fail:
            raise DatabaseUnavailableError("The database is unavailable.")
        self.calls.append((plan, monthly_limit))
        return CapLimit(plan=plan, monthly_limit=monthly_limit)


def client(caps: FakeCaps | None, **overrides: str) -> TestClient:
    """Build the full application around a fake cap service.

    Args:
        caps: The fake, or ``None``.
        **overrides: Environment values to add.

    Returns:
        A test client.
    """
    environ = {"APP_ENV": "production", "ALLOWED_HOSTS": TRUSTED_HOST, "CORS_ALLOWED_ORIGINS": ORIGIN, **overrides}
    api = create_api(environ, caps=caps)  # type: ignore[arg-type]
    return TestClient(create_app(environ, api=api), raise_server_exceptions=False)


def test_the_routes_answer_404_without_a_token() -> None:
    """No ``PLATFORM_ADMIN_TOKEN``: 404 for a read and a change, and nothing changes."""
    fake = FakeCaps()
    assert client(fake).get(PATH, headers=GOOD).status_code == 404
    assert client(fake).put(f"{PATH}/free", headers=GOOD, json={"monthly_limit": 5}).status_code == 404
    assert fake.calls == []


@pytest.mark.parametrize("header", [None, "Bearer wrong", f"Basic {TOKEN}", f"Bearer {TOKEN}x", f"Bearer {OTHER}"])
def test_a_missing_wrong_or_other_token_is_refused(header: str | None) -> None:
    """Any header other than the exact admin token, including the reminder token: 401, and nothing changes."""
    fake = FakeCaps()
    headers = {"Authorization": header} if header else {}
    app = client(fake, PLATFORM_ADMIN_TOKEN=TOKEN, REMINDERS_TOKEN=OTHER)
    assert app.get(PATH, headers=headers).status_code == 401
    assert app.put(f"{PATH}/free", headers=headers, json={"monthly_limit": 5}).status_code == 401
    assert fake.calls == []


def test_the_caps_are_listed_and_changed() -> None:
    """The right token lists the caps and sets one."""
    fake = FakeCaps()
    app = client(fake, PLATFORM_ADMIN_TOKEN=TOKEN)
    assert app.get(PATH, headers=GOOD).json() == [
        {"plan": "free", "monthly_limit": 100},
        {"plan": "pro", "monthly_limit": 2000},
    ]
    response = app.put(f"{PATH}/starter", headers=GOOD, json={"monthly_limit": 750})
    assert (response.status_code, response.json()) == (200, {"plan": "starter", "monthly_limit": 750})
    assert fake.calls == [("starter", 750)]


@pytest.mark.parametrize(
    "body", [{"monthly_limit": -1}, {"monthly_limit": 1_000_001}, {"monthly_limit": "5"}, {"monthly_limit": 5.5}, {}]
)
def test_an_unusable_cap_never_reaches_the_service(body: dict[str, Any]) -> None:
    """Negative, too large, not a whole number or missing: 422."""
    fake = FakeCaps()
    response = client(fake, PLATFORM_ADMIN_TOKEN=TOKEN).put(f"{PATH}/free", headers=GOOD, json=body)
    assert response.status_code == 422
    assert fake.calls == []


@pytest.mark.parametrize("path", ["gold", "FREE", "starter%20"])
def test_an_unknown_plan_is_refused(path: str) -> None:
    """Only the three plans have a cap."""
    fake = FakeCaps()
    response = client(fake, PLATFORM_ADMIN_TOKEN=TOKEN).put(f"{PATH}/{path}", headers=GOOD, json={"monthly_limit": 5})
    assert response.status_code == 422
    assert fake.calls == []


def test_an_extra_field_is_refused() -> None:
    """The body carries the limit and nothing else."""
    fake = FakeCaps()
    response = client(fake, PLATFORM_ADMIN_TOKEN=TOKEN).put(
        f"{PATH}/free", headers=GOOD, json={"monthly_limit": 5, "plan": "pro"}
    )
    assert response.status_code == 422
    assert fake.calls == []


def test_an_unavailable_database_answers_503() -> None:
    """The service cannot reach the database: 503 for a read and a change."""
    fake = FakeCaps()
    fake.fail = True
    app = client(fake, PLATFORM_ADMIN_TOKEN=TOKEN)
    assert app.get(PATH, headers=GOOD).status_code == 503
    assert app.put(f"{PATH}/free", headers=GOOD, json={"monthly_limit": 5}).status_code == 503


def test_no_database_answers_503() -> None:
    """A token but no database and no cap service: 503."""
    assert client(None, PLATFORM_ADMIN_TOKEN=TOKEN).get(PATH, headers=GOOD).status_code == 503


def test_a_short_token_stops_the_api_from_starting() -> None:
    """A token under 32 characters is refused at start-up."""
    with pytest.raises(ApiConfigError):
        create_api({"APP_ENV": "production", "PLATFORM_ADMIN_TOKEN": "short"})


def test_the_real_service_is_the_default_type() -> None:
    """The fake stands in for the one service class, so the routes use only its two methods."""
    assert {n for n in dir(CapService) if not n.startswith("_")} == {"limits", "set_limit"}
