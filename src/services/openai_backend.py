"""
OpenAI chat backend (CHAT_PROVIDER = "openai"): Chat Completions in real time, the Batch API (50% off)
for nightly runs.

- Structured output: response_format json_schema with strict=True when the schema meets the strict-mode
  rules (every object closed with additionalProperties: false and every property required; nullable
  fields as type arrays such as ["string", "null"]). Other schemas are sent with strict=False.
- Effort: reasoning models (gpt-5*, gpt-6*, o-series) get reasoning_effort; others ignore it.
- Usage: prompt_tokens includes cached tokens; they are split into cache_read_input_tokens so the
  cached-input price applies.
- Batch: one JSONL input file per model (the Batch API takes one model per file), uploaded with
  purpose="batch" and run on /v1/chat/completions with a 24h window. Output and error files are read
  back; anything missing is retried in real time by the runner.
"""
import json
import re
from typing import Any, Dict, Optional, Tuple

from src.config import settings
from src.services.claude_runner import ChatBackend, ClaudeRequest, ClaudeResult, empty_usage, finish_text

BATCH_ENDPOINT = "/v1/chat/completions"
BATCH_TERMINAL = ("completed", "failed", "expired", "cancelled")
BATCH_MAX_REQUESTS = 50_000
REQUEST_TIMEOUT = 30 * 60   # seconds; deep reads can produce tens of thousands of output tokens

# Max output tokens per model prefix (longest match wins); everything else: 128K.
_MAX_OUTPUT = [("gpt-4o", 16_384), ("gpt-4.1", 32_768), ("o3", 100_000), ("o4-mini", 100_000)]
_EFFORT = {"none": "low", "minimal": "low", "low": "low", "medium": "medium", "high": "high", "xhigh": "high", "max": "high"}
_UNSUPPORTED_STRICT = {"allOf", "not", "if", "then", "else", "oneOf", "patternProperties", "dependentRequired",
                       "dependentSchemas", "unevaluatedProperties", "propertyNames"}
_STRICT_MAX_DEPTH = 10


def make_openai_client(max_retries: int = 4, api_key: Optional[str] = None):
    import openai
    kw: Dict[str, Any] = {"api_key": api_key or settings.OPENAI_API_KEY, "max_retries": max_retries,
                          "timeout": REQUEST_TIMEOUT}
    if settings.OPENAI_BASE_URL:
        kw["base_url"] = settings.OPENAI_BASE_URL
    return openai.AsyncOpenAI(**kw)


# ---------------------------------------------------------------------------- request translation
def is_reasoning_model(model: str) -> bool:
    m = (model or "").lower()
    return bool(re.match(r"^(o\d|gpt-5|gpt-6)", m)) and "chat" not in m


def openai_effort(model: str, effort: Optional[str]) -> Optional[str]:
    if not effort or not is_reasoning_model(model):
        return None
    return _EFFORT.get(effort.lower(), "medium")


def max_output_tokens(model: str, requested: int) -> int:
    cap = 128_000
    best = ""
    for prefix, n in _MAX_OUTPUT:
        if model.startswith(prefix) and len(prefix) > len(best):
            best, cap = prefix, n
    return min(requested, cap)


def strict_schema_problems(schema: Any, path: str = "$", depth: int = 0) -> list:
    """Why a schema cannot be used with strict structured outputs ([] = compatible)."""
    problems = []
    if not isinstance(schema, dict):
        return [f"{path}: not an object"]
    if depth > _STRICT_MAX_DEPTH:
        return [f"{path}: nested deeper than {_STRICT_MAX_DEPTH}"]
    if depth == 0 and schema.get("type") != "object":
        problems.append("$: root must be an object")
    for k in _UNSUPPORTED_STRICT & set(schema):
        problems.append(f"{path}: '{k}' is not supported")
    types = schema.get("type")
    types = types if isinstance(types, list) else [types]
    if "object" in types:
        props = schema.get("properties")
        if not isinstance(props, dict) or not props:
            problems.append(f"{path}: object without properties")
            props = {}
        if schema.get("additionalProperties") is not False:
            problems.append(f"{path}: additionalProperties must be false")
        if set(schema.get("required") or []) != set(props):
            problems.append(f"{path}: every property must be required")
        for name, sub in props.items():
            problems += strict_schema_problems(sub, f"{path}.{name}", depth + 1)
    if "array" in types and "items" in schema:
        problems += strict_schema_problems(schema["items"], f"{path}[]", depth + 1)
    for i, sub in enumerate(schema.get("anyOf") or []):
        problems += strict_schema_problems(sub, f"{path}|{i}", depth + 1)
    for name, sub in (schema.get("$defs") or {}).items():
        problems += strict_schema_problems(sub, f"$defs.{name}", depth + 1)
    return problems


def response_format(schema: dict, name: str) -> Dict[str, Any]:
    name = re.sub(r"[^a-zA-Z0-9_-]", "_", name or "response")[:64] or "response"
    return {"type": "json_schema",
            "json_schema": {"name": name, "strict": not strict_schema_problems(schema), "schema": schema}}


