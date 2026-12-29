"""
Read-only API key checks for the chat / embedding providers (Settings → "Test key").

Each probe is one free, authenticated GET that lists models or describes the key, so it costs no
tokens and changes nothing upstream. A draft key / base URL from the Settings page is used only for
the request at hand: it is never stored, logged, written to the env file or put on `settings`.
Error text from upstream is shortened and scrubbed of the key (and anything key-shaped) first.
"""
import asyncio
import re
import time
from typing import Dict, Iterable, List, Optional, Tuple

import httpx

from src.config import CHAT_KEY_NAMES, settings
from src.services.settings_service import _secret_hint

PROBE_PROVIDERS: Tuple[str, ...] = ("anthropic", "openrouter", "openai", "gemini")
PROBE_TIMEOUT_S = 10.0

DEFAULT_OPENAI_BASE_URL = "https://api.openai.com/v1"
DEFAULT_OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
ANTHROPIC_MODELS_URL = "https://api.anthropic.com/v1/models"
ANTHROPIC_VERSION = "2023-06-01"
GEMINI_MODELS_URL = "https://generativelanguage.googleapis.com/v1beta/models"

# Providers whose endpoint can be overridden (OPENAI_BASE_URL / OPENROUTER_BASE_URL).
BASE_URL_PROVIDERS = ("openai", "openrouter")
_BASE_URL_RE = re.compile(r"^https?://.+")

_STATUS_LABEL = {400: "Bad request", 401: "Unauthorized", 402: "Payment required", 403: "Forbidden",
                 404: "Not found", 408: "Timeout", 429: "Rate limited"}
_DETAIL_MAX = 180
_KEY_PATTERNS = [
    (re.compile(r"(?i)\bbearer\s+\S+"), "Bearer [redacted]"),
    (re.compile(r"sk-[A-Za-z0-9_\-\*\.]{4,}"), "sk-[redacted]"),
    (re.compile(r"AIza[0-9A-Za-z_\-]{8,}"), "AIza[redacted]"),
]


class ProbeRequestError(ValueError):
    """Invalid probe request (unknown provider, draft values with provider=all, bad base URL)."""


def redact(text: str, secrets: Iterable[Optional[str]] = ()) -> str:
    """Remove the given secrets and anything key-shaped, collapse whitespace, cap the length."""
    out = str(text or "")
    for s in secrets:
        if s and len(s) >= 4:
            out = out.replace(s, "[redacted]")
    for pat, repl in _KEY_PATTERNS:
        out = pat.sub(repl, out)
    out = " ".join(out.split())
    return out if len(out) <= _DETAIL_MAX else out[:_DETAIL_MAX - 1] + "…"


def _upstream_message(resp: httpx.Response) -> str:
    """The error message of an upstream JSON error body (OpenAI / Anthropic / Gemini / OpenRouter shapes), else raw text."""
    try:
        data = resp.json()
    except Exception:
        return resp.text or ""
    if isinstance(data, dict):
        err = data.get("error")
        if isinstance(err, dict) and err.get("message"):
            return str(err["message"])
        if isinstance(err, str):
            return err
        for k in ("message", "detail"):
            if data.get(k):
                return str(data[k])
    return resp.text or ""


def _status_detail(resp: httpx.Response, secrets: List[Optional[str]]) -> str:
    code = resp.status_code
    label = _STATUS_LABEL.get(code) or ("Server error" if code >= 500 else (resp.reason_phrase or "Error"))
    msg = redact(_upstream_message(resp), secrets)
    return f"{code} {label}: {msg}" if msg else f"{code} {label}"


def _saved_base_url(provider: str) -> str:
    if provider == "openai":
        return (settings.OPENAI_BASE_URL or "").strip() or DEFAULT_OPENAI_BASE_URL
    return (settings.OPENROUTER_BASE_URL or "").strip() or DEFAULT_OPENROUTER_BASE_URL


def _default_base_url(provider: str) -> str:
    return DEFAULT_OPENAI_BASE_URL if provider == "openai" else DEFAULT_OPENROUTER_BASE_URL


