"""Cost of one model call in USD.

Prices come from `genai-prices` (pydantic/genai-prices), a maintained price database with a calculator that
knows each model's tiers, so this repo keeps no price table of its own: a price change arrives as a package
update through Dependabot and passes CI like any other dependency. The data ships inside the package; nothing
is fetched at run time.

A model the database does not know yet is billed at a conservative default price and the cost is marked as an
estimate (`Usage.cost_estimated`), so the daily budget guard still counts it.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import cache

from genai_prices import Usage as TokenUsage
from genai_prices import calc_price

from app.core.logging import get_logger

log = get_logger(__name__)

# (input, output) USD per million tokens for a model the database does not know: a mid-tier price, so a new
# model is more likely overcounted than undercounted by the budget guard.
DEFAULT_PRICE_PER_MTOK = (3.0, 15.0)


@dataclass(frozen=True)
class CallCost:
    usd: float
    estimated: bool  # True: the model is not in the price database and DEFAULT_PRICE_PER_MTOK was used


def call_cost(provider: str, model: str, input_tokens: int, output_tokens: int) -> CallCost:
    """The cost of one request (one model call): a long-prompt tier depends on that call's input."""
    if input_tokens <= 0 and output_tokens <= 0:
        return CallCost(0.0, estimated=False)
    try:
        price = calc_price(
            TokenUsage(input_tokens=input_tokens, output_tokens=output_tokens),
            model_ref=model,
            provider_id=provider,
        )
    except LookupError:
        _warn_unpriced(provider, model)
        price_in, price_out = DEFAULT_PRICE_PER_MTOK
        return CallCost(round((input_tokens * price_in + output_tokens * price_out) / 1_000_000, 6), True)
    return CallCost(round(float(price.total_price), 6), estimated=False)


@cache
def _warn_unpriced(provider: str, model: str) -> None:
    """Once per model: the cost is a default-price estimate until genai-prices knows the model."""
    log.warning("model_price_unknown", provider=provider, model=model, price_per_mtok=DEFAULT_PRICE_PER_MTOK)
