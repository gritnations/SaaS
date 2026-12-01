"""Team routes: the owner invites staff and manages what each may do, and an invited person joins.

Owner routes, added to the owner router so they share its sign-in check (``Authorization: Bearer <token>``). Only the
owner of the business may use them; a staff member is refused with 403:
    * ``GET /owner/businesses/{business}/team``: the staff, the open invitations and the limit.
    * ``POST /owner/businesses/{business}/team/invitations``: invite someone and email them the link.
    * ``POST /owner/businesses/{business}/team/invitations/{id}/resend``: send an invitation again, with a new link.
    * ``POST /owner/businesses/{business}/team/invitations/{id}/cancel``: withdraw an invitation.
    * ``PATCH /owner/businesses/{business}/team/members/{id}``: change a staff member's switches.
    * ``POST /owner/businesses/{business}/team/members/{id}/remove``: take a staff member off the team.

For the person who was invited:
    * ``POST /owner/invitations/preview``: what the link is for. Needs no sign-in: the secret in the body is the proof.
    * ``POST /owner/invitations/accept``: join the team. Needs sign-in with the address that was invited.

The secret is always in a request body, never in a web address, so it does not reach server logs.
"""

from collections.abc import Callable
from typing import Annotated, Protocol, TypeVar

from fastapi import APIRouter, Depends, HTTPException, Path
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from api.booking import Slug
from booking.owner import ConflictError, InvalidChangeError, PermissionDeniedError
from booking.service import NotFoundError
from booking.team import InvitationPreview, PendingInvitation, PermissionChanges, StaffMember, TeamState
from contracts import OwnerEmail, OwnerName
from postgres import DatabaseUnavailableError

T = TypeVar("T")

