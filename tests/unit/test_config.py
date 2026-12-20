"""Tests for configuration validation (``app/config.py``).

The app's documented contract is to fail fast at startup on missing *or invalid*
configuration, so these pin the numeric-guardrail validators: amounts must be
positive, counts at least one, and the login-lockout window must be ordered. A
bad value here would silently break a guardrail (e.g. a 0 cost cap refuses every
call; a 0 lockout base disables login throttling), so each must be rejected.
"""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from app.config import ConfigError, get_settings
from tests.conftest import make_settings


def test_defaults_are_valid() -> None:
    """The shipped defaults (and the test fixture overrides) must all pass."""
    settings = make_settings()
    assert settings.max_cost_per_session_usd > 0
    assert settings.login_lockout_max_seconds >= settings.login_lockout_base_seconds


@pytest.mark.parametrize(
    "field",
    [
        "openai_request_timeout_s",
        "max_cost_per_session_usd",
        "max_cost_per_user_per_day_usd",
    ],
)
@pytest.mark.parametrize("bad", [0, -1, -0.5])
def test_positive_amounts_reject_non_positive(field: str, bad: float) -> None:
    with pytest.raises(ValidationError) as exc:
        make_settings(**{field: bad})
    assert "must be greater than 0" in str(exc.value)
    assert f"APP_{field.upper()}" in str(exc.value)


def test_tiny_positive_amount_is_accepted() -> None:
    """A deliberately tiny positive cap (used by tests to force CostLimitExceeded)
    must still be valid — only zero/negative is rejected."""
    settings = make_settings(max_cost_per_session_usd=0.0001)
    assert settings.max_cost_per_session_usd == pytest.approx(0.0001)


@pytest.mark.parametrize(
    "field",
    [
        "openai_max_retries",
        "max_jd_chars",
        "max_cv_chars",
        "interview_default_questions",
        "password_min_length",
        "login_max_failures",
        "login_lockout_base_seconds",
        "login_lockout_max_seconds",
    ],
)
@pytest.mark.parametrize("bad", [0, -3])
def test_counts_reject_below_one(field: str, bad: int) -> None:
    overrides: dict[str, Any] = {field: bad}
    # login_lockout_max_seconds has a second (ordering) validator; keep base low
    # so this test isolates the "at least 1" rule rather than the ordering one.
    if field == "login_lockout_base_seconds":
        overrides["login_lockout_max_seconds"] = 60
    with pytest.raises(ValidationError) as exc:
        make_settings(**overrides)
    assert "must be at least 1" in str(exc.value)
    assert f"APP_{field.upper()}" in str(exc.value)


def test_lockout_max_below_base_is_rejected() -> None:
    with pytest.raises(ValidationError) as exc:
        make_settings(login_lockout_base_seconds=30, login_lockout_max_seconds=10)
    assert "APP_LOGIN_LOCKOUT_MAX_SECONDS must be >= APP_LOGIN_LOCKOUT_BASE_SECONDS" in str(
        exc.value
    )


def test_lockout_max_equal_to_base_is_allowed() -> None:
    settings = make_settings(login_lockout_base_seconds=30, login_lockout_max_seconds=30)
    assert settings.login_lockout_max_seconds == 30


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        ("DEBUG", "DEBUG"),
        ("info", "INFO"),
        ("  warning  ", "WARNING"),
        ("Error", "ERROR"),
    ],
)
def test_log_level_is_normalized(given: str, expected: str) -> None:
    """A valid level is accepted and canonicalized to the upper-case name the
    logging layer resolves, so ``settings.log_level`` is stable regardless of
    the casing/whitespace an operator supplies."""
    assert make_settings(log_level=given).log_level == expected


@pytest.mark.parametrize("bad", ["EROR", "WARNN", "verbose", "trace", ""])
def test_unknown_log_level_is_rejected(bad: str) -> None:
    """An unrecognized level must fail fast rather than silently degrade to INFO
    inside ``configure_logging``."""
    with pytest.raises(ValidationError) as exc:
        make_settings(log_level=bad)
    assert "APP_LOG_LEVEL must be one of" in str(exc.value)


def test_get_settings_wraps_invalid_value_in_config_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An invalid env value surfaces as a readable, secret-free ConfigError that
    names the offending APP_ variable — not a raw pydantic traceback."""
    # Environment variables take precedence over any .env file in
    # pydantic-settings, so these fully determine the parsed config.
    monkeypatch.setenv("APP_OPENAI_API_KEY", "sk-not-a-placeholder-value")
    monkeypatch.setenv("APP_STORAGE_SECRET", "s" * 48)
    monkeypatch.setenv("APP_MAX_COST_PER_SESSION_USD", "0")
    get_settings.cache_clear()
    try:
        with pytest.raises(ConfigError) as exc:
            get_settings()
        message = str(exc.value)
        assert "APP_MAX_COST_PER_SESSION_USD" in message
        assert "must be greater than 0" in message
    finally:
        get_settings.cache_clear()
