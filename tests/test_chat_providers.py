"""
OpenAI and Gemini chat providers: request translation (structured output, effort, schema sanitizing),
real-time calls and the Batch API flows through the real SDKs over a mocked HTTP transport (or fake
clients where the SDK's upload protocol is in the way), cost estimation, settings and budget.
"""
import copy
import json
from datetime import date, datetime
from types import SimpleNamespace

import httpx
import pytest
from sqlmodel import Session, SQLModel, create_engine, select
from sqlmodel.pool import StaticPool

from src.models import LLMUsage
from src.services import claude_budget, gemini_backend as gb, llm_pricing, openai_backend as ob, verdict_pipeline as vp
from src.services.claude_runner import ClaudeRequest, ClaudeRunner, estimate_cost, make_client


@pytest.fixture
def db(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    SQLModel.metadata.create_all(engine)
    monkeypatch.setattr("src.database.engine", engine)
    return engine


def _rows(db):
    with Session(db) as s:
        return s.exec(select(LLMUsage)).all()


ALL_SCHEMAS = {
    "screen": vp.SCREEN_SCHEMA, "screen+projects": vp.screen_schema(["Alpha", "Beta"]),
    "review": vp.REVIEW_SCHEMA, "review+projects": vp.review_schema(["Alpha"]),
    "deep": vp.DEEP_SCHEMA, "translate": vp.TRANSLATE_SCHEMA,
}
REVIEW_JSON = {"strengths": ["s"], "weaknesses": [], "risk_flags": [], "relevance": 5, "novelty": 4, "evidence": 3,
               "reusability": 4, "verdict": "worth_reading", "one_line_reason": "good", "affiliations": ["Uni A"],
               "main_company": None, "main_university": "Uni A", "main_affiliation": "Uni A"}


def _req(key="a", model="gpt-5.4-mini", schema=vp.REVIEW_SCHEMA, effort=None, max_tokens=16000, task="score_stage2"):
    return ClaudeRequest(key=key, task=task, model=model, system="SYS", user=f"USER {key}", schema=schema,
                         effort=effort, max_tokens=max_tokens, paper_id="2612.00001")


# ============================================================================ pricing
def test_pricing_openai_cached_and_batch():
    u = {"input_tokens": 1_000_000, "cache_read_input_tokens": 1_000_000, "output_tokens": 1_000_000}
    assert estimate_cost("gpt-5.4-mini", u) == pytest.approx(0.75 + 0.075 + 4.50)
    assert estimate_cost("gpt-5.4-mini", u, batch=True) == pytest.approx((0.75 + 0.075 + 4.50) / 2)
    assert estimate_cost("gpt-4.1-2025-04-14", u) == estimate_cost("gpt-4.1", u)   # dated snapshot
    for m in ("gpt-5", "gpt-5-mini", "gpt-5-nano", "gpt-4.1", "gpt-4.1-mini", "gpt-4.1-nano", "gpt-4o",
              "gpt-4o-mini", "o3", "o4-mini", "gpt-5.4", "gpt-5.5"):
        assert estimate_cost(m, u) is not None, m


def test_pricing_gemini_tiers_and_scheduled_changes():
    u = {"input_tokens": 100_000, "cache_read_input_tokens": 50_000, "output_tokens": 10_000}
    assert estimate_cost("gemini-3.1-pro-preview", u) == pytest.approx((100_000 * 2 + 50_000 * 0.2 + 10_000 * 12) / 1e6)
    long = {"input_tokens": 250_000, "output_tokens": 1_000}       # > 200k prompt: long-context price
    assert estimate_cost("gemini-3.1-pro-preview", long) == pytest.approx((250_000 * 4 + 1_000 * 18) / 1e6)
    assert estimate_cost("models/gemini-2.5-flash", u) == estimate_cost("gemini-2.5-flash", u)
    one = {"input_tokens": 1_000_000}
    assert llm_pricing.estimate_cost("gemini-3.8-flash", one, today=date(2026, 12, 31)) == pytest.approx(0.75)
    assert llm_pricing.estimate_cost("gemini-3.8-flash", one, today=date(2027, 1, 1)) == pytest.approx(1.50)
    for m in ("gemini-2.5-pro", "gemini-2.5-flash", "gemini-2.5-flash-lite", "gemini-3.1-pro-preview", "gemini-3-flash-preview"):
        assert estimate_cost(m, u, batch=True) == pytest.approx(estimate_cost(m, u) / 2), m


def test_pricing_claude_unchanged():
    u = {"input_tokens": 1_000_000, "output_tokens": 1_000_000, "cache_creation_input_tokens": 1_000_000}
    assert estimate_cost("claude-sonnet-5-5", u) == pytest.approx(2 + 10 + 2 * 1.25)
    assert estimate_cost("claude-haiku-5-5", {"input_tokens": 200_000}) == pytest.approx(200_000 * 0.5 / 1e6)
    assert estimate_cost("deepseek/deepseek-v4", u) is None


def test_model_family():
    f = llm_pricing.model_family
    assert f("claude-haiku-5-5") == "anthropic" and f("gpt-5.4") == "openai" and f("o4-mini") == "openai"
    assert f("gemini-3.1-pro-preview") == "gemini" and f("models/gemini-2.5-pro") == "gemini"
    assert f("anthropic/claude-sonnet-5") is None and f("openai/gpt-4o-mini") is None and f("") is None


# ============================================================================ OpenAI request translation
@pytest.mark.parametrize("name", list(ALL_SCHEMAS))
def test_pipeline_schemas_are_openai_strict(name):
    schema = ALL_SCHEMAS[name]
    assert ob.strict_schema_problems(schema) == []
    rf = ob.response_format(schema, "score_stage2")
    assert rf["type"] == "json_schema" and rf["json_schema"]["strict"] is True and rf["json_schema"]["schema"] is schema


def test_openai_strict_detects_incompatible_schemas():
    assert ob.response_format({"type": "object"}, "t")["json_schema"]["strict"] is False
    open_obj = {"type": "object", "properties": {"a": {"type": "string"}}, "required": ["a"]}
    assert any("additionalProperties" in p for p in ob.strict_schema_problems(open_obj))
    partial = {"type": "object", "additionalProperties": False, "properties": {"a": {"type": "string"}, "b": _NULLABLE}, "required": ["a"]}
    assert any("required" in p for p in ob.strict_schema_problems(partial))
    nested = vp._obj({"x": {"type": "array", "items": {"type": "object", "properties": {"y": {"type": "string"}}}}})
    assert ob.strict_schema_problems(nested)
    assert ob.response_format(vp.REVIEW_SCHEMA, "score stage/2!")["json_schema"]["name"] == "score_stage_2_"


_NULLABLE = {"type": ["string", "null"]}


def test_openai_body_effort_and_token_caps():
    body = ob.openai_body(_req(model="gpt-5.4-mini", effort="low"))
    assert body["messages"] == [{"role": "system", "content": "SYS"}, {"role": "user", "content": "USER a"}]
    assert body["reasoning_effort"] == "low" and body["max_completion_tokens"] == 16000 and "max_tokens" not in body
    assert ob.openai_body(_req(model="o4-mini", effort="max"))["reasoning_effort"] == "high"
    assert "reasoning_effort" not in ob.openai_body(_req(model="gpt-4o", effort="low"))       # not a reasoning model
    assert "reasoning_effort" not in ob.openai_body(_req(model="gpt-5.4", effort=None))
    assert ob.openai_body(_req(model="gpt-4o-mini", max_tokens=48000))["max_completion_tokens"] == 16_384
    assert ob.openai_body(_req(model="gpt-4.1", max_tokens=64000))["max_completion_tokens"] == 32_768
    assert "response_format" not in ob.openai_body(_req(schema=None))


# ============================================================================ OpenAI over a mocked transport
def _completion(content, finish="stop", refusal=None, model="gpt-5.4-mini"):
    return {"id": "chatcmpl-1", "object": "chat.completion", "created": 1, "model": model,
            "choices": [{"index": 0, "finish_reason": finish,
                         "message": {"role": "assistant", "content": content, "refusal": refusal}}],
            "usage": {"prompt_tokens": 1000, "completion_tokens": 200, "total_tokens": 1200,
                      "prompt_tokens_details": {"cached_tokens": 600}}}


class OpenAIServer:
    """Minimal fake of the OpenAI REST API (chat completions, files, batches)."""

    def __init__(self, answer=lambda body: _completion(json.dumps(REVIEW_JSON)), batch_status="completed",
                 fail_ids=(), drop_ids=(), cancel_status="cancelled"):
        self.answer = answer
        self.batch_status = batch_status
        self.cancel_status = cancel_status
        self.fail_ids, self.drop_ids = set(fail_ids), set(drop_ids)
        self.requests, self.files, self.batches, self.cancelled = [], {}, {}, []

    def client(self):
        import openai
        return openai.AsyncOpenAI(api_key="sk-test", max_retries=0,
                                  http_client=httpx.AsyncClient(transport=httpx.MockTransport(self.handle)))

    def _batch(self, bid):
        b = self.batches[bid]
        return {"id": bid, "object": "batch", "endpoint": "/v1/chat/completions", "input_file_id": b["input"],
                "completion_window": "24h", "created_at": 1, "status": b["status"],
                "output_file_id": b.get("out"), "error_file_id": b.get("err")}

    def _finish(self, bid):
        b = self.batches[bid]
        out, err = [], []
        for line in self.files[b["input"]].decode().splitlines():
            req = json.loads(line)
            cid = req["custom_id"]
            if cid in self.drop_ids:
                continue
            if cid in self.fail_ids:
                err.append({"id": "x", "custom_id": cid, "response": {"status_code": 400, "request_id": "r",
                            "body": {"error": {"message": "bad request"}}}, "error": None})
            else:
                out.append({"id": "x", "custom_id": cid, "response": {"status_code": 200, "request_id": "r",
                            "body": self.answer(req["body"])}, "error": None})
        if out:
            b["out"] = f"file-out-{bid}"
            self.files[b["out"]] = "\n".join(json.dumps(x) for x in out).encode()
        if err:
            b["err"] = f"file-err-{bid}"
            self.files[b["err"]] = "\n".join(json.dumps(x) for x in err).encode()

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.requests.append((request.method, path))
        if path.endswith("/chat/completions"):
            return httpx.Response(200, json=self.answer(json.loads(request.content)))
        if path.endswith("/files") and request.method == "POST":
            raw = request.content
            body = raw[raw.index(b"\r\n\r\n", raw.index(b'name="file"')) + 4:]
            body = body[:body.rindex(b"\r\n--")]
            fid = f"file-in-{len(self.files)}"
            self.files[fid] = body
            return httpx.Response(200, json={"id": fid, "object": "file", "bytes": len(body), "created_at": 1,
                                             "filename": "in.jsonl", "purpose": "batch", "status": "processed"})
        if path.endswith("/batches") and request.method == "POST":
            d = json.loads(request.content)
            bid = f"batch_{len(self.batches)}"
            self.batches[bid] = {"input": d["input_file_id"], "status": "validating", "req": d}
            return httpx.Response(200, json=self._batch(bid))
        if "/batches/" in path:
            bid = path.split("/batches/")[1].split("/")[0]
            b = self.batches[bid]
            if path.endswith("/cancel"):
                self.cancelled.append(bid)
                b["status"] = "cancelling"
                return httpx.Response(200, json=self._batch(bid))
            if b["status"] == "cancelling":
                b["status"] = self.cancel_status
                self._finish(bid)
            elif b["status"] == "validating":
                b["status"] = self.batch_status
                if self.batch_status == "completed":
                    self._finish(bid)
            return httpx.Response(200, json=self._batch(bid))
        if path.endswith("/content"):
            fid = path.split("/files/")[1].split("/")[0]
            return httpx.Response(200, content=self.files[fid])
        return httpx.Response(404, json={"error": {"message": f"unknown {path}"}})

    def input_lines(self):
        return [json.loads(l) for k, v in self.files.items() if k.startswith("file-in") for l in v.decode().splitlines()]


async def test_openai_realtime_structured_output(db):
    srv = OpenAIServer()
    runner = ClaudeRunner(provider="openai", client=srv.client(), use_batch=False)
    res = await runner.run([_req(effort="low")])
    r = res["a"]
    assert r.ok and r.data["verdict"] == "worth_reading" and not r.batch
    assert r.usage == {"input_tokens": 400, "cache_read_input_tokens": 600, "output_tokens": 200, "cache_creation_input_tokens": 0}
    (row,) = _rows(db)
    assert row.model == "gpt-5.4-mini" and row.prompt_tokens == 1000 and row.completion_tokens == 200
    assert row.cost == pytest.approx((400 * 0.75 + 600 * 0.075 + 200 * 4.5) / 1e6) and row.success


async def test_openai_refusal_length_and_bad_json(db):
    answers = {"USER r": _completion(None, refusal="I can't help with that"), "USER l": _completion('{"a"', finish="length"),
               "USER j": _completion("not json"), "USER f": _completion("x", finish="content_filter")}
    srv = OpenAIServer(answer=lambda body: answers[body["messages"][-1]["content"]])
    res = await ClaudeRunner(provider="openai", client=srv.client(), use_batch=False).run(
        [_req(k) for k in ("r", "l", "j", "f")])
    assert res["r"].error == "refusal" and res["f"].error == "refusal"
    assert res["l"].error == "max_tokens" and "invalid JSON" in res["j"].error


async def test_openai_batch_one_file_per_model_and_retries_failures(db):
    srv = OpenAIServer(fail_ids={"r1"}, drop_ids={"r2"})
    reqs = [_req("k0", model="gpt-5.4"), _req("k1", model="gpt-5.4"), _req("k2", model="gpt-5.4"),
            _req("t0", model="gpt-5.4-nano", schema=vp.TRANSLATE_SCHEMA, task="translate")]
    srv.answer = lambda body: _completion(json.dumps(REVIEW_JSON if body["model"] == "gpt-5.4" else {"translations": []}))
    logs = []

    async def log(m):
        logs.append(m)
    res = await ClaudeRunner(provider="openai", client=srv.client(), use_batch=True, poll_seconds=0).run(reqs, log)
    assert all(r.ok for r in res.values())
    assert res["k0"].batch and res["t0"].batch
    assert not res["k1"].batch and not res["k2"].batch          # failed / missing -> real time once
    assert len(srv.batches) == 2                                 # one batch per model
    for b in srv.batches.values():
        assert b["req"]["endpoint"] == "/v1/chat/completions" and b["req"]["completion_window"] == "24h"
    lines = srv.input_lines()
    assert {l["url"] for l in lines} == {"/v1/chat/completions"} and {l["method"] for l in lines} == {"POST"}
    per_file = [{json.loads(l)["body"]["model"] for l in v.decode().splitlines()} for k, v in srv.files.items() if k.startswith("file-in")]
    assert sorted(per_file, key=str) == [{"gpt-5.4"}, {"gpt-5.4-nano"}]
    assert any("Retrying 2 request(s) in real time" in m for m in logs)
    rows = _rows(db)
    assert sum(r.model.endswith("(batch)") for r in rows) == 3 and len(rows) == 5
    batch_row = next(r for r in rows if r.model == "gpt-5.4 (batch)" and r.success)
    assert batch_row.cost == pytest.approx((400 * 2.5 + 600 * 0.25 + 200 * 15) / 1e6 / 2)


async def test_openai_batch_timeout_cancels_and_falls_back(db):
    srv = OpenAIServer(batch_status="in_progress", drop_ids={"r1"})
    reqs = [_req("k0"), _req("k1")]
    res = await ClaudeRunner(provider="openai", client=srv.client(), use_batch=True, poll_seconds=0,
                             max_wait_minutes=0).run(reqs)
    assert srv.cancelled == ["batch_0"]
    assert res["k0"].ok and res["k0"].batch                     # finished before the cancel: kept
    assert res["k1"].ok and not res["k1"].batch                 # never ran: real time


async def test_openai_batch_submission_failure_falls_back(db):
    srv = OpenAIServer()
    orig = srv.handle

    def broken(request):
        if request.url.path.endswith("/files"):
            return httpx.Response(500, json={"error": {"message": "files down"}})
        return orig(request)
    srv.handle = broken
    res = await ClaudeRunner(provider="openai", client=srv.client(), use_batch=True, poll_seconds=0).run([_req()])
    assert res["a"].ok and not res["a"].batch


def test_openai_client_and_runner_config(monkeypatch):
    from src.services import claude_runner as cr
    monkeypatch.setattr(cr.settings, "CHAT_PROVIDER", "openai")
    monkeypatch.setattr(cr.settings, "OPENAI_API_KEY", "sk-openai-test")
    monkeypatch.setattr(cr.settings, "OPENAI_BASE_URL", None)
    monkeypatch.setattr(cr.settings, "LLM_USE_BATCH", True)
    runner = ClaudeRunner()
    assert runner.provider == "openai" and runner.use_batch is True
    assert str(runner.client.base_url).rstrip("/") == "https://api.openai.com/v1"
    monkeypatch.setattr(cr.settings, "OPENAI_BASE_URL", "https://proxy.example.com/v1")
    assert str(make_client().base_url).rstrip("/") == "https://proxy.example.com/v1"
    assert cr.settings.chat_key_name == "OPENAI_API_KEY" and cr.settings.chat_api_key == "sk-openai-test"


# ============================================================================ Gemini request translation
def test_gemini_schema_sanitizing():
    original = copy.deepcopy(vp.DEEP_SCHEMA)
    s = gb.gemini_schema(vp.DEEP_SCHEMA)
    assert vp.DEEP_SCHEMA == original                                   # input untouched
    dumped = json.dumps(s)
    assert "additionalProperties" not in dumped
    assert s["properties"]["relevance"] == {"type": "integer", "minimum": 0, "maximum": 5}
    assert s["properties"]["verdict"]["enum"] == vp.VERDICTS            # string enums stay
    assert s["required"] == vp.DEEP_SCHEMA["required"]
    flag = s["properties"]["notes"]["items"]["properties"]["flags"]["items"]
    assert flag["properties"]["kind"]["enum"] == ["questionable", "big_claim"] and "additionalProperties" not in flag
    r = gb.gemini_schema(vp.REVIEW_SCHEMA)
    assert r["properties"]["main_company"] == {"type": ["string", "null"]}   # nullable type array kept
    odd = gb.gemini_schema({"type": "integer", "enum": [1, 3, 7], "default": 1, "minLength": 2, "$schema": "x"})
    assert odd == {"type": "integer", "enum": [1, 3, 7]}                  # non-contiguous: enum kept, unknown keys dropped
    for name, schema in ALL_SCHEMAS.items():
        assert "additionalProperties" not in json.dumps(gb.gemini_schema(schema)), name


def test_gemini_config_and_rest_request():
    cfg = gb.gemini_config(_req(model="gemini-3.1-pro-preview", effort="low", max_tokens=100_000))
    assert cfg["system_instruction"] == "SYS" and cfg["max_output_tokens"] == gb.MAX_OUTPUT_TOKENS
    assert cfg["response_mime_type"] == "application/json" and "additionalProperties" not in json.dumps(cfg["response_json_schema"])
    assert cfg["thinking_config"] == {"thinking_level": "LOW"}
    assert gb.thinking_config("gemini-2.5-flash", "low") == {"thinking_budget": 1024}
    assert gb.thinking_config("gemini-3-flash-preview", None) is None
    assert "response_mime_type" not in gb.gemini_config(_req(model="gemini-3-flash-preview", schema=None))
    rest = gb.gemini_rest_request(_req(model="gemini-2.5-flash", effort="low"))
    assert rest["contents"] == [{"role": "user", "parts": [{"text": "USER a"}]}]
    assert rest["systemInstruction"] == {"parts": [{"text": "SYS"}]}
    g = rest["generationConfig"]
    assert g["responseMimeType"] == "application/json" and g["maxOutputTokens"] == 16000
    assert g["thinkingConfig"] == {"thinkingBudget": 1024} and g["responseJsonSchema"]["properties"]["relevance"]["maximum"] == 5
    # the SDK accepts the config as-is
    from google.genai import types
    types.GenerateContentConfig(**cfg)


# ============================================================================ Gemini over a mocked transport
def _gresp(text, finish="STOP", prompt=1000, cached=400, out=150, thoughts=50):
    return {"candidates": [{"content": {"role": "model", "parts": [{"text": "thinking...", "thought": True}, {"text": text}]},
                            "finishReason": finish}],
            "usageMetadata": {"promptTokenCount": prompt, "cachedContentTokenCount": cached,
                              "candidatesTokenCount": out, "thoughtsTokenCount": thoughts}}


class GeminiServer:
    """
    Minimal fake of the Gemini REST API (generateContent, batchGenerateContent from an uploaded JSONL file,
    batches.get/cancel). files.upload / download are replaced on the client (the resumable upload is not mocked).
    """

    def __init__(self, answer=lambda req: _gresp(json.dumps(REVIEW_JSON)), state="BATCH_STATE_SUCCEEDED",
                 fail_keys=(), drop_keys=()):
        self.answer, self.state = answer, state
        self.fail_keys, self.drop_keys = set(fail_keys), set(drop_keys)
        self.calls, self.jobs, self.cancelled, self.files = [], {}, [], {}

    def client(self):
        from google import genai
        from google.genai import types
        client = genai.Client(api_key="g-test", http_options=types.HttpOptions(
            httpx_async_client=httpx.AsyncClient(transport=httpx.MockTransport(self.handle))))

        async def upload(file, config):
            name = f"files/in{len(self.files)}"
            self.files[name] = file.read()
            return SimpleNamespace(name=name)

        async def download(file):
            return self.files[file]
        client.aio._files = SimpleNamespace(upload=upload, download=download)
        assert client.aio.files.upload is upload
        return client

    def _job(self, name):
        j = self.jobs[name]
        meta = {"name": name, "state": j["state"], "model": j["model"]}
        if j["state"] in ("BATCH_STATE_SUCCEEDED", "BATCH_STATE_CANCELLED"):
            out = []
            for req in j["requests"]:
                key = req["key"]
                if key in self.drop_keys:
                    continue
                if key in self.fail_keys:
                    out.append({"key": key, "error": {"code": 400, "message": "bad"}})
                else:
                    out.append({"key": key, "response": self.answer(req["request"])})
            result = name.replace("batches/", "files/out-")
            self.files[result] = "\n".join(json.dumps(x, ensure_ascii=False) for x in out).encode()
            meta["output"] = {"responsesFile": result}
        return {"name": name, "metadata": meta, "done": j["state"] != "BATCH_STATE_RUNNING"}

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        body = json.loads(request.content) if request.content else {}
        self.calls.append((request.method, path, body))
        if path.endswith(":generateContent"):
            return httpx.Response(200, json=self.answer(body))
        if path.endswith(":batchGenerateContent"):
            name = f"batches/job{len(self.jobs)}"
            model = path.split("/models/")[1].split(":")[0]
            self.jobs[name] = {"state": "BATCH_STATE_PENDING", "model": model,
                               "requests": [json.loads(x) for x in
                                            self.files[body["batch"]["inputConfig"]["fileName"]].decode().split("\n") if x]}
            return httpx.Response(200, json=self._job(name))
        if "/batches/" in path:
            name = "batches/" + path.split("/batches/")[1].split(":")[0]
            j = self.jobs[name]
            if path.endswith(":cancel"):
                self.cancelled.append(name)
                j["state"] = "BATCH_STATE_CANCELLED"
                return httpx.Response(200, json={})
            if j["state"] == "BATCH_STATE_PENDING":
                j["state"] = self.state
            return httpx.Response(200, json=self._job(name))
        return httpx.Response(404, json={"error": {"code": 404, "message": path}})


async def test_gemini_realtime_structured_output(db):
    srv = GeminiServer()
    res = await ClaudeRunner(provider="gemini", client=srv.client(), use_batch=False).run(
        [_req(model="gemini-3.1-flash-lite", effort="low")])
    r = res["a"]
    assert r.ok and r.data == REVIEW_JSON and not r.batch
    assert r.usage == {"input_tokens": 600, "cache_read_input_tokens": 400, "output_tokens": 200, "cache_creation_input_tokens": 0}
    _, path, body = srv.calls[0]
    assert path.endswith("/models/gemini-3.1-flash-lite:generateContent")
    assert body["systemInstruction"]["parts"][0]["text"] == "SYS"
    g = body["generationConfig"]
    assert g["responseMimeType"] == "application/json" and g["maxOutputTokens"] == 16000
    assert "additionalProperties" not in json.dumps(g["responseJsonSchema"]) and "thinkingConfig" in g
    (row,) = _rows(db)
    assert row.model == "gemini-3.1-flash-lite" and row.prompt_tokens == 1000 and row.completion_tokens == 200
    assert row.cost == pytest.approx((600 * 0.25 + 400 * 0.025 + 200 * 1.5) / 1e6)


async def test_gemini_finish_reasons(db):
    answers = {"USER m": _gresp('{"a"', finish="MAX_TOKENS"), "USER s": _gresp("", finish="SAFETY"),
               "USER b": {"promptFeedback": {"blockReason": "SAFETY"}}, "USER j": _gresp("nope")}
    srv = GeminiServer(answer=lambda body: answers[body["contents"][0]["parts"][0]["text"]])
    res = await ClaudeRunner(provider="gemini", client=srv.client(), use_batch=False).run(
        [_req(k, model="gemini-3-flash-preview") for k in ("m", "s", "b", "j")])
    assert res["m"].error == "max_tokens" and res["s"].error == "refusal" and res["b"].error == "refusal"
    assert "invalid JSON" in res["j"].error


async def test_gemini_batch_per_model_with_retry(db):
    srv = GeminiServer(fail_keys={"r1"}, drop_keys={"r2"})
    reqs = [_req("k0", model="gemini-3.1-pro-preview"), _req("k1", model="gemini-3.1-pro-preview"),
            _req("k2", model="gemini-3.1-pro-preview"), _req("t0", model="gemini-3.1-flash-lite", task="translate")]
    logs = []

    async def log(m):
        logs.append(m)
    res = await ClaudeRunner(provider="gemini", client=srv.client(), use_batch=True, poll_seconds=0).run(reqs, log)
    failures = next(m for m in logs if "Batch failures" in m)
    assert "2x" in failures and "gemini-3.1-pro-preview" in failures
    assert "batch error" in failures and "no result returned" in failures
    assert all(r.ok for r in res.values())
    assert res["k0"].batch and res["t0"].batch and not res["k1"].batch and not res["k2"].batch
    assert sorted(j["model"] for j in srv.jobs.values()) == ["gemini-3.1-flash-lite", "gemini-3.1-pro-preview"]
    sent = srv.jobs["batches/job0"]["requests"][0]
    assert sent["key"] == "r0" and sent["request"]["systemInstruction"]["parts"][0]["text"] == "SYS"
    assert sent["request"]["generationConfig"]["responseMimeType"] == "application/json"
    rows = _rows(db)
    # k0, t0 and the failed k1 come back from the batch (the failure is logged too); k1, k2 then run in real time
    assert sum(r.model.endswith("(batch)") for r in rows) == 3 and len(rows) == 5
    b = next(r for r in rows if r.model == "gemini-3.1-pro-preview (batch)" and r.success)
    assert b.cost == pytest.approx((600 * 2 + 400 * 0.2 + 200 * 12) / 1e6 / 2)


async def test_gemini_batch_timeout_cancels_and_falls_back(db):
    srv = GeminiServer(state="BATCH_STATE_RUNNING", drop_keys={"r1"})
    res = await ClaudeRunner(provider="gemini", client=srv.client(), use_batch=True, poll_seconds=0,
                             max_wait_minutes=0).run([_req("k0", model="gemini-3-flash-preview"),
                                                      _req("k1", model="gemini-3-flash-preview")])
    assert srv.cancelled == ["batches/job0"]
    assert res["k0"].ok and res["k0"].batch and res["k1"].ok and not res["k1"].batch


class _FakeGeminiFiles:
    """Gemini client stand-in for the JSONL-file batch path (the SDK's resumable upload is not mocked)."""

    def __init__(self, out_lines):
        self.uploaded, self.out_lines, self.created = None, out_lines, []
        outer = self

        async def upload(file, config):
            outer.uploaded = (file.read().decode(), config)
            return SimpleNamespace(name="files/in-1")

        async def download(file):
            assert file == "files/out-1"
            return ("\n".join(json.dumps(x, ensure_ascii=False) for x in outer.out_lines(outer)) + "\n").encode()

        async def create(model, src, config):
            outer.created.append((model, src, config))
            return SimpleNamespace(name="batches/f1")

        async def get(name):
            return SimpleNamespace(name=name, state=SimpleNamespace(value="JOB_STATE_SUCCEEDED"),
                                   dest=SimpleNamespace(file_name="files/out-1", inlined_responses=None))

        async def cancel(name):
            raise AssertionError("not expected")

        async def generate_content(model, contents, config):
            return _gresp(json.dumps(REVIEW_JSON))
        self.aio = SimpleNamespace(files=SimpleNamespace(upload=upload, download=download),
                                   batches=SimpleNamespace(create=create, get=get, cancel=cancel),
                                   models=SimpleNamespace(generate_content=generate_content))


async def test_gemini_batch_is_submitted_as_a_jsonl_file(db):
    def out_lines(fake):
        lines = [json.loads(l) for l in fake.uploaded[0].splitlines()]
        # a raw U+2028 inside a result line must not split it
        return [{"key": lines[0]["key"], "response": _gresp(json.dumps(REVIEW_JSON)), "note": "a\u2028b"},
                {"key": lines[1]["key"], "error": {"code": 13, "message": "internal"}}]
    fake = _FakeGeminiFiles(out_lines)
    res = await ClaudeRunner(provider="gemini", client=fake, use_batch=True, poll_seconds=0).run(
        [_req("k0", model="gemini-2.5-flash", effort="low"), _req("k1", model="gemini-2.5-flash")])
    assert res["k0"].ok and res["k0"].batch and res["k1"].ok and not res["k1"].batch
    text, cfg = fake.uploaded
    assert cfg["mime_type"] == "jsonl"
    first = json.loads(text.splitlines()[0])
    assert first["key"] == "r0" and first["request"]["generationConfig"]["thinkingConfig"] == {"thinkingBudget": 1024}
    assert "additionalProperties" not in text
    assert fake.created == [("gemini-2.5-flash", "files/in-1", {"display_name": "paper-agent-score_stage2"})]


def test_gemini_client_and_runner_config(monkeypatch):
    from src.services import claude_runner as cr
    monkeypatch.setattr(cr.settings, "CHAT_PROVIDER", "gemini")
    monkeypatch.setattr(cr.settings, "GEMINI_API_KEY", "g-key")
    monkeypatch.setattr(cr.settings, "LLM_USE_BATCH", True)
    runner = ClaudeRunner()
    from google import genai
    assert isinstance(runner.client, genai.Client) and runner.use_batch is True
    assert cr.settings.chat_key_name == "GEMINI_API_KEY" and cr.settings.chat_api_key == "g-key"
    assert cr.settings.chat_supports_batch
    monkeypatch.setattr(cr.settings, "CHAT_PROVIDER", "openrouter")
    assert not cr.settings.chat_supports_batch


# ============================================================================ malformed answers, per-model batch
def test_finish_text_rejects_non_object_json_for_object_schema():
    from src.services.claude_runner import ClaudeResult, finish_text
    req = _req(schema=vp.TRANSLATE_SCHEMA)
    r = finish_text(req, ClaudeResult(key="a"), '[{"id": "u1", "zh": "x"}]')
    assert r.data is None and r.error == "expected JSON object, got list" and not r.ok
    r = finish_text(req, ClaudeResult(key="a"), '"just a string"')
    assert r.data is None and r.error == "expected JSON object, got str"
    r = finish_text(req, ClaudeResult(key="a"), '{"translations": []}')
    assert r.ok and r.data == {"translations": []}
    # a non-object schema accepts whatever parses
    r = finish_text(_req(schema={"type": "array"}), ClaudeResult(key="a"), "[1, 2]")
    assert r.ok and r.data == [1, 2]


async def test_gemini_top_level_array_is_an_error_not_data(db):
    srv = GeminiServer(answer=lambda body: _gresp('[{"id": "u1", "zh": "x"}]'))
    res = await ClaudeRunner(provider="gemini", client=srv.client(), use_batch=False).run(
        [_req(model="gemini-3.1-flash-lite", schema=vp.TRANSLATE_SCHEMA)])
    assert res["a"].data is None and res["a"].error == "expected JSON object, got list"


def test_translations_tolerates_dict_list_and_malformed_items():
    from src.services.claude_runner import ClaudeResult
    ok = lambda data: ClaudeResult(key="t", data=data, text="")
    good = [{"id": "u1", "zh": "一"}, {"id": "u2", "zh": "二"}]
    assert vp._translations(ok({"translations": good})) == {"u1": "一", "u2": "二"}
    assert vp._translations(ok(good)) == {"u1": "一", "u2": "二"}            # bare list
    messy = [{"id": "u1", "zh": "一"}, "junk", None, 3, ["u2", "二"], {"id": "u3"}, {"zh": "四"},
             {"id": "", "zh": "空"}, {"id": "u5", "zh": None}, {"id": 6, "zh": "六"}]
    assert vp._translations(ok({"translations": messy})) == {"u1": "一"}
    assert vp._translations(ok(messy)) == {"u1": "一"}
    for bad in ({"translations": None}, {"translations": "x"}, {"translations": {"id": "u1"}}, {}, "text", 7, []):
        assert vp._translations(ok(bad)) == {}
    assert vp._translations(None) == {}
    assert vp._translations(ClaudeResult(key="t", error="boom")) == {}


def test_apply_stages_reject_non_dict_and_skip_malformed_items(monkeypatch):
    saved, added = [], []
    monkeypatch.setattr(vp, "_save", lambda p, **f: saved.append(f))
    monkeypatch.setattr(vp, "_upsert_reading", lambda pid, **f: saved.append(f))
    monkeypatch.setattr(vp.project_service, "add_papers", lambda name, ids, **kw: added.append(name))
    p = SimpleNamespace(id="2612.00001", score_reason=None, summary_personalized=None)
    for fn, args in ((vp._apply_screen, ("m", set())), (vp._apply_review, (None, "m", {}))):
        for bad in ([{"relevance": 5}], "x", None):
            with pytest.raises(ValueError, match="expected JSON object"):
                fn(p, bad, *args)
    assert not saved
    d = {"relevance": 4, "matched_projects": ["Alpha", 3, None], "one_line_reason": "r"}
    vp._apply_screen(p, d, "m", set())
    assert d["matched_projects"] == ["Alpha"]
    d = {**REVIEW_JSON, "project_matches": ["Alpha", None, {"project": "Alpha", "relevant": True, "reason": "r"},
                                            {"project": ["Alpha"], "relevant": True}]}
    vp._apply_review(p, d, None, "m", {"Alpha": 0.9})
    assert added == ["Alpha"]
    deep = {"verdict": "worth_reading", "relevance": 5, "novelty": 4, "evidence": 4, "reusability": 4,
            "one_line_reason": "r", "tldr": ["not", "text"],
            "notes": ["junk", {"id": "u1", "flags": ["bad", {"id": "u1", "span": "hello"}]}, {"id": "u2", "flags": "x"}]}
    out = vp._apply_deep(p, deep, [{"id": "u1", "text": "hello world"}], {}, "m", True, False, 85)
    assert out["verdict"] == "worth_reading"
    notes = json.loads(saved[-1]["notes"])
    assert notes == [{"id": "u1", "flags": [{"id": "u1", "span": "hello", "verified": True}]}, {"id": "u2", "flags": []}]


async def test_gemini_failed_job_reports_its_error():
    b = gb.GeminiBackend(client=None)
    b._cids["batches/x"] = ["r0"]
    job = SimpleNamespace(name="batches/x", dest=None, error=SimpleNamespace(code=8, message="quota", details=None))
    out = [x async for x in b.results(job, {"r0": _req("k0", model="gemini-4-hydrogen")})]
    assert [(cid, r.error) for cid, r in out] == [("r0", "batch error: 8 quota")]


def test_gemini_batch_capability_per_model(monkeypatch):
    b = gb.GeminiBackend(client=None)
    assert b.supports_batch_for("gemini-4-neon")
    monkeypatch.setattr(gb, "BATCH_UNSUPPORTED_MODELS", {"gemini-4-neon"})
    b = gb.GeminiBackend(client=None)
    assert not b.supports_batch_for("gemini-4-neon") and not b.supports_batch_for("models/gemini-4-neon")
    assert b.supports_batch_for("gemini-3.1-flash-lite") and b.supports_batch_for("gemini-4-hydrogen")
    assert ob.OpenAIBackend(client=None).supports_batch_for("gpt-5.4-mini")


async def test_mixed_models_batch_and_realtime_side_by_side(db, monkeypatch):
    monkeypatch.setattr(gb, "BATCH_UNSUPPORTED_MODELS", {"gemini-4-neon"})
    srv = GeminiServer()
    logs = []

    async def log(m):
        logs.append(m)
    reqs = [_req("deep0", model="gemini-4-neon", task="summary"), _req("deep1", model="gemini-4-neon", task="summary"),
            _req("tr0", model="gemini-3.1-flash-lite", task="translate"),
            _req("tr1", model="gemini-3.1-flash-lite", task="translate")]
    res = await ClaudeRunner(provider="gemini", client=srv.client(), use_batch=True, poll_seconds=0).run(
        reqs, log, batch=True)
    assert set(res) == {"deep0", "deep1", "tr0", "tr1"} and all(r.ok for r in res.values())
    assert not res["deep0"].batch and not res["deep1"].batch and res["tr0"].batch and res["tr1"].batch
    # only flash-lite went to the Batch API; neon went straight to generateContent, never retried
    assert [j["model"] for j in srv.jobs.values()] == ["gemini-3.1-flash-lite"]
    realtime = [path for _, path, _ in srv.calls if path.endswith(":generateContent")]
    assert len(realtime) == 2 and all(p.endswith("/models/gemini-4-neon:generateContent") for p in realtime)
    assert not any("Retrying" in m for m in logs)
    assert any("gemini-4-neon" in m and "real time" in m for m in logs)
    rows = _rows(db)
    assert sorted(r.model for r in rows) == ["gemini-3.1-flash-lite (batch)"] * 2 + ["gemini-4-neon"] * 2


async def test_only_unbatchable_models_skip_the_batch_api(db, monkeypatch):
    monkeypatch.setattr(gb, "BATCH_UNSUPPORTED_MODELS", {"gemini-4-neon"})
    srv = GeminiServer()
    res = await ClaudeRunner(provider="gemini", client=srv.client(), use_batch=True, poll_seconds=0).run(
        [_req("d", model="gemini-4-neon")])
    assert res["d"].ok and not res["d"].batch and not srv.jobs


# ============================================================================ settings
def test_settings_schema_has_new_providers_and_keys():
    from src.services.settings_service import SCHEMA_BY_KEY, SECRET_KEYS
    assert SCHEMA_BY_KEY["CHAT_PROVIDER"].options == ["anthropic", "openrouter", "openai", "gemini"]
    assert {"OPENAI_API_KEY", "GEMINI_API_KEY", "ANTHROPIC_API_KEY", "OPENROUTER_API_KEY"} <= set(SECRET_KEYS)
    assert SCHEMA_BY_KEY["OPENAI_BASE_URL"].type == "str"


def test_settings_update_provider_keys_and_validation(env_file):
    from src.config import settings as s
    from src.services.settings_service import describe_settings, update_settings
    echo, _ = update_settings({"CHAT_PROVIDER": "gemini", "GEMINI_API_KEY": "AIza-secret-9876",
                               "OPENAI_API_KEY": "sk-proj-secret-5555", "OPENAI_BASE_URL": ""})
    assert echo["GEMINI_API_KEY"] == "(updated)" and s.CHAT_PROVIDER == "gemini" and s.chat_api_key == "AIza-secret-9876"
    text = env_file.read_text()
    assert 'CHAT_PROVIDER="gemini"' in text and 'GEMINI_API_KEY="AIza-secret-9876"' in text
    d = describe_settings()
    f = {x["key"]: x for x in d["fields"]}
    assert f["GEMINI_API_KEY"]["value"] is None and f["GEMINI_API_KEY"]["hint"] == "…9876"
    assert d["provider"]["chat"] == "gemini" and d["provider"]["chat_key_name"] == "GEMINI_API_KEY" and d["provider"]["chat_batch"]
    with pytest.raises(ValueError):
        update_settings({"CHAT_PROVIDER": "mistral"})
    with pytest.raises(ValueError):
        update_settings({"OPENAI_BASE_URL": "api.openai.com"})
    update_settings({"OPENAI_BASE_URL": "https://proxy.example.com/v1"})
    assert s.OPENAI_BASE_URL == "https://proxy.example.com/v1"


def test_models_follow_the_provider(env_file, monkeypatch):
    from src.config import settings as s
    from src.services.settings_service import get_llm_config, llm_defaults, stale_model_warnings, update_llm_config
    monkeypatch.setattr(s, "CHAT_PROVIDER", "openai")
    for k, v in (("LLM_MODEL_STAGE1", "claude-haiku-5-5"), ("LLM_MODEL_STAGE2", "gpt-4.1"),
                 ("LLM_MODEL_SUMMARY", "gpt-5.5"), ("LLM_MODEL_TRANSLATE", "gemini-3.1-flash-lite")):
        monkeypatch.setattr(s, k, v)
    cfg = get_llm_config()
    assert (cfg.stage1_model, cfg.stage2_model, cfg.summary_model, cfg.translate_model) == \
        ("gpt-5.4-nano", "gpt-4.1", "gpt-5.5", "gpt-5.4-nano")
    w = stale_model_warnings()
    assert len(w) == 2 and any("LLM_MODEL_STAGE1" in x and "OpenAI" in x for x in w)
    cfg, _ = update_llm_config(stage1_model="o4-mini")
    assert cfg.stage1_model == "o4-mini"
    with pytest.raises(ValueError):
        update_llm_config(summary_model="claude-sonnet-5-5")
    monkeypatch.setattr(s, "CHAT_PROVIDER", "gemini")
    assert get_llm_config().summary_model == "gemini-3.1-pro-preview"
    with pytest.raises(ValueError):
        update_llm_config(summary_model="gpt-5.4")
    assert update_llm_config(summary_model="gemini-2.5-pro")[0].summary_model == "gemini-2.5-pro"
    assert llm_defaults("gemini")["stage1"] == "gemini-3.1-flash-lite" and llm_defaults("anthropic")["stage1"] == "claude-haiku-5-5"
    monkeypatch.setattr(s, "CHAT_PROVIDER", "openrouter")
    assert get_llm_config().stage1_model == "claude-haiku-5-5"     # Claude ids again


def test_models_endpoint_per_provider(client):
    r = client.get("/api/claude/models", params={"provider": "gemini"})
    assert r.status_code == 200
    d = r.json()
    ids = {m["id"] for m in d["models"]}
    assert d["provider"] == "gemini" and "gemini-3.1-pro-preview" in ids and not any(i.startswith("gpt") for i in ids)
    assert set(d["by_provider"]) == {"anthropic", "openrouter", "openai", "gemini"}
    assert d["defaults"]["openai"]["summary"] == "gpt-5.4"
    assert all("cache_read_price_per_m" in m for m in d["by_provider"]["openai"])
    assert client.get("/api/claude/models", params={"provider": "nope"}).status_code == 400
    assert client.get("/api/claude/models").json()["models"]       # default: the configured provider


# ============================================================================ budget
def test_budget_is_separate_per_model_family(db, monkeypatch):
    for k, v in (("CLAUDE_MONTHLY_BUDGET", 10), ("OPENAI_MONTHLY_BUDGET", 5), ("GEMINI_MONTHLY_BUDGET", 4)):
        monkeypatch.setattr(claude_budget.settings, k, v)
    with Session(db) as s:
        s.add(LLMUsage(task="score_stage1", model="claude-haiku-5-5 (batch)", cost=1.0))
        s.add(LLMUsage(task="score_stage2", model="gpt-5.4-mini (batch)", cost=2.0))
        s.add(LLMUsage(task="summarize", model="gemini-3.1-pro-preview", cost=3.0))
        s.add(LLMUsage(task="translate", model="o4-mini", cost=0.5))
        s.add(LLMUsage(task="hot_chatter", model="claude-sonnet-5-5 (openrouter)", cost=0.25))
        s.add(LLMUsage(task="embed", model="voyageai/voyage-4", cost=7.0))            # embeddings: separate key
        s.add(LLMUsage(task="embed", model="gpt-embedding", cost=7.0))
        s.add(LLMUsage(task="score_stage1", model="deepseek/deepseek-v4-flash", cost=9.0))  # old OpenRouter setup
        s.add(LLMUsage(task="score_stage1", model="gpt-5.4", cost=100.0, created_at=datetime(2020, 1, 1)))  # old cycle
        s.commit()
    expected = {"anthropic": ("claude", 1.25, 8.75), "openrouter": ("claude", 1.25, 8.75),
                "openai": ("openai", 2.5, 2.5), "gemini": ("gemini", 3.0, 1.0)}
    for provider, (family, spent, remaining) in expected.items():
        monkeypatch.setattr(claude_budget.settings, "CHAT_PROVIDER", provider)
        st = claude_budget.status()
        assert st["family"] == family and st["provider"] == provider
        assert st["spent"] == pytest.approx(spent) and st["remaining"] == pytest.approx(remaining)
        assert claude_budget.affordable("deep", 1000) == int(st["remaining"] // claude_budget.EST["deep"])
        assert {f: v["spent"] for f, v in st["families"].items()} == pytest.approx({"claude": 1.25, "openai": 2.5, "gemini": 3.0})
