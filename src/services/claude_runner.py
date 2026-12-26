"""
Chat-model runner for the verdict pipeline (the name is historical: it drives every CHAT_PROVIDER).

- Requests carry a cacheable system prompt (instructions + profile, identical across papers) and a
  per-paper user message; structured output via a JSON schema.
- run() sends a list of requests either through the provider's Batch API (50% off, async, used by the
  nightly worker) or in real time (on-demand deep reads, single papers). Batch requests that error,
  expire or are still pending after BATCH_MAX_WAIT_MINUTES are retried once in real time. Models a
  backend marks as not batchable (supports_batch_for) run in real time next to the batch of the rest.
- Providers (CHAT_PROVIDER):
    anthropic   Claude API, Message Batches API                       (this module)
    openrouter  Claude via OpenRouter's Anthropic-compatible endpoint, real time only (this module)
    openai      Chat Completions + Batch API                          (openai_backend.py)
    gemini      generateContent + Batch API (google-genai)            (gemini_backend.py)
- Every call is logged to the llmusage table with a cost computed from the provider's list prices
  (llm_pricing.py), halved for batch.
"""
import asyncio
import json
import re
import time
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Awaitable, Callable, Dict, List, Optional, Tuple

from src.config import settings
from src.services.llm_pricing import CLAUDE_PRICES, LONG_CONTEXT
from src.services.llm_pricing import estimate_cost as _estimate_cost

# USD per 1M tokens: (input, output, cache read) for the Claude models (kept for existing imports).
PRICES: Dict[str, tuple] = CLAUDE_PRICES
HAIKU_55_LONG = LONG_CONTEXT["claude-haiku-5-5"][1]  # Claude Haiku 5.5 prompts over 100K tokens


OPENROUTER_ANTHROPIC_URL = "https://openrouter.ai/api"   # OpenRouter's Anthropic-compatible Messages endpoint


def openrouter_model_id(model: str) -> str:
    """claude-haiku-5-5 -> anthropic/claude-haiku-5.5; claude-sonnet-5 -> anthropic/claude-sonnet-5."""
    if model.startswith("anthropic/"):
        return model
    m = re.match(r"^(claude-[a-z]+)-(\d+)-(\d+)$", model)
    return f"anthropic/{m.group(1)}-{m.group(2)}.{m.group(3)}" if m else f"anthropic/{model}"


def make_client(max_retries: int = 4, provider: Optional[str] = None, api_key: Optional[str] = None):
    """Async SDK client for a CHAT_PROVIDER (default: the configured one)."""
    provider = provider or settings.CHAT_PROVIDER
    if provider == "openai":
        from src.services.openai_backend import make_openai_client
        return make_openai_client(max_retries=max_retries, api_key=api_key)
    if provider == "gemini":
        from src.services.gemini_backend import make_gemini_client
        return make_gemini_client(max_retries=max_retries, api_key=api_key)
    import anthropic
    if provider == "openrouter":
        return anthropic.AsyncAnthropic(api_key=api_key or settings.OPENROUTER_API_KEY, base_url=OPENROUTER_ANTHROPIC_URL,
                                        max_retries=max_retries)
    return anthropic.AsyncAnthropic(api_key=api_key or settings.ANTHROPIC_API_KEY, max_retries=max_retries)


def is_claude_model(model: Optional[str]) -> bool:
    return bool(model) and model.startswith("claude-")


def estimate_cost(model: str, usage: Dict[str, int], batch: bool = False) -> Optional[float]:
    """List-price cost of one call (any provider); None for unknown models."""
    return _estimate_cost(model, usage, batch=batch)


