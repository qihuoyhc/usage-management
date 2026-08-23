from __future__ import annotations

import threading
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP


MICRO = Decimal("1000000")
LONG_CONTEXT_INPUT_THRESHOLD = 272_000
LONG_CONTEXT_EFFECTIVE_AT = datetime(2026, 8, 1, tzinfo=timezone.utc)
LONG_CONTEXT_INPUT_MULTIPLIER = Decimal("2")
LONG_CONTEXT_OUTPUT_MULTIPLIER = Decimal("1.5")


@dataclass(frozen=True, slots=True)
class ModelPrice:
    model: str
    input_per_million: Decimal
    output_per_million: Decimal
    cached_input_per_million: Decimal | None = None
    source: str = "OpenAI API Pricing"


OPENAI_PRICES: dict[str, ModelPrice] = {
    # Standard token rates, USD per 1M tokens. Verified against
    # https://developers.openai.com/api/docs/pricing (2026-08-14).
    "gpt-5.6-sol": ModelPrice("gpt-5.6-sol", Decimal("5.00"), Decimal("30.00"), Decimal("0.50")),
    "gpt-5.6-terra": ModelPrice("gpt-5.6-terra", Decimal("2.00"), Decimal("12.00"), Decimal("0.20")),
    "gpt-5.6-luna": ModelPrice("gpt-5.6-luna", Decimal("0.20"), Decimal("1.20"), Decimal("0.02")),
    "gpt-5.5": ModelPrice("gpt-5.5", Decimal("5.00"), Decimal("30.00"), Decimal("0.50")),
    "gpt-5.5-pro": ModelPrice("gpt-5.5-pro", Decimal("30.00"), Decimal("180.00")),
    "gpt-5.4": ModelPrice("gpt-5.4", Decimal("2.50"), Decimal("15.00"), Decimal("0.25")),
    "gpt-5.4-mini": ModelPrice("gpt-5.4-mini", Decimal("0.75"), Decimal("4.50"), Decimal("0.075")),
    "gpt-5.4-nano": ModelPrice("gpt-5.4-nano", Decimal("0.20"), Decimal("1.25"), Decimal("0.02")),
    "gpt-5.4-pro": ModelPrice("gpt-5.4-pro", Decimal("30.00"), Decimal("180.00")),
    "gpt-5.2": ModelPrice("gpt-5.2", Decimal("1.75"), Decimal("14.00"), Decimal("0.175")),
    "gpt-5.2-pro": ModelPrice("gpt-5.2-pro", Decimal("21.00"), Decimal("168.00")),
    "gpt-5.1": ModelPrice("gpt-5.1", Decimal("1.25"), Decimal("10.00"), Decimal("0.125")),
    "gpt-5": ModelPrice("gpt-5", Decimal("1.25"), Decimal("10.00"), Decimal("0.125")),
    "gpt-5-mini": ModelPrice("gpt-5-mini", Decimal("0.25"), Decimal("2.00"), Decimal("0.025")),
    "gpt-5-nano": ModelPrice("gpt-5-nano", Decimal("0.05"), Decimal("0.40"), Decimal("0.005")),
    "gpt-5-pro": ModelPrice("gpt-5-pro", Decimal("15.00"), Decimal("120.00")),
    "gpt-5.3-codex": ModelPrice("gpt-5.3-codex", Decimal("1.75"), Decimal("14.00"), Decimal("0.175")),
    "chat-latest": ModelPrice("chat-latest", Decimal("5.00"), Decimal("30.00"), Decimal("0.50")),
    "gpt-5-search-api": ModelPrice("gpt-5-search-api", Decimal("1.25"), Decimal("10.00"), Decimal("0.125")),
    "gpt-4.1": ModelPrice("gpt-4.1", Decimal("2.00"), Decimal("8.00"), Decimal("0.50")),
    "gpt-4.1-mini": ModelPrice("gpt-4.1-mini", Decimal("0.40"), Decimal("1.60"), Decimal("0.10")),
    "gpt-4.1-nano": ModelPrice("gpt-4.1-nano", Decimal("0.10"), Decimal("0.40"), Decimal("0.025")),
    "gpt-4o": ModelPrice("gpt-4o", Decimal("2.50"), Decimal("10.00"), Decimal("1.25")),
    "gpt-4o-2024-05-13": ModelPrice("gpt-4o-2024-05-13", Decimal("5.00"), Decimal("15.00")),
    "gpt-4o-mini": ModelPrice("gpt-4o-mini", Decimal("0.15"), Decimal("0.60"), Decimal("0.075")),
    "o1": ModelPrice("o1", Decimal("15.00"), Decimal("60.00"), Decimal("7.50")),
    "o1-pro": ModelPrice("o1-pro", Decimal("150.00"), Decimal("600.00")),
    "o3-pro": ModelPrice("o3-pro", Decimal("20.00"), Decimal("80.00")),
    "o3": ModelPrice("o3", Decimal("2.00"), Decimal("8.00"), Decimal("0.50")),
    "o4-mini": ModelPrice("o4-mini", Decimal("1.10"), Decimal("4.40"), Decimal("0.275")),
    "o3-mini": ModelPrice("o3-mini", Decimal("1.10"), Decimal("4.40"), Decimal("0.55")),
    "gpt-4-turbo-2024-04-09": ModelPrice("gpt-4-turbo-2024-04-09", Decimal("10.00"), Decimal("30.00")),
    "gpt-4-0613": ModelPrice("gpt-4-0613", Decimal("30.00"), Decimal("60.00")),
    "gpt-3.5-turbo": ModelPrice("gpt-3.5-turbo", Decimal("0.50"), Decimal("1.50")),
    "gpt-3.5-turbo-0125": ModelPrice("gpt-3.5-turbo-0125", Decimal("0.50"), Decimal("1.50")),
    "gpt-3.5-turbo-1106": ModelPrice("gpt-3.5-turbo-1106", Decimal("1.00"), Decimal("2.00")),
    "gpt-3.5-turbo-instruct": ModelPrice("gpt-3.5-turbo-instruct", Decimal("1.50"), Decimal("2.00")),
    "davinci-002": ModelPrice("davinci-002", Decimal("2.00"), Decimal("2.00")),
    "babbage-002": ModelPrice("babbage-002", Decimal("0.40"), Decimal("0.40")),
    # CLIProxyAPI exposes one input/output stream for image generation. Current
    # records represent text prompt input and generated image output, so combine
    # the official text-input rates with the official image-output rate.
    "gpt-image-2": ModelPrice(
        "gpt-image-2",
        Decimal("5.00"),
        Decimal("30.00"),
        Decimal("1.25"),
        source="OpenAI API Pricing · text input / image output",
    ),
    "text-embedding-3-small": ModelPrice("text-embedding-3-small", Decimal("0.02"), Decimal("0")),
    "text-embedding-3-large": ModelPrice("text-embedding-3-large", Decimal("0.13"), Decimal("0")),
    "text-embedding-ada-002": ModelPrice("text-embedding-ada-002", Decimal("0.10"), Decimal("0")),
}


