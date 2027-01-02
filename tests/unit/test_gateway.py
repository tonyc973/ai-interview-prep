"""Unit tests for the LLM gateway: usage accounting, retries, error mapping,
and cost-cap enforcement. The OpenAI client is stubbed — no network."""

from __future__ import annotations

import itertools
import types
import uuid
from typing import Any, cast

import httpx
import pytest
from openai import (
    APIConnectionError,
    APITimeoutError,
    AuthenticationError,
    BadRequestError,
    InternalServerError,
    RateLimitError,
)
from structlog.testing import capture_logs

from app.agents import gateway as gw
from app.agents import pricing
from app.agents.gateway import (
    CallContext,
    ContextOverflow,
    CostLimitExceeded,
    LLMGateway,
    LLMTimeout,
    LLMUnavailable,
    RateLimited,
    UsageLedger,
)
from app.agents.schemas import ResearchBrief
from app.domain.enums import LLMOperation
from tests.conftest import make_settings
from tests.fakes import make_brief

_REQUEST = httpx.Request("POST", "https://api.openai.com/v1/chat/completions")


def _usage_obj(prompt: int = 100, completion: int = 50) -> Any:
    return types.SimpleNamespace(
        prompt_tokens=prompt,
        completion_tokens=completion,
        total_tokens=prompt + completion,
        prompt_tokens_details=types.SimpleNamespace(cached_tokens=0),
    )


def _text_response(text: str = "hello") -> Any:
    message = types.SimpleNamespace(content=text)
    return types.SimpleNamespace(
        choices=[types.SimpleNamespace(message=message)], usage=_usage_obj()
    )


def _parsed_response(parsed: Any) -> Any:
    message = types.SimpleNamespace(parsed=parsed, refusal=None)
    return types.SimpleNamespace(
        choices=[types.SimpleNamespace(message=message)], usage=_usage_obj()
    )


def _refusal_response(refusal: str = "I can't help with that.") -> Any:
    # Structured-output API returned no parsed object (e.g. a model refusal).
    message = types.SimpleNamespace(parsed=None, refusal=refusal)
    return types.SimpleNamespace(
        choices=[types.SimpleNamespace(message=message)], usage=_usage_obj()
    )


def _ledger(**over: Any) -> UsageLedger:
    return UsageLedger(
        user_id=uuid.uuid4(),
        session_id=uuid.uuid4(),
        max_cost_per_session_usd=over.get("session_cap", 1.0),
        max_cost_per_user_per_day_usd=over.get("day_cap", 5.0),
        session_spend_seed=over.get("session_seed", 0.0),
        user_day_spend_seed=over.get("day_seed", 0.0),
    )


def _ctx() -> CallContext:
    return CallContext(user_id=uuid.uuid4(), operation=LLMOperation.RESEARCH, agent_name="x")


def _make_gateway() -> LLMGateway:
    return LLMGateway(make_settings(openai_max_retries=3))


def _set_sync_client(gateway: LLMGateway, *, create: Any = None, parse: Any = None) -> None:
    completions = types.SimpleNamespace(create=create, parse=parse)
    cast(Any, gateway)._client = types.SimpleNamespace(
        chat=types.SimpleNamespace(completions=completions)
    )


def _set_async_client(gateway: LLMGateway, *, create: Any = None, parse: Any = None) -> None:
    completions = types.SimpleNamespace(create=create, parse=parse)
    cast(Any, gateway)._aclient = types.SimpleNamespace(
        chat=types.SimpleNamespace(completions=completions)
    )


# --------------------------------------------------------------------------- #
# Happy paths
# --------------------------------------------------------------------------- #
def test_complete_text_sync_records_usage() -> None:
    gateway = _make_gateway()
    _set_sync_client(gateway, create=lambda **_: _text_response("hi there"))
    ledger = _ledger()
    result = gateway.complete_text_sync(
        messages=[{"role": "user", "content": "x"}],
        model="gpt-4o-mini",
        ledger=ledger,
        context=_ctx(),
    )
    assert result.value == "hi there"
    assert result.usage.prompt_tokens == 100
    assert len(ledger.entries) == 1
    assert ledger.entries[0].cost_usd > 0


