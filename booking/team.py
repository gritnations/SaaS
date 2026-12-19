"""Staff under a business: invitations, switches and removal.

Trust path: ``api -> booking.team -> postgres.Database -> PostgreSQL``.

Only the owner manages the team. Every operation starts from an account the API has already verified, and checks
through :meth:`booking.owner.OwnerService._access` that the account is the owner of the business. A business the
account is not on the team of answers :class:`booking.service.NotFoundError`, as everywhere in the owner service.

An invitation carries a random secret in the link, in the part after ``#`` that a browser never sends to a server.
Only a hash of the secret is stored. The secret works once, for one address, for :data:`INVITE_DAYS` days. Accepting
needs the invited person to be signed in with the very address the invitation was sent to.

Staff accounts are part of the Pro plan, and the Pro trial. The plan is checked when inviting, when accepting and
on every request a staff member makes (in :meth:`booking.owner.OwnerService._access`).
"""

import logging
import secrets
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
from psycopg import errors
from pydantic import BaseModel, model_validator

from booking.notify import InviteContext, Notifier, invitation_message
from booking.owner import (
    ConflictError,
    InvalidChangeError,
    OwnerService,
    PermissionDeniedError,
    StaffPermissions,
    team_access_allowed,
)
from booking.service import NotFoundError, hash_token
from contracts import STRICT, AwareDatetime, BusinessName, DisplayName, StoredEmail
from postgres import Database, set_business

LOGGER = logging.getLogger(__name__)

MAX_STAFF = 2
"""The most staff a business may have, counting invitations that are still open."""

INVITE_DAYS = 7
"""How long an invitation link works."""

MAX_INVITATIONS_PER_DAY = 5
"""The most invitations one business may send in 24 hours, so the owner pages cannot be used to send many emails."""

RESEND_AFTER = timedelta(minutes=1)
"""How long an owner must wait before sending the same invitation again."""

MAX_RESENDS_PER_DAY = 3
"""How many times one invitation may be sent again in a day. With the daily limit on new invitations, this bounds
the emails a business can cause to any address."""

LINK_TAKEN = "That email address is already linked to a business. Ask the person to use another address."


class StaffMember(BaseModel):
    """One staff member, as the owner sees them.

    Attributes:
        member_id: The identifier the owner pages use for them. It is not their sign-in account identifier.
        name: The name the owner gave when inviting them.
        permissions: What the owner has switched on for them.
    """

    model_config = STRICT

    member_id: str
    name: DisplayName
    permissions: StaffPermissions


class PendingInvitation(BaseModel):
    """An invitation that has not been accepted.

    Attributes:
        invitation_id: Its identifier.
        name: The name the owner gave.
        email: The address it was sent to.
        sent_at: When it was last sent.
        expires_at: When the link stops working.
        expired: The link no longer works. The owner can send it again.
    """

    model_config = STRICT

    invitation_id: str
    name: DisplayName
    email: StoredEmail
    sent_at: AwareDatetime
    expires_at: AwareDatetime
    expired: bool


class TeamState(BaseModel):
    """The team, for the owner.

    Attributes:
        staff: The staff members.
        invitations: Invitations that are still open or have run out.
        limit: How many staff the business may have, counting open invitations.
        access_allowed: The plan includes staff accounts now.
    """

    model_config = STRICT

    staff: tuple[StaffMember, ...]
    invitations: tuple[PendingInvitation, ...]
    limit: int
    access_allowed: bool


class InvitationPreview(BaseModel):
    """What someone holding an invitation link may see before they sign in.

    Attributes:
        business_name: The business that invited them.
        name: The name the owner gave.
        email: The address the invitation was sent to, which they must use.
    """

    model_config = STRICT

    business_name: BusinessName
    name: DisplayName
    email: StoredEmail


