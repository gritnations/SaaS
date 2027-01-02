"""A business's connection to its Google account: connect, show and disconnect.

Trust path: ``api -> booking.google -> postgres.Database -> PostgreSQL``, with Google reached over fixed https
addresses. Only the owner of a business may use any of it.

How connecting works (OAuth authorisation code flow with PKCE):
    1. :meth:`GoogleConnectionService.start` stores a hash of a one-time ``state`` value and the PKCE verifier for
       ten minutes, and returns Google's approval page.
    2. Google sends the owner back to the settings page with a ``code`` and the ``state``.
    3. :meth:`GoogleConnectionService.finish` accepts them only from the same signed-in owner, uses the stored row
       up, swaps the code for a refresh token and stores that encrypted.

The refresh token never leaves the server and is never logged. Revoking at Google ends every grant the Google
account has given this application, so it is done only when no other business is connected with that account.

Nothing here creates meetings.
"""

import base64
import hashlib
import http.client
import logging
import secrets
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal, Protocol

import jwt
import psycopg
from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from psycopg import errors
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from booking.owner import ConflictError, InvalidChangeError, OwnerService
from contracts import STRICT
from postgres import Database, DatabaseUnavailableError, set_business

LOGGER = logging.getLogger(__name__)

CLIENT_ID_ENV = "GOOGLE_CLIENT_ID"
CLIENT_SECRET_ENV = "GOOGLE_CLIENT_SECRET"
TOKEN_KEYS_ENV = "GOOGLE_TOKEN_KEYS"
"""Fernet keys separated by commas. The first encrypts; all are tried to decrypt, so a key can be replaced."""

AUTHORISATION_PAGE = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_ENDPOINT = "https://oauth2.googleapis.com/token"
REVOKE_ENDPOINT = "https://oauth2.googleapis.com/revoke"
CALENDAR_SCOPE = "https://www.googleapis.com/auth/calendar.events.owned"
SCOPES = f"openid email {CALENDAR_SCOPE}"
ISSUERS = ("https://accounts.google.com", "accounts.google.com")
RETURN_PATH = "/app/settings/"
"""The owner page Google sends people back to. It must be registered with Google exactly."""

SIGN_IN_AGAIN = "Press Connect Google to try again."


class GoogleConfigError(RuntimeError):
    """Raised when the Google settings are incomplete or unusable."""


class GoogleRefusedError(Exception):
    """Google answered and did not accept the request."""


class GoogleUnavailableError(Exception):
    """Google cannot be used right now. The message is safe to show."""


class GoogleGrant(BaseModel):
    """What a completed sign-in gave.

    Attributes:
        refresh_token: The long-lived credential.
        email: The Google account's address.
        calendar: Whether permission to manage the account's own events was given.
    """

    model_config = STRICT

    refresh_token: str = Field(min_length=1, max_length=2048, repr=False)
    email: str = Field(min_length=3, max_length=254)
    calendar: bool


class _TokenAnswer(BaseModel):
    """The parts of Google's token response that are used."""

    model_config = ConfigDict(frozen=True, extra="ignore")

    refresh_token: str = Field(repr=False)
    id_token: str = Field(repr=False)
    scope: str


class _IdentityClaims(BaseModel):
    """The parts of Google's ID token that are used."""

    model_config = ConfigDict(frozen=True, extra="ignore")

    iss: str
    aud: str
    email: str
    email_verified: bool


class GoogleOAuth(Protocol):
    """What the service needs from Google. Tests substitute a fake."""

    def authorisation_page(self, redirect_uri: str, state: str, challenge: str) -> str:
        """Build the address of Google's approval page.

        Args:
            redirect_uri: Where Google sends the person back.
            state: The one-time value that comes back with them.
            challenge: The PKCE code challenge.
        """

    def exchange(self, code: str, verifier: str, redirect_uri: str) -> GoogleGrant:
        """Swap an authorisation code for a grant.

        Args:
            code: The code Google sent back.
            verifier: The PKCE verifier.
            redirect_uri: The same address as on the approval page.
        """

    def revoke(self, refresh_token: str) -> bool:
        """End a grant at Google. Never raises.

        Args:
            refresh_token: The grant's credential.
        """