def test_records_measured_latency_on_entry(monkeypatch: pytest.MonkeyPatch) -> None:
    # The persisted usage entry must carry the measured call latency, not a
    # placeholder zero (regression: _entry previously hardcoded latency_ms=0).
    # A monotonically increasing fake clock guarantees a positive latency without
    # depending on how many times tenacity reads the clock internally.
    gateway = _make_gateway()
    _set_sync_client(gateway, create=lambda **_: _text_response("hi"))
    ticks = itertools.count(start=10.0, step=0.5)
    monkeypatch.setattr("app.agents.gateway.time.monotonic", lambda: next(ticks))
    ledger = _ledger()
    result = gateway.complete_text_sync(
        messages=[{"role": "user", "content": "x"}],
        model="gpt-4o-mini",
        ledger=ledger,
        context=_ctx(),
    )
    assert result.latency_ms > 0
    assert ledger.entries[0].latency_ms == result.latency_ms


def test_complete_structured_sync_returns_model() -> None:
    gateway = _make_gateway()
    _set_sync_client(gateway, parse=lambda **_: _parsed_response(make_brief()))
    ledger = _ledger()
    result = gateway.complete_structured_sync(
        messages=[{"role": "user", "content": "x"}],
        model="gpt-4o-mini",
        response_model=ResearchBrief,
        ledger=ledger,
        context=_ctx(),
    )
    assert isinstance(result.value, ResearchBrief)
    assert len(ledger.entries) == 1


def test_recorded_entry_captures_measured_latency(monkeypatch: pytest.MonkeyPatch) -> None:
    # Regression: the persisted UsageEntry must carry the real measured latency,
    # not a hardcoded 0. A fixed clock makes the elapsed time deterministic.
    gateway = _make_gateway()
    _set_sync_client(gateway, create=lambda **_: _text_response())
    clock = iter([1000.0])

    def _fake_monotonic() -> float:
        return next(clock, 1000.25)  # first call 1000.0, then 1000.25 -> 250ms

    monkeypatch.setattr("app.agents.gateway.time.monotonic", _fake_monotonic)
    ledger = _ledger()
    result = gateway.complete_text_sync(
        messages=[{"role": "user", "content": "x"}],
        model="gpt-4o-mini",
        ledger=ledger,
        context=_ctx(),
    )
    assert result.latency_ms == 250
    assert ledger.entries[0].latency_ms == 250


async def test_acomplete_text_records_usage() -> None:
    gateway = _make_gateway()

    async def _create(**_: Any) -> Any:
        return _text_response("async hi")

    _set_async_client(gateway, create=_create)
    ledger = _ledger()
    result = await gateway.acomplete_text(
        messages=[{"role": "user", "content": "x"}],
        model="gpt-4o-mini",
        ledger=ledger,
        context=_ctx(),
    )
    assert result.value == "async hi"
    assert len(ledger.entries) == 1


async def test_acomplete_structured_returns_model() -> None:
    # The async structured path drives every live interview turn and the final
    # evaluation; exercise it directly (the interview tests use a fake gateway).
    gateway = _make_gateway()

    async def _parse(**_: Any) -> Any:
        return _parsed_response(make_brief())

    _set_async_client(gateway, parse=_parse)
    ledger = _ledger()
    result = await gateway.acomplete_structured(
        messages=[{"role": "user", "content": "x"}],
        model="gpt-4o-mini",
        response_model=ResearchBrief,
        ledger=ledger,
        context=_ctx(),
        temperature=0.3,
    )
    assert isinstance(result.value, ResearchBrief)
    assert len(ledger.entries) == 1
    assert ledger.entries[0].cost_usd > 0


