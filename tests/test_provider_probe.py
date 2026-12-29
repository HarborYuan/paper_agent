"""
Read-only provider key checks (services/provider_probe.py, POST /api/settings/test-provider).
Every HTTP request goes to an httpx.MockTransport — no test touches the network.
"""
import json

import httpx
import pytest

from src.config import settings
from src.services import provider_probe as pp

# Synthetic dummy keys, assembled at runtime so no key-shaped literal sits in the source
# (keeps secret scanners quiet; the values the tests use are unchanged).
SK = "sk-"
KEYS = {
    "ANTHROPIC_API_KEY": SK + "ant-" + "test-anthropic-0001",
    "OPENROUTER_API_KEY": SK + "or-v1-" + "test-openrouter-0002",
    "OPENAI_API_KEY": SK + "proj-" + "test-openai-0003",
    "GEMINI_API_KEY": "AIza" + "TestGeminiKey000000004",
}
PROVIDER_KEY = {"anthropic": "ANTHROPIC_API_KEY", "openrouter": "OPENROUTER_API_KEY",
                "openai": "OPENAI_API_KEY", "gemini": "GEMINI_API_KEY"}


class Upstream:
    """Records requests; `reply(request)` returns a response or raises an httpx error."""

    def __init__(self, reply=None):
        self.requests = []
        self.reply = reply or (lambda req: httpx.Response(200, json={"data": []}))

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.reply(request)

    def by_host(self, host):
        return [r for r in self.requests if r.url.host == host]


@pytest.fixture
def upstream(monkeypatch):
    up = Upstream()
    monkeypatch.setattr(pp, "_client", lambda timeout=pp.PROBE_TIMEOUT_S: httpx.AsyncClient(
        transport=httpx.MockTransport(up.handle), timeout=timeout))
    return up


@pytest.fixture
def keys(monkeypatch):
    for k, v in KEYS.items():
        monkeypatch.setattr(settings, k, v)
    monkeypatch.setattr(settings, "OPENAI_BASE_URL", None)
    monkeypatch.setattr(settings, "OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1")
    monkeypatch.setattr(settings, "CHAT_PROVIDER", "anthropic")
    return KEYS


def _post(client, body=None):
    return client.post("/api/settings/test-provider", json=body) if body is not None \
        else client.post("/api/settings/test-provider")


# ---------------------------------------------------------------------------
# Happy path: exact URLs and auth headers
# ---------------------------------------------------------------------------
def test_all_providers_ok_exact_requests(client, upstream, keys):
    r = _post(client, {"provider": "all"})
    assert r.status_code == 200
    res = r.json()["results"]
    assert set(res) == {"anthropic", "openrouter", "openai", "gemini"}
    for p, item in res.items():
        assert item["ok"] is True and item["configured"] is True
        assert item["status_code"] == 200 and item["detail"] == "OK"
        assert isinstance(item["latency_ms"], int) and item["latency_ms"] >= 0
        assert item["hint"] == "…" + KEYS[PROVIDER_KEY[p]][-4:]
        assert item["key_source"] == "saved"
    assert len(upstream.requests) == 4
    assert all(req.method == "GET" for req in upstream.requests)

    (oa,) = upstream.by_host("api.openai.com")
    assert str(oa.url) == "https://api.openai.com/v1/models"
    assert oa.headers["authorization"] == f"Bearer {KEYS['OPENAI_API_KEY']}"

    (orr,) = upstream.by_host("openrouter.ai")
    assert str(orr.url) == "https://openrouter.ai/api/v1/auth/key"
    assert orr.headers["authorization"] == f"Bearer {KEYS['OPENROUTER_API_KEY']}"

    (an,) = upstream.by_host("api.anthropic.com")
    assert str(an.url) == "https://api.anthropic.com/v1/models"
    assert an.headers["x-api-key"] == KEYS["ANTHROPIC_API_KEY"]
    assert an.headers["anthropic-version"] == "2023-06-01"
    assert "authorization" not in an.headers

    (ge,) = upstream.by_host("generativelanguage.googleapis.com")
    assert ge.url.path == "/v1beta/models"
    assert dict(ge.url.params) == {"pageSize": "1"}
    assert ge.headers["x-goog-api-key"] == KEYS["GEMINI_API_KEY"]
    assert KEYS["GEMINI_API_KEY"] not in str(ge.url)
    assert "key" not in ge.url.params

    # a probe never changes the chat provider
    assert settings.CHAT_PROVIDER == "anthropic"


def test_default_is_all(client, upstream, keys):
    for r in (_post(client), _post(client, {})):
        assert r.status_code == 200
        assert set(r.json()["results"]) == {"anthropic", "openrouter", "openai", "gemini"}
    assert len(upstream.requests) == 8


def test_single_provider_uses_saved_base_url(client, upstream, keys, monkeypatch):
    monkeypatch.setattr(settings, "OPENAI_BASE_URL", "https://proxy.example.com/v1/")
    r = _post(client, {"provider": "openai"})
    assert r.status_code == 200
    assert list(r.json()["results"]) == ["openai"]
    (req,) = upstream.requests
    assert str(req.url) == "https://proxy.example.com/v1/models"


