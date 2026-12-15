"""Tests for staff accounts against a real PostgreSQL database.

Skipped unless ``BOOKING_TEST_DATABASE_URL`` is set. The database must have every migration applied. Each test builds a
Pro business with an owner, and a second business, and deletes everything afterwards.

What these tests establish: an invitation link works once, for the invited address only, until it expires, and only a
hash of its secret is stored; a staff member starts with every switch off and can then only look at bookings, services,
hours and days off; each switch opens exactly what it names; every owner operation is closed to staff unless named
(a list of every operation must be kept complete, or a test fails); removing staff, or a plan that no longer includes
staff, stops access on the very next request; an address already linked to a business is refused, at inviting and
again at accepting; at most two staff, counting open invitations; a staff cancel is recorded with the name, which
stays readable after the person is removed; a booking added by the owner or by staff allowed to ignores the notice
period and booking window but not hours, days off, other bookings or the past, is free or paid at the venue, records
who added it, emails the customer and tells the business who added it (not the owner, who did it); such staff may
move a booking too; and the service code works as the limited database role.
"""

import hashlib
import os
import secrets
import threading
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

import pytest
from test_app_api_role_postgres import LimitedDatabase

from booking.billing import BillingService
from booking.look import LookService
from booking.notify import Notifier
from booking.owner import (
    ConflictError,
    HoursBlock,
    InvalidChangeError,
    OwnerService,
    OwnerServiceRecord,
    PermissionDeniedError,
    ReminderChanges,
    ServiceChanges,
    SettingsChanges,
    SetupChanges,
)
from booking.payments import PaymentService
from booking.service import (
    BookingRequest,
    BookingService,
    InvalidSlotError,
    NotFoundError,
    PaymentUnavailableError,
    SlotTakenError,
)
from booking.team import MAX_INVITATIONS_PER_DAY, MAX_RESENDS_PER_DAY, PermissionChanges, TeamService
from mail import Message
from postgres import Database, DatabaseSettings

URL_ENV = "BOOKING_TEST_DATABASE_URL"

pytestmark = pytest.mark.skipif(not os.environ.get(URL_ENV), reason=f"{URL_ENV} is not set")

SITE = "https://owners.example.com"


class RecordingMailer:
    """Keeps every message it is asked to send.

    Attributes:
        sent: The messages.
    """

    def __init__(self) -> None:
        """Create the mailer."""
        self.sent: list[Message] = []

    def send(self, message: Message) -> str:
        """Record a message.

        Args:
            message: The message.

        Returns:
            A provider identifier.
        """
        self.sent.append(message)
        return f"id-{len(self.sent)}"


@dataclass
class Shop:
    """A Pro business with an owner, a second business and the services that act on them.

    Attributes:
        database: The database boundary.
        owners: The owner service.
        team: The team service.
        mailer: The recording mailer.
        slug: The business.
        owner: Its owner's account.
        other_slug: A second business.
        other_owner: Its owner's account.
        reference: A confirmed booking at the business.
        day: The day of that booking.
        ids: Identifiers of both businesses, for cleaning up.
    """

    database: Database
    owners: OwnerService
    team: TeamService
    mailer: RecordingMailer
    slug: str
    owner: str
    other_slug: str
    other_owner: str
    reference: str
    day: date
    ids: list[str]


def link_secret(mailer: RecordingMailer, index: int = -1) -> str:
    """Read the secret out of the link in an invitation email.

    Args:
        mailer: The mailer.
        index: Which message.

    Returns:
        The secret.
    """
    text = mailer.sent[index].text
    return text.split("/join/#", 1)[1].split()[0]


@pytest.fixture
def shop() -> Iterator[Shop]:
    """Build a Pro business and a second one, each with an owner, hours and a free service, plus one booking.

    Yields:
        The shop.
    """
    database = Database(DatabaseSettings.from_env({"DATABASE_URL": os.environ[URL_ENV]}))
    tag = secrets.token_hex(5)
    slugs = [f"team-{tag}-a", f"team-{tag}-b"]
    accounts = [str(uuid.uuid4()), str(uuid.uuid4())]
    ids: list[str] = []
    with database.connection() as connection:
        for slug, account, email, plan in zip(
            slugs, accounts, (f"owner-{tag}@example.com", f"other-{tag}@example.com"), ("pro", "free")
        ):
            row: Any = connection.execute(
                "INSERT INTO businesses (slug, name, notice_minutes, plan, account_email, contact_email) "
                "VALUES (%s, 'Team Test', 0, %s, %s, 'desk@example.com') RETURNING id",
                (slug, plan, email),
            ).fetchone()
            business_id = str(row[0])
            ids.append(business_id)
            connection.execute(
                "INSERT INTO services (business_id, slug, name, duration_minutes, price_minor) "
                "VALUES (%s, 'hour', 'Hour', 60, 0)",
                (business_id,),
            )
            for weekday in range(7):
                connection.execute(
                    "INSERT INTO weekly_hours (business_id, weekday, start_time, end_time) "
                    "VALUES (%s, %s, '08:00', '20:00')",
                    (business_id, weekday),
                )
            connection.execute(
                "INSERT INTO business_members (business_id, user_id, role, display_name) VALUES (%s, %s, 'owner', %s)",
                (business_id, account, "Olive Owner" if slug.endswith("-a") else "Other Owner"),
            )
    mailer = RecordingMailer()
    notifier = Notifier(database, mailer, "https://book.example.com")
    day = datetime.now(UTC).date() + timedelta(days=3)
    confirmed = BookingService(database).create_booking(
        slugs[0],
        BookingRequest(
            service="hour", date=day, time="10:00", name="Pat Customer", email="pat@example.com", phone=None, note=None
        ),
    )
    try:
        yield Shop(
            database,
            OwnerService(database, notifier=notifier),
            TeamService(database, notifier, SITE),
            mailer,
            slugs[0],
            accounts[0],
            slugs[1],
            accounts[1],
            confirmed.reference,
            day,
            ids,
        )
    finally:
        with database.connection() as connection:
            for table in (
                "email_log",
                "reminder_tests",
                "team_invitations",
                "time_off",
                "bookings",
                "business_members",
                "weekly_hours",
                "services",
            ):
                connection.execute(f"DELETE FROM {table} WHERE business_id = ANY(%s::uuid[])", (ids,))
            connection.execute("DELETE FROM businesses WHERE id = ANY(%s::uuid[])", (ids,))
        database.close()


