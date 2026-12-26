"""
Gemini chat backend (CHAT_PROVIDER = "gemini") on the official google-genai SDK: generateContent in real
time, the Gemini Batch API (50% off) for nightly runs.

- Structured output: response_mime_type="application/json" + response_json_schema. gemini_schema()
  rewrites our schemas into the subset Gemini documents: unknown keywords and additionalProperties are
  dropped (every property is required anyway), contiguous integer enums become minimum/maximum, and
  nullable type arrays stay as ["string", "null"].
- Effort: Gemini 3+ gets thinking_level, Gemini 2.5 a thinking_budget.
- Usage: prompt_token_count includes cached_content_token_count (billed at the cache price);
  thoughts_token_count is billed as output.
- Batch: one job per model. Small groups go inline (metadata carries the custom id); groups whose
  requests exceed INLINE_MAX_BYTES (the API caps inline batches at 20 MB) are uploaded as a JSONL file
  of {"key", "request"} lines and read back from the result file. Models in BATCH_UNSUPPORTED_MODELS
  are never batched (the runner sends them in real time).
"""
import io
import json
from typing import Any, Dict, List, Optional, Tuple

from src.config import settings
from src.services.claude_runner import ChatBackend, ClaudeRequest, ClaudeResult, empty_usage, finish_text

REQUEST_TIMEOUT_MS = 30 * 60 * 1000
INLINE_MAX_BYTES = 10 * 1024 * 1024
MAX_OUTPUT_TOKENS = 65_536
BATCH_TERMINAL = ("JOB_STATE_SUCCEEDED", "JOB_STATE_FAILED", "JOB_STATE_CANCELLED", "JOB_STATE_EXPIRED",
                  "JOB_STATE_PARTIALLY_SUCCEEDED")
# Models whose Batch API jobs fail: every item of a gemini-4-neon batchGenerateContent job, even a
# minimal 128-token plain-text request, comes back {"error": {"code": 3, "message": "Request contains an
# invalid argument."}} (live run, 2026-12), while the same requests succeed via generateContent and
# gemini-3.1-flash-lite / gemini-4-hydrogen succeed in batch. Requests for these run in real time
# instead of waiting out a doomed batch.
BATCH_UNSUPPORTED_MODELS = {"gemini-4-neon"}
REFUSAL_REASONS = ("SAFETY", "PROHIBITED_CONTENT", "BLOCKLIST", "SPII", "RECITATION", "IMAGE_SAFETY")

# JSON Schema keywords Gemini's response_json_schema supports (others are dropped).
_KEEP = {"type", "properties", "required", "items", "enum", "description", "title", "format", "minimum", "maximum",
         "anyOf", "prefixItems", "minItems", "maxItems", "$defs", "$ref"}
_BUDGET = {"none": 512, "minimal": 512, "low": 1024, "medium": 8192, "high": 24576, "xhigh": 32768, "max": 32768}


def make_gemini_client(max_retries: int = 4, api_key: Optional[str] = None):
    from google import genai
    from google.genai import types
    return genai.Client(api_key=api_key or settings.GEMINI_API_KEY,
                        http_options=types.HttpOptions(timeout=REQUEST_TIMEOUT_MS,
                                                       retry_options=types.HttpRetryOptions(attempts=max_retries + 1)))


# ---------------------------------------------------------------------------- request translation
def gemini_schema(schema: Any) -> Any:
    """A JSON schema rewritten into the subset Gemini's structured output accepts."""
    if isinstance(schema, list):
        return [gemini_schema(s) for s in schema]
    if not isinstance(schema, dict):
        return schema
    out: Dict[str, Any] = {}
    for k, v in schema.items():
        if k not in _KEEP:
            continue
        if k in ("properties", "$defs"):
            out[k] = {name: gemini_schema(sub) for name, sub in v.items()}
        elif k in ("items", "anyOf", "prefixItems"):
            out[k] = gemini_schema(v)
        else:
            out[k] = v
    enum = out.get("enum")
    types = out.get("type") if isinstance(out.get("type"), list) else [out.get("type")]
    if enum and all(isinstance(x, int) and not isinstance(x, bool) for x in enum) and ("integer" in types or "number" in types):
        lo, hi = min(enum), max(enum)
        if sorted(set(enum)) == list(range(lo, hi + 1)):   # 0..5 -> minimum/maximum
            out.pop("enum")
            out["minimum"], out["maximum"] = lo, hi
    return out


