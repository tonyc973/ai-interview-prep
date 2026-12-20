"""Application configuration.

ALL runtime configuration is sourced from the environment (prefixed ``APP_``)
via pydantic-settings. There are no other config inputs. The app fails fast at
startup with a readable message listing any missing/invalid required variables,
so a misconfigured deployment never starts in a half-working state.

Secrets are wrapped in :class:`~pydantic.SecretStr` so they never render in
logs, tracebacks, or ``repr`` output.
"""

from __future__ import annotations

import logging
from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr, ValidationError, ValidationInfo, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.domain.enums import AgentName

_PLACEHOLDER_TOKENS = ("replace-me", "replace-with", "sk-replace-me", "changeme")


class ConfigError(RuntimeError):
    """Raised when configuration is missing or invalid. Message is user-safe."""


class Settings(BaseSettings):
    """Strongly-typed application settings. Immutable after load."""

    model_config = SettingsConfigDict(
        env_prefix="APP_",
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
        frozen=True,
    )

    # --- REQUIRED secrets -------------------------------------------------
    openai_api_key: SecretStr = Field(..., description="OpenAI API key for the LLM gateway")
    storage_secret: SecretStr = Field(
        ..., description="Signing secret for NiceGUI server-side user storage"
    )

    # --- Database ---------------------------------------------------------
    database_url: str = Field(default="sqlite+aiosqlite:///./data/app.db")

    # --- LLM configuration ------------------------------------------------
    openai_default_model: str = "gpt-4o-mini"
    model_role_researcher: str | None = None
    model_question_architect: str | None = None
    model_mock_interviewer: str | None = None
    model_evaluator: str | None = None
    openai_request_timeout_s: float = 60.0
    openai_max_retries: int = 4

    # --- Guardrails / cost caps ------------------------------------------
    max_cost_per_session_usd: float = 0.50
    max_cost_per_user_per_day_usd: float = 5.00
    max_jd_chars: int = 20_000
    max_cv_chars: int = 20_000
    interview_default_questions: int = 8

    # --- Auth / security --------------------------------------------------
    password_min_length: int = 12
    password_max_length: int = 128
    password_min_zxcvbn_score: int = 3
    login_max_failures: int = 5
    login_lockout_base_seconds: int = 2
    login_lockout_max_seconds: int = 900

    # --- Runtime ----------------------------------------------------------
    env: Literal["development", "production", "test"] = "development"
    log_level: str = "INFO"
    host: str = "0.0.0.0"  # noqa: S104 — binding all interfaces is intended for containers
    port: int = 8080

    # ------------------------------------------------------------------ #
    @field_validator("storage_secret")
    @classmethod
    def _secret_is_strong(cls, value: SecretStr) -> SecretStr:
        raw = value.get_secret_value()
        if len(raw) < 32:
            raise ValueError("APP_STORAGE_SECRET must be at least 32 characters")
        if any(tok in raw.lower() for tok in _PLACEHOLDER_TOKENS):
            raise ValueError("APP_STORAGE_SECRET is still the placeholder value")
        return value

    @field_validator("openai_api_key")
    @classmethod
    def _key_not_placeholder(cls, value: SecretStr) -> SecretStr:
        raw = value.get_secret_value()
        if not raw or any(tok in raw.lower() for tok in _PLACEHOLDER_TOKENS):
            raise ValueError("APP_OPENAI_API_KEY is missing or still the placeholder value")
        return value

    @field_validator("password_min_zxcvbn_score")
    @classmethod
    def _score_range(cls, value: int) -> int:
        if not 0 <= value <= 4:
            raise ValueError("APP_PASSWORD_MIN_ZXCVBN_SCORE must be between 0 and 4")
        return value

    @field_validator("password_max_length")
    @classmethod
    def _max_length_sane(cls, value: int, info: ValidationInfo) -> int:
        # Validated after password_min_length (declared earlier), so info.data has it.
        min_length = info.data.get("password_min_length")
        if min_length is not None and value < min_length:
            raise ValueError("APP_PASSWORD_MAX_LENGTH must be >= APP_PASSWORD_MIN_LENGTH")
        return value

    @field_validator(
        "openai_request_timeout_s",
        "max_cost_per_session_usd",
        "max_cost_per_user_per_day_usd",
    )
    @classmethod
    def _positive_amount(cls, value: float, info: ValidationInfo) -> float:
        # These bound real request behaviour and spend. A zero/negative value
        # does not loosen a guardrail — it silently breaks one: a 0 cost cap
        # makes ``session_total >= cap`` true immediately and refuses every call.
        # Surface it at startup rather than ship a half-working deployment.
        if value <= 0:
            raise ValueError(f"APP_{(info.field_name or '').upper()} must be greater than 0")
        return value

    @field_validator(
        "openai_max_retries",
        "max_jd_chars",
        "max_cv_chars",
        "interview_default_questions",
        "password_min_length",
        "login_max_failures",
        "login_lockout_base_seconds",
        "login_lockout_max_seconds",
    )
    @classmethod
    def _at_least_one(cls, value: int, info: ValidationInfo) -> int:
        # Counts and bounds that are only meaningful as positive integers. A
        # value below 1 either disables a security guardrail silently (a 0
        # lockout base means no login throttling at all) or makes a core flow
        # impossible (a 0-question interview), so fail fast instead.
        if value < 1:
            raise ValueError(f"APP_{(info.field_name or '').upper()} must be at least 1")
        return value

    @field_validator("login_lockout_max_seconds")
    @classmethod
    def _lockout_bounds_ordered(cls, value: int, info: ValidationInfo) -> int:
        # Validated after login_lockout_base_seconds (declared earlier), so
        # info.data has it. A max below the base would cap the exponential
        # backoff below its own floor — an incoherent lockout window.
        base = info.data.get("login_lockout_base_seconds")
        if base is not None and value < base:
            raise ValueError(
                "APP_LOGIN_LOCKOUT_MAX_SECONDS must be >= APP_LOGIN_LOCKOUT_BASE_SECONDS"
            )
        return value

    @field_validator("log_level")
    @classmethod
    def _known_log_level(cls, value: str) -> str:
        # Validate against exactly the names the logging layer can resolve, and
        # return the canonical upper-case form. ``configure_logging`` otherwise
        # falls back to INFO for any unrecognized value, so a typo
        # (``EROR``, ``WARNN``, ``verbose``) would silently ship the wrong
        # verbosity — e.g. an operator who set ``ERROR`` to quiet a production
        # log stream would get INFO-level noise instead. Failing fast here keeps
        # this consistent with the numeric guardrails rather than degrading
        # quietly. ``getLevelNamesMapping`` is the same table ``logging`` uses,
        # so config accepts precisely the values the logging layer honors.
        normalized = value.strip().upper()
        valid = logging.getLevelNamesMapping()
        if normalized not in valid:
            allowed = ", ".join(sorted(valid))
            raise ValueError(f"APP_LOG_LEVEL must be one of: {allowed}")
        return normalized

    # ------------------------------------------------------------------ #
    @property
    def is_sqlite(self) -> bool:
        return self.database_url.startswith("sqlite")

    @property
    def is_production(self) -> bool:
        return self.env == "production"

    def model_for_agent(self, agent: AgentName) -> str:
        """Resolve the OpenAI model for an agent, falling back to the default."""
        override = {
            AgentName.ROLE_RESEARCHER: self.model_role_researcher,
            AgentName.QUESTION_ARCHITECT: self.model_question_architect,
            AgentName.MOCK_INTERVIEWER: self.model_mock_interviewer,
            AgentName.EVALUATOR: self.model_evaluator,
        }[agent]
        return override or self.openai_default_model


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return the process-wide settings singleton.

    Raises :class:`ConfigError` with a readable, secret-free summary of every
    missing or invalid variable rather than leaking a raw pydantic traceback.
    """
    try:
        return Settings()  # values come from env/.env (validated by pydantic-settings)
    except ValidationError as exc:
        problems = []
        for err in exc.errors():
            loc = ".".join(str(p) for p in err["loc"]) or "(root)"
            var = f"APP_{loc.upper()}"
            problems.append(f"  - {var}: {err['msg']}")
        joined = "\n".join(problems)
        raise ConfigError(
            "Invalid or missing configuration. Fix the following environment "
            f"variables (see .env.example):\n{joined}"
        ) from None
