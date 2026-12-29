"""Unit tests for the NiceGUI auth gate and session helpers.

``app/middleware/auth.py`` is the boundary between anonymous and authenticated
requests. It had no direct coverage, yet it owns three security-relevant
behaviours: the allowlist that decides which paths bypass the login gate
(``_is_public``), the session-identity rotation performed on login (the
session-fixation mitigation documented in ``SECURITY.md``), and the parsing of
the signed session back into a user id/email.

These tests exercise that logic without a live NiceGUI request context by
swapping the module's ``app`` handle for a fake whose ``storage.user`` is an
ordinary dict — the same operations (``get``/``clear``/item-assignment) the real
signed store supports.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response

from app.db.models import User
from app.middleware import auth


class _RaisingStorage:
    """Stand-in for ``app.storage`` outside a request: reading ``user`` raises.

    NiceGUI's ``app.storage.user`` is only available inside a request context and
    raises otherwise; the helpers swallow that into a safe "not authenticated"
    answer, and this reproduces it so those ``except`` branches are covered.
    """

    @property
    def user(self) -> dict[str, Any]:
        raise RuntimeError("app.storage.user is only available within a request")


@pytest.fixture
def storage(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Replace the module's ``app`` with a fake backed by a plain-dict user store."""
    store: dict[str, Any] = {}
    fake_app = SimpleNamespace(storage=SimpleNamespace(user=store))
    monkeypatch.setattr(auth, "app", fake_app)
    return store


@pytest.fixture
def raising_storage(monkeypatch: pytest.MonkeyPatch) -> None:
    """Replace the module's ``app`` with one whose storage has no request context."""
    fake_app = SimpleNamespace(storage=_RaisingStorage())
    monkeypatch.setattr(auth, "app", fake_app)


def _make_user(*, dark_mode: bool = False) -> User:
    return User(id=uuid.uuid4(), email="candidate@example.com", dark_mode=dark_mode)


# --------------------------------------------------------------------------- #
# _is_public — the auth-bypass allowlist
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("path", ["/login", "/register", "/healthz"])
def test_is_public_allows_known_public_paths(path: str) -> None:
    assert auth._is_public(path) is True


@pytest.mark.parametrize("path", ["/_nicegui/x", "/static/app.css", "/favicon.ico"])
def test_is_public_allows_framework_and_asset_prefixes(path: str) -> None:
    assert auth._is_public(path) is True


@pytest.mark.parametrize(
    "path",
    [
        "/",
        "/dashboard",
        "/session/abc",
        "/account",
        # A string that merely *starts with* a public path is NOT itself public:
        # the allowlist matches the exact path, never a prefix of it.
        "/loginx",
        "/registration",
        "/healthz-internal",
    ],
)
def test_is_public_gates_everything_else(path: str) -> None:
    assert auth._is_public(path) is False


# --------------------------------------------------------------------------- #
# login_user — session-identity rotation (fixation mitigation)
# --------------------------------------------------------------------------- #
def test_login_user_clears_prior_storage_and_stores_claims(storage: dict[str, Any]) -> None:
    # Pre-existing (possibly attacker-seeded) storage must not survive login.
    storage["auth"] = {"user_id": "stale", "token": "old-token"}
    storage["leftover"] = "should-be-wiped"

    user = _make_user(dark_mode=True)
    auth.login_user(user)

    assert "leftover" not in storage
    assert storage["auth"]["user_id"] == str(user.id)
    assert storage["auth"]["email"] == user.email
    assert storage["dark_mode"] is True
    token = storage["auth"]["token"]
    assert isinstance(token, str)
    assert token and token != "old-token"


def test_login_user_mints_a_fresh_token_each_time(storage: dict[str, Any]) -> None:
    user = _make_user()
    auth.login_user(user)
    first = storage["auth"]["token"]
    auth.login_user(user)
    second = storage["auth"]["token"]
    assert first != second


def test_logout_user_clears_the_session(storage: dict[str, Any]) -> None:
    storage["auth"] = {"user_id": "x"}
    storage["dark_mode"] = True
    auth.logout_user()
    assert storage == {}


# --------------------------------------------------------------------------- #
# current_user_id / current_user_email — parsing the session back
# --------------------------------------------------------------------------- #
def test_current_user_id_parses_a_valid_uuid(storage: dict[str, Any]) -> None:
    uid = uuid.uuid4()
    storage["auth"] = {"user_id": str(uid), "email": "a@b.co"}
    assert auth.current_user_id() == uid