# Moonshot AI (Kimi) standard token rates, USD per 1M tokens, from the
# international open platform pricing page. Adjustable at runtime through the
# admin price-override feature below.
KIMI_PRICES: dict[str, ModelPrice] = {
    "kimi-k2": ModelPrice(
        "kimi-k2", Decimal("0.60"), Decimal("2.50"), Decimal("0.15"),
        source="Moonshot AI 开放平台",
    ),
    "kimi-k2-0711-preview": ModelPrice(
        "kimi-k2-0711-preview", Decimal("0.60"), Decimal("2.50"), Decimal("0.15"),
        source="Moonshot AI 开放平台",
    ),
    "kimi-k2-0905-preview": ModelPrice(
        "kimi-k2-0905-preview", Decimal("0.60"), Decimal("2.50"), Decimal("0.15"),
        source="Moonshot AI 开放平台",
    ),
    "kimi-k2-turbo-preview": ModelPrice(
        "kimi-k2-turbo-preview", Decimal("1.15"), Decimal("8.00"), Decimal("0.15"),
        source="Moonshot AI 开放平台",
    ),
    "kimi-k2-thinking": ModelPrice(
        "kimi-k2-thinking", Decimal("0.60"), Decimal("2.50"), Decimal("0.15"),
        source="Moonshot AI 开放平台",
    ),
    "kimi-k2-thinking-turbo": ModelPrice(
        "kimi-k2-thinking-turbo", Decimal("1.15"), Decimal("8.00"), Decimal("0.15"),
        source="Moonshot AI 开放平台",
    ),
}


