from decimal import Decimal
from datetime import datetime, timezone

from app.pricing import (
    ModelPrice,
    estimate_cost_usd,
    get_model_price,
    price_table,
    remove_price_override,
    set_price_override,
)


def test_long_context_pricing_is_strictly_request_level_from_august_2026():
    effective = datetime(2026, 8, 1, tzinfo=timezone.utc)

    assert estimate_cost_usd(
        "gpt-5.6-sol", 272_000, 1_000, occurred_at=effective
    ) == Decimal("1.390000")
    assert estimate_cost_usd(
        "gpt-5.6-sol", 272_001, 1_000, occurred_at=effective
    ) == Decimal("2.765010")
    assert estimate_cost_usd(
        "gpt-5.6-sol",
        272_001,
        1_000,
        occurred_at=datetime(2026, 7, 31, 23, 59, tzinfo=timezone.utc),
    ) == Decimal("1.390005")


def test_aggregate_cost_only_surcharges_tokens_from_qualifying_requests():
    assert estimate_cost_usd(
        "gpt-5.6-sol",
        400_000,
        2_000,
        long_context_input_tokens=0,
        long_context_cached_input_tokens=0,
        long_context_output_tokens=0,
    ) == Decimal("2.060000")
    assert estimate_cost_usd(
        "gpt-5.6-sol",
        400_000,
        2_000,
        long_context_input_tokens=300_000,
        long_context_cached_input_tokens=0,
        long_context_output_tokens=1_000,
    ) == Decimal("3.575000")


def test_cached_input_tokens_use_discounted_rate():
    assert estimate_cost_usd("gpt-5", 1_000_000, 0, 900_000) == Decimal(
        "0.237500"
    )


def test_gpt_image_2_uses_official_text_input_and_image_output_rates():
    price = get_model_price("gpt-image-2")

    assert price is not None
    assert price.input_per_million == Decimal("5.00")
    assert price.cached_input_per_million == Decimal("1.25")
    assert price.output_per_million == Decimal("30.00")


def test_kimi_models_have_builtin_prices():
    price = get_model_price("kimi-k2-0905-preview")

    assert price is not None
    assert price.input_per_million == Decimal("0.60")
    assert price.cached_input_per_million == Decimal("0.15")
    assert price.output_per_million == Decimal("2.50")
    assert price.source == "Moonshot AI 开放平台"


def test_kimi_variant_falls_back_to_family_price():
    price = get_model_price("kimi-k2-thinking-2027-01-01")

    assert price is not None
    assert price.model == "kimi-k2-thinking"


def test_price_override_takes_precedence_over_builtin():
    set_price_override(
        ModelPrice(
            "gpt-5",
            Decimal("9.99"),
            Decimal("19.99"),
            Decimal("0.99"),
            source="自定义",
        )
    )
    try:
        price = get_model_price("gpt-5")
        assert price is not None
        assert price.input_per_million == Decimal("9.99")
        assert price.output_per_million == Decimal("19.99")
        assert price.source == "自定义"
        assert "gpt-5" in price_table()
    finally:
        assert remove_price_override("gpt-5")

    restored = get_model_price("gpt-5")
    assert restored is not None
    assert restored.input_per_million == Decimal("1.25")


def test_price_override_supports_brand_new_model():
    set_price_override(
        ModelPrice("my-custom-model", Decimal("1.00"), Decimal("2.00"))
    )
    try:
        assert estimate_cost_usd("my-custom-model", 1_000_000, 1_000_000) == Decimal(
            "3.000000"
        )
    finally:
        assert remove_price_override("my-custom-model")

    assert get_model_price("my-custom-model") is None