def join(shop: Shop, name: str = "Sam Staff", tag: str | None = None) -> tuple[str, str]:
    """Invite someone and let them accept, as a brand new account.

    Args:
        shop: The shop.
        name: The name to give.
        tag: A token to build the address from.

    Returns:
        The staff member's account and member identifier.
    """
    address = f"{(tag or secrets.token_hex(4))}@example.com"
    shop.team.invite(shop.owner, shop.slug, name, address)
    account = str(uuid.uuid4())
    assert shop.team.accept(account, address, link_secret(shop.mailer)) == shop.slug
    member = shop.team.team(shop.owner, shop.slug).staff[-1]
    return account, member.member_id


def test_an_invitation_is_emailed_once_and_only_its_hash_is_stored(shop: Shop) -> None:
    """The link goes to the invited address; the secret is in the email and nowhere in the database."""
    address = f"sam-{secrets.token_hex(3)}@example.com"
    pending, sent = shop.team.invite(shop.owner, shop.slug, "Sam Staff", address)
    assert sent is True
    assert [m.to for m in shop.mailer.sent] == [address]
    secret = link_secret(shop.mailer)
    assert shop.mailer.sent[0].text.count(secret) == 1
    with shop.database.connection() as connection:
        stored: Any = connection.execute(
            "SELECT token_hash, status, email FROM team_invitations WHERE id::text = %s", (pending.invitation_id,)
        ).fetchone()
        mentions: Any = connection.execute(
            "SELECT count(*) FROM team_invitations WHERE name ILIKE %s OR email ILIKE %s",
            (f"%{secret}%", f"%{secret}%"),
        ).fetchone()
    assert bytes(stored[0]) == hashlib.sha256(secret.encode()).digest()
    assert stored[1:] == ("pending", address)
    assert mentions[0] == 0
    assert shop.team.preview(secret).email == address


def test_the_link_works_for_the_invited_address_only(shop: Shop) -> None:
    """Another address, no address, or another case of the right one: only the last is accepted."""
    address = f"sam-{secrets.token_hex(3)}@example.com"
    shop.team.invite(shop.owner, shop.slug, "Sam Staff", address)
    secret = link_secret(shop.mailer)
    account = str(uuid.uuid4())
    for wrong in ("someone@example.com", None, ""):
        with pytest.raises(PermissionDeniedError):
            shop.team.accept(account, wrong, secret)
    assert shop.team.accept(account, address.upper(), secret) == shop.slug
    assert shop.team.accept(account, address, secret) == shop.slug
    with pytest.raises(PermissionDeniedError):
        shop.team.accept(str(uuid.uuid4()), "someone@example.com", secret)
    with pytest.raises(InvalidChangeError):
        shop.team.accept(str(uuid.uuid4()), address, secret)


def test_a_wrong_or_unknown_secret_is_not_found(shop: Shop) -> None:
    """Nothing about a link that was never issued is revealed."""
    for bad in ("x" * 43, secrets.token_urlsafe(32)):
        with pytest.raises(NotFoundError):
            shop.team.preview(bad)
        with pytest.raises(NotFoundError):
            shop.team.accept(str(uuid.uuid4()), "a@example.com", bad)


def test_a_new_staff_member_starts_with_every_switch_off(shop: Shop) -> None:
    """They are staff of this business only, shown with all four switches off."""
    account, member_id = join(shop)
    listed = shop.owners.memberships(account)
    assert [(m.slug, m.role, m.team_access) for m in listed] == [(shop.slug, "staff", True)]
    assert listed[0].permissions is not None and not any(listed[0].permissions.model_dump().values())
    state = shop.team.team(shop.owner, shop.slug)
    assert [s.member_id for s in state.staff] == [member_id]
    assert state.invitations == ()


def phone_booking(day: date, start: str, **changes: Any) -> BookingRequest:
    """Build a booking the business adds for a customer.

    Args:
        day: The local date.
        start: The local start.
        **changes: Fields to change.

    Returns:
        The request.
    """
    fields: dict[str, Any] = {
        "service": "hour",
        "date": day,
        "time": start,
        "name": "Phone Customer",
        "email": "phone@example.com",
        "phone": None,
        "note": None,
    }
    return BookingRequest(**{**fields, **changes})


