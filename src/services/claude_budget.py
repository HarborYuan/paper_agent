"""
Spend guard for the chat models (Claude API, OpenRouter, OpenAI or Gemini — whatever CHAT_PROVIDER is).

Spend = sum of llmusage.cost of every chat-model call since the start of the current billing cycle
(CLAUDE_BUDGET_RESET_DAY): rows whose model is a direct Claude / OpenAI / Gemini id (claude-*, gpt-*,
o3..., gemini-*, with " (batch)" / " (openrouter)" suffixes). Embeddings (OpenRouter key, billed
separately) and rows from the old OpenRouter-only setup ("vendor/model" ids) are not counted.
Costs are list-price estimates written by claude_runner (batch halved), so they track the provider's
bill closely but not exactly; keep CLAUDE_MONTHLY_BUDGET a bit under the real credit to leave headroom.
The setting names keep their historical CLAUDE_ prefix.
"""
from datetime import datetime
from typing import Dict

from sqlalchemy import and_, func, or_
from sqlmodel import Session, select

from src.config import settings

NON_CHAT_TASKS = ("embed",)   # llmusage tasks that are not chat-model calls
# llmusage.model prefixes of chat models billed against the budget (every CHAT_PROVIDER)
CHAT_MODEL_PREFIXES = ("claude-", "gpt-", "chatgpt-", "gemini-") + tuple(f"o{d}" for d in range(1, 10))


def chat_usage_filter(model_col, task_col):
    """SQL condition selecting the llmusage rows that count against the chat budget."""
    return and_(or_(*(model_col.like(f"{p}%") for p in CHAT_MODEL_PREFIXES)), task_col.not_in(NON_CHAT_TASKS))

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


def spent(now: datetime = None) -> float:
    from src.database import engine
    from src.models import LLMUsage
    with Session(engine) as s:
        v = s.exec(select(func.sum(LLMUsage.cost)).where(
            LLMUsage.created_at >= cycle_start(now), chat_usage_filter(LLMUsage.model, LLMUsage.task))).one()
    return float(v or 0.0)


def status(now: datetime = None) -> Dict[str, float]:
    sp = spent(now)
    budget = float(settings.CLAUDE_MONTHLY_BUDGET)
    return {"budget": budget, "spent": round(sp, 4), "remaining": round(budget - sp, 4),
            "cycle_start": cycle_start(now).isoformat(), "provider": settings.CHAT_PROVIDER}


def affordable(kind: str, n: int) -> int:
    """How many of n requests of this kind fit in the remaining budget."""
    rem = status()["remaining"]
    if rem <= 0:
        return 0
    return max(0, min(n, int(rem // EST[kind])))
