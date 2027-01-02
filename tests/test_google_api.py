"""Tests for the Google routes, the calls to Google and the settings, with no database and no network.

What these tests establish: every route needs a valid sign-in; refusals answer 403, 404, 422 and 503; the finishing
body is strict; the approval page asks for the agreed permissions with PKCE; Google's answer is accepted only with
the right issuer, audience and a verified address; failures never carry the secret or the code; and incomplete
settings stop start-up. They do not establish that Google itself behaves this way.
"""

import http.client
import io
import json
import urllib.error
import urllib.parse
from typing import Any

import jwt
import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from helpers import ORIGIN, TRUSTED_HOST, FakeDatabase
from test_owner_api import ACCOUNT, GOOD, FakeOwners, FakeVerifier

from api.main import create_api
from booking.google import (
    CALENDAR_SCOPE,
    REVOKE_ENDPOINT,
    TOKEN_ENDPOINT,
    GoogleClient,
    GoogleConfigError,
    GoogleConnection,
    GoogleRefusedError,
    GoogleUnavailableError,
    google_from_environment,
)
from booking.owner import InvalidChangeError, PermissionDeniedError
from booking.service import NotFoundError
from main import create_app
from postgres import DatabaseUnavailableError

BASE = "/owner/businesses/example/google"
STATE = "s" * 43
CONNECTED = GoogleConnection(available=True, connected=True, account_email="owner@example.com", status="working")
ROUTES: list[tuple[str, str, dict[str, Any] | None]] = [
    ("get", BASE, None),
    ("post", f"{BASE}/sign-in", None),
    ("post", f"{BASE}/connect", {"code": "4/abc", "state": STATE}),
    ("post", f"{BASE}/disconnect", None),
]


class FakeGoogle:
    """A connection service answering from fixed data, recording calls, or raising a chosen outcome.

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
        self.calls: list[tuple[str, tuple[str, ...]]] = []

    def _record(self, name: str, *args: str) -> None:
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

    def connection(self, account: str, slug: str) -> GoogleConnection:
        """Return a connection.

        Args:
            account: The account.
            slug: Business slug.

        Returns:
            The connection.
        """
        self._record("connection", account, slug)
        return CONNECTED

    def start(self, account: str, slug: str) -> str:
        """Return an approval page.

        Args:
            account: The account.
            slug: Business slug.

        Returns:
            The address.
        """
        self._record("start", account, slug)
        return "https://accounts.example.com/approve"

    def finish(self, account: str, slug: str, code: str, state: str) -> GoogleConnection:
        """Return a connection.

        Args:
            account: The account.
            slug: Business slug.
            code: The code.
            state: The state.

        Returns:
            The connection.
        """
        self._record("finish", account, slug, code, state)
        return CONNECTED

    def disconnect(self, account: str, slug: str) -> GoogleConnection:
        """Return no connection.

        Args:
            account: The account.
            slug: Business slug.

        Returns:
            The connection.
        """
        self._record("disconnect", account, slug)
        return GoogleConnection(available=True, connected=False)


def client_for(google: FakeGoogle | None) -> TestClient:
    """Build the full application around a fake service.

    Args:
        google: The fake, or ``None``.

    Returns:
        A client that reports server errors as responses.
    """
    environ = {"APP_ENV": "test", "ALLOWED_HOSTS": TRUSTED_HOST, "CORS_ALLOWED_ORIGINS": ORIGIN}
    api = create_api(environ, database=FakeDatabase(), owners=FakeOwners(), verifier=FakeVerifier(), google=google)
    return TestClient(create_app(environ, api=api), raise_server_exceptions=False)


def call(
    google: FakeGoogle | None, method: str, path: str, body: dict[str, Any] | None, headers: dict[str, str]
) -> Any:
    """Make one request.

    Args:
        google: The fake service.
        method: ``get`` or ``post``.
        path: The path.
        body: The JSON body, or ``None``.
        headers: The headers.

    Returns:
        The response.
    """
    client = client_for(google)
    if method == "get":
        return client.get(path, headers=headers)
    if body is None:
        return client.post(path, headers=headers, content=b"")
    return client.post(path, headers=headers, json=body)


@pytest.mark.parametrize(("method", "path", "body"), ROUTES)
@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer bad"}])
def test_every_route_needs_a_valid_token(
    method: str, path: str, body: dict[str, Any] | None, headers: dict[str, str]
) -> None:
    """Without a valid bearer token each route answers 401 and the service is never called."""
    google = FakeGoogle()
    assert call(google, method, path, body, headers).status_code == 401
    assert google.calls == []


@pytest.mark.parametrize(("method", "path", "body"), ROUTES)
@pytest.mark.parametrize(
    ("failure", "status"),
    [
        (PermissionDeniedError("no"), 403),
        (NotFoundError("no"), 404),
        (InvalidChangeError("no"), 422),
        (GoogleUnavailableError("no"), 503),
        (DatabaseUnavailableError("no"), 503),
    ],
)
def test_each_refusal_has_its_status(
    method: str, path: str, body: dict[str, Any] | None, failure: Exception, status: int
) -> None:
    """The service's refusals become the matching HTTP answers."""
    assert call(FakeGoogle(failure), method, path, body, GOOD).status_code == status