@dataclass
class ClaudeRequest:
    key: str                         # caller-chosen id, unique within one run()
    task: str                        # llmusage task name
    model: str
    system: str                      # stable across papers -> cached
    user: str
    schema: Optional[dict] = None    # JSON schema for structured output
    max_tokens: int = 16000
    effort: Optional[str] = None     # reasoning effort (Claude output_config.effort; mapped for OpenAI / Gemini)
    paper_id: Optional[str] = None

    def params(self) -> Dict[str, Any]:
        """Anthropic Messages API parameters (Claude API / OpenRouter)."""
        p: Dict[str, Any] = {
            "model": openrouter_model_id(self.model) if settings.CHAT_PROVIDER == "openrouter" else self.model,
            "max_tokens": self.max_tokens,
            "messages": [{"role": "user", "content": self.user}],
        }
        if self.system:
            p["system"] = [{"type": "text", "text": self.system, "cache_control": {"type": "ephemeral"}}]
        oc: Dict[str, Any] = {}
        if self.schema is not None:
            oc["format"] = {"type": "json_schema", "schema": self.schema}
        if self.effort:
            oc["effort"] = self.effort
        if oc:
            p["output_config"] = oc
        return p


@dataclass
class ClaudeResult:
    key: str
    data: Optional[dict] = None
    text: Optional[str] = None
    error: Optional[str] = None
    usage: Dict[str, int] = field(default_factory=dict)
    batch: bool = False

    @property
    def ok(self) -> bool:
        return self.error is None and (self.data is not None or self.text is not None)


def empty_usage() -> Dict[str, int]:
    return {"input_tokens": 0, "output_tokens": 0, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}


def _usage_dict(usage: Any) -> Dict[str, int]:
    if usage is None:
        return {}
    d = usage.model_dump() if hasattr(usage, "model_dump") else dict(usage)
    return {k: int(d.get(k) or 0) for k in ("input_tokens", "output_tokens",
                                             "cache_creation_input_tokens", "cache_read_input_tokens")}


def finish_text(req: ClaudeRequest, res: ClaudeResult, text: Optional[str]) -> ClaudeResult:
    """Set the text and, for structured requests, the parsed JSON (shared by every provider)."""
    res.text = text
    if req.schema is not None:
        try:
            parsed = json.loads(text or "")
        except (json.JSONDecodeError, TypeError) as e:
            res.error = f"invalid JSON: {e}"
            return res
        if req.schema.get("type") == "object" and not isinstance(parsed, dict):
            # e.g. a top-level array for an object schema: downstream code reads it with .get()
            res.error = f"expected JSON object, got {type(parsed).__name__}"
            return res
        res.data = parsed
    return res


def _parse_message(req: ClaudeRequest, msg: Any, batch: bool) -> ClaudeResult:
    res = ClaudeResult(key=req.key, usage=_usage_dict(getattr(msg, "usage", None)), batch=batch)
    stop = getattr(msg, "stop_reason", None)
    if stop == "refusal":
        res.error = "refusal"
        return res
    if stop == "max_tokens":
        res.error = "max_tokens"
        return res
    text = next((b.text for b in (msg.content or []) if getattr(b, "type", None) == "text"), None)
    return finish_text(req, res, text)


def _record(req: ClaudeRequest, res: ClaudeResult, latency_ms: Optional[int], provider: Optional[str] = None) -> None:
    """Persist one call to llmusage. Never raises."""
    try:
        from sqlmodel import Session
        from src.database import engine
        from src.models import LLMUsage
        provider = provider or settings.CHAT_PROVIDER
        u = res.usage
        prompt = u.get("input_tokens", 0) + u.get("cache_creation_input_tokens", 0) + u.get("cache_read_input_tokens", 0)
        out = u.get("output_tokens", 0)
        with Session(engine) as session:
            session.add(LLMUsage(
                paper_id=req.paper_id, task=req.task,
                model=req.model + (" (batch)" if res.batch else "") + (" (openrouter)" if provider == "openrouter" else ""),
                prompt_tokens=prompt, completion_tokens=out, total_tokens=prompt + out,
                cost=estimate_cost(req.model, u, batch=res.batch), cost_estimated=True,
                latency_ms=latency_ms, success=res.ok,
            ))
            session.commit()
    except Exception as e:  # pragma: no cover - logging must never break the pipeline
        print(f"  - (usage logging failed: {e})")