# Administrator-managed overrides, persisted in SQLite and mirrored here so the
# pure pricing helpers stay synchronous and cheap to call in hot paths.
_OVERRIDE_LOCK = threading.Lock()
_PRICE_OVERRIDES: dict[str, ModelPrice] = {}


def _normalize_model_name(model: str) -> str:
    return model.strip().lower()


def set_price_override(price: ModelPrice) -> None:
    with _OVERRIDE_LOCK:
        _PRICE_OVERRIDES[_normalize_model_name(price.model)] = price


def remove_price_override(model: str) -> bool:
    with _OVERRIDE_LOCK:
        return _PRICE_OVERRIDES.pop(_normalize_model_name(model), None) is not None


def sync_price_overrides(prices: Iterable[ModelPrice]) -> None:
    with _OVERRIDE_LOCK:
        _PRICE_OVERRIDES.clear()
        for price in prices:
            _PRICE_OVERRIDES[_normalize_model_name(price.model)] = price


def overridden_model_names() -> set[str]:
    with _OVERRIDE_LOCK:
        return set(_PRICE_OVERRIDES)


def price_table() -> dict[str, ModelPrice]:
    """Built-in prices with administrator overrides applied on top."""
    with _OVERRIDE_LOCK:
        return {**OPENAI_PRICES, **KIMI_PRICES, **_PRICE_OVERRIDES}


def _candidate_model_names(model: str) -> list[str]:
    lowered = model.strip().lower()
    candidates = [lowered]
    if "/" in lowered:
        candidates.append(lowered.rsplit("/", 1)[-1])
    if ":" in lowered:
        candidates.append(lowered.split(":", 1)[0])
    return list(dict.fromkeys(candidates))


def get_model_price(model: str | None) -> ModelPrice | None:
    if not model:
        return None

    table = price_table()
    for candidate in _candidate_model_names(model):
        if candidate in table:
            return table[candidate]

    for candidate in _candidate_model_names(model):
        for model_name in sorted(table, key=len, reverse=True):
            if candidate.startswith(f"{model_name}-") or candidate.startswith(f"{model_name}:"):
                return table[model_name]
    return None


def estimate_cost_usd(
    model: str | None,
    input_tokens: int,
    output_tokens: int,
    cached_input_tokens: int = 0,
    *,
    occurred_at: datetime | None = None,
    long_context_input_tokens: int | None = None,
    long_context_cached_input_tokens: int | None = None,
    long_context_output_tokens: int | None = None,
) -> Decimal | None:
    input_cost, output_cost = estimate_cost_components_usd(
        model,
        input_tokens,
        output_tokens,
        cached_input_tokens,
        occurred_at=occurred_at,
        long_context_input_tokens=long_context_input_tokens,
        long_context_cached_input_tokens=long_context_cached_input_tokens,
        long_context_output_tokens=long_context_output_tokens,
    )
    if input_cost is None or output_cost is None:
        return None
    return (input_cost + output_cost).quantize(
        Decimal("0.000001"), rounding=ROUND_HALF_UP
    )