def test_the_routes_pass_the_verified_account_and_answer_without_credentials() -> None:
    """The account comes from the token and the answers hold only what the owner sees."""
    google = FakeGoogle()
    answers = [call(google, method, path, body, GOOD).json() for method, path, body in ROUTES]
    assert answers[0] == {
        "available": True,
        "connected": True,
        "account_email": "owner@example.com",
        "status": "working",
    }
    assert answers[1] == {"url": "https://accounts.example.com/approve"}
    assert [name for name, _ in google.calls] == ["connection", "start", "finish", "disconnect"]
    assert all(args[:2] == (ACCOUNT, "example") for _, args in google.calls)
    assert google.calls[2][1][2:] == ("4/abc", STATE)


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"code": "4/abc"},
        {"code": "", "state": STATE},
        {"code": "4/abc", "state": "short"},
        {"code": "a b", "state": STATE},
        {"code": "a" * 2049, "state": STATE},
        {"code": "4/abc", "state": STATE, "account_email": "x@example.com"},
    ],
)
def test_the_finishing_body_is_strict(body: dict[str, Any]) -> None:
    """Anything else is refused before the service is asked."""
    google = FakeGoogle()
    assert call(google, "post", f"{BASE}/connect", body, GOOD).status_code == 422
    assert google.calls == []


def test_without_a_service_the_routes_answer_503() -> None:
    """With no database there is nothing to connect."""
    assert call(None, "get", BASE, None, GOOD).status_code == 503


def test_the_approval_page_asks_for_the_agreed_permissions_with_pkce() -> None:
    """The scopes, PKCE method and offline access are in the address; the secret is not."""
    address = GoogleClient("client-id", "client-secret").authorisation_page(
        "https://app.example.com/app/settings/", STATE, "challenge"
    )
    assert address.startswith("https://accounts.google.com/o/oauth2/v2/auth?")
    query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(address).query))
    assert query["scope"].split() == ["openid", "email", CALENDAR_SCOPE]
    assert (query["code_challenge"], query["code_challenge_method"], query["state"]) == ("challenge", "S256", STATE)
    assert (query["access_type"], query["prompt"], query["response_type"]) == ("offline", "consent", "code")
    assert "client-secret" not in address


def answer(scope: str = f"openid {CALENDAR_SCOPE}", **claims: Any) -> bytes:
    """Make a token response.

    Args:
        scope: The scopes granted.
        **claims: Changes to the identity claims.

    Returns:
        The body.
    """
    identity = {
        "iss": "https://accounts.google.com",
        "aud": "client-id",
        "sub": "google-sub-owner",
        "email": "owner@example.com",
        "email_verified": True,
        **claims,
    }
    return json.dumps(
        {
            "access_token": "access",
            "refresh_token": "1//refresh",
            "id_token": jwt.encode(identity, "k" * 32, algorithm="HS256"),
            "scope": scope,
        }
    ).encode()


def google_says(monkeypatch: pytest.MonkeyPatch, reply: bytes | Exception) -> list[tuple[str, dict[str, str]]]:
    """Replace the network with a fixed reply.

    Args:
        monkeypatch: Pytest's patcher.
        reply: The response body, or the error to raise.

    Returns:
        A list that records ``(address, form)`` for each call.
    """
    sent: list[tuple[str, dict[str, str]]] = []

    def urlopen(request: Any, timeout: float) -> io.BytesIO:
        """Record the request and reply.

        Args:
            request: The outgoing request.
            timeout: The wait allowed.

        Returns:
            The body.

        Raises:
            Exception: The configured error.
        """
        sent.append((request.full_url, dict(urllib.parse.parse_qsl(request.data.decode()))))
        if isinstance(reply, Exception):
            raise reply
        return io.BytesIO(reply)

    monkeypatch.setattr("urllib.request.urlopen", urlopen)
    return sent


