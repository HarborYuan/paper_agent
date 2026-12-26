"""
Spend guard for the chat models (Claude API, OpenRouter, OpenAI or Gemini — whatever CHAT_PROVIDER is).

Spend = sum of llmusage.cost of every chat-model call since the start of the current billing cycle
(CLAUDE_BUDGET_RESET_DAY): rows whose model is a direct Claude / OpenAI / Gemini id (claude-*, gpt-*,
o3..., gemini-*, with " (batch)" / " (openrouter)" suffixes). Embeddings (OpenRouter key, billed
separately) and rows from the old OpenRouter-only setup ("vendor/model" ids) are not counted.
Costs are list-price estimates written by claude_runner (batch halved), so they track the provider's
bill closely but not exactly; keep each budget a bit under the real credit to leave headroom.
Each model family (claude / openai / gemini) has its own budget; the pipeline is guarded by the one of
the current CHAT_PROVIDER.
"""
from datetime import datetime
from typing import Any, Dict

from sqlalchemy import func, or_
from sqlmodel import Session, select

from src.config import settings

NON_CHAT_TASKS = ("embed",)   # llmusage tasks that are not chat-model calls
# model family -> (llmusage.model prefixes, budget setting); anthropic and openrouter both run Claude models
FAMILIES = {
    "claude": (("claude-",), "CLAUDE_MONTHLY_BUDGET"),
    "openai": (("gpt-", "chatgpt-") + tuple(f"o{d}" for d in range(1, 10)), "OPENAI_MONTHLY_BUDGET"),
    "gemini": (("gemini-",), "GEMINI_MONTHLY_BUDGET"),
}

# Rough per-request costs (batch prices) used to size a stage before submitting it.
EST = {"screen": 0.0003, "review": 0.015, "deep": 0.08}


def cycle_start(now: datetime = None) -> datetime:
    now = now or datetime.now()
    day = max(1, min(28, int(settings.CLAUDE_BUDGET_RESET_DAY)))
    start = now.replace(day=day, hour=0, minute=0, second=0, microsecond=0)
    if start > now:  # reset day not reached yet this month -> cycle began last month
        y, m = (now.year, now.month - 1) if now.month > 1 else (now.year - 1, 12)
        start = start.replace(year=y, month=m)
    return start


def _family(provider: str) -> str:
    return provider if provider in FAMILIES else "claude"   # anthropic / openrouter


def spent(now: datetime = None, family: str = None) -> float:
    """Spend this cycle on one family's models (default: the current CHAT_PROVIDER's)."""
    from src.database import engine
    from src.models import LLMUsage
    prefixes = FAMILIES[family or _family(settings.CHAT_PROVIDER)][0]
    with Session(engine) as s:
        v = s.exec(select(func.sum(LLMUsage.cost)).where(
            LLMUsage.created_at >= cycle_start(now), LLMUsage.task.not_in(NON_CHAT_TASKS),
            or_(*(LLMUsage.model.like(f"{p}%") for p in prefixes)))).one()
    return float(v or 0.0)


def _numbers(family: str, now: datetime = None) -> Dict[str, float]:
    sp = spent(now, family)
    budget = float(getattr(settings, FAMILIES[family][1]))
    return {"budget": budget, "spent": round(sp, 4), "remaining": round(budget - sp, 4)}


def status(now: datetime = None) -> Dict[str, Any]:
    """The current provider's budget at the top level, every family's under `families`."""
    families = {f: _numbers(f, now) for f in FAMILIES}
    current = _family(settings.CHAT_PROVIDER)
    return {**families[current], "cycle_start": cycle_start(now).isoformat(), "provider": settings.CHAT_PROVIDER,
            "family": current, "families": families}


def affordable(kind: str, n: int) -> int:
    """How many of n requests of this kind fit in the remaining budget."""
    rem = status()["remaining"]
    if rem <= 0:
        return 0
    return max(0, min(n, int(rem // EST[kind])))