def thinking_config(model: str, effort: Optional[str]) -> Optional[Dict[str, Any]]:
    if not effort:
        return None
    e = effort.lower()
    m = model.split("/")[-1]
    if m.startswith(("gemini-2.", "gemini-1.")):
        return {"thinking_budget": _BUDGET.get(e, 8192)}
    return {"thinking_level": "LOW" if e in ("none", "minimal", "low") else "HIGH"}


def gemini_config(req: ClaudeRequest) -> Dict[str, Any]:
    """GenerateContentConfig (as a dict) for real-time calls and inline batch requests."""
    cfg: Dict[str, Any] = {"max_output_tokens": min(req.max_tokens, MAX_OUTPUT_TOKENS)}
    if req.system:
        cfg["system_instruction"] = req.system
    if req.schema is not None:
        cfg["response_mime_type"] = "application/json"
        cfg["response_json_schema"] = gemini_schema(req.schema)
    tc = thinking_config(req.model, req.effort)
    if tc:
        cfg["thinking_config"] = tc
    return cfg


def _camel(key: str) -> str:
    head, *rest = key.split("_")
    return head + "".join(w.title() for w in rest)


def gemini_rest_request(req: ClaudeRequest) -> Dict[str, Any]:
    """The same request as REST JSON (camelCase), for the JSONL batch input file."""
    cfg = gemini_config(req)
    gen: Dict[str, Any] = {}
    body: Dict[str, Any] = {"contents": [{"role": "user", "parts": [{"text": req.user}]}]}
    for k, v in cfg.items():
        if k == "system_instruction":
            body["systemInstruction"] = {"parts": [{"text": v}]}
        elif k == "thinking_config":
            gen["thinkingConfig"] = {_camel(a): b for a, b in v.items()}
        else:
            gen[_camel(k)] = v   # the schema value itself keeps its JSON Schema keys
    body["generationConfig"] = gen
    return body


# ---------------------------------------------------------------------------- response translation
def _g(obj: Any, key: str, default: Any = None) -> Any:
    """Field of an SDK object or of a REST dict (snake_case or camelCase)."""
    if obj is None:
        return default
    if isinstance(obj, dict):
        if key in obj:
            return obj[key]
        return obj.get(_camel(key), default)
    return getattr(obj, key, default)


def _enum_name(v: Any) -> Optional[str]:
    if v is None:
        return None
    v = getattr(v, "value", v)
    return str(v).split(".")[-1]


def usage_from_gemini(meta: Any) -> Dict[str, int]:
    if meta is None:
        return {}
    prompt = int(_g(meta, "prompt_token_count") or 0)
    cached = int(_g(meta, "cached_content_token_count") or 0)
    u = empty_usage()
    u.update(input_tokens=max(0, prompt - cached), cache_read_input_tokens=cached,
             output_tokens=int(_g(meta, "candidates_token_count") or 0) + int(_g(meta, "thoughts_token_count") or 0))
    return u


def parse_response(req: ClaudeRequest, resp: Any, batch: bool) -> ClaudeResult:
    """A GenerateContentResponse (SDK object or REST dict) -> ClaudeResult."""
    res = ClaudeResult(key=req.key, usage=usage_from_gemini(_g(resp, "usage_metadata")), batch=batch)
    candidates = _g(resp, "candidates") or []
    if not candidates:
        block = _enum_name(_g(_g(resp, "prompt_feedback"), "block_reason"))
        res.error = "refusal" if block else "no candidates in response"
        return res
    cand = candidates[0]
    finish = _enum_name(_g(cand, "finish_reason"))
    if finish == "MAX_TOKENS":
        res.error = "max_tokens"
        return res
    if finish in REFUSAL_REASONS:
        res.error = "refusal"
        return res
    parts = _g(_g(cand, "content"), "parts") or []
    texts = [_g(p, "text") for p in parts if _g(p, "text") and not _g(p, "thought")]
    return finish_text(req, res, "".join(texts) if texts else None)


