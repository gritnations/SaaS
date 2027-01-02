"""Google connection routes, added to the owner router so they share its sign-in check.

Only the owner of the business may use them; a staff member is refused with 403:
    * ``GET /owner/businesses/{business}/google``: whether Google is connected, and with which account.
    * ``POST /owner/businesses/{business}/google/sign-in``: begin connecting; answers with Google's approval page.
    * ``POST /owner/businesses/{business}/google/connect``: finish, with the code and state Google sent back.
    * ``POST /owner/businesses/{business}/google/disconnect``: forget the connection.

The code and state are in a request body, never in this API's web addresses. No route returns a Google credential.
"""

from collections.abc import Callable
from typing import Annotated, Protocol, TypeVar

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, StringConstraints

from api.booking import Slug
from booking.google import GoogleConnection, GoogleUnavailableError
from booking.owner import ConflictError, InvalidChangeError, PermissionDeniedError
from booking.service import NotFoundError
from postgres import DatabaseUnavailableError

T = TypeVar("T")

UNAVAILABLE = "Connecting Google is unavailable right now."


class GoogleBackend(Protocol):
    """What the routes need from the service. Tests substitute a fake."""

    def connection(self, account: str, slug: str) -> GoogleConnection:
        """See :meth:`booking.google.GoogleConnectionService.connection`.

        Args:
            account: The verified account identifier.
            slug: Business slug.
        """

    def start(self, account: str, slug: str) -> str:
        """See :meth:`booking.google.GoogleConnectionService.start`.

        Args:
            account: The verified account identifier.
            slug: Business slug.
        """

    def finish(self, account: str, slug: str, code: str, state: str) -> GoogleConnection:
        """See :meth:`booking.google.GoogleConnectionService.finish`.

        Args:
            account: The verified account identifier.
            slug: Business slug.
            code: The code Google sent back.
            state: The state Google sent back.
        """

    def disconnect(self, account: str, slug: str) -> GoogleConnection:
        """See :meth:`booking.google.GoogleConnectionService.disconnect`.

        Args:
            account: The verified account identifier.
            slug: Business slug.
        """


class SignInOut(BaseModel):
    """Where to send the owner.

    Attributes:
        url: Google's approval page.
    """

    url: str


class ConnectBody(BaseModel):
    """What Google sent back.

    Attributes:
        code: The authorisation code.
        state: The one-time value from the sign-in.
    """

    model_config = ConfigDict(extra="forbid")

    code: Annotated[str, StringConstraints(min_length=1, max_length=2048, pattern=r"^[\x21-\x7e]+$")]
    state: Annotated[str, StringConstraints(min_length=20, max_length=200, pattern=r"^[A-Za-z0-9_-]+$")]


def _answer(call: Callable[[], T]) -> T:
    """Run a service call, turning its refusals into HTTP answers.

    Args:
        call: The call.

    Returns:
        Its result.

    Raises:
        HTTPException: 403 not allowed, 404 not found, 422 refused sign-in, 503 Google or the database unavailable.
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
    except GoogleUnavailableError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from None
    except DatabaseUnavailableError:
        raise HTTPException(status_code=503, detail=UNAVAILABLE) from None


def _require(backend: Callable[[], GoogleBackend | None]) -> GoogleBackend:
    """Get the service, or answer 503 when there is none.

    Args:
        backend: Returns the service, or ``None`` when the database is not configured.

    Returns:
        The service.

    Raises:
        HTTPException: 503 when the database is not configured.
    """
    found = backend()
    if found is None:
        raise HTTPException(status_code=503, detail=UNAVAILABLE)
    return found


def add_owner_routes(
    router: APIRouter, account: Callable[..., str], backend: Callable[[], GoogleBackend | None]
) -> None:
    """Add the Google routes to the owner router.

    Args:
        router: The owner router, whose prefix is ``/owner``.
        account: The owner router's dependency that verifies the bearer token and gives the account.
        backend: Returns the service, or ``None`` when the database is not configured.
    """
    Account = Annotated[str, Depends(account)]

    @router.get("/businesses/{business}/google", response_model=GoogleConnection)
    def get_google(who: Account, business: Slug) -> GoogleConnection:
        """Show the connection.

        Args:
            who: The verified account.
            business: Business slug.

        Returns:
            The connection.
        """
        return _answer(lambda: _require(backend).connection(who, business))

    @router.post("/businesses/{business}/google/sign-in", response_model=SignInOut)
    def sign_in(who: Account, business: Slug) -> SignInOut:
        """Begin connecting.

        Args:
            who: The verified account.
            business: Business slug.

        Returns:
            Google's approval page.
        """
        return SignInOut(url=_answer(lambda: _require(backend).start(who, business)))

    @router.post("/businesses/{business}/google/connect", response_model=GoogleConnection)
    def connect(who: Account, business: Slug, body: ConnectBody) -> GoogleConnection:
        """Finish connecting.

        Args:
            who: The verified account.
            business: Business slug.
            body: What Google sent back.

        Returns:
            The connection.
        """
        return _answer(lambda: _require(backend).finish(who, business, body.code, body.state))

    @router.post("/businesses/{business}/google/disconnect", response_model=GoogleConnection)
    def disconnect(who: Account, business: Slug) -> GoogleConnection:
        """Forget the connection.

        Args:
            who: The verified account.
            business: Business slug.

        Returns:
            The connection, now empty.
        """
        return _answer(lambda: _require(backend).disconnect(who, business))
