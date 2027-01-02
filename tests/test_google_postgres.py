"""Connecting, showing and disconnecting Google against a real database, with a stand-in for Google."""

import os
import secrets
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from cryptography.fernet import Fernet, MultiFernet
from test_manage_postgres import URL_ENV, World, world  # noqa: F401

from booking.google import (
    GoogleConnectionService,
    GoogleGrant,
    GoogleRefusedError,
    GoogleSetup,
    GoogleUnavailableError,
)
from booking.owner import ConflictError, InvalidChangeError, PermissionDeniedError
from booking.service import NotFoundError
from postgres import DatabaseUnavailableError

pytestmark = pytest.mark.skipif(not os.environ.get(URL_ENV), reason=f"{URL_ENV} is not set")

SITE = "https://app.example.com"


class StandIn:
    """Google, as far as the service can tell.

    Attributes:
        email: The account the next sign-in is for.
        calendar: Whether the calendar permission is given.
        fail_with: If set, the exchange raises it.
        exchanged: ``(code, verifier, redirect_uri)`` for each exchange.
        revoked: Each credential revoked.
        states: The state of each approval page.
    """

    def __init__(self) -> None:
        """Start with one willing account."""
        self.email = "owner@example.com"
        self.calendar = True
        self.fail_with: Exception | None = None
        self.exchanged: list[tuple[str, str, str]] = []
        self.revoked: list[str] = []
        self.states: list[str] = []

    def authorisation_page(self, redirect_uri: str, state: str, challenge: str) -> str:
        """Remember the state.

        Args:
            redirect_uri: The return address.
            state: The one-time value.
            challenge: The PKCE challenge.

        Returns:
            A page address.
        """
        self.states.append(state)
        return f"https://accounts.example.com/approve?back={redirect_uri}"

    def exchange(self, code: str, verifier: str, redirect_uri: str) -> GoogleGrant:
        """Give a grant whose credential names the code.

        Args:
            code: The code.
            verifier: The verifier.
            redirect_uri: The return address.

        Returns:
            The grant.

        Raises:
            Exception: The configured failure.
        """
        self.exchanged.append((code, verifier, redirect_uri))
        if self.fail_with is not None:
            raise self.fail_with
        return GoogleGrant(
            refresh_token=f"refresh-{code}",
            email=self.email,
            calendar=self.calendar,
            sub=f"sub-{self.email.strip().lower()}",
        )

    def revoke(self, refresh_token: str) -> bool:
        """Record the revocation.

        Args:
            refresh_token: The credential.

        Returns:
            ``True``.
        """
        self.revoked.append(refresh_token)
        return True


class Rig:
    """The service, its stand-in and its cipher for one test business.

    Attributes:
        world: The test business.
        google: The stand-in.
        cipher: The cipher in use.
        service: The service under test.
    """

    def __init__(self, world: World) -> None:  # noqa: F811
        """Wire the service to the stand-in.

        Args:
            world: The test business.
        """
        self.world = world
        self.google = StandIn()
        self.cipher = MultiFernet([Fernet(Fernet.generate_key())])
        self.service = GoogleConnectionService(world.database, GoogleSetup(self.google, self.cipher), SITE)

    def connect(self, code: str, account: str | None = None, slug: str | None = None) -> Any:
        """Go through a whole sign-in.

        Args:
            code: The code Google sends back.
            account: Who signs in; the owner by default.
            slug: The business; the test business by default.

        Returns:
            What the owner sees.
        """
        account, slug = account or self.world.owner, slug or self.world.slug
        self.service.start(account, slug)
        return self.service.finish(account, slug, code, self.google.states[-1])

    def one(self, query: str) -> Any:
        """Read one value about the test business.

        Args:
            query: A query taking the business's slug once.

        Returns:
            The row.
        """
        with self.world.database.connection() as connection:
            return connection.execute(query, (self.world.slug,)).fetchone()


STORED = (
    "SELECT g.account_email, g.refresh_token_encrypted, g.status, g.connected_by::text FROM google_connections g "
    "JOIN businesses z ON z.id = g.business_id WHERE z.slug = %s"
)
PENDING = "SELECT count(*) FROM google_sign_ins s JOIN businesses z ON z.id = s.business_id WHERE z.slug = %s"


@pytest.fixture
def rig(world: World) -> Rig:  # noqa: F811
    """Give the service for a fresh business.

    Args:
        world: The test business.

    Returns:
        The rig.
    """
    return Rig(world)


@pytest.fixture
def second(rig: Rig) -> Iterator[tuple[str, str]]:
    """Create another business with its own owner, and remove it afterwards.

    Args:
        rig: The first business's rig.

    Yields:
        ``(owner_account, slug)``.
    """
    account, slug = str(uuid.uuid4()), "test-" + secrets.token_hex(6)
    with rig.world.database.connection() as connection:
        row = connection.execute(
            "INSERT INTO businesses (slug, name) VALUES (%s, 'Second') RETURNING id", (slug,)
        ).fetchone()
        assert row is not None
        connection.execute(
            "INSERT INTO business_members (business_id, user_id, role) VALUES (%s, %s, 'owner')", (row[0], account)
        )
    try:
        yield account, slug
    finally:
        with rig.world.database.connection() as connection:
            connection.execute("DELETE FROM business_members WHERE business_id = %s", (row[0],))
            connection.execute("DELETE FROM businesses WHERE id = %s", (row[0],))