def _error_text(err: Any) -> str:
    code, message, details = _g(err, "code"), _g(err, "message"), _g(err, "details")
    text = " ".join(str(x) for x in (code, message, details) if x)
    return f"batch error: {text or err}"[:500]


# ---------------------------------------------------------------------------- backend
class GeminiBackend(ChatBackend):
    provider = "gemini"
    supports_batch = True

    def __init__(self, client: Any):
        super().__init__(client)
        self._cids: Dict[str, List[str]] = {}   # job name -> custom ids in submission order

    def supports_batch_for(self, model: str) -> bool:
        return self.supports_batch and (model or "").split("/")[-1] not in BATCH_UNSUPPORTED_MODELS

    @property
    def aio(self):
        return self.client.aio

    async def call(self, req: ClaudeRequest) -> ClaudeResult:
        resp = await self.aio.models.generate_content(model=req.model, contents=req.user, config=gemini_config(req))
        return parse_response(req, resp, batch=False)

    def groups(self, by_cid):
        return self.groups_by_model(by_cid)

    async def submit(self, group: Dict[str, ClaudeRequest]) -> str:
        first = next(iter(group.values()))
        rest = {cid: gemini_rest_request(r) for cid, r in group.items()}
        size = sum(len(json.dumps(b, ensure_ascii=False).encode("utf-8")) for b in rest.values())
        name = f"paper-agent-{first.task}"[:128]
        if size <= INLINE_MAX_BYTES:
            src: Any = [{"contents": [{"role": "user", "parts": [{"text": r.user}]}], "config": gemini_config(r),
                         "metadata": {"key": cid}} for cid, r in group.items()]
        else:
            lines = [json.dumps({"key": cid, "request": body}, ensure_ascii=False) for cid, body in rest.items()]
            data = io.BytesIO(("\n".join(lines) + "\n").encode("utf-8"))
            uploaded = await self.aio.files.upload(file=data, config={"mime_type": "jsonl", "display_name": name})
            src = uploaded.name
        job = await self.aio.batches.create(model=first.model, src=src, config={"display_name": name})
        self._cids[job.name] = list(group)
        return job.name

    async def poll(self, job_id: str) -> Tuple[bool, Any]:
        job = await self.aio.batches.get(name=job_id)
        return _enum_name(_g(job, "state")) in BATCH_TERMINAL, job

    async def cancel(self, job_id: str) -> None:
        await self.aio.batches.cancel(name=job_id)

    def _result(self, req: ClaudeRequest, response: Any, error: Any) -> ClaudeResult:
        if error:
            return ClaudeResult(key=req.key, error=_error_text(error), batch=True)
        if response is None:
            return ClaudeResult(key=req.key, error="batch error: empty result", batch=True)
        return parse_response(req, response, batch=True)

    async def results(self, job: Any, by_cid: Dict[str, ClaudeRequest]):
        order = self._cids.get(_g(job, "name"), [])
        dest = _g(job, "dest")
        inlined = _g(dest, "inlined_responses")
        file_name = _g(dest, "file_name")
        if inlined:
            for i, item in enumerate(inlined):
                cid = (_g(item, "metadata") or {}).get("key") or (order[i] if i < len(order) else None)
                req = by_cid.get(cid)
                if req is not None:
                    yield cid, self._result(req, _g(item, "response"), _g(item, "error"))
        elif file_name:
            data = await self.aio.files.download(file=file_name)
            text = data.decode("utf-8") if isinstance(data, (bytes, bytearray)) else str(data or "")
            for i, raw in enumerate(x for x in text.splitlines() if x.strip()):
                line = json.loads(raw)
                cid = line.get("key") or (order[i] if i < len(order) else None)
                req = by_cid.get(cid)
                if req is not None:
                    yield cid, self._result(req, line.get("response"), line.get("error"))