def allowed_staff(shop: Shop) -> str:
    """Add a staff member with the add bookings switch on.

    Args:
        shop: The shop.

    Returns:
        Their account.
    """
    account, member_id = join(shop)
    shop.team.set_permissions(shop.owner, shop.slug, member_id, PermissionChanges(add_bookings=True))
    return account


def strict_rules(shop: Shop) -> None:
    """Give the business a week of notice and a one-day booking window, so a customer could not book ``shop.day``.

    Args:
        shop: The shop.
    """
    with shop.database.connection() as connection:
        connection.execute(
            "UPDATE businesses SET notice_minutes = 10080, window_days = 1 WHERE slug = %s", (shop.slug,)
        )


def public_methods() -> set[str]:
    """List the public operations of the owner service, apart from those that start from an account alone."""
    return {n for n in dir(OwnerService) if not n.startswith("_")} - {"memberships", "create_business"}


def calls(shop: Shop) -> dict[str, Callable[[str], object]]:
    """Build one call for every public owner operation, to be run as a given account.

    Args:
        shop: The shop.

    Returns:
        The calls by operation name.
    """
    o, s = shop.owners, shop.slug
    record = OwnerServiceRecord(
        slug="extra", name="Extra", duration_minutes=30, price_minor=0, active=True, sort_order=1
    )
    return {
        "bookings": lambda a: o.bookings(a, s, shop.day, 7),
        "booking_by_reference": lambda a: o.booking_by_reference(a, s, shop.reference),
        "week_figures": lambda a: o.week_figures(a, s),
        "email_usage": lambda a: o.email_usage(a, s),
        "period_figures": lambda a: o.period_figures(a, s, 4),
        "customers": lambda a: o.customers(a, s),
        "customer": lambda a: o.customer(a, s, shop.reference),
        "search_bookings": lambda a: o.search_bookings(a, s, "Pat"),
        "services": lambda a: o.services(a, s),
        "hours": lambda a: o.hours(a, s),
        "time_off": lambda a: o.time_off(a, s),
        "add_time_off": lambda a: o.add_time_off(
            a, s, shop.day + timedelta(days=30), shop.day + timedelta(days=30), None
        ),
        "remove_time_off": lambda a: o.remove_time_off(a, s, str(uuid.uuid4())),
        "cancel_booking": lambda a: o.cancel_booking(a, s, shop.reference),
        "create_service": lambda a: o.create_service(a, s, record),
        "update_service": lambda a: o.update_service(a, s, "hour", ServiceChanges(active=True)),
        "replace_hours": lambda a: o.replace_hours(a, s, [HoursBlock(weekday=1, start=time(9, 0), end=time(17, 0))]),
        "settings": lambda a: o.settings(a, s),
        "update_settings": lambda a: o.update_settings(a, s, SettingsChanges(window_days=20)),
        "reminder_settings": lambda a: o.reminder_settings(a, s),
        "update_reminder_settings": lambda a: o.update_reminder_settings(a, s, ReminderChanges(day_enabled=True)),
        "preview_reminder": lambda a: o.preview_reminder(a, s, None),
        "send_reminder_test": lambda a: o.send_reminder_test(a, s, "me@example.com", None),
        "setup_state": lambda a: o.setup_state(a, s),
        "update_setup_state": lambda a: o.update_setup_state(a, s, SetupChanges(hidden=True)),
        "open_times": lambda a: o.open_times(a, s, "hour", shop.day, 1),
        "add_booking": lambda a: o.add_booking(a, s, phone_booking(shop.day, "14:00")),
        "move_booking": lambda a: o.move_booking(a, s, shop.reference, shop.day, "15:00"),
    }


# What a staff member may do with no switch on, and what each switch adds. Everything else is for the owner.
STAFF_VIEWS = {"bookings", "booking_by_reference", "search_bookings", "services", "hours", "time_off"}
SWITCH_OPENS = {
    "manage_days_off": {"add_time_off", "remove_time_off"},
    "cancel_refund": {"cancel_booking"},
    "add_bookings": {"add_booking", "move_booking", "open_times"},
    "request_payment": set(),
}


def test_every_owner_operation_is_listed_here(shop: Shop) -> None:
    """A new owner operation must be added to the list above, so it is decided for staff before it ships."""
    assert set(calls(shop)) == public_methods()


def test_with_no_switch_on_staff_can_only_look(shop: Shop) -> None:
    """The six looking operations work; every other owner operation is refused with a permission error."""
    account, _ = join(shop)
    for name, call in calls(shop).items():
        if name in STAFF_VIEWS:
            call(account)
        else:
            with pytest.raises(PermissionDeniedError):
                call(account)


@pytest.mark.parametrize("switch", sorted(SWITCH_OPENS))
def test_each_switch_opens_exactly_what_it_names(shop: Shop, switch: str) -> None:
    """With one switch on, only its operations are no longer refused; the rest of the owner's are still refused."""
    account, member_id = join(shop)
    shop.team.set_permissions(shop.owner, shop.slug, member_id, PermissionChanges(**{switch: True}))
    opened = STAFF_VIEWS | SWITCH_OPENS[switch]
    for name, call in calls(shop).items():
        if name in opened:
            try:
                call(account)
            except PermissionDeniedError:
                pytest.fail(f"{name} was refused with {switch} on")
            except Exception:  # noqa: BLE001 (a business rule may refuse it; only a permission refusal is wrong here)
                pass
        else:
            with pytest.raises(PermissionDeniedError):
                call(account)


