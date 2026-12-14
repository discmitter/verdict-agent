"""Token prices (USD per million tokens) and cost calculation. Longest matching model-name prefix wins."""

from __future__ import annotations

# (input, output) USD per million tokens.
PRICES_PER_MTOK: dict[str, tuple[float, float]] = {
    "claude-sonnet": (3.0, 15.0),
    "claude-haiku": (1.0, 5.0),
    "claude-opus": (5.0, 25.0),
    "gemini-2.5-flash": (0.30, 2.50),
    "gemini-2.5-pro": (1.25, 10.0),
    "gemini": (0.30, 2.50),
    "heuristic": (0.0, 0.0),
}

_DEFAULT_PRICE = (3.0, 15.0)  # unknown model: assume a mid-tier price so the budget guard stays conservative


def price_for(model: str) -> tuple[float, float]:
    name = model.lower()
    matches = [p for p in PRICES_PER_MTOK if name.startswith(p)]
    return PRICES_PER_MTOK[max(matches, key=len)] if matches else _DEFAULT_PRICE


def cost_usd(model: str, input_tokens: int, output_tokens: int) -> float:
    price_in, price_out = price_for(model)
    return round((input_tokens * price_in + output_tokens * price_out) / 1_000_000, 6)