class PermissionChanges(BaseModel):
    """Changes to a staff member's switches. Only the switches given are changed.

    Attributes:
        add_bookings: Add a booking for a customer, and move one.
        cancel_refund: Cancel a booking, refunding it in full when it was paid online.
        request_payment: Send a customer a link to pay an added booking online.
        manage_days_off: Add and remove days off.
    """

    model_config = STRICT

    add_bookings: bool | None = None
    cancel_refund: bool | None = None
    request_payment: bool | None = None
    manage_days_off: bool | None = None

    @model_validator(mode="after")
    def check_values(self) -> "PermissionChanges":
        """Refuse ``None`` and an empty change.

        Returns:
            The changes.

        Raises:
            ValueError: If a switch is ``None`` or none is given.
        """
        if not self.model_fields_set:
            raise ValueError("at least one switch is needed")
        for name in self.model_fields_set:
            if getattr(self, name) is None:
                raise ValueError(f"{name} cannot be cleared")
        return self


_COLUMNS = {
    "add_bookings": "can_add_bookings",
    "cancel_refund": "can_cancel_refund",
    "request_payment": "can_request_payment",
    "manage_days_off": "can_manage_days_off",
}

_STAFF = (
    "SELECT member_id::text, display_name, can_add_bookings, can_cancel_refund, can_request_payment, "
    "can_manage_days_off FROM business_members WHERE business_id = %s AND role = 'staff' ORDER BY created_at"
)


def _member(row: Any) -> StaffMember:
    """Build a staff member from a row of :data:`_STAFF`.

    Args:
        row: The row.

    Returns:
        The staff member.
    """
    return StaffMember(
        member_id=row[0],
        name=row[1] or "Staff",
        permissions=StaffPermissions(
            add_bookings=row[2], cancel_refund=row[3], request_payment=row[4], manage_days_off=row[5]
        ),
    )