class GoogleClient:
    """Google's OAuth endpoints."""

    def __init__(self, client_id: str, client_secret: str, timeout: float = 10.0) -> None:
        """Create the client. Performs no I/O.

        Args:
            client_id: The application's identifier at Google.
            client_secret: The application's secret.
            timeout: Seconds to wait for each call.
        """
        self._client_id = client_id
        self._client_secret = client_secret
        self._timeout = timeout

    def authorisation_page(self, redirect_uri: str, state: str, challenge: str) -> str:
        """Build the address of Google's approval page.

        ``access_type=offline`` with ``prompt=consent`` makes Google give a refresh token every time, including when
        the same account connects again.

        Args:
            redirect_uri: Where Google sends the person back.
            state: The one-time value that comes back with them.
            challenge: The PKCE code challenge.

        Returns:
            The address.
        """
        query = {
            "client_id": self._client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": SCOPES,
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "access_type": "offline",
            "prompt": "consent",
        }
        return f"{AUTHORISATION_PAGE}?{urllib.parse.urlencode(query)}"

    def _post(self, address: str, fields: dict[str, str]) -> bytes:
        """Send a form to one of Google's fixed addresses.

        Args:
            address: :data:`TOKEN_ENDPOINT` or :data:`REVOKE_ENDPOINT`.
            fields: The form fields.

        Returns:
            The response body.

        Raises:
            GoogleRefusedError: If Google answers 400 or 401.
            GoogleUnavailableError: If Google cannot be reached or answers with another error.
        """
        request = urllib.request.Request(
            address,
            data=urllib.parse.urlencode(fields).encode("ascii"),
            headers={"Content-Type": "application/x-www-form-urlencoded", "User-Agent": "platform-google/1"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self._timeout) as response:  # noqa: S310 (fixed https URL)
                return bytes(response.read())
        except urllib.error.HTTPError as exc:
            # 401 means our own client settings are wrong, which someone has to be told about.
            LOGGER.log(logging.ERROR if exc.code == 401 else logging.WARNING, "google refused (HTTP %s)", exc.code)
            if exc.code in (400, 401):
                raise GoogleRefusedError(f"HTTP {exc.code}") from None
            raise GoogleUnavailableError("Google could not be reached.") from None
        except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError) as exc:
            LOGGER.warning("google unreachable (%s)", type(exc).__name__)
            raise GoogleUnavailableError("Google could not be reached.") from None

    def exchange(self, code: str, verifier: str, redirect_uri: str) -> GoogleGrant:
        """Swap an authorisation code for a grant.

        The ID token's signature is not checked: it arrives straight from Google's token endpoint over https, which
        OpenID Connect accepts in place of the signature. Its issuer and audience are checked.

        Args:
            code: The code Google sent back.
            verifier: The PKCE verifier.
            redirect_uri: The same address as on the approval page.

        Returns:
            The grant.

        Raises:
            GoogleRefusedError: If Google does not accept the code or the answer cannot be used.
            GoogleUnavailableError: If Google cannot be reached.
        """
        body = self._post(
            TOKEN_ENDPOINT,
            {
                "grant_type": "authorization_code",
                "code": code,
                "code_verifier": verifier,
                "redirect_uri": redirect_uri,
                "client_id": self._client_id,
                "client_secret": self._client_secret,
            },
        )
        try:
            answer = _TokenAnswer.model_validate_json(body)
            claims = _IdentityClaims.model_validate(jwt.decode(answer.id_token, options={"verify_signature": False}))
            if claims.iss not in ISSUERS or claims.aud != self._client_id or not claims.email_verified:
                raise GoogleRefusedError("identity not accepted")
            return GoogleGrant(
                refresh_token=answer.refresh_token,
                email=claims.email,
                calendar=CALENDAR_SCOPE in answer.scope.split(),
            )
        except (ValidationError, jwt.PyJWTError) as exc:
            LOGGER.warning("google answer could not be used (%s)", type(exc).__name__)
            raise GoogleRefusedError("unusable answer") from None

    def revoke(self, refresh_token: str) -> bool:
        """End a grant at Google. Never raises.

        Args:
            refresh_token: The grant's credential.

        Returns:
            Whether Google accepted it.
        """
        try:
            self._post(REVOKE_ENDPOINT, {"token": refresh_token})
        except (GoogleRefusedError, GoogleUnavailableError):
            return False
        return True


