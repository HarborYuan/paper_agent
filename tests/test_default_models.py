"""
Per-provider default model sets (screen / review / deep read / translate): every default is in the
provider's catalog, has a price, keeps explicit same-family settings, and builds valid request bodies.
Offline only: no client is created and nothing is sent.
"""
import json

import pytest

from src.config import settings as s
from src.services import gemini_backend as gb, llm_pricing, openai_backend as ob, verdict_pipeline as vp
from src.services.claude_runner import ClaudeRequest, openrouter_model_id
from src.services.settings_service import MODEL_KEYS, get_llm_config, llm_defaults

CLAUDE_SET = {"stage1": "claude-haiku-5-5", "stage2": "claude-haiku-5-5",
              "summary": "claude-sonnet-5-6", "translate": "claude-haiku-5-5"}
EXPECTED = {
    "anthropic": CLAUDE_SET,
    "openrouter": CLAUDE_SET,
    "openai": {"stage1": "gpt-6-luna", "stage2": "gpt-6-luna", "summary": "gpt-6.1-terra", "translate": "gpt-6-luna"},
    "gemini": {"stage1": "gemini-3.1-flash-lite", "stage2": "gemini-3.5-flash-lite",
               "summary": "gemini-4-hydrogen", "translate": "gemini-3.1-flash-lite"},
}
CFG_FIELDS = {"stage1": "stage1_model", "stage2": "stage2_model", "summary": "summary_model", "translate": "translate_model"}
# Hard-coded list prices (input, output, cache read) per 1M tokens, independent of the code under test.
EXPECTED_PRICES = {
    "claude-haiku-5-5": (0.10, 0.50, 0.01),
    "claude-sonnet-5-6": (2.00, 10.00, 0.10),
    "gpt-6-luna": (0.10, 0.50, 0.01),
    "gpt-6.1-terra": (1.00, 5.00, 0.05),
    "gemini-3.1-flash-lite": (0.25, 1.50, 0.025),
    "gemini-3.5-flash-lite": (0.30, 2.50, 0.03),
    "gemini-4-hydrogen": (1.50, 7.50, 0.075),
}
# A same-family model that is not a default, per family.
EXPLICIT = {"anthropic": "claude-opus-5-5", "openai": "gpt-5.5", "gemini": "gemini-4-neon"}


def _req(model, schema=vp.REVIEW_SCHEMA, effort="low", max_tokens=16000):
    return ClaudeRequest(key="k", task="score_stage2", model=model, system="SYS", user="USER", schema=schema,
                         effort=effort, max_tokens=max_tokens, paper_id="2612.00001")


def test_provider_list_is_covered():
    assert set(EXPECTED) == set(llm_pricing.PROVIDERS)
    assert {m for d in EXPECTED.values() for m in d.values()} == set(EXPECTED_PRICES)


@pytest.mark.parametrize("provider", list(EXPECTED))
def test_llm_defaults_per_provider(provider):
    assert llm_defaults(provider) == EXPECTED[provider]


@pytest.mark.parametrize("provider", list(EXPECTED))
def test_defaults_are_in_catalog_and_priced(provider):
    ids = {m["id"]: m for m in llm_pricing.catalog(provider)}
    u = {"input_tokens": 10_000, "cache_read_input_tokens": 2_000, "output_tokens": 1_000}
    for model in set(EXPECTED[provider].values()):
        assert model in ids, model
        assert llm_pricing.model_family(model) == llm_pricing.provider_family(provider), model
        p_in, p_out, p_cr = EXPECTED_PRICES[model]
        assert llm_pricing.price_for(model) == (p_in, p_out, p_cr), model
        entry = ids[model]
        assert (entry["prompt_price_per_m"], entry["completion_price_per_m"], entry["cache_read_price_per_m"]) == \
            (p_in, p_out, p_cr), model
        cost = llm_pricing.estimate_cost(model, u)
        assert cost == pytest.approx((10_000 * p_in + 2_000 * p_cr + 1_000 * p_out) / 1e6), model
        assert llm_pricing.estimate_cost(model, u, batch=True) == pytest.approx(cost / 2), model


def test_new_claude_sonnet_price_and_name():
    assert llm_pricing.CLAUDE_PRICES["claude-sonnet-5-6"] == (2.00, 10.00, 0.10)
    assert llm_pricing.MODEL_NAMES["claude-sonnet-5-6"] == "Claude Sonnet 5.6"
    entry = next(m for m in llm_pricing.catalog("anthropic") if m["id"] == "claude-sonnet-5-6")
    assert entry["name"] == "Claude Sonnet 5.6" and entry["prompt_price_per_m"] == 2.00
    u = {"input_tokens": 1_000_000, "output_tokens": 1_000_000, "cache_creation_input_tokens": 1_000_000,
         "cache_read_input_tokens": 1_000_000}
    assert llm_pricing.estimate_cost("claude-sonnet-5-6", u) == pytest.approx(2 + 10 + 2 * 1.25 + 0.10)