def test_the_owner_may_do_every_operation(shop: Shop) -> None:
    """No operation refuses the owner for permission."""
    for name, call in calls(shop).items():
        try:
            call(shop.owner)
        except PermissionDeniedError:
            pytest.fail(f"{name} refused the owner")
        except Exception:  # noqa: BLE001
            pass


def test_staff_cannot_manage_the_team(shop: Shop) -> None:
    """Even with every switch on, staff cannot invite, change switches, remove anyone or read the team."""
    account, member_id = join(shop)
    shop.team.set_permissions(
        shop.owner,
        shop.slug,
        member_id,
        PermissionChanges(add_bookings=True, cancel_refund=True, request_payment=True, manage_days_off=True),
    )
    attempts: list[Callable[[], object]] = [
        lambda: shop.team.team(account, shop.slug),
        lambda: shop.team.invite(account, shop.slug, "Other Person", "other-person@example.com"),
        lambda: shop.team.set_permissions(account, shop.slug, member_id, PermissionChanges(add_bookings=False)),
        lambda: shop.team.remove_member(account, shop.slug, member_id),
        lambda: shop.team.cancel_invitation(account, shop.slug, str(uuid.uuid4())),
    ]
    for attempt in attempts:
        with pytest.raises(PermissionDeniedError):
            attempt()
    assert shop.team.team(shop.owner, shop.slug).staff[0].permissions.cancel_refund is True


def test_staff_cannot_reach_plan_payments_or_the_look(shop: Shop) -> None:
    """Payments, plan billing and the page look are owner-only: staff get not found, or a permission error."""
    account, _ = join(shop)
    with shop.database.connection() as connection:
        with pytest.raises(NotFoundError):
            PaymentService._member_business(connection, account, shop.slug)
        with pytest.raises(NotFoundError):
            BillingService._member(connection, account, shop.slug)
        PaymentService._member_business(connection, shop.owner, shop.slug)
    with pytest.raises(PermissionDeniedError):
        LookService(shop.database).state(account, shop.slug)


def test_an_account_on_another_business_is_not_staff_here(shop: Shop) -> None:
    """The second business's owner has no access to the first, switches or not."""
    with pytest.raises(NotFoundError):
        shop.owners.bookings(shop.other_owner, shop.slug, shop.day, 7)
    with pytest.raises(NotFoundError):
        shop.team.team(shop.other_owner, shop.slug)


def test_removing_staff_stops_access_at_once_and_history_keeps_the_name(shop: Shop) -> None:
    """The next request fails; a cancel they made still shows their name, marked as removed; they can be invited again."""
    address = f"sam-{secrets.token_hex(3)}@example.com"
    shop.team.invite(shop.owner, shop.slug, "Sam Staff", address)
    account = str(uuid.uuid4())
    shop.team.accept(account, address, link_secret(shop.mailer))
    member = shop.team.team(shop.owner, shop.slug).staff[0]
    shop.team.set_permissions(shop.owner, shop.slug, member.member_id, PermissionChanges(cancel_refund=True))
    _, cancelled = shop.owners.cancel_booking(account, shop.slug, shop.reference)
    assert (cancelled.status, cancelled.cancelled_by_name) == ("cancelled", "Sam Staff")
    told = {m.to: m.text for m in shop.mailer.sent if "cancelled" in m.subject.lower()}
    assert "Cancelled by: Sam Staff" in told["desk@example.com"]
    assert "by the business" in told["pat@example.com"]
    with shop.database.connection() as connection:
        row: Any = connection.execute(
            "SELECT cancelled_by, cancelled_by_user::text, cancelled_by_name FROM bookings WHERE reference = %s",
            (shop.reference,),
        ).fetchone()
    assert row == ("staff", account, "Sam Staff")
    shop.team.remove_member(shop.owner, shop.slug, member.member_id)
    with pytest.raises(NotFoundError):
        shop.owners.bookings(account, shop.slug, shop.day, 7)
    assert shop.owners.memberships(account) == []
    _, seen = shop.owners.booking_by_reference(shop.owner, shop.slug, shop.reference)
    assert seen.cancelled_by_name == "Sam Staff (removed)"
    shop.team.invite(shop.owner, shop.slug, "Sam Again", address)
    assert shop.team.preview(link_secret(shop.mailer)).name == "Sam Again"


def test_an_owner_cancel_is_recorded_as_the_owner(shop: Shop) -> None:
    """The owner's own cancel keeps ``owner`` and their name, and no staff email is involved."""
    _, cancelled = shop.owners.cancel_booking(shop.owner, shop.slug, shop.reference)
    assert cancelled.cancelled_by_name == "Olive Owner"
    with shop.database.connection() as connection:
        row: Any = connection.execute(
            "SELECT cancelled_by FROM bookings WHERE reference = %s", (shop.reference,)
        ).fetchone()
    assert row[0] == "owner"