# --------------------------------------------------------------------------- #
# Structured-output refusal safety net (parsed is None)
# --------------------------------------------------------------------------- #
def test_complete_structured_sync_refusal_raises() -> None:
    gateway = _make_gateway()
    _set_sync_client(gateway, parse=lambda **_: _refusal_response())
    with pytest.raises(gw.GatewayError) as excinfo:
        gateway.complete_structured_sync(
            messages=[{"role": "user", "content": "x"}],
            model="gpt-4o-mini",
            response_model=ResearchBrief,
            ledger=_ledger(),
            context=_ctx(),
        )
    assert "valid response" in excinfo.value.user_message.lower()


async def test_acomplete_structured_refusal_raises() -> None:
    gateway = _make_gateway()

    async def _parse(**_: Any) -> Any:
        return _refusal_response()

    _set_async_client(gateway, parse=_parse)
    with pytest.raises(gw.GatewayError) as excinfo:
        await gateway.acomplete_structured(
            messages=[{"role": "user", "content": "x"}],
            model="gpt-4o-mini",
            response_model=ResearchBrief,
            ledger=_ledger(),
            context=_ctx(),
        )
    assert "valid response" in excinfo.value.user_message.lower()


# --------------------------------------------------------------------------- #
# Usage extraction — cached-prompt-token accounting
# --------------------------------------------------------------------------- #
def _cached_usage_obj(prompt: int, completion: int, cached: int) -> Any:
    return types.SimpleNamespace(
        prompt_tokens=prompt,
        completion_tokens=completion,
        total_tokens=prompt + completion,
        prompt_tokens_details=types.SimpleNamespace(cached_tokens=cached),
    )


def test_cached_tokens_extracted_and_discounted_in_recorded_cost() -> None:
    # Prompt caching is on by default for the gpt-4o/4.1 families, so a real
    # response carries ``prompt_tokens_details.cached_tokens``. The gateway is the
    # single accounting chokepoint: it must read that field, expose it on Usage,
    # and bill the cached portion at the discounted rate. Without this, every
    # cached call would be silently overbilled at the full input price.
    gateway = _make_gateway()
    response = types.SimpleNamespace(
        choices=[types.SimpleNamespace(message=types.SimpleNamespace(content="hi"))],
        usage=_cached_usage_obj(prompt=1000, completion=0, cached=400),
    )
    _set_sync_client(gateway, create=lambda **_: response)
    ledger = _ledger()
    result = gateway.complete_text_sync(
        messages=[{"role": "user", "content": "x"}],
        model="gpt-4o-mini",
        ledger=ledger,
        context=_ctx(),
    )

    assert result.usage.cached_tokens == 400
    expected_cost = pricing.cost_usd(
        "gpt-4o-mini", prompt_tokens=1000, completion_tokens=0, cached_tokens=400
    )
    full_price_cost = pricing.cost_usd("gpt-4o-mini", prompt_tokens=1000, completion_tokens=0)
    assert result.usage.cost_usd == expected_cost
    assert result.usage.cost_usd < full_price_cost  # discount actually applied
    # The discounted cost is what gets persisted and counted against the caps.
    assert ledger.entries[0].cost_usd == expected_cost


def test_usage_without_prompt_tokens_details_treats_cached_as_zero() -> None:
    # Older/cheaper models (and any response lacking a usage breakdown) return no
    # ``prompt_tokens_details`` block. The gateway must default cached tokens to 0
    # rather than crash on the missing attribute.
    gateway = _make_gateway()
    response = types.SimpleNamespace(
        choices=[types.SimpleNamespace(message=types.SimpleNamespace(content="hi"))],
        usage=types.SimpleNamespace(
            prompt_tokens=100,
            completion_tokens=50,
            total_tokens=150,
            prompt_tokens_details=None,
        ),
    )
    _set_sync_client(gateway, create=lambda **_: response)
    result = gateway.complete_text_sync(
        messages=[{"role": "user", "content": "x"}],
        model="gpt-4o-mini",
        ledger=_ledger(),
        context=_ctx(),
    )

    assert result.usage.cached_tokens == 0
    assert result.usage.cost_usd == pricing.cost_usd(
        "gpt-4o-mini", prompt_tokens=100, completion_tokens=50
    )