@dataclass(frozen=True)
class GoogleSetup:
    """What is needed to use Google.

    Attributes:
        oauth: Google's OAuth endpoints.
        cipher: Encrypts and decrypts refresh tokens.
    """

    oauth: GoogleOAuth
    cipher: MultiFernet


def google_from_environment(environ: Mapping[str, str]) -> GoogleSetup | None:
    """Read the Google settings.

    Args:
        environ: The mapping to read.

    Returns:
        The setup, or ``None`` when none of the three settings is present.

    Raises:
        GoogleConfigError: If only some are present, or a key is not a Fernet key.
    """
    client_id = environ.get(CLIENT_ID_ENV, "").strip()
    client_secret = environ.get(CLIENT_SECRET_ENV, "").strip()
    keys = [key.strip() for key in environ.get(TOKEN_KEYS_ENV, "").split(",") if key.strip()]
    if not client_id and not client_secret and not keys:
        return None
    if not client_id or not client_secret or not keys:
        raise GoogleConfigError(f"{CLIENT_ID_ENV}, {CLIENT_SECRET_ENV} and {TOKEN_KEYS_ENV} must be set together.")
    try:
        cipher = MultiFernet([Fernet(key) for key in keys])
    except ValueError:
        raise GoogleConfigError(f"{TOKEN_KEYS_ENV} must hold Fernet keys.") from None
    return GoogleSetup(GoogleClient(client_id, client_secret), cipher)


class GoogleConnection(BaseModel):
    """What the owner sees.

    Attributes:
        available: Whether Google can be connected on this server.
        connected: Whether this business has a connection.
        account_email: The connected Google account, or ``None``.
        status: ``working``, ``broken``, or ``None`` when not connected.
    """

    model_config = STRICT

    available: bool
    connected: bool
    account_email: str | None = None
    status: Literal["working", "broken"] | None = None


def _hash(state: str) -> bytes:
    """Hash a state value, so the value itself is never stored.

    Args:
        state: The value.

    Returns:
        32 bytes.
    """
    return hashlib.sha256(state.encode("utf-8")).digest()


def _challenge(verifier: str) -> str:
    """Make the PKCE S256 code challenge for a verifier.

    Args:
        verifier: The verifier.

    Returns:
        The challenge.
    """
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).decode("ascii").rstrip("=")


_ACCOUNT_CONSTRAINTS = {"google_connections_account_email_key", "google_account_claims_pkey"}