def test_a_plan_without_staff_stops_them_at_once(shop: Shop) -> None:
    """Free, or a Starter trial, pauses staff; the Pro plan or a Pro trial restores them; their settings are kept."""
    account, member_id = join(shop)
    shop.team.set_permissions(shop.owner, shop.slug, member_id, PermissionChanges(cancel_refund=True))

    def plan(plan_name: str, trial_plan: str | None, ends: datetime | None) -> None:
        """Put the business on a plan, with or without a trial."""
        with shop.database.connection() as connection:
            connection.execute(
                "UPDATE businesses SET plan = %s, trial_plan = %s, trial_ends_at = %s WHERE slug = %s",
                (plan_name, trial_plan, ends, shop.slug),
            )

    soon = datetime.now(UTC) + timedelta(days=5)
    for paused in (
        ("free", None, None),
        ("free", "starter", soon),
        ("starter", None, None),
        ("free", "pro", datetime.now(UTC) - timedelta(days=1)),
    ):
        plan(*paused)
        with pytest.raises(PermissionDeniedError):
            shop.owners.bookings(account, shop.slug, shop.day, 7)
        assert [m.team_access for m in shop.owners.memberships(account)] == [False]
        assert shop.team.team(shop.owner, shop.slug).access_allowed is False
        with pytest.raises(InvalidChangeError):
            shop.team.invite(shop.owner, shop.slug, "New Person", f"new-{secrets.token_hex(3)}@example.com")
    for allowed in (("free", "pro", soon), ("pro", None, None)):
        plan(*allowed)
        shop.owners.bookings(account, shop.slug, shop.day, 7)
        assert shop.team.team(shop.owner, shop.slug).staff[0].permissions.cancel_refund is True


def test_a_pro_trial_that_ends_pauses_staff_and_an_invitation_cannot_be_accepted(shop: Shop) -> None:
    """When the plan stops including staff after an invitation was sent, accepting is refused."""
    address = f"sam-{secrets.token_hex(3)}@example.com"
    shop.team.invite(shop.owner, shop.slug, "Sam Staff", address)
    with shop.database.connection() as connection:
        connection.execute("UPDATE businesses SET plan = 'free' WHERE slug = %s", (shop.slug,))
    with pytest.raises(InvalidChangeError):
        shop.team.accept(str(uuid.uuid4()), address, link_secret(shop.mailer))


def test_at_most_two_staff_counting_open_invitations(shop: Shop) -> None:
    """Two places; a third is refused until one is freed, by cancelling, or by removing."""
    first = shop.team.invite(shop.owner, shop.slug, "One Person", f"one-{secrets.token_hex(3)}@example.com")[0]
    shop.team.invite(shop.owner, shop.slug, "Two Person", f"two-{secrets.token_hex(3)}@example.com")
    with pytest.raises(ConflictError):
        shop.team.invite(shop.owner, shop.slug, "Three Person", f"three-{secrets.token_hex(3)}@example.com")
    shop.team.cancel_invitation(shop.owner, shop.slug, first.invitation_id)
    shop.team.invite(shop.owner, shop.slug, "Three Person", f"three-{secrets.token_hex(3)}@example.com")
    with pytest.raises(ConflictError):
        shop.team.invite(shop.owner, shop.slug, "Four Person", f"four-{secrets.token_hex(3)}@example.com")


def test_an_address_linked_to_a_business_is_refused(shop: Shop) -> None:
    """Another owner's address, an address invited elsewhere or here, and the owner's own address are all refused."""
    with shop.database.connection() as connection:
        other: Any = connection.execute(
            "SELECT account_email FROM businesses WHERE slug = %s", (shop.other_slug,)
        ).fetchone()
        own: Any = connection.execute("SELECT account_email FROM businesses WHERE slug = %s", (shop.slug,)).fetchone()
    with pytest.raises(ConflictError):
        shop.team.invite(shop.owner, shop.slug, "Other Owner", other[0].upper())
    with pytest.raises(ConflictError):
        shop.team.invite(shop.owner, shop.slug, "Myself", own[0])
    address = f"sam-{secrets.token_hex(3)}@example.com"
    shop.team.invite(shop.owner, shop.slug, "Sam Staff", address)
    with pytest.raises(ConflictError):
        shop.team.invite(shop.owner, shop.slug, "Sam Again", address)
    with shop.database.connection() as connection:
        connection.execute("UPDATE businesses SET plan = 'pro' WHERE slug = %s", (shop.other_slug,))
    with pytest.raises(ConflictError):
        shop.team.invite(shop.other_owner, shop.other_slug, "Sam Elsewhere", address)


def test_an_account_that_already_runs_a_business_cannot_accept(shop: Shop) -> None:
    """The one-business-per-account rule holds at accepting, even for an address nothing recorded."""
    with shop.database.connection() as connection:
        connection.execute("UPDATE businesses SET account_email = NULL WHERE slug = %s", (shop.other_slug,))
    address = f"elsewhere-{secrets.token_hex(3)}@example.com"
    shop.team.invite(shop.owner, shop.slug, "Elsewhere", address)
    with pytest.raises(ConflictError):
        shop.team.accept(shop.other_owner, address, link_secret(shop.mailer))
    assert [m.slug for m in shop.owners.memberships(shop.other_owner)] == [shop.other_slug]
    assert shop.team.preview(link_secret(shop.mailer)).email == address