# --------------------------------------------------------------------------- #
# Unknown-model pricing warning (the operator signal behind fail-safe costing)
# --------------------------------------------------------------------------- #
def test_unknown_model_emits_pricing_warning() -> None:
    # A model missing from the price table is billed at the conservative upper
    # bound (pricing.DEFAULT_MODEL_PRICE), so spend is over-counted rather than
    # under-counted against the hard cost caps. The gateway must ALSO emit
    # ``llm.unknown_model_pricing`` so an operator knows accounting went
    # approximate and can add the model to PRICES to restore exact costing — see
    # the "Unknown models are costed at a conservative upper bound" decision in
    # ARCHITECTURE.md. That warning is the only signal backing the fail-safe cap,
    # so guard it against a silent regression (e.g. an inverted condition).
    gateway = _make_gateway()
    _set_sync_client(gateway, create=lambda **_: _text_response())
    with capture_logs() as logs:
        gateway.complete_text_sync(
            messages=[{"role": "user", "content": "x"}],
            model="unpriced-experimental-model",
            ledger=_ledger(),
            context=_ctx(),
        )
    warnings = [e for e in logs if e["event"] == "llm.unknown_model_pricing"]
    assert len(warnings) == 1
    assert warnings[0]["log_level"] == "warning"
    assert warnings[0]["model"] == "unpriced-experimental-model"


def test_known_model_emits_no_pricing_warning() -> None:
    # The flip side: a model present in PRICES has exact accounting, so the
    # warning must NOT fire — otherwise it would be constant noise an operator
    # learns to ignore, defeating its purpose as a signal.
    gateway = _make_gateway()
    _set_sync_client(gateway, create=lambda **_: _text_response())
    with capture_logs() as logs:
        gateway.complete_text_sync(
            messages=[{"role": "user", "content": "x"}],
            model="gpt-4o-mini",
            ledger=_ledger(),
            context=_ctx(),
        )
    assert not [e for e in logs if e["event"] == "llm.unknown_model_pricing"]


# --------------------------------------------------------------------------- #
# Temperature handling (reasoning models reject a non-default temperature)
# --------------------------------------------------------------------------- #
def test_supports_temperature_classification() -> None:
    # Only the OpenAI "o" series (o1/o3/o4…) must be treated as reasoning models;
    # gpt-4o and gpt-4.1 families accept a custom temperature.
    assert gw._supports_temperature("gpt-4o-mini")
    assert gw._supports_temperature("gpt-4o")
    assert gw._supports_temperature("gpt-4.1-mini")
    assert not gw._supports_temperature("o1")
    assert not gw._supports_temperature("o3-mini")
    assert not gw._supports_temperature("o4-mini")
    assert not gw._supports_temperature("o3-mini-2025-01-31")


def test_temperature_sent_for_standard_model() -> None:
    gateway = _make_gateway()
    captured: dict[str, Any] = {}

    def _create(**kwargs: Any) -> Any:
        captured.update(kwargs)
        return _text_response()

    _set_sync_client(gateway, create=_create)
    gateway.complete_text_sync(
        messages=[{"role": "user", "content": "x"}],
        model="gpt-4o-mini",
        ledger=_ledger(),
        context=_ctx(),
        temperature=0.5,
    )
    assert captured["temperature"] == 0.5