LogFn = Optional[Callable[[str], Awaitable[None]]]


# ---------------------------------------------------------------------------- provider backends
class ChatBackend:
    """
    One provider's API. The runner owns the flow (concurrency, polling, timeout, retry, usage logging);
    a backend only translates requests and results.

      call(req)                 one real-time request -> ClaudeResult
      groups(by_cid)            split a batch into separately submitted jobs (e.g. one model per job)
      submit(group)             create one batch job -> job id
      poll(job_id)              -> (terminal, job)
      cancel(job_id)
      results(job, by_cid)      async iterator of (custom_id, ClaudeResult) for a terminal job
      supports_batch_for(model) whether requests for this model may go through the Batch API
    """
    provider = "anthropic"
    supports_batch = True

    def __init__(self, client: Any):
        self.client = client

    def supports_batch_for(self, model: str) -> bool:
        return self.supports_batch

    async def call(self, req: ClaudeRequest) -> ClaudeResult:
        raise NotImplementedError

    def groups(self, by_cid: Dict[str, ClaudeRequest]) -> List[Dict[str, ClaudeRequest]]:
        return [by_cid]

    def groups_by_model(self, by_cid: Dict[str, ClaudeRequest]) -> List[Dict[str, ClaudeRequest]]:
        out: Dict[str, Dict[str, ClaudeRequest]] = {}
        for cid, r in by_cid.items():
            out.setdefault(r.model, {})[cid] = r
        return list(out.values())

    async def submit(self, group: Dict[str, ClaudeRequest]) -> str:
        raise NotImplementedError

    async def poll(self, job_id: str) -> Tuple[bool, Any]:
        raise NotImplementedError

    async def cancel(self, job_id: str) -> None:
        raise NotImplementedError

    def results(self, job: Any, by_cid: Dict[str, ClaudeRequest]) -> AsyncIterator[Tuple[str, ClaudeResult]]:
        raise NotImplementedError


class AnthropicBackend(ChatBackend):
    """Claude API (Messages + Message Batches) and OpenRouter's Anthropic-compatible endpoint."""

    def __init__(self, client: Any, provider: str = "anthropic"):
        super().__init__(client)
        self.provider = provider
        self.supports_batch = provider != "openrouter"   # OpenRouter has no Message Batches API

    async def call(self, req: ClaudeRequest) -> ClaudeResult:
        # Streaming keeps long outputs (deep reads) clear of HTTP timeouts.
        async with self.client.messages.stream(**req.params()) as stream:
            msg = await stream.get_final_message()
        return _parse_message(req, msg, batch=False)

    async def submit(self, group: Dict[str, ClaudeRequest]) -> str:
        batch = await self.client.messages.batches.create(
            requests=[{"custom_id": cid, "params": r.params()} for cid, r in group.items()])
        return batch.id

    async def poll(self, job_id: str) -> Tuple[bool, Any]:
        batch = await self.client.messages.batches.retrieve(job_id)
        return batch.processing_status == "ended", batch

    async def cancel(self, job_id: str) -> None:
        await self.client.messages.batches.cancel(job_id)

    async def results(self, job: Any, by_cid: Dict[str, ClaudeRequest]):
        entries = await self.client.messages.batches.results(job.id)
        async for entry in entries:
            req = by_cid.get(entry.custom_id)
            if req is None:
                continue
            if entry.result.type == "succeeded":
                yield entry.custom_id, _parse_message(req, entry.result.message, batch=True)
            else:
                yield entry.custom_id, ClaudeResult(key=req.key, error=f"batch {entry.result.type}", batch=True)