class TeamService:
    """Team operations backed by PostgreSQL."""

    def __init__(self, database: Database, notifier: Notifier | None, site_url: str | None) -> None:
        """Create the service. Performs no I/O.

        Args:
            database: The database boundary.
            notifier: Sends the invitation email and records it. ``None`` sends nothing.
            site_url: Where the owner pages are, without a trailing slash, for the link in the invitation. ``None``
                means invitations cannot be sent.
        """
        self._database = database
        self._notifier = notifier
        self._site_url = site_url

    @staticmethod
    def _lock_business(connection: psycopg.Connection[Any], business_id: str) -> Any:
        """Lock the business row, so that invitations to one business are handled one at a time.

        Args:
            connection: An open connection.
            business_id: The business.

        Returns:
            The row: name, time zone, plan, trial plan, trial end and the owner's sign-in address.
        """
        return connection.execute(
            "SELECT name, time_zone, plan, trial_plan, trial_ends_at, lower(account_email) "
            "FROM businesses WHERE id = %s FOR UPDATE",
            (business_id,),
        ).fetchone()

    @staticmethod
    def _open_places(connection: psycopg.Connection[Any], business_id: str, besides: str | None = None) -> int:
        """Count the places taken: staff plus invitations that have not run out.

        Args:
            connection: An open connection.
            business_id: The business.
            besides: An invitation to leave out of the count, when it is being sent again.

        Returns:
            The number.
        """
        staff: Any = connection.execute(
            "SELECT count(*) FROM business_members WHERE business_id = %s AND role = 'staff'", (business_id,)
        ).fetchone()
        open_: Any = connection.execute(
            "SELECT count(*) FROM team_invitations WHERE business_id = %s AND status = 'pending' "
            "AND expires_at > now() AND (%s::uuid IS NULL OR id <> %s::uuid)",
            (business_id, besides, besides),
        ).fetchone()
        return int(staff[0]) + int(open_[0])

    def _invite_link(self, token: str) -> str:
        """Build the link in an invitation.

        Args:
            token: The secret.

        Returns:
            The link. The secret is after ``#``.

        Raises:
            InvalidChangeError: If the site address is not set.
        """
        if not self._site_url:
            raise InvalidChangeError("Invitations are unavailable right now.")
        return f"{self._site_url}/join/#{token}"

    def _send(
        self,
        business_id: str,
        business_name: str,
        time_zone: str,
        name: str,
        email: str,
        token: str,
        expires_at: datetime,
    ) -> bool:
        """Send an invitation email. Never raises.

        Args:
            business_id: The business.
            business_name: Its name.
            time_zone: Its IANA time zone.
            name: The invited person's name.
            email: Where to send it.
            token: The secret for the link.
            expires_at: When the link stops working.

        Returns:
            Whether the email provider accepted it.
        """
        if self._notifier is None:
            return False
        try:
            message = invitation_message(
                InviteContext(
                    business_name=business_name,
                    invitee_name=name,
                    invitee_email=email,
                    join_url=self._invite_link(token),
                    expires_at=expires_at,
                    time_zone=time_zone,
                )
            )
        except Exception as exc:  # noqa: BLE001 (a stored detail may be unusable; the owner can correct it and resend)
            LOGGER.warning("invitation email could not be built (%s)", type(exc).__name__)
            return False
        return self._notifier.owner_notice(business_id, "team_invite", message, "staff") == "sent"

    def team(self, account: str, slug: str) -> TeamState:
        """Show the team.

        Args:
            account: The verified account identifier.
            slug: The business's public identifier.

        Returns:
            The staff, the invitations and the limit.

        Raises:
            NotFoundError: If the account is not on the business's team.
            PermissionDeniedError: If the account is a staff member.
        """
        now = datetime.now(UTC)
        with self._database.connection() as connection:
            business, _ = OwnerService._access(connection, account, slug, "owner")
            allowed: Any = connection.execute(
                "SELECT plan, trial_plan, trial_ends_at FROM businesses WHERE id = %s", (business.id,)
            ).fetchone()
            staff = [_member(row) for row in connection.execute(_STAFF, (business.id,)).fetchall()]
            invitations = [
                PendingInvitation(
                    invitation_id=row[0],
                    name=row[1],
                    email=row[2],
                    sent_at=row[3],
                    expires_at=row[4],
                    expired=row[4] <= now,
                )
                for row in connection.execute(
                    "SELECT id::text, name, email, sent_at, expires_at FROM team_invitations "
                    "WHERE business_id = %s AND status = 'pending' ORDER BY created_at",
                    (business.id,),
                ).fetchall()
            ]
        return TeamState(
            staff=tuple(staff),
            invitations=tuple(invitations),
            limit=MAX_STAFF,
            access_allowed=team_access_allowed(allowed[0], allowed[1], allowed[2], now),
        )

    def invite(self, account: str, slug: str, name: str, email: str) -> tuple[PendingInvitation, bool]:
        """Invite someone to join the business's team and email them the link.

        Args:
            account: The verified account identifier.
            slug: The business's public identifier.
            name: The name to show for them.
            email: The address to send the invitation to, in lower case.

        Returns:
            The invitation, and whether the email provider accepted the email.

        Raises:
            NotFoundError: If the account is not on the business's team.
            PermissionDeniedError: If the account is a staff member.
            InvalidChangeError: If the plan does not include staff, or invitations are unavailable.
            ConflictError: If the address is already linked to a business or invited, the places are taken, or too
                many invitations were sent today.
        """
        address = email.strip().lower()
        self._invite_link("probe")
        token = secrets.token_urlsafe(32)
        expires_at = datetime.now(UTC) + timedelta(days=INVITE_DAYS)
        with self._database.connection() as connection:
            business, _ = OwnerService._access(connection, account, slug, "owner")
            row = self._lock_business(connection, business.id)
            if not team_access_allowed(row[2], row[3], row[4], datetime.now(UTC)):
                raise InvalidChangeError("Staff accounts are part of the Pro plan.")
            if address == row[5]:
                raise ConflictError("That is your own address. Invite your staff member's address.")
            connection.execute(
                "UPDATE team_invitations SET status = 'cancelled' "
                "WHERE business_id = %s AND email = %s AND status = 'pending' AND expires_at <= now()",
                (business.id, address),
            )
            same: Any = connection.execute(
                "SELECT 1 FROM team_invitations WHERE business_id = %s AND email = %s AND status = 'pending'",
                (business.id, address),
            ).fetchone()
            if same is not None:
                raise ConflictError("That address has already been invited. Send the invitation again instead.")
            linked: Any = connection.execute(
                "SELECT 1 FROM businesses WHERE lower(account_email) = %s "
                "UNION ALL SELECT 1 FROM team_invitations WHERE email = %s AND status IN ('pending', 'accepted') "
                "AND NOT (status = 'pending' AND expires_at <= now()) LIMIT 1",
                (address, address),
            ).fetchone()
            if linked is not None:
                raise ConflictError(LINK_TAKEN)
            if self._open_places(connection, business.id) >= MAX_STAFF:
                raise ConflictError(f"You can have {MAX_STAFF} staff, counting invitations that are still open.")
            today: Any = connection.execute(
                "SELECT count(*) FROM team_invitations WHERE business_id = %s AND created_at > now() - interval '1 day'",
                (business.id,),
            ).fetchone()
            if int(today[0]) >= MAX_INVITATIONS_PER_DAY:
                raise ConflictError("Too many invitations today. Try again tomorrow.")
            created: Any = connection.execute(
                "INSERT INTO team_invitations (business_id, email, name, token_hash, expires_at) "
                "VALUES (%s, %s, %s, %s, %s) RETURNING id::text, sent_at",
                (business.id, address, name, hash_token(token), expires_at),
            ).fetchone()
        sent = self._send(business.id, row[0], row[1], name, address, token, expires_at)
        pending = PendingInvitation(
            invitation_id=created[0], name=name, email=address, sent_at=created[1], expires_at=expires_at, expired=False
        )
        return pending, sent

    def resend(self, account: str, slug: str, invitation_id: str) -> tuple[PendingInvitation, bool]:
        """Send an invitation again with a new link. The old link stops working, and the days start again.

        Args:
            account: The verified account identifier.
            slug: The business's public identifier.
            invitation_id: The invitation.

        Returns:
            The invitation, and whether the email provider accepted the email.

        Raises:
            NotFoundError: If there is no such open invitation.
            PermissionDeniedError: If the account is a staff member.
            InvalidChangeError: If the plan does not include staff.
            ConflictError: If it was sent less than a minute ago, it was sent again too often today, or the places are
                taken by others.
        """
        self._invite_link("probe")
        token = secrets.token_urlsafe(32)
        expires_at = datetime.now(UTC) + timedelta(days=INVITE_DAYS)
        with self._database.connection() as connection:
            business, _ = OwnerService._access(connection, account, slug, "owner")
            row = self._lock_business(connection, business.id)
            if not team_access_allowed(row[2], row[3], row[4], datetime.now(UTC)):
                raise InvalidChangeError("Staff accounts are part of the Pro plan.")
            found: Any = connection.execute(
                "SELECT name, email, sent_at, resends, resends_since FROM team_invitations "
                "WHERE id::text = %s AND business_id = %s AND status = 'pending' FOR UPDATE",
                (invitation_id, business.id),
            ).fetchone()
            if found is None:
                raise NotFoundError("Invitation not found.")
            if found[2] > datetime.now(UTC) - RESEND_AFTER:
                raise ConflictError("That invitation was sent a moment ago. Wait a minute before sending it again.")
            if self._open_places(connection, business.id, besides=invitation_id) >= MAX_STAFF:
                raise ConflictError(f"You can have {MAX_STAFF} staff, counting invitations that are still open.")
            # The count covers the day since the first send again; after that day it starts over.
            same_day = found[4] > datetime.now(UTC) - timedelta(days=1)
            if same_day and found[3] >= MAX_RESENDS_PER_DAY:
                raise ConflictError("That invitation was sent again too many times today. Try again tomorrow.")
            connection.execute(
                "UPDATE team_invitations SET token_hash = %s, expires_at = %s, sent_at = now(), "
                "resends = %s, resends_since = %s WHERE id::text = %s AND business_id = %s",
                (
                    hash_token(token),
                    expires_at,
                    found[3] + 1 if same_day else 1,
                    found[4] if same_day else datetime.now(UTC),
                    invitation_id,
                    business.id,
                ),
            )
            sent_at: Any = connection.execute(
                "SELECT sent_at FROM team_invitations WHERE id::text = %s", (invitation_id,)
            ).fetchone()
        sent = self._send(business.id, row[0], row[1], found[0], found[1], token, expires_at)
        pending = PendingInvitation(
            invitation_id=invitation_id,
            name=found[0],
            email=found[1],
            sent_at=sent_at[0],
            expires_at=expires_at,
            expired=False,
        )
        return pending, sent

    def cancel_invitation(self, account: str, slug: str, invitation_id: str) -> None:
        """Withdraw an invitation. Its link stops working.

        Args:
            account: The verified account identifier.
            slug: The business's public identifier.
            invitation_id: The invitation.

        Raises:
            NotFoundError: If there is no such open invitation.
            PermissionDeniedError: If the account is a staff member.
        """
        with self._database.connection() as connection:
            business, _ = OwnerService._access(connection, account, slug, "owner")
            done: Any = connection.execute(
                "UPDATE team_invitations SET status = 'cancelled' "
                "WHERE id::text = %s AND business_id = %s AND status = 'pending' RETURNING id",
                (invitation_id, business.id),
            ).fetchone()
        if done is None:
            raise NotFoundError("Invitation not found.")

    def set_permissions(self, account: str, slug: str, member_id: str, changes: PermissionChanges) -> StaffMember:
        """Change what a staff member may do. It applies from their next request.

        Args:
            account: The verified account identifier.
            slug: The business's public identifier.
            member_id: The staff member, as :class:`StaffMember` gives it.
            changes: The switches to change.

        Returns:
            The staff member after the change.

        Raises:
            NotFoundError: If there is no such staff member.
            PermissionDeniedError: If the account is a staff member.
        """
        given = sorted(changes.model_fields_set)
        assignments = ", ".join(f"{_COLUMNS[name]} = %s" for name in given)
        with self._database.connection() as connection:
            business, _ = OwnerService._access(connection, account, slug, "owner")
            changed: Any = connection.execute(
                f"UPDATE business_members SET {assignments} "
                "WHERE member_id::text = %s AND business_id = %s AND role = 'staff' "
                "RETURNING member_id::text, display_name, can_add_bookings, can_cancel_refund, can_request_payment, "
                "can_manage_days_off",
                (*(getattr(changes, name) for name in given), member_id, business.id),
            ).fetchone()
        if changed is None:
            raise NotFoundError("Staff member not found.")
        return _member(changed)

    def remove_member(self, account: str, slug: str, member_id: str) -> None:
        """Take a staff member off the team. Their access stops at once; their past work keeps their name.

        Args:
            account: The verified account identifier.
            slug: The business's public identifier.
            member_id: The staff member.

        Raises:
            NotFoundError: If there is no such staff member.
            PermissionDeniedError: If the account is a staff member.
        """
        with self._database.connection() as connection:
            business, _ = OwnerService._access(connection, account, slug, "owner")
            gone: Any = connection.execute(
                "DELETE FROM business_members WHERE member_id::text = %s AND business_id = %s AND role = 'staff' "
                "RETURNING user_id",
                (member_id, business.id),
            ).fetchone()
            if gone is None:
                raise NotFoundError("Staff member not found.")
            connection.execute(
                "UPDATE team_invitations SET status = 'removed' "
                "WHERE business_id = %s AND accepted_by = %s AND status = 'accepted'",
                (business.id, gone[0]),
            )

    def preview(self, token: str) -> InvitationPreview:
        """Show what an invitation link is for, before the person signs in.

        Args:
            token: The secret from the link.

        Returns:
            The business, the name and the address.

        Raises:
            NotFoundError: If the link is not valid, has run out, or was used or withdrawn. The answer is the same
                for every reason.
        """
        with self._database.connection() as connection:
            owner_of: Any = connection.execute(
                "SELECT app_private.business_id_for_invitation(%s)", (hash_token(token),)
            ).fetchone()
            row: Any = None
            if owner_of[0] is not None:
                set_business(connection, str(owner_of[0]))
                row = connection.execute(
                    "SELECT b.name, i.name, i.email FROM team_invitations i JOIN businesses b ON b.id = i.business_id "
                    "WHERE i.token_hash = %s AND i.status = 'pending' AND i.expires_at > now()",
                    (hash_token(token),),
                ).fetchone()
        if row is None:
            raise NotFoundError("This invitation isn't valid, or it has expired.")
        return InvitationPreview(business_name=row[0], name=row[1], email=row[2])

    def accept(self, account: str, email: str | None, token: str) -> str:
        """Join the business's team as staff, using an invitation link.

        Args:
            account: The verified account identifier.
            email: The signed-in account's verified address, or ``None`` if the token has none.
            token: The secret from the link.

        Returns:
            The business's public identifier. Accepting again with the same account returns it again.

        Raises:
            NotFoundError: If the link is not valid.
            PermissionDeniedError: If the account's address is not the one invited.
            InvalidChangeError: If the link has run out or was withdrawn, or the plan no longer includes staff.
            ConflictError: If the account already manages or works for a business, or the places are taken.
        """
        with self._database.connection() as connection:
            # Lock the business first, then the invitation, the order every other operation uses.
            owner_of: Any = connection.execute(
                "SELECT app_private.business_id_for_invitation(%s)", (hash_token(token),)
            ).fetchone()
            if owner_of[0] is None:
                raise NotFoundError("This invitation isn't valid, or it has expired.")
            set_business(connection, str(owner_of[0]))
            row = self._lock_business(connection, str(owner_of[0]))
            found: Any = connection.execute(
                "SELECT i.id::text, i.business_id::text, i.email, i.name, i.status, i.expires_at, i.accepted_by, "
                "b.slug FROM team_invitations i JOIN businesses b ON b.id = i.business_id "
                "WHERE i.token_hash = %s FOR UPDATE OF i",
                (hash_token(token),),
            ).fetchone()
            if found is None:
                raise NotFoundError("This invitation isn't valid, or it has expired.")
            invitation_id, business_id, invited, name, status, expires_at, accepted_by, slug = found
            if status == "accepted" and str(accepted_by) == account:
                return str(slug)
            if not email or email.strip().lower() != invited:
                raise PermissionDeniedError("This invitation is for a different email address. Sign in with that one.")
            if status != "pending" or expires_at <= datetime.now(UTC):
                raise InvalidChangeError(
                    "This invitation has expired or was withdrawn. Ask the owner to send it again."
                )
            if not team_access_allowed(row[2], row[3], row[4], datetime.now(UTC)):
                raise InvalidChangeError("Staff accounts are not available for this business right now.")
            staff: Any = connection.execute(
                "SELECT count(*) FROM business_members WHERE business_id = %s AND role = 'staff'", (business_id,)
            ).fetchone()
            if int(staff[0]) >= MAX_STAFF:
                raise ConflictError("This team is full. Ask the owner.")
            try:
                with connection.transaction():
                    connection.execute(
                        "INSERT INTO business_members (business_id, user_id, role, display_name) "
                        "VALUES (%s, %s, 'staff', %s)",
                        (business_id, account, name),
                    )
            except errors.UniqueViolation:
                raise ConflictError("This account already manages or works for a business.") from None
            connection.execute(
                "UPDATE team_invitations SET status = 'accepted', accepted_by = %s, accepted_at = now() WHERE id::text = %s",
                (account, invitation_id),
            )
        return str(slug)