def test_temperature_dropped_for_reasoning_model() -> None:
    # o-series reasoning models (o3-mini / o4-mini are priced and selectable via
    # APP_MODEL_*) reject any non-default temperature with a 400. The gateway must
    # omit the parameter rather than send a request that always fails.
    gateway = _make_gateway()
    captured: dict[str, Any] = {}

    def _create(**kwargs: Any) -> Any:
        captured.update(kwargs)
        return _text_response()

    _set_sync_client(gateway, create=_create)
    gateway.complete_text_sync(
        messages=[{"role": "user", "content": "x"}],
        model="o4-mini",
        ledger=_ledger(),
        context=_ctx(),
        temperature=0.5,
    )
    assert "temperature" not in captured


async def test_temperature_dropped_for_reasoning_model_structured() -> None:
    # The structured path drives every interview turn and the evaluation; it must
    # drop temperature for reasoning models too (dated id resolves to the family).
    gateway = _make_gateway()
    captured: dict[str, Any] = {}

    async def _parse(**kwargs: Any) -> Any:
        captured.update(kwargs)
        return _parsed_response(make_brief())

    _set_async_client(gateway, parse=_parse)
    result = await gateway.acomplete_structured(
        messages=[{"role": "user", "content": "x"}],
        model="o3-mini-2025-01-31",
        response_model=ResearchBrief,
        ledger=_ledger(),
        context=_ctx(),
        temperature=0.5,
    )
    assert isinstance(result.value, ResearchBrief)
    assert "temperature" not in captured
    assert captured["response_format"] is ResearchBrief


def test_temperature_sent_for_standard_model_structured_sync() -> None:
    # The sync structured path is the one the CrewAI research->questions pipeline
    # runs through (GatewayLLM.call -> complete_structured_sync, at temperature
    # 0.4). A standard model must receive the configured temperature.
    gateway = _make_gateway()
    captured: dict[str, Any] = {}

    def _parse(**kwargs: Any) -> Any:
        captured.update(kwargs)
        return _parsed_response(make_brief())

    _set_sync_client(gateway, parse=_parse)
    result = gateway.complete_structured_sync(
        messages=[{"role": "user", "content": "x"}],
        model="gpt-4o-mini",
        response_model=ResearchBrief,
        ledger=_ledger(),
        context=_ctx(),
        temperature=0.4,
    )
    assert isinstance(result.value, ResearchBrief)
    assert captured["temperature"] == 0.4
    assert captured["response_format"] is ResearchBrief


def test_temperature_dropped_for_reasoning_model_structured_sync() -> None:
    # Regression guard for the CrewAI pipeline's own gateway method. The researcher
    # and architect agents can be pointed at an o-series reasoning model via
    # APP_MODEL_ROLE_RESEARCHER / APP_MODEL_QUESTION_ARCHITECT, and that model
    # rejects any non-default temperature with a 400. The sync structured path must
    # drop the parameter just as the async structured path already does; otherwise
    # every crew call on such a model would fail. The async sibling is covered by
    # test_temperature_dropped_for_reasoning_model_structured — this closes the
    # matching gap on the sync path the crews actually use.
    gateway = _make_gateway()
    captured: dict[str, Any] = {}

    def _parse(**kwargs: Any) -> Any:
        captured.update(kwargs)
        return _parsed_response(make_brief())

    _set_sync_client(gateway, parse=_parse)
    result = gateway.complete_structured_sync(
        messages=[{"role": "user", "content": "x"}],
        model="o4-mini",
        response_model=ResearchBrief,
        ledger=_ledger(),
        context=_ctx(),
        temperature=0.5,
    )
    assert isinstance(result.value, ResearchBrief)
    assert "temperature" not in captured
    assert captured["response_format"] is ResearchBrief