@pytest.mark.parametrize("provider", list(EXPECTED))
def test_explicit_same_family_model_is_kept(provider, monkeypatch):
    monkeypatch.setattr(s, "CHAT_PROVIDER", provider)
    explicit = EXPLICIT[llm_pricing.provider_family(provider)]
    for key in MODEL_KEYS:
        monkeypatch.setattr(s, key, explicit)
    cfg = get_llm_config()
    assert all(getattr(cfg, f) == explicit for f in CFG_FIELDS.values())


@pytest.mark.parametrize("provider", list(EXPECTED))
def test_cross_family_or_empty_falls_back_to_new_defaults(provider, monkeypatch):
    monkeypatch.setattr(s, "CHAT_PROVIDER", provider)
    other = {"anthropic": "gpt-6-luna", "openai": "gemini-4-hydrogen", "gemini": "claude-sonnet-5-6"}
    monkeypatch.setattr(s, "LLM_MODEL_STAGE1", other[llm_pricing.provider_family(provider)])
    monkeypatch.setattr(s, "LLM_MODEL_STAGE2", "deepseek/deepseek-v4-flash")    # old OpenRouter id
    monkeypatch.setattr(s, "LLM_MODEL_SUMMARY", "")
    monkeypatch.setattr(s, "LLM_MODEL_TRANSLATE", other[llm_pricing.provider_family(provider)])
    cfg = get_llm_config()
    assert {k: getattr(cfg, f) for k, f in CFG_FIELDS.items()} == EXPECTED[provider]


def test_openrouter_id_for_new_sonnet():
    assert openrouter_model_id("claude-sonnet-5-6") == "anthropic/claude-sonnet-5.6"
    assert openrouter_model_id("claude-haiku-5-5") == "anthropic/claude-haiku-5.5"


@pytest.mark.parametrize("model", ["gpt-6-luna", "gpt-6.1-terra"])
def test_openai_body_for_new_defaults(model):
    body = ob.openai_body(_req(model))
    assert body["model"] == model and body["reasoning_effort"] == "low"
    assert body["max_completion_tokens"] == 16000 and "max_tokens" not in body
    rf = body["response_format"]
    assert rf["type"] == "json_schema" and rf["json_schema"]["strict"] is True
    assert ob.openai_body(_req(model, effort="max"))["reasoning_effort"] == "high"
    assert ob.openai_body(_req(model, max_tokens=200_000))["max_completion_tokens"] == 128_000
    for schema in (vp.REVIEW_SCHEMA, vp.DEEP_SCHEMA):          # review / deep read send no effort
        body = ob.openai_body(_req(model, schema=schema, effort=None, max_tokens=48000))
        assert "reasoning_effort" not in body and body["max_completion_tokens"] == 48000
        assert body["response_format"]["json_schema"]["strict"] is True
        assert body["response_format"]["json_schema"]["schema"] is schema


@pytest.mark.parametrize("model", ["gemini-3.1-flash-lite", "gemini-3.5-flash-lite", "gemini-4-hydrogen"])
def test_gemini_rest_request_for_new_defaults(model):
    body = gb.gemini_rest_request(_req(model, max_tokens=100_000))
    line = json.loads(json.dumps({"key": "k", "request": body}))    # one JSONL batch line
    req = line["request"]
    assert req["contents"] == [{"role": "user", "parts": [{"text": "USER"}]}]
    assert req["systemInstruction"] == {"parts": [{"text": "SYS"}]}
    gen = req["generationConfig"]
    assert gen["maxOutputTokens"] == gb.MAX_OUTPUT_TOKENS and gen["responseMimeType"] == "application/json"
    assert gen["thinkingConfig"] == {"thinkingLevel": "LOW"} and gen["responseJsonSchema"]["type"] == "object"
    for schema in (vp.REVIEW_SCHEMA, vp.DEEP_SCHEMA):          # review / deep read send no effort
        body = gb.gemini_rest_request(_req(model, schema=schema, effort=None, max_tokens=48000))
        line = json.loads(json.dumps({"key": "k", "request": body}))
        assert line["request"] == body                            # JSONL round trip is lossless
        gen = line["request"]["generationConfig"]
        assert "thinkingConfig" not in gen and gen["maxOutputTokens"] == 48000
        assert gen["responseMimeType"] == "application/json" and gen["responseJsonSchema"]["type"] == "object"