def make_backend(provider: str, client: Any = None, api_key: Optional[str] = None) -> ChatBackend:
    if provider == "openai":
        from src.services.openai_backend import OpenAIBackend
        return OpenAIBackend(client if client is not None else make_client(provider=provider, api_key=api_key))
    if provider == "gemini":
        from src.services.gemini_backend import GeminiBackend
        return GeminiBackend(client if client is not None else make_client(provider=provider, api_key=api_key))
    return AnthropicBackend(client if client is not None else make_client(provider=provider, api_key=api_key), provider)


# ---------------------------------------------------------------------------- runner
class ClaudeRunner:
    MAX_POLL_ERRORS = 40   # consecutive failed status checks (~20 min at the default poll) before giving up

    def __init__(self, api_key: Optional[str] = None, use_batch: Optional[bool] = None,
                 max_wait_minutes: Optional[int] = None, poll_seconds: float = 30.0,
                 concurrency: int = 6, client: Any = None, provider: Optional[str] = None):
        self.provider = provider or settings.CHAT_PROVIDER
        self.backend = make_backend(self.provider, client, api_key)
        self.client = self.backend.client
        self.use_batch = settings.LLM_USE_BATCH if use_batch is None else use_batch
        if not self.backend.supports_batch:
            self.use_batch = False
        self.max_wait = 60 * (settings.BATCH_MAX_WAIT_MINUTES if max_wait_minutes is None else max_wait_minutes)
        self.poll_seconds = poll_seconds
        self.concurrency = concurrency

    async def _log(self, log: LogFn, msg: str) -> None:
        if log:
            await log(msg)
        else:
            print(msg)

    # ------------------------------------------------------------------ real time
    async def _one(self, req: ClaudeRequest) -> ClaudeResult:
        t0 = time.monotonic()
        try:
            res = await self.backend.call(req)
        except Exception as e:
            res = ClaudeResult(key=req.key, error=f"{type(e).__name__}: {e}"[:500])
        _record(req, res, int((time.monotonic() - t0) * 1000), self.provider)
        return res

    async def run_realtime(self, reqs: List[ClaudeRequest]) -> Dict[str, ClaudeResult]:
        sem = asyncio.Semaphore(self.concurrency)

        async def go(r):
            async with sem:
                return await self._one(r)
        results = await asyncio.gather(*(go(r) for r in reqs))
        return {r.key: r for r in results}

    # ------------------------------------------------------------------ batch
    async def _poll_once(self, job_id: str, log: LogFn, errors: Dict[str, int]) -> Tuple[bool, Any]:
        try:
            done, job = await self.backend.poll(job_id)
            errors[job_id] = 0
            return done, job
        except Exception as e:
            # A network blip must not drop a submitted (and billed) batch for a real-time re-run.
            errors[job_id] = errors.get(job_id, 0) + 1
            if errors[job_id] == 1:
                await self._log(log, f"  - Batch {job_id}: status check failed ({type(e).__name__}: {e}); retrying")
            if errors[job_id] >= self.MAX_POLL_ERRORS:
                raise
            return False, None

    async def run_batch(self, reqs: List[ClaudeRequest], log: LogFn = None) -> Dict[str, ClaudeResult]:
        by_cid = {f"r{i}": r for i, r in enumerate(reqs)}   # custom_id must match ^[a-zA-Z0-9_-]{1,64}$
        groups = self.backend.groups(by_cid)
        pending: List[str] = []
        failed_submit: Optional[Exception] = None
        for group in groups:
            try:
                job_id = await self.backend.submit(group)
            except Exception as e:
                failed_submit = e
                if len(groups) > 1:
                    await self._log(log, f"  - Batch submission of {len(group)} request(s) failed ({e}); they run in real time")
                continue
            pending.append(job_id)
            first = next(iter(group.values()))
            await self._log(log, f"  - Submitted batch {job_id} ({len(group)} requests, {first.task}"
                                 f"{', ' + first.model if len(groups) > 1 else ''})")
        if not pending and failed_submit is not None:
            raise failed_submit

        t0 = time.monotonic()
        errors: Dict[str, int] = {}
        finished: Dict[str, Any] = {}
        while pending:
            for job_id in list(pending):
                done, job = await self._poll_once(job_id, log, errors)
                if done:
                    finished[job_id] = job
                    pending.remove(job_id)
            if not pending:
                break
            if time.monotonic() - t0 > self.max_wait:
                for job_id in pending:
                    await self._log(log, f"  - Batch {job_id} still running after {self.max_wait // 60} min; cancelling")
                    try:
                        await self.backend.cancel(job_id)
                    except Exception:
                        pass
                # wait briefly for the cancellation to settle so finished results can still be read
                for _ in range(20):
                    await asyncio.sleep(min(self.poll_seconds, 15))
                    for job_id in list(pending):
                        try:
                            done, job = await self.backend.poll(job_id)
                        except Exception:
                            continue
                        if done:
                            finished[job_id] = job
                            pending.remove(job_id)
                    if not pending:
                        break
                break
            await asyncio.sleep(self.poll_seconds)

        out: Dict[str, ClaudeResult] = {}
        for job_id, job in finished.items():
            for attempt in range(3):
                try:
                    async for cid, res in self.backend.results(job, by_cid):
                        req = by_cid.get(cid)
                        if req is None or req.key in out:
                            continue
                        res.key, res.batch = req.key, True
                        _record(req, res, None, self.provider)
                        out[req.key] = res
                    break
                except Exception as e:  # results stream cut off: read it again, keeping what arrived
                    await self._log(log, f"  - Batch {job_id}: reading results failed ({type(e).__name__}: {e})")
                    await asyncio.sleep(min(self.poll_seconds, 15) * (attempt + 1))
        # retry anything missing or failed (except refusals) once in real time
        retry = [r for r in reqs if r.key not in out or (out[r.key].error and out[r.key].error != "refusal")]
        reasons = Counter(out[r.key].error if r.key in out else "no result returned" for r in retry)
        by_group = Counter((r.task, r.model) for r in retry)
        if retry:
            await self._log(log, "  - Batch failures: " + ", ".join(f"{n}x {t} {m}" for (t, m), n in by_group.items())
                            + "; reasons: " + "; ".join(f"{n}x {e}" for e, n in reasons.most_common(3)))
            await self._log(log, f"  - Retrying {len(retry)} request(s) in real time")
            out.update(await self.run_realtime(retry))
        return out

    async def run(self, reqs: List[ClaudeRequest], log: LogFn = None,
                  batch: Optional[bool] = None) -> Dict[str, ClaudeResult]:
        if not reqs:
            return {}
        use_batch = self.use_batch if batch is None else batch
        if use_batch and not self.backend.supports_batch:
            use_batch = False
        if not use_batch:
            return await self.run_realtime(reqs)
        # Models the provider's Batch API rejects run in real time, alongside the batch of the others.
        batched = [r for r in reqs if self.backend.supports_batch_for(r.model)]
        direct = [r for r in reqs if not self.backend.supports_batch_for(r.model)]
        for model in dict.fromkeys(r.model for r in direct):
            n = sum(r.model == model for r in direct)
            await self._log(log, f"  - {model}: {n} request(s) run in real time ({self.provider} Batch API rejects this model)")
        if not batched:
            return await self.run_realtime(direct)

        async def via_batch() -> Dict[str, ClaudeResult]:
            try:
                return await self.run_batch(batched, log)
            except Exception as e:
                await self._log(log, f"  - Batch submission failed ({e}); falling back to real time")
                return await self.run_realtime(batched)
        if not direct:
            return await via_batch()
        batch_out, direct_out = await asyncio.gather(via_batch(), self.run_realtime(direct))
        return {**batch_out, **direct_out}
