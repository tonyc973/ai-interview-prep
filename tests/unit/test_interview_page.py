"""Unit tests for the interview page's user-safe error mapping.

The page handler can no longer assume ``start()`` only raises
``InterviewStateError``: it generates the opening question synchronously, so a
transient gateway failure propagates as a ``GatewayError``. ``_safe_error`` is
the pure helper that turns any such exception into a message safe to show the
candidate, so the page never leaks internals or escapes as an unhandled error.
"""

from __future__ import annotations

from app.agents.gateway import CostLimitExceeded, GatewayError, LLMTimeout, RateLimited
from app.services.interview_service import InterviewStateError
from app.ui.pages.interview import _safe_error


def test_safe_error_surfaces_gateway_user_message() -> None:
    # The raw detail (first arg) stays internal; only the user-safe message shows.
    exc = RateLimited("OpenAI rate limited: 429 from upstream")
    assert _safe_error(exc) == RateLimited.user_message
    assert "429" not in _safe_error(exc)


def test_safe_error_surfaces_timeout_and_cost_cap_messages() -> None:
    assert _safe_error(LLMTimeout("timed out")) == LLMTimeout.user_message
    assert _safe_error(CostLimitExceeded("session spend 0.5 >= cap 0.5")) == (
        CostLimitExceeded.user_message
    )


def test_safe_error_prefers_an_explicit_user_message() -> None:
    exc = GatewayError("auth failed: bad key", user_message="Please contact support.")
    assert _safe_error(exc) == "Please contact support."


def test_safe_error_handles_interview_state_error() -> None:
    assert _safe_error(InterviewStateError("Session not found.")) == "Session not found."


def test_safe_error_falls_back_for_a_plain_exception() -> None:
    # A bare exception has no ``user_message``: never echo ``str(exc)``.
    assert _safe_error(RuntimeError("psycopg: connection refused at 10.0.0.3")) == (
        "Something went wrong. Please try again."
    )


def test_safe_error_falls_back_when_user_message_is_empty() -> None:
    # An empty user_message must not render as a blank notification.
    exc = GatewayError("boom", user_message="")
    assert _safe_error(exc) == "Something went wrong. Please try again."