def test_a_sign_in_stores_the_token_encrypted(rig: Rig) -> None:
    """The owner sees the account; the database holds no readable token."""
    before = rig.service.connection(rig.world.owner, rig.world.slug)
    assert (before.available, before.connected) == (True, False)
    view = rig.connect("one")
    assert (view.connected, view.account_email, view.status) == (True, "owner@example.com", "working")
    email, encrypted, status, connected_by = rig.one(STORED)
    assert (email, status, connected_by) == ("owner@example.com", "working", rig.world.owner)
    assert "refresh-one" not in encrypted
    assert rig.cipher.decrypt(encrypted.encode()).decode() == "refresh-one"
    assert rig.google.exchanged[0][2] == f"{SITE}/app/settings/"
    assert rig.one(PENDING)[0] == 0


def test_a_state_works_once(rig: Rig) -> None:
    """Repeating the same code and state is refused without asking Google again."""
    rig.connect("one")
    with pytest.raises(InvalidChangeError):
        rig.service.finish(rig.world.owner, rig.world.slug, "one", rig.google.states[-1])
    assert len(rig.google.exchanged) == 1


def test_starting_again_replaces_the_earlier_sign_in(rig: Rig) -> None:
    """Only the newest approval page can finish."""
    rig.service.start(rig.world.owner, rig.world.slug)
    rig.service.start(rig.world.owner, rig.world.slug)
    assert rig.one(PENDING)[0] == 1
    with pytest.raises(InvalidChangeError):
        rig.service.finish(rig.world.owner, rig.world.slug, "one", rig.google.states[0])


def test_an_expired_sign_in_is_refused(rig: Rig) -> None:
    """After ten minutes the state is no use."""
    rig.service.start(rig.world.owner, rig.world.slug)
    with rig.world.database.connection() as connection:
        connection.execute(
            "UPDATE google_sign_ins SET created_at = now() - interval '20 minutes', "
            "expires_at = now() - interval '10 minutes' WHERE user_id = %s",
            (rig.world.owner,),
        )
    with pytest.raises(InvalidChangeError):
        rig.service.finish(rig.world.owner, rig.world.slug, "one", rig.google.states[-1])
    assert rig.google.exchanged == []


def test_another_business_cannot_finish_the_sign_in(rig: Rig, second: tuple[str, str]) -> None:
    """A state is tied to the person and business that started it."""
    rig.service.start(rig.world.owner, rig.world.slug)
    account, slug = second
    with pytest.raises(InvalidChangeError):
        rig.service.finish(account, slug, "one", rig.google.states[-1])
    with pytest.raises(NotFoundError):
        rig.service.finish(account, rig.world.slug, "one", rig.google.states[-1])
    assert rig.google.exchanged == []


def test_staff_and_strangers_are_refused(rig: Rig) -> None:
    """Only the owner may see or change the connection."""
    staff = str(uuid.uuid4())
    with rig.world.database.connection() as connection:
        connection.execute(
            "INSERT INTO business_members (business_id, user_id, role) "
            "SELECT id, %s, 'staff' FROM businesses WHERE slug = %s",
            (staff, rig.world.slug),
        )
    service, slug = rig.service, rig.world.slug
    for account, refused in ((staff, PermissionDeniedError), (str(uuid.uuid4()), NotFoundError)):
        for attempt in (
            lambda a=account: service.connection(a, slug),
            lambda a=account: service.start(a, slug),
            lambda a=account: service.finish(a, slug, "one", "s" * 43),
            lambda a=account: service.disconnect(a, slug),
        ):
            with pytest.raises(refused):
                attempt()


@pytest.mark.parametrize(
    ("failure", "raised"),
    [(GoogleRefusedError("no"), InvalidChangeError), (GoogleUnavailableError("down"), GoogleUnavailableError)],
)
def test_a_failed_exchange_stores_nothing(rig: Rig, failure: Exception, raised: type[Exception]) -> None:
    """The sign-in is used up and no connection appears."""
    rig.google.fail_with = failure
    with pytest.raises(raised):
        rig.connect("one")
    assert rig.one(STORED) is None
    assert rig.one(PENDING)[0] == 0


def test_without_the_calendar_permission_nothing_is_stored(rig: Rig) -> None:
    """Nothing is stored, the unsaved grant is left unrevoked, and the owner is told what to do."""
    rig.google.calendar = False
    with pytest.raises(InvalidChangeError, match="permission"):
        rig.connect("one")
    assert rig.one(STORED) is None
    assert rig.google.revoked == []