def test_an_expired_link_is_refused_and_sending_again_replaces_it(shop: Shop) -> None:
    """Past its days the link fails; sending again makes a new link and the old one stops working."""
    address = f"sam-{secrets.token_hex(3)}@example.com"
    pending, _ = shop.team.invite(shop.owner, shop.slug, "Sam Staff", address)
    old = link_secret(shop.mailer)
    with shop.database.connection() as connection:
        connection.execute(
            "UPDATE team_invitations SET expires_at = now() - interval '1 hour', sent_at = now() - interval '2 hours' "
            "WHERE id::text = %s",
            (pending.invitation_id,),
        )
    with pytest.raises(NotFoundError):
        shop.team.preview(old)
    with pytest.raises(InvalidChangeError):
        shop.team.accept(str(uuid.uuid4()), address, old)
    assert shop.team.team(shop.owner, shop.slug).invitations[0].expired is True
    shop.team.resend(shop.owner, shop.slug, pending.invitation_id)
    new = link_secret(shop.mailer)
    assert new != old
    with pytest.raises(NotFoundError):
        shop.team.preview(old)
    assert shop.team.preview(new).email == address
    with pytest.raises(ConflictError):
        shop.team.resend(shop.owner, shop.slug, pending.invitation_id)


def test_only_the_accepting_account_can_repeat_an_acceptance_after_the_link_runs_out(shop: Shop) -> None:
    """The invitation lookup does not filter by expiry, so the repeat is decided by accept: only the account that
    accepted gets the business again, and every other account is refused."""
    address = f"sam-{secrets.token_hex(3)}@example.com"
    shop.team.invite(shop.owner, shop.slug, "Sam Staff", address)
    secret = link_secret(shop.mailer)
    account = str(uuid.uuid4())
    assert shop.team.accept(account, address, secret) == shop.slug
    with shop.database.connection() as connection:
        connection.execute(
            "UPDATE team_invitations SET expires_at = now() - interval '1 hour' WHERE accepted_by = %s", (account,)
        )
    assert shop.team.accept(account, address, secret) == shop.slug
    with pytest.raises(InvalidChangeError):
        shop.team.accept(str(uuid.uuid4()), address, secret)
    with pytest.raises(PermissionDeniedError):
        shop.team.accept(str(uuid.uuid4()), "someone@example.com", secret)


def test_a_cancelled_invitation_stops_working(shop: Shop) -> None:
    """Withdrawing it makes the link fail, and the address can be invited again."""
    address = f"sam-{secrets.token_hex(3)}@example.com"
    pending, _ = shop.team.invite(shop.owner, shop.slug, "Sam Staff", address)
    secret = link_secret(shop.mailer)
    shop.team.cancel_invitation(shop.owner, shop.slug, pending.invitation_id)
    with pytest.raises(NotFoundError):
        shop.team.preview(secret)
    with pytest.raises(InvalidChangeError):
        shop.team.accept(str(uuid.uuid4()), address, secret)
    with pytest.raises(NotFoundError):
        shop.team.cancel_invitation(shop.owner, shop.slug, pending.invitation_id)
    shop.team.invite(shop.owner, shop.slug, "Sam Staff", address)


def test_invitations_per_day_are_limited(shop: Shop) -> None:
    """After five in a day, no more, even though each earlier one was withdrawn."""
    for n in range(MAX_INVITATIONS_PER_DAY):
        pending, _ = shop.team.invite(shop.owner, shop.slug, f"Person {n}", f"p{n}-{secrets.token_hex(3)}@example.com")
        shop.team.cancel_invitation(shop.owner, shop.slug, pending.invitation_id)
    with pytest.raises(ConflictError):
        shop.team.invite(shop.owner, shop.slug, "One Too Many", f"many-{secrets.token_hex(3)}@example.com")


def test_sending_again_is_limited_per_day_and_starts_over_the_next_day(shop: Shop) -> None:
    """After the daily number of resends no more go out, however long the owner waits a minute; a day later it resets."""
    address = f"sam-{secrets.token_hex(3)}@example.com"
    pending, _ = shop.team.invite(shop.owner, shop.slug, "Sam Staff", address)
    wait = "UPDATE team_invitations SET sent_at = now() - interval '2 minutes' WHERE id::text = %s"
    for _ in range(MAX_RESENDS_PER_DAY):
        with shop.database.connection() as connection:
            connection.execute(wait, (pending.invitation_id,))
        shop.team.resend(shop.owner, shop.slug, pending.invitation_id)
    sent_before = len(shop.mailer.sent)
    with shop.database.connection() as connection:
        connection.execute(wait, (pending.invitation_id,))
    with pytest.raises(ConflictError, match="too many times"):
        shop.team.resend(shop.owner, shop.slug, pending.invitation_id)
    assert len(shop.mailer.sent) == sent_before
    with shop.database.connection() as connection:
        connection.execute(
            "UPDATE team_invitations SET sent_at = now() - interval '2 minutes', "
            "resends_since = now() - interval '25 hours' WHERE id::text = %s",
            (pending.invitation_id,),
        )
    shop.team.resend(shop.owner, shop.slug, pending.invitation_id)
    assert len(shop.mailer.sent) == sent_before + 1
    with shop.database.connection() as connection:
        counted = connection.execute(
            "SELECT resends FROM team_invitations WHERE id::text = %s", (pending.invitation_id,)
        ).fetchone()
    assert counted is not None and counted[0] == 1