async def test_temperature_sent_for_standard_model_structured_async() -> None:
    # The async structured path drives EVERY live interview turn and the final
    # evaluation (at temperature 0.5). Its reasoning-model drop is already guarded
    # (test_temperature_dropped_for_reasoning_model_structured), but nothing
    # asserted that a standard model actually RECEIVES the configured temperature
    # — test_acomplete_structured_returns_model passes one but only checks the
    # returned model. An inverted _supports_temperature (or a dropped param) on
    # this path would silently make the product's core flow ignore the configured
    # temperature, and the fake-gateway interview tests could not catch it. Mirrors
    # the sync-structured sibling the crew pipeline relies on.
    gateway = _make_gateway()
    captured: dict[str, Any] = {}

    async def _parse(**kwargs: Any) -> Any:
        captured.update(kwargs)
        return _parsed_response(make_brief())

    _set_async_client(gateway, parse=_parse)
    result = await gateway.acomplete_structured(
        messages=[{"role": "user", "content": "x"}],
        model="gpt-4o-mini",
        response_model=ResearchBrief,
        ledger=_ledger(),
        context=_ctx(),
        temperature=0.5,
    )
    assert isinstance(result.value, ResearchBrief)
    assert captured["temperature"] == 0.5
    assert captured["response_format"] is ResearchBrief


async def test_temperature_sent_for_standard_model_text_async() -> None:
    # Completes the temperature matrix across all four completion methods: the
    # async text path must forward the configured temperature for a standard
    # model, exactly as its sync sibling (test_temperature_sent_for_standard_model)
    # does. This was the one remaining unexercised temperature branch in the
    # gateway.
    gateway = _make_gateway()
    captured: dict[str, Any] = {}

    async def _create(**kwargs: Any) -> Any:
        captured.update(kwargs)
        return _text_response()

    _set_async_client(gateway, create=_create)
    result = await gateway.acomplete_text(
        messages=[{"role": "user", "content": "x"}],
        model="gpt-4o-mini",
        ledger=_ledger(),
        context=_ctx(),
        temperature=0.5,
    )
    assert result.value == "hello"
    assert captured["temperature"] == 0.5


# --------------------------------------------------------------------------- #
# Cost caps
# --------------------------------------------------------------------------- #
def test_session_cap_blocks_before_call() -> None:
    gateway = _make_gateway()
    called = {"n": 0}

    def _create(**_: Any) -> Any:
        called["n"] += 1
        return _text_response()

    _set_sync_client(gateway, create=_create)
    ledger = _ledger(session_cap=0.001, session_seed=0.001)  # already at cap
    with pytest.raises(CostLimitExceeded):
        gateway.complete_text_sync(
            messages=[{"role": "user", "content": "x"}],
            model="gpt-4o-mini",
            ledger=ledger,
            context=_ctx(),
        )
    assert called["n"] == 0  # never reached the API


def test_day_cap_blocks() -> None:
    ledger = _ledger(day_cap=0.5, day_seed=0.5)
    with pytest.raises(CostLimitExceeded):
        ledger.check_budget()


# --------------------------------------------------------------------------- #
# Retries + error mapping
# --------------------------------------------------------------------------- #
def test_retries_transient_then_succeeds() -> None:
    gateway = _make_gateway()
    attempts = {"n": 0}

    def _create(**_: Any) -> Any:
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise APIConnectionError(request=_REQUEST)
        return _text_response("recovered")

    _set_sync_client(gateway, create=_create)
    result = gateway.complete_text_sync(
        messages=[{"role": "user", "content": "x"}],
        model="gpt-4o-mini",
        ledger=_ledger(),
        context=_ctx(),
    )
    assert result.value == "recovered"
    assert attempts["n"] == 2


def test_retries_internal_server_error_then_succeeds() -> None:
    # 5xx responses surface as InternalServerError and are the most common
    # real-world OpenAI outage. ARCHITECTURE.md and the gateway docstring promise
    # 5xx are retried transiently; the other retry tests only cover connection and
    # timeout errors, so exercise the 5xx path explicitly.
    gateway = _make_gateway()
    attempts = {"n": 0}

    def _create(**_: Any) -> Any:
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise InternalServerError(
                "service unavailable",
                response=httpx.Response(503, request=_REQUEST),
                body=None,
            )
        return _text_response("recovered")

    _set_sync_client(gateway, create=_create)
    result = gateway.complete_text_sync(
        messages=[{"role": "user", "content": "x"}],
        model="gpt-4o-mini",
        ledger=_ledger(),
        context=_ctx(),
    )
    assert result.value == "recovered"
    assert attempts["n"] == 2


