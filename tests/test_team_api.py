"""Tests for the team routes, with a fake team service and no database.

What these tests establish: every team route that changes or shows a team needs a valid sign-in; the two invitation
routes take the secret in a request body, never in a web address, and only the preview needs no sign-in; bodies are
strict (wrong types, unknown fields, a switch set to null, nothing to change); a refusal for permission answers 403,
not found 404, a clash 409, a refused change 422; the address that accepts an invitation comes from the verified token
and cannot be supplied in the body; and the answer to the owner never carries the staff member's account identifier.
"""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from helpers import ORIGIN, TRUSTED_HOST, FakeDatabase
from test_owner_api import ACCOUNT, GOOD, FakeOwners, FakeVerifier

from api.main import create_api
from booking.owner import ConflictError, InvalidChangeError, PermissionDeniedError, StaffPermissions
from booking.service import NotFoundError
from booking.team import InvitationPreview, PendingInvitation, PermissionChanges, StaffMember, TeamState
from main import create_app
from postgres import DatabaseUnavailableError

MEMBER = "2b6c3f0e-6a8e-4d3e-9a51-0f3c1f2d9a10"
INVITATION = "3b6c3f0e-6a8e-4d3e-9a51-0f3c1f2d9a11"
SECRET = "s" * 43
BASE = "/owner/businesses/example/team"
NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)

STAFF = StaffMember(member_id=MEMBER, name="Sam Staff", permissions=StaffPermissions())
PENDING = PendingInvitation(
    invitation_id=INVITATION,
    name="Sam Staff",
    email="sam@example.com",
    sent_at=NOW,
    expires_at=NOW + timedelta(days=7),
    expired=False,
)


class FakeTeam:
    """A team service answering from fixed data, recording calls, or raising a chosen outcome.

    Attributes:
        fail_with: If set, every call raises it.
        calls: ``(method, args)`` for each call.
    """

    def __init__(self, fail_with: Exception | None = None) -> None:
        """Create the fake.

        Args:
            fail_with: An exception for every call to raise.
        """
        self.fail_with = fail_with
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    def _record(self, name: str, *args: Any) -> None:
        """Record a call, then raise the configured outcome, if any.

        Args:
            name: The method called.
            *args: Its arguments.

        Raises:
            Exception: The configured outcome.
        """
        self.calls.append((name, args))
        if self.fail_with is not None:
            raise self.fail_with

    def team(self, account: str, slug: str) -> TeamState:
        """Return a team with one staff member and one invitation.

        Args:
            account: The account.
            slug: Business slug.

        Returns:
            The team.
        """
        self._record("team", account, slug)
        return TeamState(staff=(STAFF,), invitations=(PENDING,), limit=2, access_allowed=True)

    def invite(self, account: str, slug: str, name: str, email: str) -> tuple[PendingInvitation, bool]:
        """Return the invitation.

        Args:
            account: The account.
            slug: Business slug.
            name: The name.
            email: The address.

        Returns:
            The invitation and that its email was sent.
        """
        self._record("invite", account, slug, name, email)
        return PENDING, True

    def resend(self, account: str, slug: str, invitation_id: str) -> tuple[PendingInvitation, bool]:
        """Return the invitation.

        Args:
            account: The account.
            slug: Business slug.
            invitation_id: The invitation.

        Returns:
            The invitation and that its email was not accepted.
        """
        self._record("resend", account, slug, invitation_id)
        return PENDING, False

    def cancel_invitation(self, account: str, slug: str, invitation_id: str) -> None:
        """Record the call.

        Args:
            account: The account.
            slug: Business slug.
            invitation_id: The invitation.
        """
        self._record("cancel_invitation", account, slug, invitation_id)

    def set_permissions(self, account: str, slug: str, member_id: str, changes: PermissionChanges) -> StaffMember:
        """Return the staff member.

        Args:
            account: The account.
            slug: Business slug.
            member_id: The staff member.
            changes: The switches.

        Returns:
            The staff member.
        """
        self._record("set_permissions", account, slug, member_id, changes)
        return STAFF

    def remove_member(self, account: str, slug: str, member_id: str) -> None:
        """Record the call.

        Args:
            account: The account.
            slug: Business slug.
            member_id: The staff member.
        """
        self._record("remove_member", account, slug, member_id)

    def preview(self, token: str) -> InvitationPreview:
        """Return what the link is for.

        Args:
            token: The secret.

        Returns:
            The preview.
        """
        self._record("preview", token)
        return InvitationPreview(business_name="Example Advisory", name="Sam Staff", email="sam@example.com")

    def accept(self, account: str, email: str | None, token: str) -> str:
        """Return the business joined.

        Args:
            account: The account.
            email: The verified address.
            token: The secret.

        Returns:
            The business.
        """
        self._record("accept", account, email, token)
        return "example"