def test_a_code_is_swapped_with_the_verifier(monkeypatch: pytest.MonkeyPatch) -> None:
    """The verifier and secret go to the token endpoint and the grant carries the account."""
    sent = google_says(monkeypatch, answer())
    grant = GoogleClient("client-id", "client-secret").exchange("4/code", "verifier", "https://app.example.com/back")
    assert (grant.email, grant.refresh_token, grant.calendar) == ("owner@example.com", "1//refresh", True)
    assert "1//refresh" not in repr(grant)
    address, form = sent[0]
    assert address == TOKEN_ENDPOINT
    assert (form["code"], form["code_verifier"], form["grant_type"]) == ("4/code", "verifier", "authorization_code")


def test_a_grant_without_the_calendar_permission_is_marked(monkeypatch: pytest.MonkeyPatch) -> None:
    """The owner can leave the box unticked on Google's page."""
    google_says(monkeypatch, answer(scope="openid email"))
    assert GoogleClient("client-id", "s").exchange("c", "v", "https://app.example.com/back").calendar is False


@pytest.mark.parametrize(
    "reply",
    [
        answer(iss="https://evil.example.com"),
        answer(aud="someone-else"),
        answer(email_verified=False),
        b"not json",
        json.dumps({"access_token": "a", "scope": "openid"}).encode(),
        json.dumps({"refresh_token": "r", "id_token": "rubbish", "scope": "openid"}).encode(),
    ],
)
def test_an_answer_that_cannot_be_trusted_is_refused(monkeypatch: pytest.MonkeyPatch, reply: bytes) -> None:
    """Wrong issuer, audience or unverified address, and malformed answers."""
    google_says(monkeypatch, reply)
    with pytest.raises(GoogleRefusedError):
        GoogleClient("client-id", "s").exchange("c", "v", "https://app.example.com/back")


@pytest.mark.parametrize(
    ("error", "raised"),
    [
        (urllib.error.HTTPError(TOKEN_ENDPOINT, 400, "bad", None, None), GoogleRefusedError),  # type: ignore[arg-type]
        (urllib.error.HTTPError(TOKEN_ENDPOINT, 500, "down", None, None), GoogleUnavailableError),  # type: ignore[arg-type]
        (urllib.error.URLError("no route"), GoogleUnavailableError),
        (TimeoutError(), GoogleUnavailableError),
        (http.client.IncompleteRead(b""), GoogleUnavailableError),
    ],
)
def test_failures_are_told_apart_and_say_nothing_secret(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    error: Exception,
    raised: type[Exception],
) -> None:
    """A refusal differs from an outage, and neither the secret nor the code is logged or carried."""
    google_says(monkeypatch, error)
    with pytest.raises(raised) as caught:
        GoogleClient("client-id", "very-secret").exchange("4/private-code", "v", "https://app.example.com/back")
    assert "very-secret" not in caplog.text + str(caught.value)
    assert "4/private-code" not in caplog.text + str(caught.value)


def test_revoking_never_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    """The answer is a yes or no."""
    sent = google_says(monkeypatch, b"{}")
    assert GoogleClient("i", "s").revoke("1//refresh") is True
    assert sent == [(REVOKE_ENDPOINT, {"token": "1//refresh"})]
    google_says(monkeypatch, urllib.error.URLError("no route"))
    assert GoogleClient("i", "s").revoke("1//refresh") is False


def test_the_settings_are_all_or_none() -> None:
    """Nothing set means unavailable; a part or a bad key stops start-up without echoing values."""
    key = Fernet.generate_key().decode()
    full = {"GOOGLE_CLIENT_ID": "id", "GOOGLE_CLIENT_SECRET": "secret", "GOOGLE_TOKEN_KEYS": key}
    assert google_from_environment({}) is None
    assert google_from_environment({**full, "GOOGLE_TOKEN_KEYS": f"{key},{Fernet.generate_key().decode()}"})
    for missing in full:
        with pytest.raises(GoogleConfigError):
            google_from_environment({name: value for name, value in full.items() if name != missing})
    with pytest.raises(GoogleConfigError) as caught:
        google_from_environment({**full, "GOOGLE_TOKEN_KEYS": "not-a-key"})
    assert "not-a-key" not in str(caught.value)