Identifier = Annotated[
    str,
    Path(pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"),
]
"""A team member's or invitation's identifier, as a lower-case UUID."""

Secret = Annotated[str, StringConstraints(min_length=20, max_length=200, pattern=r"^[A-Za-z0-9_-]+$")]
"""The secret in an invitation link."""


class TeamBackend(Protocol):
    """What the team routes need from the team service. Tests substitute a fake."""

    def team(self, account: str, slug: str) -> TeamState:
        """See :meth:`booking.team.TeamService.team`.

        Args:
            account: The verified account identifier.
            slug: Business slug.
        """

    def invite(self, account: str, slug: str, name: str, email: str) -> tuple[PendingInvitation, bool]:
        """See :meth:`booking.team.TeamService.invite`.

        Args:
            account: The verified account identifier.
            slug: Business slug.
            name: The name to show.
            email: The address to invite.
        """

    def resend(self, account: str, slug: str, invitation_id: str) -> tuple[PendingInvitation, bool]:
        """See :meth:`booking.team.TeamService.resend`.

        Args:
            account: The verified account identifier.
            slug: Business slug.
            invitation_id: The invitation.
        """

    def cancel_invitation(self, account: str, slug: str, invitation_id: str) -> None:
        """See :meth:`booking.team.TeamService.cancel_invitation`.

        Args:
            account: The verified account identifier.
            slug: Business slug.
            invitation_id: The invitation.
        """

    def set_permissions(self, account: str, slug: str, member_id: str, changes: PermissionChanges) -> StaffMember:
        """See :meth:`booking.team.TeamService.set_permissions`.

        Args:
            account: The verified account identifier.
            slug: Business slug.
            member_id: The staff member.
            changes: The switches to change.
        """

    def remove_member(self, account: str, slug: str, member_id: str) -> None:
        """See :meth:`booking.team.TeamService.remove_member`.

        Args:
            account: The verified account identifier.
            slug: Business slug.
            member_id: The staff member.
        """

    def preview(self, token: str) -> InvitationPreview:
        """See :meth:`booking.team.TeamService.preview`.

        Args:
            token: The secret from the link.
        """

    def accept(self, account: str, email: str | None, token: str) -> str:
        """See :meth:`booking.team.TeamService.accept`.

        Args:
            account: The verified account identifier.
            email: The signed-in account's verified address.
            token: The secret from the link.
        """


class PermissionsOut(BaseModel):
    """What a staff member may do.

    Attributes:
        add_bookings: Add a booking for a customer, and move one.
        cancel_refund: Cancel a booking, refunding it in full when it was paid online.
        request_payment: Send a customer a link to pay an added booking online.
        manage_days_off: Add and remove days off.
    """

    add_bookings: bool
    cancel_refund: bool
    request_payment: bool
    manage_days_off: bool


class StaffOut(BaseModel):
    """A staff member.

    Attributes:
        id: The identifier to use in addresses.
        name: The name the owner gave.
        permissions: What they may do.
    """

    id: str
    name: str
    permissions: PermissionsOut


class InvitationOut(BaseModel):
    """An open or expired invitation.

    Attributes:
        id: The identifier to use in addresses.
        name: The name the owner gave.
        email: The address it was sent to.
        sent_at: When it was last sent, ISO 8601.
        expires_at: When the link stops working, ISO 8601.
        expired: The link no longer works.
        email_sent: Whether the email provider accepted the email. ``None`` when not sent just now.
    """

    id: str
    name: str
    email: str
    sent_at: str
    expires_at: str
    expired: bool
    email_sent: bool | None = None


class TeamOut(BaseModel):
    """The team.

    Attributes:
        staff: The staff members.
        invitations: Invitations still open, or that have run out.
        limit: How many staff the business may have, counting open invitations.
        access_allowed: The plan includes staff accounts now.
    """

    staff: list[StaffOut]
    invitations: list[InvitationOut]
    limit: int
    access_allowed: bool


class InviteBody(BaseModel):
    """Who to invite.

    Attributes:
        name: The name to show for them.
        email: The address to send the invitation to.
    """

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: OwnerName
    email: OwnerEmail


class PermissionsBody(BaseModel):
    """Changes to a staff member's switches. Only the switches sent are changed.

    Attributes:
        add_bookings: Add a booking for a customer, and move one.
        cancel_refund: Cancel a booking, refunding it in full when it was paid online.
        request_payment: Send a customer a link to pay an added booking online.
        manage_days_off: Add and remove days off.
    """

    model_config = ConfigDict(extra="forbid")

    add_bookings: Annotated[bool, Field(strict=True)] | None = None
    cancel_refund: Annotated[bool, Field(strict=True)] | None = None
    request_payment: Annotated[bool, Field(strict=True)] | None = None
    manage_days_off: Annotated[bool, Field(strict=True)] | None = None

    @model_validator(mode="after")
    def check_values(self) -> "PermissionsBody":
        """Refuse ``null`` and an empty change.

        Returns:
            The body.

        Raises:
            ValueError: If a switch is ``null`` or none is sent.
        """
        if not self.model_fields_set:
            raise ValueError("at least one switch is needed")
        for name in self.model_fields_set:
            if getattr(self, name) is None:
                raise ValueError(f"{name} cannot be null")
        return self

    def changes(self) -> PermissionChanges:
        """Turn the body into the service's changes.

        Returns:
            Only the switches sent.
        """
        return PermissionChanges(**{name: getattr(self, name) for name in self.model_fields_set})


class SecretBody(BaseModel):
    """An invitation's secret.

    Attributes:
        token: The secret from the link.
    """

    model_config = ConfigDict(extra="forbid")

    token: Secret


class PreviewOut(BaseModel):
    """What an invitation link is for.

    Attributes:
        business_name: The business that invited them.
        name: The name the owner gave.
        email: The address they must sign in with.
    """

    business_name: str
    name: str
    email: str


class JoinedOut(BaseModel):
    """The team joined.

    Attributes:
        slug: The business's public identifier.
    """

    slug: str


def _staff_out(member: StaffMember) -> StaffOut:
    """Convert a staff member for the response.

    Args:
        member: The staff member.

    Returns:
        Their public form for the owner.
    """
    return StaffOut(
        id=member.member_id,
        name=member.name,
        permissions=PermissionsOut(**member.permissions.model_dump()),
    )


def _invitation_out(invitation: PendingInvitation, email_sent: bool | None = None) -> InvitationOut:
    """Convert an invitation for the response.

    Args:
        invitation: The invitation.
        email_sent: Whether the email was accepted, when it was just sent.

    Returns:
        Its public form for the owner.
    """
    return InvitationOut(
        id=invitation.invitation_id,
        name=invitation.name,
        email=invitation.email,
        sent_at=invitation.sent_at.isoformat(),
        expires_at=invitation.expires_at.isoformat(),
        expired=invitation.expired,
        email_sent=email_sent,
    )


def _team_out(state: TeamState) -> TeamOut:
    """Convert the team for the response.

    Args:
        state: The team.

    Returns:
        Its public form for the owner.
    """
    return TeamOut(
        staff=[_staff_out(m) for m in state.staff],
        invitations=[_invitation_out(i) for i in state.invitations],
        limit=state.limit,
        access_allowed=state.access_allowed,
    )


def _answer(call: Callable[[], T]) -> T:
    """Run a team operation and turn its outcomes into HTTP answers.

    Args:
        call: The operation.

    Returns:
        Its result.

    Raises:
        HTTPException: 403 not allowed, 404 not found, 409 conflict, 422 refused change, 503 database unreachable.
    """
    try:
        return call()
    except PermissionDeniedError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from None
    except NotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from None
    except ConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except InvalidChangeError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    except DatabaseUnavailableError:
        raise HTTPException(status_code=503, detail="The team is unavailable right now.") from None


def _require(backend: Callable[[], TeamBackend | None]) -> TeamBackend:
    """Get the team service, or answer 503 when there is none.

    Args:
        backend: Returns the team service, or ``None`` when the database is not configured.

    Returns:
        The team service.

    Raises:
        HTTPException: 503 when the database is not configured.
    """
    found = backend()
    if found is None:
        raise HTTPException(status_code=503, detail="The team is unavailable right now.")
    return found


def add_owner_routes(
    router: APIRouter,
    account: Callable[..., str],
    account_email: Callable[..., str | None],
    backend: Callable[[], TeamBackend | None],
) -> None:
    """Add the team routes to the owner router.

    Args:
        router: The owner router, whose prefix is ``/owner``.
        account: The owner router's dependency that verifies the bearer token and gives the account.
        account_email: Its dependency that gives the signed-in account's verified address.
        backend: Returns the team service, or ``None`` when the database is not configured.
    """
    Account = Annotated[str, Depends(account)]
    Email = Annotated[str | None, Depends(account_email)]

    @router.get("/businesses/{business}/team", response_model=TeamOut)
    def get_team(who: Account, business: Slug) -> TeamOut:
        """Show the team.

        Args:
            who: The verified account.
            business: Business slug.

        Returns:
            The team.
        """
        return _team_out(_answer(lambda: _require(backend).team(who, business)))

    @router.post("/businesses/{business}/team/invitations", response_model=InvitationOut, status_code=201)
    def invite(who: Account, business: Slug, body: InviteBody) -> InvitationOut:
        """Invite someone and email them the link.

        Args:
            who: The verified account.
            business: Business slug.
            body: Who to invite.

        Returns:
            The invitation, and whether the email was accepted.
        """
        pending, sent = _answer(lambda: _require(backend).invite(who, business, body.name, body.email))
        return _invitation_out(pending, sent)

    @router.post("/businesses/{business}/team/invitations/{invitation}/resend", response_model=InvitationOut)
    def resend(who: Account, business: Slug, invitation: Identifier) -> InvitationOut:
        """Send an invitation again with a new link.

        Args:
            who: The verified account.
            business: Business slug.
            invitation: The invitation.

        Returns:
            The invitation, and whether the email was accepted.
        """
        pending, sent = _answer(lambda: _require(backend).resend(who, business, invitation))
        return _invitation_out(pending, sent)

    @router.post("/businesses/{business}/team/invitations/{invitation}/cancel", response_model=TeamOut)
    def cancel(who: Account, business: Slug, invitation: Identifier) -> TeamOut:
        """Withdraw an invitation.

        Args:
            who: The verified account.
            business: Business slug.
            invitation: The invitation.

        Returns:
            The team after the change.
        """
        _answer(lambda: _require(backend).cancel_invitation(who, business, invitation))
        return _team_out(_answer(lambda: _require(backend).team(who, business)))

    @router.patch("/businesses/{business}/team/members/{member}", response_model=StaffOut)
    def change_permissions(who: Account, business: Slug, member: Identifier, body: PermissionsBody) -> StaffOut:
        """Change what a staff member may do.

        Args:
            who: The verified account.
            business: Business slug.
            member: The staff member.
            body: The switches to change.

        Returns:
            The staff member after the change.
        """
        changes = body.changes()
        return _staff_out(_answer(lambda: _require(backend).set_permissions(who, business, member, changes)))

    @router.post("/businesses/{business}/team/members/{member}/remove", response_model=TeamOut)
    def remove(who: Account, business: Slug, member: Identifier) -> TeamOut:
        """Take a staff member off the team.

        Args:
            who: The verified account.
            business: Business slug.
            member: The staff member.

        Returns:
            The team after the change.
        """
        _answer(lambda: _require(backend).remove_member(who, business, member))
        return _team_out(_answer(lambda: _require(backend).team(who, business)))

    @router.post("/invitations/preview", response_model=PreviewOut)
    def preview(body: SecretBody) -> PreviewOut:
        """Show what an invitation link is for. No sign-in is needed: the secret is the proof.

        Args:
            body: The secret from the link.

        Returns:
            The business, the name and the address.
        """
        found = _answer(lambda: _require(backend).preview(body.token))
        return PreviewOut(business_name=found.business_name, name=found.name, email=found.email)

    @router.post("/invitations/accept", response_model=JoinedOut)
    def accept(who: Account, email: Email, body: SecretBody) -> JoinedOut:
        """Join the team. The signed-in address must be the one invited.

        Args:
            who: The verified account.
            email: The account's verified address.
            body: The secret from the link.

        Returns:
            The business joined.
        """
        return JoinedOut(slug=_answer(lambda: _require(backend).accept(who, email, body.token)))