def test_current_user_id_is_none_without_a_session(storage: dict[str, Any]) -> None:
    assert auth.current_user_id() is None


def test_current_user_id_is_none_for_a_malformed_id(storage: dict[str, Any]) -> None:
    storage["auth"] = {"user_id": "not-a-uuid"}
    assert auth.current_user_id() is None


def test_current_user_id_is_none_when_claim_missing(storage: dict[str, Any]) -> None:
    storage["auth"] = {"email": "a@b.co"}  # no user_id key
    assert auth.current_user_id() is None


def test_current_user_email_returns_the_stored_email(storage: dict[str, Any]) -> None:
    storage["auth"] = {"user_id": str(uuid.uuid4()), "email": "a@b.co"}
    assert auth.current_user_email() == "a@b.co"


def test_current_user_email_is_none_without_a_session(storage: dict[str, Any]) -> None:
    assert auth.current_user_email() is None


def test_current_user_email_is_none_when_claim_missing(storage: dict[str, Any]) -> None:
    storage["auth"] = {"user_id": "x"}  # no email key
    assert auth.current_user_email() is None


def test_auth_helpers_ignore_a_non_dict_value(storage: dict[str, Any]) -> None:
    # A corrupted/legacy value that is not a dict must be treated as "no session"
    # rather than crashing the id/email parsers.
    storage["auth"] = "corrupted"
    assert auth.current_user_id() is None
    assert auth.current_user_email() is None


def test_is_authenticated_reflects_presence_of_auth(storage: dict[str, Any]) -> None:
    assert auth._is_authenticated() is False
    storage["auth"] = {"user_id": "x"}
    assert auth._is_authenticated() is True


# --------------------------------------------------------------------------- #
# Outside a request context: everything degrades to "not authenticated"
# --------------------------------------------------------------------------- #
def test_helpers_are_safe_outside_a_request_context(raising_storage: None) -> None:
    assert auth._is_authenticated() is False
    assert auth.current_user_id() is None
    assert auth.current_user_email() is None


# --------------------------------------------------------------------------- #
# AuthMiddleware.dispatch — the actual gate
# --------------------------------------------------------------------------- #
async def _dummy_asgi(scope: Any, receive: Any, send: Any) -> None:
    return None


def _request(path: str) -> Request:
    scope: dict[str, Any] = {
        "type": "http",
        "method": "GET",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": [],
        "scheme": "http",
        "server": ("testserver", 80),
    }
    return Request(scope)


@pytest.fixture
def middleware() -> auth.AuthMiddleware:
    return auth.AuthMiddleware(_dummy_asgi)


async def test_dispatch_passes_public_paths_through(
    storage: dict[str, Any], middleware: auth.AuthMiddleware
) -> None:
    called: dict[str, bool] = {}

    async def call_next(request: Request) -> Response:
        called["hit"] = True
        return Response("ok")

    resp = await middleware.dispatch(_request("/login"), call_next)
    assert called.get("hit") is True
    assert not isinstance(resp, RedirectResponse)


async def test_dispatch_redirects_anonymous_to_login_with_target(
    storage: dict[str, Any], middleware: auth.AuthMiddleware
) -> None:
    async def call_next(request: Request) -> Response:
        raise AssertionError("call_next must not run for a gated anonymous request")

    resp = await middleware.dispatch(_request("/dashboard"), call_next)
    assert isinstance(resp, RedirectResponse)
    assert resp.headers["location"] == "/login?redirect_to=/dashboard"


async def test_dispatch_redirects_root_without_a_redirect_param(
    storage: dict[str, Any], middleware: auth.AuthMiddleware
) -> None:
    async def call_next(request: Request) -> Response:
        raise AssertionError("call_next must not run for a gated anonymous request")

    resp = await middleware.dispatch(_request("/"), call_next)
    assert isinstance(resp, RedirectResponse)
    # The root path carries no ``redirect_to`` — it would be redundant.
    assert resp.headers["location"] == "/login"


async def test_dispatch_lets_authenticated_requests_through(
    storage: dict[str, Any], middleware: auth.AuthMiddleware
) -> None:
    storage["auth"] = {"user_id": str(uuid.uuid4())}
    called: dict[str, bool] = {}

    async def call_next(request: Request) -> Response:
        called["hit"] = True
        return Response("ok")

    resp = await middleware.dispatch(_request("/dashboard"), call_next)
    assert called.get("hit") is True
    assert not isinstance(resp, RedirectResponse)