def openai_body(req: ClaudeRequest) -> Dict[str, Any]:
    """Chat Completions request body (real time kwargs and the batch JSONL "body")."""
    messages = []
    if req.system:
        messages.append({"role": "system", "content": req.system})
    messages.append({"role": "user", "content": req.user})
    body: Dict[str, Any] = {"model": req.model, "messages": messages,
                            "max_completion_tokens": max_output_tokens(req.model, req.max_tokens)}
    if req.schema is not None:
        body["response_format"] = response_format(req.schema, req.task)
    effort = openai_effort(req.model, req.effort)
    if effort:
        body["reasoning_effort"] = effort
    return body


# ---------------------------------------------------------------------------- response translation
def _g(obj: Any, key: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def usage_from_openai(usage: Any) -> Dict[str, int]:
    if usage is None:
        return {}
    prompt = int(_g(usage, "prompt_tokens") or 0)
    cached = int(_g(_g(usage, "prompt_tokens_details"), "cached_tokens") or 0)
    u = empty_usage()
    u.update(input_tokens=max(0, prompt - cached), cache_read_input_tokens=cached,
             output_tokens=int(_g(usage, "completion_tokens") or 0))
    return u


def parse_completion(req: ClaudeRequest, resp: Any, batch: bool) -> ClaudeResult:
    """A ChatCompletion (SDK object, or the dict body of a batch output line) -> ClaudeResult."""
    res = ClaudeResult(key=req.key, usage=usage_from_openai(_g(resp, "usage")), batch=batch)
    choices = _g(resp, "choices") or []
    if not choices:
        res.error = "no choices in response"
        return res
    choice = choices[0]
    msg = _g(choice, "message")
    finish = _g(choice, "finish_reason")
    if _g(msg, "refusal") or finish == "content_filter":
        res.error = "refusal"
        return res
    if finish == "length":
        res.error = "max_tokens"
        return res
    return finish_text(req, res, _g(msg, "content"))


def _error_text(line: Dict[str, Any]) -> str:
    err = line.get("error") or _g(_g(line.get("response"), "body"), "error") or {}
    msg = _g(err, "message") or _g(err, "code") or "failed"
    status = _g(line.get("response"), "status_code")
    return f"batch error{f' {status}' if status else ''}: {msg}"[:500]


# ---------------------------------------------------------------------------- backend
class OpenAIBackend(ChatBackend):
    provider = "openai"
    supports_batch = True

    async def call(self, req: ClaudeRequest) -> ClaudeResult:
        resp = await self.client.chat.completions.create(**openai_body(req))
        return parse_completion(req, resp, batch=False)

    def groups(self, by_cid):
        return self.groups_by_model(by_cid)

    async def submit(self, group: Dict[str, ClaudeRequest]) -> str:
        if len(group) > BATCH_MAX_REQUESTS:
            raise ValueError(f"OpenAI batches take at most {BATCH_MAX_REQUESTS} requests, got {len(group)}")
        lines = [json.dumps({"custom_id": cid, "method": "POST", "url": BATCH_ENDPOINT, "body": openai_body(r)},
                            ensure_ascii=False) for cid, r in group.items()]
        data = ("\n".join(lines) + "\n").encode("utf-8")
        first = next(iter(group.values()))
        f = await self.client.files.create(file=(f"{first.task}.jsonl", data, "application/jsonl"), purpose="batch")
        batch = await self.client.batches.create(input_file_id=f.id, endpoint=BATCH_ENDPOINT, completion_window="24h",
                                                 metadata={"task": first.task[:500], "app": "paper-agent"})
        return batch.id

    async def poll(self, job_id: str) -> Tuple[bool, Any]:
        batch = await self.client.batches.retrieve(job_id)
        return batch.status in BATCH_TERMINAL, batch

    async def cancel(self, job_id: str) -> None:
        await self.client.batches.cancel(job_id)

    async def _lines(self, file_id: Optional[str]):
        if not file_id:
            return
        content = await self.client.files.content(file_id)
        text = content.text if hasattr(content, "text") else content.read().decode("utf-8")
        for raw in text.splitlines():
            raw = raw.strip()
            if raw:
                yield json.loads(raw)

    async def results(self, job: Any, by_cid: Dict[str, ClaudeRequest]):
        for file_id in (_g(job, "output_file_id"), _g(job, "error_file_id")):
            async for line in self._lines(file_id):
                cid = line.get("custom_id")
                req = by_cid.get(cid)
                if req is None:
                    continue
                resp = line.get("response") or {}
                if not line.get("error") and _g(resp, "status_code") == 200 and _g(resp, "body"):
                    yield cid, parse_completion(req, resp["body"], batch=True)
                else:
                    yield cid, ClaudeResult(key=req.key, error=_error_text(line), batch=True)