def client_for(team: FakeTeam | None) -> TestClient:
    """Build the full application around a fake team service.

    Args:
        team: The fake, or ``None``.

    Returns:
        A client that reports server errors as responses.
    """
    environ = {"APP_ENV": "test", "ALLOWED_HOSTS": TRUSTED_HOST, "CORS_ALLOWED_ORIGINS": ORIGIN}
    api = create_api(environ, database=FakeDatabase(), owners=FakeOwners(), verifier=FakeVerifier(), teams=team)
    return TestClient(create_app(environ, api=api), raise_server_exceptions=False)


ROUTES: list[tuple[str, str, dict[str, Any] | None]] = [
    ("get", BASE, None),
    ("post", f"{BASE}/invitations", {"name": "Sam Staff", "email": "sam@example.com"}),
    ("post", f"{BASE}/invitations/{INVITATION}/resend", None),
    ("post", f"{BASE}/invitations/{INVITATION}/cancel", None),
    ("patch", f"{BASE}/members/{MEMBER}", {"add_bookings": True}),
    ("post", f"{BASE}/members/{MEMBER}/remove", None),
    ("post", "/owner/invitations/accept", {"token": SECRET}),
]


@pytest.mark.parametrize(("method", "path", "body"), ROUTES)
@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer bad"}, {"Authorization": "Basic abc"}])
def test_every_team_route_needs_a_valid_token(
    method: str, path: str, body: dict[str, Any] | None, headers: dict[str, str]
) -> None:
    """Without a valid bearer token each route answers 401 and the service is never called."""
    team = FakeTeam()
    kwargs: dict[str, Any] = {"headers": headers}
    if body is not None:
        kwargs["json"] = body
    response = getattr(client_for(team), method)(path, **kwargs)
    assert response.status_code == 401
    assert team.calls == []


def test_the_preview_needs_no_sign_in_and_takes_the_secret_in_the_body() -> None:
    """A person who has not signed in yet can see what the link is for; the secret is never in the address."""
    team = FakeTeam()
    client = client_for(team)
    response = client.post("/owner/invitations/preview", json={"token": SECRET})
    assert response.status_code == 200
    assert response.json() == {"business_name": "Example Advisory", "name": "Sam Staff", "email": "sam@example.com"}
    assert team.calls == [("preview", (SECRET,))]
    assert client.get(f"/owner/invitations/preview?token={SECRET}").status_code in (404, 405)
    assert client.get(f"/owner/invitations/accept?token={SECRET}").status_code in (404, 405)


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"token": ""},
        {"token": "short"},
        {"token": "x" * 201},
        {"token": "has spaces " * 4},
        {"token": SECRET, "x": 1},
    ],
)
def test_the_preview_and_accept_refuse_unusable_secrets(body: dict[str, Any]) -> None:
    """A missing, odd or oversized secret, or an extra field, never reaches the service."""
    team = FakeTeam()
    client = client_for(team)
    assert client.post("/owner/invitations/preview", json=body).status_code == 422
    assert client.post("/owner/invitations/accept", headers=GOOD, json=body).status_code == 422
    assert team.calls == []


def test_the_address_that_accepts_comes_from_the_verified_token() -> None:
    """The service receives the token's address; one supplied in the body is refused."""
    team = FakeTeam()
    client = client_for(team)
    response = client.post("/owner/invitations/accept", headers=GOOD, json={"token": SECRET})
    assert response.status_code == 200
    assert response.json() == {"slug": "example"}
    assert team.calls == [("accept", (ACCOUNT, "owner@example.com", SECRET))]
    assert (
        client.post(
            "/owner/invitations/accept", headers=GOOD, json={"token": SECRET, "email": "x@example.com"}
        ).status_code
        == 422
    )


def test_the_team_is_shown_without_account_identifiers() -> None:
    """Staff and invitations are identified by their own identifiers; the sign-in account never appears."""
    response = client_for(FakeTeam()).get(BASE, headers=GOOD)
    assert response.status_code == 200
    body = response.json()
    assert body["limit"] == 2 and body["access_allowed"] is True
    assert body["staff"] == [
        {
            "id": MEMBER,
            "name": "Sam Staff",
            "permissions": {
                "add_bookings": False,
                "cancel_refund": False,
                "request_payment": False,
                "manage_days_off": False,
            },
        }
    ]
    assert body["invitations"][0]["id"] == INVITATION and body["invitations"][0]["expired"] is False
    assert ACCOUNT not in response.text