def test_connecting_the_same_account_again_replaces_the_token_without_revoking(rig: Rig) -> None:
    """Revoking would end the new grant too."""
    rig.connect("one")
    with rig.world.database.connection() as connection:
        connection.execute(
            "UPDATE google_connections SET status = 'broken' WHERE connected_by = %s", (rig.world.owner,)
        )
    view = rig.connect("two")
    assert view.status == "working"
    assert rig.cipher.decrypt(rig.one(STORED)[1].encode()).decode() == "refresh-two"
    assert rig.google.revoked == []


def remove_owner_during_exchange(rig: Rig) -> None:
    """Make the owner leave the business while Google is being asked.

    Args:
        rig: The rig.
    """
    answer = rig.google.exchange

    def exchange(code: str, verifier: str, redirect_uri: str) -> GoogleGrant:
        """Remove the owner, then answer.

        Args:
            code: The code.
            verifier: The verifier.
            redirect_uri: The return address.

        Returns:
            The grant.
        """
        with rig.world.database.connection() as connection:
            connection.execute("DELETE FROM business_members WHERE user_id = %s", (rig.world.owner,))
        return answer(code, verifier, redirect_uri)

    rig.google.exchange = exchange  # type: ignore[method-assign]


def test_a_grant_that_is_not_saved_is_left_alone(rig: Rig) -> None:
    """Nothing is stored, and an unsaved grant is not revoked without cross-tenant visibility."""
    remove_owner_during_exchange(rig)
    with pytest.raises(NotFoundError):
        rig.connect("one")
    assert rig.one(STORED) is None
    assert rig.google.revoked == []


def test_without_the_database_an_unsaved_grant_is_left_alone(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    """The first failure is the one reported."""
    answer = rig.google.exchange

    def refuse() -> Any:
        """Fail as the pool does.

        Raises:
            DatabaseUnavailableError: Always.
        """
        raise DatabaseUnavailableError("down")

    def exchange(code: str, verifier: str, redirect_uri: str) -> GoogleGrant:
        """Take the database away, then answer.

        Args:
            code: The code.
            verifier: The verifier.
            redirect_uri: The return address.

        Returns:
            The grant.
        """
        monkeypatch.setattr(rig.world.database, "connection", refuse)
        return answer(code, verifier, redirect_uri)

    rig.google.exchange = exchange  # type: ignore[method-assign]
    with pytest.raises(DatabaseUnavailableError):
        rig.connect("one")
    assert rig.google.revoked == []
    monkeypatch.undo()


def test_changing_account_revokes_the_old_one(rig: Rig) -> None:
    """The account no longer used is released at Google."""
    rig.connect("one")
    rig.google.email = "other@example.com"
    assert rig.connect("two").account_email == "other@example.com"
    assert rig.google.revoked == ["refresh-one"]


def test_disconnecting_forgets_and_revokes(rig: Rig) -> None:
    """The row goes and Google is told; doing it again is harmless."""
    rig.connect("one")
    view = rig.service.disconnect(rig.world.owner, rig.world.slug)
    assert (view.connected, view.account_email) == (False, None)
    assert rig.one(STORED) is None
    assert rig.google.revoked == ["refresh-one"]
    rig.service.disconnect(rig.world.owner, rig.world.slug)
    assert rig.google.revoked == ["refresh-one"]


def test_an_account_already_connected_to_another_business_is_refused(rig: Rig, second: tuple[str, str]) -> None:
    """One Google account connects to one business at a time; refusal does not revoke the first business."""
    account, slug = second
    rig.connect("one")
    with pytest.raises(ConflictError):
        rig.connect("two", account, slug)
    assert rig.google.revoked == []
    assert rig.service.connection(rig.world.owner, rig.world.slug).connected is True
    rig.service.disconnect(rig.world.owner, rig.world.slug)
    assert rig.google.revoked == ["refresh-one"]
    assert rig.connect("three", account, slug).connected is True


def test_an_unreadable_token_can_still_be_disconnected(rig: Rig) -> None:
    """If the key is lost the owner is not stuck."""
    rig.connect("one")
    other = MultiFernet([Fernet(Fernet.generate_key())])
    service = GoogleConnectionService(rig.world.database, GoogleSetup(rig.google, other), SITE)
    assert service.disconnect(rig.world.owner, rig.world.slug).connected is False
    assert rig.google.revoked == []


@pytest.mark.parametrize(("configured", "site"), [(False, SITE), (True, None)])
def test_without_settings_connecting_is_unavailable_but_disconnecting_works(
    rig: Rig, configured: bool, site: str | None
) -> None:
    """The owner sees that it is unavailable."""
    rig.connect("one")
    setup = GoogleSetup(rig.google, rig.cipher) if configured else None
    service = GoogleConnectionService(rig.world.database, setup, site)
    assert service.connection(rig.world.owner, rig.world.slug).available is False
    with pytest.raises(GoogleUnavailableError):
        service.start(rig.world.owner, rig.world.slug)
    assert service.disconnect(rig.world.owner, rig.world.slug).connected is False