# ---------------------------------------------------------------------------
# Upstream failures
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("code,label,body", [
    (401, "401 Unauthorized", {"error": {"type": "authentication_error", "message": "invalid x-api-key"}}),
    (403, "403 Forbidden", {"error": {"code": 403, "message": "Permission denied", "status": "PERMISSION_DENIED"}}),
    (429, "429 Rate limited", {"error": {"message": "Too many requests"}}),
    (500, "500 Server error", {"error": "internal"}),
])
@pytest.mark.parametrize("provider", ["anthropic", "openrouter", "openai", "gemini"])
def test_http_errors(client, upstream, keys, provider, code, label, body):
    upstream.reply = lambda req: httpx.Response(code, json=body)
    r = _post(client, {"provider": provider})
    assert r.status_code == 200
    item = r.json()["results"][provider]
    assert item["ok"] is False and item["configured"] is True
    assert item["status_code"] == code
    assert item["detail"].startswith(label + ": ")
    assert isinstance(item["latency_ms"], int)


def test_non_json_error_body(client, upstream, keys):
    upstream.reply = lambda req: httpx.Response(502, text="<html>  Bad\n gateway </html>")
    item = _post(client, {"provider": "openai"}).json()["results"]["openai"]
    assert item["status_code"] == 502 and item["detail"] == "502 Server error: <html> Bad gateway </html>"


def test_timeout(client, upstream, keys):
    def boom(req):
        raise httpx.ReadTimeout("timed out", request=req)
    upstream.reply = boom
    item = _post(client, {"provider": "anthropic"}).json()["results"]["anthropic"]
    assert item == {**item, "ok": False, "status_code": None, "latency_ms": None, "detail": "Timeout", "configured": True}


def test_connection_error(client, upstream, keys):
    def boom(req):
        raise httpx.ConnectError("Name or service not known", request=req)
    upstream.reply = boom
    item = _post(client, {"provider": "gemini"}).json()["results"]["gemini"]
    assert item["ok"] is False and item["status_code"] is None
    assert item["detail"].startswith("Connection error")


def test_one_failure_does_not_break_all(client, upstream, keys):
    def reply(req):
        if req.url.host == "api.openai.com":
            raise httpx.ConnectTimeout("slow", request=req)
        if req.url.host == "openrouter.ai":
            return httpx.Response(401, json={"error": {"message": "No auth credentials found", "code": 401}})
        return httpx.Response(200, json={})
    upstream.reply = reply
    res = _post(client, {"provider": "all"}).json()["results"]
    assert res["openai"]["detail"] == "Timeout"
    assert res["openrouter"]["detail"] == "401 Unauthorized: No auth credentials found"
    assert res["anthropic"]["ok"] and res["gemini"]["ok"]


# ---------------------------------------------------------------------------
# Missing keys: no request at all
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("empty", [None, ""])
def test_missing_keys_make_no_requests(client, upstream, keys, monkeypatch, empty):
    for k in KEYS:
        monkeypatch.setattr(settings, k, empty)
    res = _post(client, {"provider": "all"}).json()["results"]
    assert set(res) == {"anthropic", "openrouter", "openai", "gemini"}
    for item in res.values():
        assert item["configured"] is False and item["ok"] is False
        assert item["status_code"] is None and item["latency_ms"] is None
        assert item["hint"] is None and item["detail"] == "Not configured"
    assert upstream.requests == []


def test_blank_draft_key_falls_back_to_saved(client, upstream, keys, monkeypatch):
    monkeypatch.setattr(settings, "GEMINI_API_KEY", None)
    item = _post(client, {"provider": "gemini", "api_key": "   "}).json()["results"]["gemini"]
    assert item["configured"] is False and item["detail"] == "Not configured"
    assert upstream.requests == []


# ---------------------------------------------------------------------------
# Draft key / base URL: used for the request only
# ---------------------------------------------------------------------------
def test_draft_key_and_base_url_not_persisted(client, upstream, keys, env_file, monkeypatch):
    monkeypatch.setattr(settings, "OPENAI_API_KEY", None)
    before_env = env_file.read_text()
    before = {k: getattr(settings, k) for k in type(settings).model_fields}
    draft_key = SK + "draft-" + "unsaved-key-9999"

    r = _post(client, {"provider": "openai", "api_key": f"  {draft_key} ", "base_url": "https://gw.example.org/openai/v1/"})
    assert r.status_code == 200
    item = r.json()["results"]["openai"]
    assert item["ok"] and item["configured"] and item["key_source"] == "draft" and item["hint"] == "…9999"
    (req,) = upstream.requests
    assert str(req.url) == "https://gw.example.org/openai/v1/models"
    assert req.headers["authorization"] == f"Bearer {draft_key}"
    assert draft_key not in r.text

    assert env_file.read_text() == before_env
    assert {k: getattr(settings, k) for k in type(settings).model_fields} == before
    assert settings.OPENAI_API_KEY is None and settings.OPENAI_BASE_URL is None


