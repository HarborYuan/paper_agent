"""
List prices and model catalogs for the chat providers (Anthropic / OpenRouter, OpenAI, Gemini).

Prices are USD per 1M tokens: (input, output, cache read). Cache writes only exist on the Claude API
(5-minute TTL, 1.25x input); OpenAI and Gemini cache implicitly and bill cache hits at the cache-read
price. Batch requests cost half on every provider.

Sources (checked 2026-12-23): Claude API price list; developers.openai.com/api/docs/pricing
(Standard tier, short context); ai.google.dev/gemini-api/docs/pricing (paid tier, Standard).
Models marked "legacy" are no longer on the provider's price page; their last published prices are kept
so that old llmusage rows and pinned settings still get a cost.
"""
import re
from datetime import date
from typing import Dict, List, Optional, Tuple

Price = Tuple[float, float, float]

CLAUDE_PRICES: Dict[str, Price] = {
    "claude-haiku-5-5": (0.10, 0.50, 0.01),
    "claude-sonnet-5-6": (2.00, 10.00, 0.10),
    "claude-sonnet-5-5": (2.00, 10.00, 0.10),
    "claude-sonnet-5": (2.00, 10.00, 0.20),
    "claude-opus-5-5": (4.00, 20.00, 0.20),
    "claude-opus-5": (5.00, 25.00, 0.50),
    "claude-fable-5-2": (8.00, 40.00, 0.20),
    "claude-haiku-4-5": (1.00, 5.00, 0.10),
}

OPENAI_PRICES: Dict[str, Price] = {
    "gpt-6.3-astra": (8.00, 40.00, 0.40),
    "gpt-6.2-astra": (8.00, 40.00, 0.40),
    "gpt-6.2-sol": (2.00, 10.00, 0.10),
    "gpt-6.1-sol": (2.00, 10.00, 0.10),
    "gpt-6.1-terra": (1.00, 5.00, 0.05),
    "gpt-6-astra": (10.00, 50.00, 1.00),
    "gpt-6-sol": (2.00, 10.00, 0.20),
    "gpt-6-luna": (0.10, 0.50, 0.01),
    "gpt-5.6-sol": (5.00, 30.00, 0.50),
    "gpt-5.6-terra": (2.00, 12.00, 0.20),
    "gpt-5.6-luna": (0.20, 1.20, 0.02),
    "gpt-5.5": (5.00, 30.00, 0.50),
    "gpt-5.4": (2.50, 15.00, 0.25),
    "gpt-5.4-mini": (0.75, 4.50, 0.075),
    "gpt-5.4-nano": (0.20, 1.25, 0.02),
    "gpt-5.2": (1.75, 14.00, 0.175),
    "gpt-5.1": (1.25, 10.00, 0.125),
    "gpt-5": (1.25, 10.00, 0.125),          # legacy
    "gpt-5-mini": (0.25, 2.00, 0.025),      # legacy
    "gpt-5-nano": (0.05, 0.40, 0.005),      # legacy
    "gpt-4.1": (2.00, 8.00, 0.50),
    "gpt-4.1-mini": (0.40, 1.60, 0.10),
    "gpt-4.1-nano": (0.10, 0.40, 0.025),    # legacy
    "gpt-4o": (2.50, 10.00, 1.25),
    "gpt-4o-mini": (0.15, 0.60, 0.075),
    "o3": (2.00, 8.00, 0.50),               # legacy
    "o4-mini": (1.10, 4.40, 0.275),         # legacy
}

GEMINI_PRICES: Dict[str, Price] = {
    "gemini-4-carbon": (4.00, 20.00, 0.20),
    "gemini-4-neon": (3.00, 15.00, 0.15),
    "gemini-4-hydrogen": (1.50, 7.50, 0.075),
    "gemini-helium": (1.50, 7.50, 0.075),
    "gemini-3.1-pro-preview": (2.00, 12.00, 0.20),
    "gemini-3.8-flash": (0.75, 3.75, 0.075),
    "gemini-3.6-flash": (0.75, 3.75, 0.075),
    "gemini-3.5-flash-lite": (0.30, 2.50, 0.03),
    "gemini-3.1-flash-lite": (0.25, 1.50, 0.025),
    "gemini-3-flash-preview": (0.50, 3.00, 0.05),
    "gemini-2.5-pro": (1.25, 10.00, 0.125),          # legacy
    "gemini-2.5-flash": (0.30, 2.50, 0.03),          # legacy
    "gemini-2.5-flash-lite": (0.10, 0.40, 0.01),     # legacy
}

# Long-prompt tiers: (prompt tokens above which the whole request is billed at the long price, price).
LONG_CONTEXT: Dict[str, Tuple[int, Price]] = {
    "claude-haiku-5-5": (100_000, (0.50, 2.50, 0.05)),
    "gpt-5.6-sol": (272_000, (10.00, 45.00, 1.00)),
    "gpt-5.6-terra": (272_000, (4.00, 18.00, 0.40)),
    "gpt-5.6-luna": (272_000, (0.40, 1.80, 0.04)),
    "gpt-5.5": (272_000, (10.00, 45.00, 1.00)),
    "gpt-5.4": (272_000, (5.00, 22.50, 0.50)),
    "gemini-3.1-pro-preview": (200_000, (4.00, 18.00, 0.40)),
    "gemini-2.5-pro": (200_000, (2.50, 15.00, 0.25)),
}

