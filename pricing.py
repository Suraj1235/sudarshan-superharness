#!/usr/bin/env python3
"""Cache-aware model pricing for Sudarshan budgets.

Prices are USD per one million tokens and are held as ``Decimal`` so budget
arithmetic never drifts. ``cost_usd`` charges each token class at its own
price; ``worst_case_usd`` is the reservation bound the engine uses before a
provider call, when the cache split is not yet known.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Dict, Optional, Tuple


_MILLION = Decimal(1_000_000)


def _to_decimal(value: object, name: str) -> Decimal:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a number")
    try:
        result = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        raise ValueError(f"{name} must be a number") from None
    if not result.is_finite() or result < 0:
        raise ValueError(f"{name} must be finite and non-negative")
    return result


def _tokens(value: object) -> int:
    if isinstance(value, bool):
        return 0
    try:
        number = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return 0
    return max(0, number)


@dataclass(frozen=True)
class Pricing:
    """Per-million-token prices for one model and service tier.

    ``cache_read_per_million`` and ``cache_write_per_million`` default to the
    input price when they are not given.
    """

    input_per_million: Decimal
    output_per_million: Decimal
    cache_read_per_million: Optional[Decimal] = None
    cache_write_per_million: Optional[Decimal] = None

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "input_per_million", _to_decimal(self.input_per_million, "input_per_million")
        )
        object.__setattr__(
            self, "output_per_million", _to_decimal(self.output_per_million, "output_per_million")
        )
        for name in ("cache_read_per_million", "cache_write_per_million"):
            value = getattr(self, name)
            if value is not None:
                object.__setattr__(self, name, _to_decimal(value, name))

    @property
    def effective_cache_read_per_million(self) -> Decimal:
        if self.cache_read_per_million is None:
            return self.input_per_million
        return self.cache_read_per_million

    @property
    def effective_cache_write_per_million(self) -> Decimal:
        if self.cache_write_per_million is None:
            return self.input_per_million
        return self.cache_write_per_million

    def cost_usd(
        self,
        *,
        input_tokens: int,
        output_tokens: int,
        cached_input_tokens: int = 0,
        cache_write_input_tokens: int = 0,
    ) -> Decimal:
        """Return the cost of one call.

        ``input_tokens`` counts every prompt token, including the cached and
        cache-write subsets. Uncached input is ``input - cached - cache_write``
        and is never negative.
        """
        total_input = _tokens(input_tokens)
        cached = _tokens(cached_input_tokens)
        cache_write = _tokens(cache_write_input_tokens)
        output = _tokens(output_tokens)
        uncached = max(0, total_input - cached - cache_write)
        cost = (
            Decimal(uncached) * self.input_per_million
            + Decimal(cached) * self.effective_cache_read_per_million
            + Decimal(cache_write) * self.effective_cache_write_per_million
            + Decimal(output) * self.output_per_million
        )
        return cost / _MILLION

    def worst_case_usd(self, *, input_tokens: int, output_tokens: int) -> Decimal:
        """Upper bound for a call before its cache split is known.

        Every input token is priced at the highest input-side price (input,
        cache write, or cache read) and every output token at the output price.
        For every real price table the highest input-side price is
        ``max(input, cache_write)``.
        """
        input_price = max(
            self.input_per_million,
            self.effective_cache_write_per_million,
            self.effective_cache_read_per_million,
        )
        cost = (
            Decimal(_tokens(input_tokens)) * input_price
            + Decimal(_tokens(output_tokens)) * self.output_per_million
        )
        return cost / _MILLION

    def scaled(self, factor: object) -> "Pricing":
        """Return a copy with every price multiplied by ``factor``."""
        multiplier = _to_decimal(factor, "factor")
        return Pricing(
            input_per_million=self.input_per_million * multiplier,
            output_per_million=self.output_per_million * multiplier,
            cache_read_per_million=(
                None
                if self.cache_read_per_million is None
                else self.cache_read_per_million * multiplier
            ),
            cache_write_per_million=(
                None
                if self.cache_write_per_million is None
                else self.cache_write_per_million * multiplier
            ),
        )

    def to_dict(self) -> Dict[str, Optional[str]]:
        """JSON-friendly representation (prices as decimal strings)."""
        return {
            "input_per_million": str(self.input_per_million),
            "output_per_million": str(self.output_per_million),
            "cache_read_per_million": (
                None if self.cache_read_per_million is None else str(self.cache_read_per_million)
            ),
            "cache_write_per_million": (
                None if self.cache_write_per_million is None else str(self.cache_write_per_million)
            ),
        }

    @classmethod
    def from_dict(cls, data: Dict[str, object]) -> "Pricing":
        if not isinstance(data, dict):
            raise ValueError("pricing must be an object")
        return cls(
            input_per_million=data.get("input_per_million", 0),  # type: ignore[arg-type]
            output_per_million=data.get("output_per_million", 0),  # type: ignore[arg-type]
            cache_read_per_million=data.get("cache_read_per_million"),  # type: ignore[arg-type]
            cache_write_per_million=data.get("cache_write_per_million"),  # type: ignore[arg-type]
        )


SERVICE_TIER_MULTIPLIERS: Dict[str, Decimal] = {
    "default": Decimal("1"),
    "flex": Decimal("0.5"),
    "priority": Decimal("1.75"),
}

_TIER_ALIASES = {
    "": "default",
    "auto": "default",
    "default": "default",
    "standard": "default",
    "flex": "flex",
    "priority": "priority",
}

_PROVIDER_ALIASES = {
    "amazon-bedrock": "bedrock",
    "aws-bedrock": "bedrock",
    "bedrock": "bedrock",
    "bedrock-chat": "bedrock",
    "bedrock-converse": "bedrock",
}

# Standard-tier Bedrock prices (USD per 1M tokens): input, output, cache read,
# cache write. Source: AWS model cards, 2026-12-24.
_BEDROCK_STANDARD: Dict[str, Tuple[str, str, str, str]] = {
    "global.moonshotai.kimi-k3.1": ("4.00", "20.00", "0.20", "5.00"),
    "us.moonshotai.kimi-k3.1": ("4.40", "22.00", "0.22", "5.50"),
    "global.moonshotai.kimi-k3": ("3.00", "15.00", "0.30", "3.75"),
    "us.moonshotai.kimi-k3": ("3.30", "16.50", "0.33", "4.125"),
}


def _build_price_table() -> Dict[str, Pricing]:
    table: Dict[str, Pricing] = {}
    for model, (inp, out, read, write) in _BEDROCK_STANDARD.items():
        standard = Pricing(
            input_per_million=Decimal(inp),
            output_per_million=Decimal(out),
            cache_read_per_million=Decimal(read),
            cache_write_per_million=Decimal(write),
        )
        for tier, multiplier in SERVICE_TIER_MULTIPLIERS.items():
            table[f"bedrock:{model}:{tier}"] = standard.scaled(multiplier)
    return table


PRICE_TABLE: Dict[str, Pricing] = _build_price_table()


def _split_key(key: str) -> Tuple[str, str, str]:
    provider, rest = key.split(":", 1)
    model, tier = rest.rsplit(":", 1)
    return provider, model, tier


_INDEX: Dict[Tuple[str, str, str], Pricing] = {
    _split_key(key): value for key, value in PRICE_TABLE.items()
}


def normalize_service_tier(service_tier: Optional[str]) -> Optional[str]:
    """Map a service tier to ``default``, ``flex`` or ``priority``; ``None`` if unknown."""
    if service_tier is None:
        return "default"
    return _TIER_ALIASES.get(str(service_tier).strip().lower())


def lookup_pricing(
    provider: str,
    model: str,
    service_tier: Optional[str] = None,
) -> Optional[Pricing]:
    """Return known pricing for ``provider``/``model``/``service_tier``.

    ``provider`` may be a preset name (``bedrock``, ``bedrock-converse``) or
    empty, in which case the bare model id is matched against every provider
    and must be unambiguous.
    ``model`` may also be a full ``PRICE_TABLE`` key. Unknown models and
    unknown service tiers return ``None`` so callers never guess a price.
    """
    model_text = str(model or "").strip()
    if model_text in PRICE_TABLE and service_tier is None:
        return PRICE_TABLE[model_text]
    tier = normalize_service_tier(service_tier)
    if tier is None or not model_text:
        return None
    model_key = model_text.lower()
    provider_key = str(provider or "").strip().lower()
    provider_key = _PROVIDER_ALIASES.get(provider_key, provider_key)
    if provider_key:
        return _INDEX.get((provider_key, model_key, tier))
    matches = [
        value
        for (entry_provider, entry_model, entry_tier), value in _INDEX.items()
        if entry_model == model_key and entry_tier == tier
    ]
    if len(matches) == 1:
        return matches[0]
    return None


__all__ = [
    "PRICE_TABLE",
    "SERVICE_TIER_MULTIPLIERS",
    "Pricing",
    "lookup_pricing",
    "normalize_service_tier",
]