def test_one_business_cannot_touch_anothers_team(shop: Shop) -> None:
    """Invitations and members are looked up within the business named; another business's identifiers find nothing."""
    pending, _ = shop.team.invite(shop.owner, shop.slug, "Sam Staff", f"sam-{secrets.token_hex(3)}@example.com")
    with shop.database.connection() as connection:
        connection.execute("UPDATE businesses SET plan = 'pro' WHERE slug = %s", (shop.other_slug,))
    with pytest.raises(NotFoundError):
        shop.team.cancel_invitation(shop.other_owner, shop.other_slug, pending.invitation_id)
    with pytest.raises(NotFoundError):
        shop.team.resend(shop.other_owner, shop.other_slug, pending.invitation_id)
    with pytest.raises(NotFoundError):
        shop.team.set_permissions(
            shop.other_owner, shop.other_slug, str(uuid.uuid4()), PermissionChanges(add_bookings=True)
        )
    with pytest.raises(NotFoundError):
        shop.team.remove_member(shop.other_owner, shop.other_slug, str(uuid.uuid4()))


def test_the_team_code_works_as_the_limited_role(shop: Shop) -> None:
    """Inviting, accepting, switching, a staff cancel and removing all run with only the API role's privileges."""
    limited = LimitedDatabase(DatabaseSettings.from_env({"DATABASE_URL": os.environ[URL_ENV]}))
    try:
        mailer = RecordingMailer()
        notifier = Notifier(limited, mailer, "https://book.example.com")
        team = TeamService(limited, notifier, SITE)
        owners = OwnerService(limited, notifier=notifier)
        address = f"limited-{secrets.token_hex(3)}@example.com"
        team.invite(shop.owner, shop.slug, "Lee Limited", address)
        account = str(uuid.uuid4())
        team.accept(account, address, link_secret(mailer))
        member = team.team(shop.owner, shop.slug).staff[0]
        team.set_permissions(shop.owner, shop.slug, member.member_id, PermissionChanges(cancel_refund=True))
        owners.cancel_booking(account, shop.slug, shop.reference)
        team.remove_member(shop.owner, shop.slug, member.member_id)
        assert owners.memberships(account) == []
    finally:
        limited.close()