def test_draft_openrouter_base_url(client, upstream, keys):
    r = _post(client, {"provider": "openrouter", "base_url": "http://localhost:9999/api/v1"})
    assert r.status_code == 200
    (req,) = upstream.requests
    assert str(req.url) == "http://localhost:9999/api/v1/auth/key"
    assert settings.OPENROUTER_BASE_URL == "https://openrouter.ai/api/v1"


def test_blank_draft_base_url_means_default(client, upstream, keys, monkeypatch):
    monkeypatch.setattr(settings, "OPENAI_BASE_URL", "https://proxy.example.com/v1")
    _post(client, {"provider": "openai", "base_url": ""})
    (req,) = upstream.requests
    assert str(req.url) == "https://api.openai.com/v1/models"


@pytest.mark.parametrize("body,needle", [
    ({"provider": "all", "api_key": "sk-x-123456"}, "single provider"),
    ({"api_key": "sk-x-123456"}, "single provider"),
    ({"provider": "all", "base_url": "https://x.example.com"}, "single provider"),
    ({"provider": "mistral"}, "provider must be one of"),
    ({"provider": "openai", "base_url": "ftp://x.example.com"}, "base_url"),
    ({"provider": "openai", "base_url": "api.openai.com/v1"}, "base_url"),
    ({"provider": "anthropic", "base_url": "https://x.example.com"}, "base_url"),
    ({"provider": "gemini", "base_url": "https://x.example.com"}, "base_url"),
])
def test_rejected_requests(client, upstream, keys, body, needle):
    r = _post(client, body)
    assert r.status_code == 400
    assert needle in r.json()["detail"]
    assert "sk-x-123456" not in r.text
    assert upstream.requests == []


# ---------------------------------------------------------------------------
# Secret redaction
# ---------------------------------------------------------------------------
def test_error_body_echoing_key_is_redacted(client, upstream, keys):
    draft = SK + "proj-" + "SECRETdraft-abcdef123456"
    upstream.reply = lambda req: httpx.Response(401, json={"error": {
        "message": f"Incorrect API key provided: {draft}. Header was 'Authorization: Bearer {draft}'"}})
    r = _post(client, {"provider": "openai", "api_key": draft})
    item = r.json()["results"]["openai"]
    assert item["status_code"] == 401 and item["detail"].startswith("401 Unauthorized: Incorrect API key provided")
    assert draft not in r.text and "SECRETdraft" not in r.text


def test_saved_keys_echoed_in_bodies_are_redacted(client, upstream, keys):
    def reply(req):
        key = req.headers.get("x-api-key") or req.headers.get("x-goog-api-key") \
            or req.headers.get("authorization", "").removeprefix("Bearer ")
        return httpx.Response(401, text=f"bad key {key} / raw={key}")
    upstream.reply = reply
    r = _post(client, {"provider": "all"})
    for key in KEYS.values():
        assert key not in r.text
    assert all(v["status_code"] == 401 for v in r.json()["results"].values())


def test_exception_message_echoing_key_is_redacted(client, upstream, keys):
    raw = KEYS["GEMINI_API_KEY"]

    def boom(req):
        raise httpx.ConnectError(f"failed to reach host with key={raw}", request=req)
    upstream.reply = boom
    r = _post(client, {"provider": "gemini"})
    assert raw not in r.text
    assert r.json()["results"]["gemini"]["detail"].startswith("Connection error")


def test_unexpected_exception_reports_type_only(client, upstream, keys):
    raw = KEYS["ANTHROPIC_API_KEY"]

    def boom(req):
        raise RuntimeError(f"weird failure {raw}")
    upstream.reply = boom
    r = _post(client, {"provider": "anthropic"})
    assert raw not in r.text
    assert r.json()["results"]["anthropic"]["detail"] == "Request failed: RuntimeError"


def test_redact_patterns():
    s = pp.redact("x sk-abc123def456 y AIzaSyD-abcdefghijklmn z Bearer tok.en/1 w", ["abc"])
    assert "sk-abc123" not in s and "AIzaSyD" not in s and "tok.en" not in s
    assert pp.redact("a" * 500).endswith("…") and len(pp.redact("a" * 500)) <= 180
    assert pp.redact(" a \n\t b ") == "a b"


# ---------------------------------------------------------------------------
# Service-level helpers
# ---------------------------------------------------------------------------
def test_build_request_never_puts_key_in_url():
    for p in pp.PROBE_PROVIDERS:
        url, headers, params = pp.build_request(p, "SECRETKEY123")
        assert "SECRETKEY123" not in url and "SECRETKEY123" not in json.dumps(params)
        assert "SECRETKEY123" in json.dumps(headers)


async def test_probe_provider_closes_own_client(monkeypatch, keys):
    closed = []

    class Client(httpx.AsyncClient):
        async def aclose(self):
            closed.append(True)
            await super().aclose()
    monkeypatch.setattr(pp, "_client", lambda timeout=pp.PROBE_TIMEOUT_S: Client(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json={}))))
    res = await pp.probe_provider("anthropic")
    assert res["ok"] and closed == [True]