def is_long_context_request(input_tokens: int, occurred_at: datetime | None) -> bool:
    if int(input_tokens or 0) <= LONG_CONTEXT_INPUT_THRESHOLD:
        return False
    if occurred_at is None:
        return True
    effective_at = LONG_CONTEXT_EFFECTIVE_AT
    candidate = occurred_at
    if candidate.tzinfo is None:
        candidate = candidate.replace(tzinfo=timezone.utc)
    else:
        candidate = candidate.astimezone(timezone.utc)
    return candidate >= effective_at


def estimate_cost_components_usd(
    model: str | None,
    input_tokens: int,
    output_tokens: int,
    cached_input_tokens: int = 0,
    *,
    occurred_at: datetime | None = None,
    long_context_input_tokens: int | None = None,
    long_context_cached_input_tokens: int | None = None,
    long_context_output_tokens: int | None = None,
) -> tuple[Decimal | None, Decimal | None]:
    price = get_model_price(model)
    if price is None:
        return None, None
    cached_tokens = min(max(int(cached_input_tokens), 0), max(int(input_tokens), 0))
    uncached_tokens = max(int(input_tokens) - cached_tokens, 0)
    cached_rate = price.cached_input_per_million or price.input_per_million
    base_input_cost = (
        Decimal(uncached_tokens) * price.input_per_million
        + Decimal(cached_tokens) * cached_rate
    ) / MICRO
    base_output_cost = Decimal(max(int(output_tokens), 0)) * price.output_per_million / MICRO

    if long_context_input_tokens is None:
        long_request = occurred_at is not None and is_long_context_request(
            input_tokens, occurred_at
        )
        long_input = max(int(input_tokens), 0) if long_request else 0
        long_cached = cached_tokens if long_request else 0
        long_output = max(int(output_tokens), 0) if long_request else 0
    else:
        long_input = min(max(int(long_context_input_tokens), 0), max(int(input_tokens), 0))
        long_cached = min(
            max(int(long_context_cached_input_tokens or 0), 0),
            long_input,
            cached_tokens,
        )
        long_output = min(
            max(int(long_context_output_tokens or 0), 0), max(int(output_tokens), 0)
        )
    long_uncached = max(long_input - long_cached, 0)
    input_surcharge = (
        Decimal(long_uncached) * price.input_per_million
        + Decimal(long_cached) * cached_rate
    ) * (LONG_CONTEXT_INPUT_MULTIPLIER - Decimal("1")) / MICRO
    output_surcharge = (
        Decimal(long_output)
        * price.output_per_million
        * (LONG_CONTEXT_OUTPUT_MULTIPLIER - Decimal("1"))
        / MICRO
    )
    return (
        (base_input_cost + input_surcharge).quantize(
            Decimal("0.000001"), rounding=ROUND_HALF_UP
        ),
        (base_output_cost + output_surcharge).quantize(
            Decimal("0.000001"), rounding=ROUND_HALF_UP
        ),
    )


def estimate_input_cost_usd(
    model: str | None,
    input_tokens: int,
    cached_input_tokens: int = 0,
    *,
    occurred_at: datetime | None = None,
    long_context_input_tokens: int | None = None,
    long_context_cached_input_tokens: int | None = None,
) -> Decimal | None:
    input_cost, _ = estimate_cost_components_usd(
        model,
        input_tokens,
        0,
        cached_input_tokens,
        occurred_at=occurred_at,
        long_context_input_tokens=long_context_input_tokens,
        long_context_cached_input_tokens=long_context_cached_input_tokens,
        long_context_output_tokens=0,
    )
    return input_cost


def estimate_output_cost_usd(
    model: str | None,
    output_tokens: int,
    *,
    long_context_output_tokens: int = 0,
) -> Decimal | None:
    _, output_cost = estimate_cost_components_usd(
        model,
        0,
        output_tokens,
        0,
        long_context_input_tokens=0,
        long_context_cached_input_tokens=0,
        long_context_output_tokens=long_context_output_tokens,
    )
    return output_cost