def test_inviting_passes_the_cleaned_name_and_address_and_says_whether_the_email_went() -> None:
    """The service gets the trimmed name and address; the answer says whether the email was accepted."""
    team = FakeTeam()
    response = client_for(team).post(
        f"{BASE}/invitations", headers=GOOD, json={"name": "  Sam Staff  ", "email": " Sam@Example.com "}
    )
    assert response.status_code == 201
    assert response.json()["email_sent"] is True
    assert team.calls[0][1][2:] == ("Sam Staff", "Sam@Example.com")  # the service lower-cases it
    assert (
        client_for(FakeTeam()).post(f"{BASE}/invitations/{INVITATION}/resend", headers=GOOD).json()["email_sent"]
        is False
    )


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"name": "Sam Staff"},
        {"email": "sam@example.com"},
        {"name": "", "email": "sam@example.com"},
        {"name": "Sam Staff", "email": "not an address"},
        {"name": "Sam Staff", "email": "sam@example.com", "role": "owner"},
        {"name": "Sam\nStaff", "email": "sam@example.com"},
    ],
)
def test_unusable_invitations_are_refused(body: dict[str, Any]) -> None:
    """A missing field, an odd name or address, or an extra field such as a role never reaches the service."""
    team = FakeTeam()
    assert client_for(team).post(f"{BASE}/invitations", headers=GOOD, json=body).status_code == 422
    assert team.calls == []


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"add_bookings": None},
        {"add_bookings": "true"},
        {"add_bookings": 1},
        {"role": "owner"},
        {"add_bookings": True, "can_add_bookings": True},
    ],
)
def test_unusable_switch_changes_are_refused(body: dict[str, Any]) -> None:
    """Nothing to change, null, a text or a number for a switch, and any other field never reach the service."""
    team = FakeTeam()
    assert client_for(team).patch(f"{BASE}/members/{MEMBER}", headers=GOOD, json=body).status_code == 422
    assert team.calls == []


def test_only_the_switches_sent_are_changed() -> None:
    """The service receives exactly the switches in the body."""
    team = FakeTeam()
    response = client_for(team).patch(
        f"{BASE}/members/{MEMBER}", headers=GOOD, json={"cancel_refund": True, "manage_days_off": False}
    )
    assert response.status_code == 200
    changes = team.calls[0][1][3]
    assert {name: getattr(changes, name) for name in changes.model_fields_set} == {
        "cancel_refund": True,
        "manage_days_off": False,
    }


@pytest.mark.parametrize(
    "path", [f"{BASE}/members/not-an-id", f"{BASE}/invitations/1234/resend", f"{BASE}/members/{MEMBER.upper()}/remove"]
)
def test_identifiers_in_addresses_must_be_lower_case_uuids(path: str) -> None:
    """Anything else is refused before the service is asked."""
    team = FakeTeam()
    method = "patch" if "/members/not-an-id" in path else "post"
    kwargs: dict[str, Any] = {"json": {"add_bookings": True}} if method == "patch" else {}
    assert getattr(client_for(team), method)(path, headers=GOOD, **kwargs).status_code == 422
    assert team.calls == []


@pytest.mark.parametrize(
    ("outcome", "status"),
    [
        (PermissionDeniedError("Not yours."), 403),
        (NotFoundError("Business not found."), 404),
        (ConflictError("Taken."), 409),
        (InvalidChangeError("Not allowed."), 422),
        (DatabaseUnavailableError("down"), 503),
    ],
)
def test_outcomes_map_to_http_answers(outcome: Exception, status: int) -> None:
    """A refused permission is 403, never 404 or 500."""
    client = client_for(FakeTeam(fail_with=outcome))
    assert client.get(BASE, headers=GOOD).status_code == status
    assert client.post("/owner/invitations/accept", headers=GOOD, json={"token": SECRET}).status_code == status
    assert client.post("/owner/invitations/preview", json={"token": SECRET}).status_code == status


def test_the_team_routes_answer_503_without_a_team_service() -> None:
    """With no database the team is unavailable rather than open."""
    client = client_for(None)
    assert client.get(BASE, headers=GOOD).status_code == 503
    assert client.post("/owner/invitations/preview", json={"token": SECRET}).status_code == 503


def test_the_invitation_response_is_never_cached() -> None:
    """The ingress boundary's no-store rule applies to the team."""
    assert client_for(FakeTeam()).get(BASE, headers=GOOD).headers["cache-control"] == "no-store"
