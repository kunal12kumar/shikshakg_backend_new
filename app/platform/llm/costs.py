"""Estimated Bedrock cost per call (plan §12.2, "token/latency accounting").

Prices are USD per 1M tokens and are ESTIMATES copied from public on-demand list prices; they
are not read from AWS. Verify against the AWS Bedrock pricing page for ap-south-1 before using
them for billing decisions, and override via `PRICE_OVERRIDES` if they differ. A model with no
entry yields `None`, never a silent zero, so unpriced usage shows up as "unknown" in reports.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

_MILLION = Decimal(1_000_000)


@dataclass(frozen=True, slots=True)
class ModelPrice:
    input_per_million: Decimal
    output_per_million: Decimal
    # Converse cache reads bill at a fraction of the input price; writes at the input price.
    cache_read_per_million: Decimal | None = None


PRICE_OVERRIDES: dict[str, ModelPrice] = {}

_PRICES: dict[str, ModelPrice] = {
    "amazon.nova-pro-v1:0": ModelPrice(Decimal("0.80"), Decimal("3.20"), Decimal("0.20")),
    "amazon.nova-lite-v1:0": ModelPrice(Decimal("0.06"), Decimal("0.24"), Decimal("0.015")),
    "amazon.titan-embed-text-v2:0": ModelPrice(Decimal("0.02"), Decimal("0")),
}


def _base_model_id(model_id: str) -> str:
    """`apac.amazon.nova-pro-v1:0` and `amazon.nova-pro-v1:0` are the same model."""
    head, _, rest = model_id.partition(".")
    return rest if head in {"apac", "us", "eu", "global"} else model_id


def price_for(model_id: str) -> ModelPrice | None:
    base = _base_model_id(model_id)
    return PRICE_OVERRIDES.get(base) or _PRICES.get(base)


def estimate_cost_usd(
    model_id: str,
    *,
    input_tokens: int,
    output_tokens: int,
    cache_read_tokens: int = 0,
    cache_write_tokens: int = 0,
) -> Decimal | None:
    """`input_tokens` is the uncached input as reported by Bedrock (cache reads are separate)."""
    price = price_for(model_id)
    if price is None:
        return None
    cache_read_rate = price.cache_read_per_million or price.input_per_million
    total = (
        Decimal(input_tokens + cache_write_tokens) * price.input_per_million
        + Decimal(output_tokens) * price.output_per_million
        + Decimal(cache_read_tokens) * cache_read_rate
    ) / _MILLION
    return total.quantize(Decimal("0.000001"))