async def test_async_retries_transient_then_succeeds() -> None:
    # The async retry controller (AsyncRetrying + `with attempt:`) is a distinct
    # code path from the sync one and must retry transient errors too.
    gateway = _make_gateway()
    attempts = {"n": 0}

    async def _create(**_: Any) -> Any:
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise APITimeoutError(request=_REQUEST)
        return _text_response("async recovered")

    _set_async_client(gateway, create=_create)
    result = await gateway.acomplete_text(
        messages=[{"role": "user", "content": "x"}],
        model="gpt-4o-mini",
        ledger=_ledger(),
        context=_ctx(),
    )
    assert result.value == "async recovered"
    assert attempts["n"] == 2


async def test_async_error_mapped_after_retry_exhaustion() -> None:
    gateway = _make_gateway()
    attempts = {"n": 0}

    async def _create(**_: Any) -> Any:
        attempts["n"] += 1
        raise RateLimitError("slow down", response=httpx.Response(429, request=_REQUEST), body=None)

    _set_async_client(gateway, create=_create)
    with pytest.raises(RateLimited):
        await gateway.acomplete_text(
            messages=[{"role": "user", "content": "x"}],
            model="gpt-4o-mini",
            ledger=_ledger(),
            context=_ctx(),
        )
    assert attempts["n"] == 3  # exhausted all attempts (openai_max_retries=3)


def test_bad_request_mapped_to_gateway_error() -> None:
    gateway = _make_gateway()

    def _create(**_: Any) -> Any:
        raise BadRequestError(
            "context_length_exceeded",
            response=httpx.Response(400, request=_REQUEST),
            body=None,
        )

    _set_sync_client(gateway, create=_create)
    with pytest.raises(ContextOverflow):
        gateway.complete_text_sync(
            messages=[{"role": "user", "content": "x"}],
            model="gpt-4o-mini",
            ledger=_ledger(),
            context=_ctx(),
        )


def test_error_mapping_classification() -> None:
    rate = RateLimitError("slow down", response=httpx.Response(429, request=_REQUEST), body=None)
    timeout = APITimeoutError(request=_REQUEST)
    auth = AuthenticationError("nope", response=httpx.Response(401, request=_REQUEST), body=None)
    assert isinstance(LLMGateway._map_error(rate), RateLimited)
    assert isinstance(LLMGateway._map_error(timeout), LLMTimeout)
    mapped_auth = LLMGateway._map_error(auth)
    assert isinstance(mapped_auth, gw.GatewayError)
    assert "support" in mapped_auth.user_message.lower()


def test_service_unavailable_error_mapping() -> None:
    # Service-down failures (5xx and any otherwise-unclassified error) must map to
    # the user-safe LLMUnavailable rather than leaking raw provider detail, and a
    # non-overflow BadRequest maps to the generic gateway error (not ContextOverflow).
    server_error = InternalServerError(
        "service unavailable", response=httpx.Response(503, request=_REQUEST), body=None
    )
    bad_request = BadRequestError(
        "invalid value for 'foo'", response=httpx.Response(400, request=_REQUEST), body=None
    )
    assert isinstance(LLMGateway._map_error(server_error), LLMUnavailable)
    assert isinstance(LLMGateway._map_error(RuntimeError("boom")), LLMUnavailable)
    mapped_bad = LLMGateway._map_error(bad_request)
    assert isinstance(mapped_bad, gw.GatewayError)
    assert not isinstance(mapped_bad, ContextOverflow)