def test_two_accounts_racing_for_one_link_leave_exactly_one_staff_member(shop: Shop) -> None:
    """Of two accounts accepting the same link at the same moment, one joins and the other is refused."""
    address = f"race-{secrets.token_hex(3)}@example.com"
    shop.team.invite(shop.owner, shop.slug, "Race Staff", address)
    secret = link_secret(shop.mailer)
    results: list[str] = []
    gate = threading.Barrier(2)

    def accept() -> None:
        """Accept as a new account once both threads are ready, and note what happened."""
        account = str(uuid.uuid4())
        gate.wait()
        try:
            shop.team.accept(account, address, secret)
            results.append("joined")
        except InvalidChangeError:
            results.append("refused")

    threads = [threading.Thread(target=accept) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(results) == ["joined", "refused"]
    assert len(shop.team.team(shop.owner, shop.slug).staff) == 1


def test_staff_allowed_to_add_bookings_ignore_notice_and_window_and_are_named(shop: Shop) -> None:
    """A customer could not book that day; allowed staff can. The booking records them and the right emails go out."""
    strict_rules(shop)
    with pytest.raises(InvalidSlotError):
        BookingService(shop.database).create_booking(
            shop.slug, phone_booking(shop.day, "14:00", email="self@example.com")
        )
    account = allowed_staff(shop)
    shop.mailer.sent.clear()
    _, added = shop.owners.add_booking(account, shop.slug, phone_booking(shop.day, "14:00"))
    assert (added.status, added.payment_status, added.added_by) == ("confirmed", "not_required", "Sam Staff")
    with shop.database.connection() as connection:
        row: Any = connection.execute(
            "SELECT created_by::text, created_by_name FROM bookings WHERE reference = %s", (added.reference,)
        ).fetchone()
    assert row == (account, "Sam Staff")
    told = {m.to: m for m in shop.mailer.sent}
    assert "Booking confirmed" in told["phone@example.com"].subject
    assert "Added by: Sam Staff" in told["desk@example.com"].text
    assert "Added by" not in told["phone@example.com"].text


def test_a_booking_the_owner_adds_emails_the_customer_only(shop: Shop) -> None:
    """The owner needs no email about their own booking; the customer gets the usual confirmation."""
    shop.mailer.sent.clear()
    _, added = shop.owners.add_booking(shop.owner, shop.slug, phone_booking(shop.day, "14:00"))
    assert added.added_by == "Olive Owner"
    assert [m.to for m in shop.mailer.sent] == ["phone@example.com"]


def test_a_booking_the_customer_made_shows_no_added_by(shop: Shop) -> None:
    """The fixture booking was made by the customer."""
    _, seen = shop.owners.booking_by_reference(shop.owner, shop.slug, shop.reference)
    assert seen.added_by is None


def test_open_times_ignore_notice_and_window_but_show_other_bookings(shop: Shop) -> None:
    """Every session that day is offered to the business, except the one already booked."""
    strict_rules(shop)
    _, service, days = shop.owners.open_times(allowed_staff(shop), shop.slug, "hour", shop.day, 1)
    assert service.slug == "hour"
    taken = {slot.time for day in days for slot in day.slots if not slot.available}
    offered = {slot.time for day in days for slot in day.slots if slot.available}
    assert taken == {"10:00"}
    assert {"08:00", "14:00", "19:00"} <= offered


def test_added_bookings_keep_hours_days_off_other_bookings_and_the_past(shop: Shop) -> None:
    """Outside opening hours, on a day off, over another booking or in the past is refused."""
    account = allowed_staff(shop)
    attempts = [
        phone_booking(shop.day, "21:00"),
        phone_booking(shop.day, "10:00"),
        phone_booking(datetime.now(UTC).date() - timedelta(days=1), "10:00"),
    ]
    for request in attempts:
        with pytest.raises((InvalidSlotError, SlotTakenError)):
            shop.owners.add_booking(account, shop.slug, request)
    off = shop.day + timedelta(days=1)
    shop.owners.add_time_off(shop.owner, shop.slug, off, off, None)
    with pytest.raises(InvalidSlotError):
        shop.owners.add_booking(account, shop.slug, phone_booking(off, "12:00"))
    with shop.database.connection() as connection:
        count: Any = connection.execute(
            "SELECT count(*) FROM bookings b JOIN businesses z ON z.id = b.business_id WHERE z.slug = %s",
            (shop.slug,),
        ).fetchone()
    assert count[0] == 1


def test_repeating_an_added_booking_with_its_key_makes_one_booking(shop: Shop) -> None:
    """A double click with the same key returns the booking already made."""
    request = phone_booking(shop.day, "14:00", idempotency_key="phone-key-12345")
    _, first = shop.owners.add_booking(shop.owner, shop.slug, request)
    _, again = shop.owners.add_booking(shop.owner, shop.slug, request)
    assert first.reference == again.reference


def test_a_paid_added_booking_is_paid_at_the_venue_only(shop: Shop) -> None:
    """Without online payment set up a link is refused; at the venue works; no payment at the venue is refused."""
    with shop.database.connection() as connection:
        connection.execute(
            "INSERT INTO services (business_id, slug, name, duration_minutes, price_minor) "
            "VALUES (%s, 'paid', 'Paid', 60, 5000)",
            (shop.ids[0],),
        )
    with pytest.raises(PaymentUnavailableError):
        shop.owners.add_booking(shop.owner, shop.slug, phone_booking(shop.day, "14:00", service="paid", pay="online"))
    _, added = shop.owners.add_booking(shop.owner, shop.slug, phone_booking(shop.day, "14:00", service="paid"))
    assert (added.status, added.price_minor) == ("confirmed", 5000)
    with shop.database.connection() as connection:
        connection.execute("UPDATE businesses SET pay_at_venue = false WHERE slug = %s", (shop.slug,))
    with pytest.raises(PaymentUnavailableError):
        shop.owners.add_booking(shop.owner, shop.slug, phone_booking(shop.day, "16:00", service="paid", pay="venue"))


def test_allowed_staff_may_move_a_booking_beyond_the_window(shop: Shop) -> None:
    """The booking moves, the customer is told, and a taken, closed or unchanged time is refused."""
    strict_rules(shop)
    account = allowed_staff(shop)
    shop.owners.add_booking(shop.owner, shop.slug, phone_booking(shop.day, "14:00"))
    for start in ("14:00", "21:00", "10:00"):
        with pytest.raises(InvalidSlotError):
            shop.owners.move_booking(account, shop.slug, shop.reference, shop.day, start)
    shop.mailer.sent.clear()
    later = shop.day + timedelta(days=20)
    _, moved = shop.owners.move_booking(account, shop.slug, shop.reference.lower(), later, "15:00")
    assert moved.starts_at.date() == later
    assert sorted(m.to for m in shop.mailer.sent if "moved" in m.subject.lower()) == [
        "desk@example.com",
        "pat@example.com",
    ]


def test_only_a_confirmed_booking_that_has_not_started_can_be_moved(shop: Shop) -> None:
    """A cancelled booking, or one already started, stays where it is; an unknown reference is not found."""
    shop.owners.cancel_booking(shop.owner, shop.slug, shop.reference)
    with pytest.raises(InvalidChangeError):
        shop.owners.move_booking(shop.owner, shop.slug, shop.reference, shop.day, "15:00")
    _, added = shop.owners.add_booking(shop.owner, shop.slug, phone_booking(shop.day, "14:00"))
    with shop.database.connection() as connection:
        connection.execute(
            "UPDATE bookings SET starts_at = now() - interval '1 hour', ends_at = now(), blocked_until = now() "
            "WHERE reference = %s",
            (added.reference,),
        )
    with pytest.raises(InvalidChangeError):
        shop.owners.move_booking(shop.owner, shop.slug, added.reference, shop.day, "15:00")
    with pytest.raises(NotFoundError):
        shop.owners.move_booking(shop.owner, shop.slug, "AAAAAAAAAA", shop.day, "15:00")