# Announced price changes: model -> [(effective date, new price)], applied from that day on.
PRICE_CHANGES: Dict[str, List[Tuple[date, Price]]] = {
    "gemini-3.8-flash": [(date(2027, 1, 1), (1.50, 7.50, 0.15))],
    "gemini-3.6-flash": [(date(2027, 1, 1), (1.50, 7.50, 0.15))],
}

MODEL_NAMES: Dict[str, str] = {
    "claude-haiku-5-5": "Claude Haiku 5.5", "claude-sonnet-5-6": "Claude Sonnet 5.6",
    "claude-sonnet-5-5": "Claude Sonnet 5.5", "claude-sonnet-5": "Claude Sonnet 5",
    "claude-opus-5-5": "Claude Opus 5.5", "claude-opus-5": "Claude Opus 5", "claude-fable-5-2": "Claude Fable 5.2",
    "claude-haiku-4-5": "Claude Haiku 4.5",
}

PROVIDERS = ["anthropic", "openrouter", "openai", "gemini"]
BATCH_PROVIDERS = ("anthropic", "openai", "gemini")   # OpenRouter has no batch API

# Stage defaults per provider (settings key -> model id). Anthropic / OpenRouter use the code defaults.
PROVIDER_DEFAULTS: Dict[str, Dict[str, str]] = {
    "openai": {"LLM_MODEL_STAGE1": "gpt-6-luna", "LLM_MODEL_STAGE2": "gpt-6-luna",
               "LLM_MODEL_SUMMARY": "gpt-6.1-terra", "LLM_MODEL_TRANSLATE": "gpt-6-luna"},
    "gemini": {"LLM_MODEL_STAGE1": "gemini-3.1-flash-lite", "LLM_MODEL_STAGE2": "gemini-3.5-flash-lite",
               "LLM_MODEL_SUMMARY": "gemini-4-hydrogen", "LLM_MODEL_TRANSLATE": "gemini-3.1-flash-lite"},
}

_DATE_SUFFIX = re.compile(r"-(\d{4}-\d{2}-\d{2}|\d{8})$")
_OPENAI_ID = re.compile(r"^(gpt-|chatgpt-|o\d)")


def model_family(model: Optional[str]) -> Optional[str]:
    """Which API a model id belongs to: "anthropic" (claude-*), "openai" (gpt-*, o3, ...), "gemini" or None."""
    m = (model or "").strip()
    if m.startswith("claude-"):
        return "anthropic"
    if m.startswith("models/"):
        m = m[len("models/"):]
    if m.startswith("gemini-"):
        return "gemini"
    if _OPENAI_ID.match(m):
        return "openai"
    return None


def provider_family(provider: str) -> str:
    """Model family a CHAT_PROVIDER expects (OpenRouter serves the Claude ids)."""
    return "anthropic" if provider in ("anthropic", "openrouter") else provider


def models_for_provider(provider: str) -> Dict[str, Price]:
    fam = provider_family(provider)
    return {"anthropic": CLAUDE_PRICES, "openai": OPENAI_PRICES, "gemini": GEMINI_PRICES}.get(fam, {})


ALL_PRICES: Dict[str, Price] = {**CLAUDE_PRICES, **OPENAI_PRICES, **GEMINI_PRICES}


def _canonical(model: str) -> Optional[str]:
    m = (model or "").strip()
    if m.startswith("models/"):
        m = m[len("models/"):]
    if m in ALL_PRICES:
        return m
    m = _DATE_SUFFIX.sub("", m)          # dated snapshots, e.g. gpt-4.1-2025-04-14
    return m if m in ALL_PRICES else None


def price_for(model: str, prompt_tokens: int = 0, today: Optional[date] = None) -> Optional[Price]:
    key = _canonical(model)
    if key is None:
        return None
    price = ALL_PRICES[key]
    today = today or date.today()
    for when, new in PRICE_CHANGES.get(key, []):
        if today >= when:
            price = new
    long = LONG_CONTEXT.get(key)
    if long and prompt_tokens > long[0]:
        price = long[1]
    return price


def estimate_cost(model: str, usage: Dict[str, int], batch: bool = False, today: Optional[date] = None) -> Optional[float]:
    """List-price cost of one call from a normalized usage dict (input_tokens excludes cached tokens)."""
    inp = usage.get("input_tokens", 0)
    cw = usage.get("cache_creation_input_tokens", 0)
    cr = usage.get("cache_read_input_tokens", 0)
    out = usage.get("output_tokens", 0)
    price = price_for(model, inp + cw + cr, today)
    if price is None:
        return None
    p_in, p_out, p_cr = price
    cost = (inp * p_in + cw * p_in * 1.25 + cr * p_cr + out * p_out) / 1_000_000
    return cost * (0.5 if batch else 1.0)


def catalog(provider: str) -> List[Dict[str, object]]:
    """Picker entries for a provider: id, display name, list prices."""
    out = []
    for k, (p_in, p_out, p_cr) in models_for_provider(provider).items():
        price = price_for(k) or (p_in, p_out, p_cr)
        out.append({"id": k, "name": MODEL_NAMES.get(k, k), "prompt_price_per_m": price[0],
                    "completion_price_per_m": price[1], "cache_read_price_per_m": price[2]})
    return out