# --------------------------------------------------------------------------- #
# Streaming structured output (live progress)
# --------------------------------------------------------------------------- #
class _FakeStream:
    """Stands in for the SDK's ChatCompletionStream context manager."""

    def __init__(self, events: list[Any], final: Any) -> None:
        self._events = events
        self._final = final

    def __enter__(self) -> _FakeStream:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None

    def __iter__(self) -> Any:
        return iter(self._events)

    def get_final_completion(self) -> Any:
        return self._final


def _delta(snapshot: str, parsed: Any) -> Any:
    return types.SimpleNamespace(type="content.delta", delta="", snapshot=snapshot, parsed=parsed)


def _set_stream_client(gateway: LLMGateway, stream: Any) -> None:
    completions = types.SimpleNamespace(stream=stream)
    cast(Any, gateway)._client = types.SimpleNamespace(
        chat=types.SimpleNamespace(completions=completions)
    )


def test_structured_sync_streams_partials_to_observer() -> None:
    gateway = _make_gateway()
    seen_params: dict[str, Any] = {}

    def _stream(**params: Any) -> _FakeStream:
        seen_params.update(params)
        events = [
            _delta('{"role_su', None),
            _delta('{"role_summary":"A"', {"role_summary": "A"}),
            types.SimpleNamespace(type="content.done"),
        ]
        return _FakeStream(events, _parsed_response(make_brief()))

    _set_stream_client(gateway, _stream)
    progress: list[gw.StreamProgress] = []
    ledger = _ledger()
    result = gateway.complete_structured_sync(
        messages=[{"role": "user", "content": "x"}],
        model="gpt-4o-mini",
        response_model=ResearchBrief,
        ledger=ledger,
        context=_ctx(),
        on_progress=progress.append,
    )

    assert isinstance(result.value, ResearchBrief)
    assert len(ledger.entries) == 1  # usage still accounted from the final completion
    assert seen_params["stream_options"] == {"include_usage": True}
    assert seen_params["response_format"] is ResearchBrief
    assert progress[0] == gw.StreamProgress(partial=None, chars=0)  # reset first
    assert progress[-1] == gw.StreamProgress(partial={"role_summary": "A"}, chars=19)
    assert progress[1].partial is None  # unparseable chunk carries no partial


def test_structured_sync_observer_errors_do_not_fail_the_call() -> None:
    gateway = _make_gateway()
    _set_stream_client(
        gateway,
        lambda **_: _FakeStream([_delta("{}", {})], _parsed_response(make_brief())),
    )

    def _broken(_progress: gw.StreamProgress) -> None:
        raise ValueError("display bug")

    with capture_logs() as logs:
        result = gateway.complete_structured_sync(
            messages=[{"role": "user", "content": "x"}],
            model="gpt-4o-mini",
            response_model=ResearchBrief,
            ledger=_ledger(),
            context=_ctx(),
            on_progress=_broken,
        )
    assert isinstance(result.value, ResearchBrief)
    assert any(log["event"] == "llm.progress_observer_failed" for log in logs)


def test_structured_sync_stream_retries_and_resets_observer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("tenacity.nap.time.sleep", lambda _s: None)
    gateway = _make_gateway()
    attempts = itertools.count()

    def _stream(**_: Any) -> _FakeStream:
        if next(attempts) == 0:
            raise APIConnectionError(request=_REQUEST)
        return _FakeStream([_delta("{}", {})], _parsed_response(make_brief()))

    _set_stream_client(gateway, _stream)
    progress: list[gw.StreamProgress] = []
    gateway.complete_structured_sync(
        messages=[{"role": "user", "content": "x"}],
        model="gpt-4o-mini",
        response_model=ResearchBrief,
        ledger=_ledger(),
        context=_ctx(),
        on_progress=progress.append,
    )
    resets = [p for p in progress if p == gw.StreamProgress(partial=None, chars=0)]
    assert len(resets) == 2  # one per attempt