def build_request(provider: str, key: str, base_url: Optional[str] = None) -> Tuple[str, Dict[str, str], Dict[str, str]]:
    """(url, headers, query params) of the auth probe. The key only ever goes into a header."""
    if provider == "openai":
        root = (base_url or _saved_base_url("openai")).rstrip("/")
        return f"{root}/models", {"Authorization": f"Bearer {key}"}, {}
    if provider == "openrouter":
        # /auth/key rejects a bad key; the public /models list would succeed without one.
        root = (base_url or _saved_base_url("openrouter")).rstrip("/")
        return f"{root}/auth/key", {"Authorization": f"Bearer {key}"}, {}
    if provider == "anthropic":
        return ANTHROPIC_MODELS_URL, {"x-api-key": key, "anthropic-version": ANTHROPIC_VERSION}, {}
    if provider == "gemini":
        return GEMINI_MODELS_URL, {"x-goog-api-key": key}, {"pageSize": "1"}
    raise ProbeRequestError(f"Unknown provider: {provider}")


def resolve_request(provider: Optional[str], api_key: Optional[str] = None,
                    base_url: Optional[str] = None) -> Tuple[List[str], Optional[str], Optional[str]]:
    """
    Validate a probe request -> (providers, draft key or None, draft base URL or None).
    A blank draft key means "use the saved key"; a blank draft base URL means the provider default.
    """
    p = (provider or "all").strip().lower()
    if p != "all" and p not in PROBE_PROVIDERS:
        raise ProbeRequestError(f"provider must be one of {list(PROBE_PROVIDERS) + ['all']}")
    if p == "all":
        if api_key is not None or base_url is not None:
            raise ProbeRequestError("api_key and base_url can only be given when testing a single provider")
        return list(PROBE_PROVIDERS), None, None
    key = api_key.strip() if isinstance(api_key, str) and api_key.strip() else None
    url = None
    if base_url is not None:
        if p not in BASE_URL_PROVIDERS:
            raise ProbeRequestError(f"base_url can only be given for {' or '.join(BASE_URL_PROVIDERS)}")
        url = base_url.strip() or _default_base_url(p)
        if not _BASE_URL_RE.match(url):
            raise ProbeRequestError("base_url must start with http:// or https://")
    return [p], key, url


def _client(timeout: float = PROBE_TIMEOUT_S) -> httpx.AsyncClient:
    """HTTP client for the probes (tests swap this for one with a mock transport)."""
    return httpx.AsyncClient(timeout=timeout, follow_redirects=False)


async def probe_provider(provider: str, api_key: Optional[str] = None, base_url: Optional[str] = None,
                         client: Optional[httpx.AsyncClient] = None) -> Dict:
    """Check one provider's key with a free read-only request. Never raises for upstream failures."""
    api_key = (api_key or "").strip() or None
    draft = bool(api_key)
    key = api_key if draft else (getattr(settings, CHAT_KEY_NAMES[provider], None) or "").strip()
    result = {"provider": provider, "configured": bool(key), "hint": _secret_hint(key),
              "key_source": ("draft" if draft else "saved") if key else None,
              "ok": False, "status_code": None, "latency_ms": None, "detail": "Not configured"}
    if not key:
        return result
    secrets = [key]
    url, headers, params = build_request(provider, key, base_url)
    own = client is None
    client = client or _client()
    t0 = time.perf_counter()
    try:
        resp = await client.get(url, headers=headers, params=params)
        result["latency_ms"] = int(round((time.perf_counter() - t0) * 1000))
        result["status_code"] = resp.status_code
        result["ok"] = 200 <= resp.status_code < 300
        result["detail"] = "OK" if result["ok"] else _status_detail(resp, secrets)
    except httpx.TimeoutException:
        result["detail"] = "Timeout"
    except httpx.RequestError as e:
        msg = redact(str(e), secrets)
        result["detail"] = f"Connection error: {msg}" if msg else "Connection error"
    except Exception as e:  # e.g. httpx.InvalidURL — report the type, never the (possibly key-bearing) text
        result["detail"] = f"Request failed: {type(e).__name__}"
    finally:
        if own:
            await client.aclose()
    return result


async def probe_providers(provider: Optional[str] = None, api_key: Optional[str] = None,
                          base_url: Optional[str] = None) -> Dict:
    """Validate and run a probe request: {"results": {provider: result, ...}}. Raises ProbeRequestError."""
    providers, key, url = resolve_request(provider, api_key, base_url)
    async with _client() as client:
        results = await asyncio.gather(*(probe_provider(p, key, url, client=client) for p in providers))
    return {"results": {r["provider"]: r for r in results}}