class GoogleConnectionService:
    """Google connections backed by PostgreSQL."""

    def __init__(self, database: Database, setup: GoogleSetup | None, site_url: str | None) -> None:
        """Create the service. Performs no I/O.

        Args:
            database: The database boundary.
            setup: How to use Google. ``None`` means it is not configured.
            site_url: Where the owner pages are, without a trailing slash. ``None`` means Google has nowhere to send
                people back to, so connecting is unavailable.
        """
        self._database = database
        self._setup = setup
        self._return_to = f"{site_url}{RETURN_PATH}" if site_url else None

    def _ready(self) -> tuple[GoogleSetup, str]:
        """Give what connecting needs.

        Returns:
            The setup and the return address.

        Raises:
            GoogleUnavailableError: If either is missing.
        """
        if self._setup is None or self._return_to is None:
            raise GoogleUnavailableError("Connecting Google is unavailable right now.")
        return self._setup, self._return_to

    def _view(self, connection: psycopg.Connection[Any], business_id: str) -> GoogleConnection:
        """Read a business's connection.

        Args:
            connection: An open connection.
            business_id: The business.

        Returns:
            What the owner sees.
        """
        row: Any = connection.execute(
            "SELECT account_email, status FROM google_connections WHERE business_id = %s", (business_id,)
        ).fetchone()
        available = self._setup is not None and self._return_to is not None
        if row is None:
            return GoogleConnection(available=available, connected=False)
        return GoogleConnection(available=available, connected=True, account_email=row[0], status=row[1])

    def connection(self, account: str, slug: str) -> GoogleConnection:
        """Show a business's connection.

        Args:
            account: The verified account identifier.
            slug: The business's public identifier.

        Returns:
            What the owner sees.

        Raises:
            NotFoundError: If the business does not exist or the account is not on its team.
            PermissionDeniedError: If the account is a staff member.
        """
        with self._database.connection() as connection:
            business = OwnerService._member_business(connection, account, slug)
            return self._view(connection, business.id)

    def start(self, account: str, slug: str) -> str:
        """Begin a sign-in.

        An earlier unfinished sign-in by the same person is replaced, and expired ones are cleared away.

        Args:
            account: The verified account identifier.
            slug: The business's public identifier.

        Returns:
            The address of Google's approval page.

        Raises:
            NotFoundError: If the business does not exist or the account is not on its team.
            PermissionDeniedError: If the account is a staff member.
            GoogleUnavailableError: If Google is not configured.
        """
        state = secrets.token_urlsafe(32)
        verifier = secrets.token_urlsafe(64)
        with self._database.connection() as connection:
            business = OwnerService._member_business(connection, account, slug)
            setup, return_to = self._ready()
            connection.execute(
                "DELETE FROM google_sign_ins WHERE business_id = %s AND (expires_at <= now() OR user_id = %s)",
                (business.id, account),
            )
            connection.execute(
                "INSERT INTO google_sign_ins (state_hash, business_id, user_id, code_verifier, expires_at) "
                "VALUES (%s, %s, %s, %s, now() + interval '10 minutes')",
                (_hash(state), business.id, account, verifier),
            )
        return setup.oauth.authorisation_page(return_to, state, _challenge(verifier))

    def finish(self, account: str, slug: str, code: str, state: str) -> GoogleConnection:
        """Complete a sign-in and store the connection, replacing any earlier one.

        The stored sign-in is used up before Google is asked, so a code and state work once.

        Args:
            account: The verified account identifier.
            slug: The business's public identifier.
            code: The code Google sent back.
            state: The state Google sent back.

        Returns:
            What the owner sees.

        Raises:
            NotFoundError: If the business does not exist or the account is not on its team.
            PermissionDeniedError: If the account is a staff member.
            InvalidChangeError: If the sign-in has expired, was started by someone else, Google does not accept it,
                or permission for the calendar was not given.
            GoogleUnavailableError: If Google is not configured or cannot be reached.
        """
        with self._database.connection() as connection:
            business = OwnerService._member_business(connection, account, slug)
            setup, return_to = self._ready()
            row: Any = connection.execute(
                "DELETE FROM google_sign_ins WHERE state_hash = %s AND business_id = %s AND user_id = %s "
                "AND expires_at > now() RETURNING code_verifier",
                (_hash(state), business.id, account),
            ).fetchone()
        if row is None:
            raise InvalidChangeError(f"That Google sign-in has expired. {SIGN_IN_AGAIN}")
        try:
            grant = setup.oauth.exchange(code, row[0], return_to)
        except GoogleRefusedError:
            raise InvalidChangeError(f"Google didn't accept that sign-in. {SIGN_IN_AGAIN}") from None
        if not grant.calendar:
            raise InvalidChangeError(f"Google needs your permission to add calendar events. {SIGN_IN_AGAIN}")
        encrypted = setup.cipher.encrypt(grant.refresh_token.encode("utf-8")).decode("ascii")
        new_email = grant.email.strip().lower()
        old_email: str | None = None
        old_encrypted: str | None = None
        op_id: str | None = None
        try:
            with self._database.connection() as connection:
                business = OwnerService._member_business(connection, account, slug)
                connection.execute("SELECT 1 FROM businesses WHERE id = %s FOR UPDATE", (business.id,))
                pending = connection.execute(
                    "SELECT 1 FROM google_account_claims WHERE business_id = %s AND state = 'revoking' LIMIT 1",
                    (business.id,),
                ).fetchone()
                if pending is not None:
                    raise ConflictError("A Google disconnection is already in progress. Please try again.")
                before: Any = connection.execute(
                    "SELECT account_email, refresh_token_encrypted FROM google_connections "
                    "WHERE business_id = %s FOR UPDATE",
                    (business.id,),
                ).fetchone()
                if before is None:
                    connection.execute(
                        "INSERT INTO google_account_claims (account_email_lower, business_id, state) "
                        "VALUES (%s, %s, 'active')",
                        (new_email, business.id),
                    )
                elif before[0].strip().lower() == new_email:
                    kept = connection.execute(
                        "INSERT INTO google_account_claims (account_email_lower, business_id, state) "
                        "VALUES (%s, %s, 'active') ON CONFLICT (account_email_lower) DO UPDATE "
                        "SET updated_at = now() "
                        "WHERE google_account_claims.business_id = %s AND google_account_claims.state = 'active' "
                        "RETURNING 1",
                        (new_email, business.id, business.id),
                    ).fetchone()
                    if kept is None:
                        raise ConflictError("That Google account is already connected to another business.")
                else:
                    old_email = before[0].strip().lower()
                    old_encrypted = str(before[1])
                    op_id = str(uuid.uuid4())
                    reserved = connection.execute(
                        "INSERT INTO google_account_claims "
                        "(account_email_lower, business_id, state, operation_id, refresh_token_encrypted) "
                        "VALUES (%s, %s, 'revoking', %s, %s) ON CONFLICT (account_email_lower) DO UPDATE "
                        "SET state = 'revoking', operation_id = EXCLUDED.operation_id, "
                        "refresh_token_encrypted = EXCLUDED.refresh_token_encrypted, updated_at = now() "
                        "WHERE google_account_claims.business_id = %s AND google_account_claims.state = 'active' "
                        "RETURNING 1",
                        (old_email, business.id, op_id, old_encrypted, business.id),
                    ).fetchone()
                    if reserved is None:
                        raise ConflictError("A Google disconnection is already in progress. Please try again.")
                    connection.execute(
                        "INSERT INTO google_account_claims (account_email_lower, business_id, state) "
                        "VALUES (%s, %s, 'active')",
                        (new_email, business.id),
                    )
                connection.execute(
                    "INSERT INTO google_connections "
                    "(business_id, account_email, refresh_token_encrypted, connected_by) "
                    "VALUES (%s, %s, %s, %s) ON CONFLICT (business_id) DO UPDATE SET "
                    "account_email = EXCLUDED.account_email, "
                    "refresh_token_encrypted = EXCLUDED.refresh_token_encrypted, "
                    "status = 'working', connected_by = EXCLUDED.connected_by, connected_at = now()",
                    (business.id, grant.email, encrypted, account),
                )
                view = self._view(connection, business.id)
        except errors.UniqueViolation as exc:
            if exc.diag.constraint_name in _ACCOUNT_CONSTRAINTS:
                raise ConflictError("That Google account is already connected to another business.") from None
            raise
        if op_id is not None and old_email is not None and old_encrypted is not None:
            if self._revoke_stored(old_encrypted):
                self._finalise_revocation(business.id, old_email, op_id)
        return view

    def disconnect(self, account: str, slug: str) -> GoogleConnection:
        """Forget a business's connection and end the grant at Google under an atomic reservation.

        The account is reserved in ``google_account_claims`` with ``state = 'revoking'`` and a unique ``operation_id``
        in the same transaction that removes ``google_connections``. The remote revocation runs outside the
        transaction; only a confirmed revocation releases the reservation for that exact ``operation_id``.

        Args:
            account: The verified account identifier.
            slug: The business's public identifier.

        Returns:
            What the owner sees.

        Raises:
            NotFoundError: If the business does not exist or the account is not on its team.
            PermissionDeniedError: If the account is a staff member.
            ConflictError: If a disconnection is already in progress for this business.
        """
        old_email: str | None = None
        old_encrypted: str | None = None
        op_id: str | None = None
        with self._database.connection() as connection:
            business = OwnerService._member_business(connection, account, slug)
            connection.execute("SELECT 1 FROM businesses WHERE id = %s FOR UPDATE", (business.id,))
            pending: Any = connection.execute(
                "SELECT account_email_lower, refresh_token_encrypted, updated_at > now() - interval '30 seconds' "
                "FROM google_account_claims WHERE business_id = %s AND state = 'revoking' LIMIT 1 FOR UPDATE",
                (business.id,),
            ).fetchone()
            if pending is not None:
                if pending[2]:
                    raise ConflictError("A Google disconnection is already in progress.")
                old_email = str(pending[0])
                old_encrypted = str(pending[1])
                op_id = str(uuid.uuid4())
                connection.execute(
                    "UPDATE google_account_claims SET operation_id = %s, updated_at = now() "
                    "WHERE account_email_lower = %s AND business_id = %s AND state = 'revoking'",
                    (op_id, old_email, business.id),
                )
            else:
                existing: Any = connection.execute(
                    "SELECT account_email, refresh_token_encrypted FROM google_connections "
                    "WHERE business_id = %s FOR UPDATE",
                    (business.id,),
                ).fetchone()
                if existing is not None:
                    old_email = existing[0].strip().lower()
                    old_encrypted = str(existing[1])
                    op_id = str(uuid.uuid4())
                    reserved = connection.execute(
                        "INSERT INTO google_account_claims "
                        "(account_email_lower, business_id, state, operation_id, refresh_token_encrypted) "
                        "VALUES (%s, %s, 'revoking', %s, %s) ON CONFLICT (account_email_lower) DO UPDATE "
                        "SET state = 'revoking', operation_id = EXCLUDED.operation_id, "
                        "refresh_token_encrypted = EXCLUDED.refresh_token_encrypted, updated_at = now() "
                        "WHERE google_account_claims.business_id = %s AND google_account_claims.state = 'active' "
                        "RETURNING 1",
                        (old_email, business.id, op_id, old_encrypted, business.id),
                    ).fetchone()
                    if reserved is None:
                        raise ConflictError("A Google disconnection is already in progress.")
                    connection.execute("DELETE FROM google_connections WHERE business_id = %s", (business.id,))
            connection.execute("DELETE FROM google_sign_ins WHERE business_id = %s", (business.id,))
            view = self._view(connection, business.id)
        if op_id is not None and old_email is not None and old_encrypted is not None:
            if self._revoke_stored(old_encrypted):
                self._finalise_revocation(business.id, old_email, op_id)
        return view

    def _revoke_stored(self, encrypted: str) -> bool:
        """End the grant behind a stored token. Never raises for Google's sake.

        Args:
            encrypted: The stored token.

        Returns:
            ``True`` only when the token was decrypted and Google confirmed revocation.
        """
        if self._setup is None:
            return False
        try:
            refresh_token = self._setup.cipher.decrypt(encrypted.encode("ascii")).decode("utf-8")
        except InvalidToken:
            LOGGER.warning("a stored google connection could not be read; it was not revoked at google")
            return False
        if not self._setup.oauth.revoke(refresh_token):
            LOGGER.warning("google did not accept a revocation")
            return False
        return True

    def _finalise_revocation(self, business_id: str, email_lower: str, operation_id: str) -> None:
        """Release a completed revocation reservation for its exact operation identity.

        Args:
            business_id: The business that owned the revocation.
            email_lower: The normalised Google account email.
            operation_id: The unique operation identity that owns the reservation.
        """
        try:
            with self._database.connection() as connection:
                set_business(connection, business_id)
                connection.execute(
                    "DELETE FROM google_account_claims "
                    "WHERE account_email_lower = %s AND business_id = %s "
                    "AND state = 'revoking' AND operation_id = %s",
                    (email_lower, business_id, operation_id),
                )
        except Exception as exc:  # noqa: BLE001 (reservation is retained for controlled recovery)
            LOGGER.warning("google revocation reservation could not be released (%s)", type(exc).__name__)
