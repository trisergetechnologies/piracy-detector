"""Free-first AI client: Google Gemini Free Tier -> Groq Free Tier -> Ollama.

OpenAI is NEVER called unless LLM_PROVIDER=openai is explicitly set.
Uses plain HTTP requests so no extra provider SDKs are required.
Never puts API keys into URL query strings (prevents key leaks in logs).
"""

from __future__ import annotations

import json
import logging
import re
import time
from typing import Any, Dict, List, Optional, Tuple

import requests

import config

logger = logging.getLogger(__name__)

# Per-provider cooldown after auth/quota/connection failures so a scan never
# stalls retrying a broken provider.
_down_until: Dict[str, float] = {}
_last_error: Dict[str, str] = {}
_resolved_gemini_target: Optional[Tuple[str, str]] = None  # (base_url, model)

_FATAL_STATUSES = (401, 403, 429)
_KEY_IN_URL_RE = re.compile(r"([?&]key=)[^&\s]+", re.IGNORECASE)

_GEMINI_STUDIO_BASE = "https://generativelanguage.googleapis.com/v1beta"
_GEMINI_VERTEX_V1_BASE = "https://aiplatform.googleapis.com/v1/publishers/google"
_GEMINI_VERTEX_BASE = "https://aiplatform.googleapis.com/v1beta1/publishers/google"
_GEMINI_FALLBACK_MODELS = (
    "gemini-flash-latest",
    "gemini-3.8-flash",
    "gemini-3.5-flash",
    "gemini-3-flash-preview",
    "gemini-2.5-flash",
    "gemini-flash-lite-latest",
)


def _redact(text: str) -> str:
    return _KEY_IN_URL_RE.sub(r"\1REDACTED", text or "")


def reset_breakers() -> None:
    """Clear cooldowns & cached model resolution (useful in tests)."""
    global _resolved_gemini_target
    _down_until.clear()
    _last_error.clear()
    _resolved_gemini_target = None


def _is_down(provider: str) -> bool:
    return time.time() < _down_until.get(provider, 0.0)


def _mark_down(provider: str, reason: str, seconds: int = 300) -> None:
    clean = _redact(reason)[:200]
    _down_until[provider] = time.time() + seconds
    _last_error[provider] = clean
    logger.warning("AI provider '%s' paused for %ds: %s", provider, seconds, clean)


def configured_providers() -> List[str]:
    """Ordered list of usable providers based on LLM_PROVIDER and env keys."""
    mode = (config.LLM_PROVIDER or "auto").strip().lower()
    if mode in ("none", "off", "false", "0"):
        return []
    if mode == "openai":
        return ["openai"] if config.OPENAI_API_KEY else []
    if mode == "gemini":
        return ["gemini"] if config.GEMINI_API_KEY else []
    if mode == "groq":
        return ["groq"] if config.GROQ_API_KEY else []
    if mode == "ollama":
        return ["ollama"] if config.OLLAMA_BASE_URL else []

    # auto: strictly free providers only (never charges paid OpenAI)
    order: List[str] = []
    if config.GEMINI_API_KEY:
        order.append("gemini")
    if config.GROQ_API_KEY:
        order.append("groq")
    if config.OLLAMA_BASE_URL:
        order.append("ollama")
    return order


def active_provider() -> str:
    """First configured provider that is not currently in cooldown, else 'none'."""
    for p in configured_providers():
        if not _is_down(p):
            return p
    return "none"


def provider_status() -> Dict[str, Any]:
    return {
        "mode": config.LLM_PROVIDER,
        "active": active_provider(),
        "configured": configured_providers(),
        "gemini_configured": bool(config.GEMINI_API_KEY),
        "gemini_model": _resolved_gemini_target[1] if _resolved_gemini_target else config.GEMINI_MODEL,
        "groq_configured": bool(config.GROQ_API_KEY),
        "ollama_url": config.OLLAMA_BASE_URL,
        "last_errors": dict(_last_error),
    }


def parse_json_payload(text: str) -> Any:
    """Extract a JSON object or array from model output (tolerates markdown fences)."""
    raw = (text or "").strip()
    if not raw:
        return None
    if raw.startswith("```"):
        raw = re.sub(r"^```(?:json)?", "", raw, flags=re.IGNORECASE).strip()
        raw = re.sub(r"```$", "", raw).strip()
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        pass
    for pattern in (r"\{.*\}", r"\[.*\]"):
        m = re.search(pattern, raw, re.DOTALL)
        if m:
            try:
                return json.loads(m.group(0))
            except json.JSONDecodeError:
                continue
    return None


def _discover_studio_flash_model(base_url: str, api_key: str, timeout: int = 12) -> Optional[str]:
    """Query GET /v1beta/models to find a working generateContent Flash model for this key."""
    try:
        resp = requests.get(
            f"{base_url}/models",
            params={"pageSize": 200},
            headers={"x-goog-api-key": api_key},
            timeout=timeout,
        )
        if resp.status_code != 200:
            return None
        models = resp.json().get("models") or []
    except Exception:
        return None

    usable: List[str] = []
    for m in models:
        methods = m.get("supportedGenerationMethods") or []
        if "generateContent" not in methods:
            continue
        name = str(m.get("name") or "").replace("models/", "").strip()
        low = name.lower()
        if not name or "flash" not in low:
            continue
        if any(skip in low for skip in ("image", "tts", "audio", "computer-use", "live", "embedding")):
            continue
        usable.append(name)

    if not usable:
        return None
    for preferred in _GEMINI_FALLBACK_MODELS:
        if preferred in usable:
            return preferred
    # Pick highest version flash model alphabetically descending
    usable.sort(reverse=True)
    return usable[0]


def _gemini_post(
    base_url: str,
    model: str,
    api_key: str,
    body: Dict[str, Any],
    timeout: int,
) -> requests.Response:
    url = f"{base_url}/models/{model}:generateContent"
    return requests.post(
        url,
        headers={
            "x-goog-api-key": api_key,
            "Content-Type": "application/json",
        },
        json=body,
        timeout=timeout,
    )


def _extract_gemini_text(data: dict) -> str:
    candidates = data.get("candidates") or []
    if not candidates:
        return ""
    parts = (candidates[0].get("content") or {}).get("parts") or []
    answer_parts = [str(p.get("text") or "") for p in parts if not p.get("thought")]
    text = "".join(answer_parts).strip()
    if text:
        return text
    return "".join(str(p.get("text") or "") for p in parts)


def _call_gemini(
    prompt: str,
    system: str = "",
    use_search: bool = False,
    timeout: int = 30,
) -> str:
    global _resolved_gemini_target

    api_key = config.GEMINI_API_KEY
    cfg_model = (config.GEMINI_MODEL or "gemini-flash-latest").strip()
    cfg_base = (getattr(config, "GEMINI_BASE_URL", "") or "").strip().rstrip("/")
    if cfg_base and "aiplatform.googleapis.com" in cfg_base and "/publishers/google" not in cfg_base:
        cfg_base = cfg_base.rstrip("/") + ("/publishers/google" if "/v1" in cfg_base else "/v1beta1/publishers/google")

    def _make_body(with_search: bool, json_mode: bool = True, minimal: bool = False) -> Dict[str, Any]:
        b: Dict[str, Any] = {
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        }
        if system:
            b["systemInstruction"] = {"parts": [{"text": system}]}
        if minimal:
            return b
        gen_cfg: Dict[str, Any] = {"temperature": 0.1}
        if with_search:
            b["tools"] = [{"google_search": {}}]
        elif json_mode:
            gen_cfg["responseMimeType"] = "application/json"
        b["generationConfig"] = gen_cfg
        return b

    # Build candidate (base_url, model) attempts; cached working pair goes first.
    attempts: List[Tuple[str, str]] = []
    if _resolved_gemini_target:
        attempts.append(_resolved_gemini_target)

    primary_base = cfg_base or _GEMINI_STUDIO_BASE
    attempts.append((primary_base, cfg_model))
    if cfg_model != "gemini-flash-latest":
        attempts.append((primary_base, "gemini-flash-latest"))

    seen_attempts = set()
    primary_err = ""
    last_err = ""
    discovered_checked = False
    vertex_queued = False

    idx = 0
    while idx < len(attempts):
        base_url, model = attempts[idx]
        idx += 1
        if (base_url, model) in seen_attempts:
            continue
        seen_attempts.add((base_url, model))

        resp = _gemini_post(base_url, model, api_key, _make_body(use_search, json_mode=not use_search), timeout)

        # If google_search tool caused 400, retry JSON mode; if still 400, retry minimal body.
        if resp.status_code == 400 and use_search:
            resp = _gemini_post(base_url, model, api_key, _make_body(False, json_mode=True), timeout)
        if resp.status_code == 400:
            resp = _gemini_post(base_url, model, api_key, _make_body(False, json_mode=False, minimal=True), timeout)

        # One quick retry on transient upstream 5xx.
        if resp.status_code in (500, 502, 503, 504):
            time.sleep(1.0)
            resp = _gemini_post(base_url, model, api_key, _make_body(False, json_mode=True), timeout)

        if resp.status_code == 200:
            _resolved_gemini_target = (base_url, model)
            return _extract_gemini_text(resp.json())

        last_err = f"HTTP {resp.status_code} ({model}): {resp.text[:220]}"
        if not primary_err and base_url == primary_base:
            primary_err = last_err

        if resp.status_code == 429:
            _mark_down("gemini", last_err, seconds=90)
            raise RuntimeError(last_err)

        # 404 model not found on AI Studio -> dynamically discover an active Flash model!
        if resp.status_code == 404 and base_url == _GEMINI_STUDIO_BASE and not discovered_checked:
            discovered_checked = True
            discovered = _discover_studio_flash_model(base_url, api_key)
            if discovered and (base_url, discovered) not in seen_attempts:
                attempts.insert(idx, (base_url, discovered))
                logger.info("Auto-discovered working Gemini model: %s", discovered)
            continue

        # Only try Vertex Express fallback if AI Studio rejected auth (401/403) on an AQ. key.
        if resp.status_code in (401, 403) and base_url == _GEMINI_STUDIO_BASE and not cfg_base and api_key.startswith("AQ.") and not vertex_queued:
            vertex_queued = True
            attempts.append((_GEMINI_VERTEX_V1_BASE, "gemini-2.5-flash"))
            attempts.append((_GEMINI_VERTEX_V1_BASE, "gemini-2.5-flash-lite"))
            attempts.append((_GEMINI_VERTEX_BASE, "gemini-2.5-flash"))
            continue

    final_err = primary_err or last_err or "Gemini request failed"
    _mark_down("gemini", final_err, seconds=300)
    raise RuntimeError(final_err)


def _call_groq(
    prompt: str,
    system: str = "",
    timeout: int = 30,
) -> str:
    messages: List[Dict[str, str]] = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": prompt})
    resp = requests.post(
        "https://api.groq.com/openai/v1/chat/completions",
        headers={
            "Authorization": f"Bearer {config.GROQ_API_KEY}",
            "Content-Type": "application/json",
        },
        json={
            "model": config.GROQ_MODEL or "llama-3.3-70b-versatile",
            "temperature": 0.1,
            "response_format": {"type": "json_object"},
            "messages": messages,
        },
        timeout=timeout,
    )
    if resp.status_code in _FATAL_STATUSES:
        detail = resp.text[:200]
        _mark_down("groq", f"HTTP {resp.status_code}: {detail}",
                   seconds=60 if resp.status_code == 429 else 600)
        raise RuntimeError(f"Groq HTTP {resp.status_code}: {detail}")
    resp.raise_for_status()
    data = resp.json()
    choices = data.get("choices") or []
    return ((choices[0].get("message") or {}).get("content") or "") if choices else ""


def _call_ollama(
    prompt: str,
    system: str = "",
    timeout: int = 20,
) -> str:
    messages: List[Dict[str, str]] = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": prompt})
    try:
        resp = requests.post(
            f"{config.OLLAMA_BASE_URL}/api/chat",
            json={
                "model": config.OLLAMA_MODEL,
                "stream": False,
                "format": "json",
                "messages": messages,
            },
            timeout=timeout,
        )
    except requests.RequestException as exc:
        _mark_down("ollama", str(exc), seconds=600)
        raise
    resp.raise_for_status()
    data = resp.json()
    return ((data.get("message") or {}).get("content")) or ""


def _call_openai(
    prompt: str,
    system: str = "",
    timeout: int = 30,
) -> str:
    from openai import OpenAI

    client = OpenAI(api_key=config.OPENAI_API_KEY, timeout=timeout)
    messages: List[Dict[str, str]] = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": prompt})
    resp = client.chat.completions.create(
        model=config.LLM_MODEL,
        temperature=0.1,
        response_format={"type": "json_object"},
        messages=messages,
    )
    return resp.choices[0].message.content or ""


def complete_json(
    prompt: str,
    system: str = "",
    use_search: bool = False,
    timeout: int = 30,
) -> Tuple[Optional[Any], str]:
    """Call the first available AI provider and return (parsed_json, provider_name).

    Returns (None, "") if no provider is configured or all fail.
    """
    for provider in configured_providers():
        if _is_down(provider):
            continue
        try:
            if provider == "gemini":
                raw = _call_gemini(prompt, system=system, use_search=use_search, timeout=timeout)
            elif provider == "groq":
                raw = _call_groq(prompt, system=system, timeout=timeout)
            elif provider == "ollama":
                raw = _call_ollama(prompt, system=system, timeout=timeout)
            elif provider == "openai":
                raw = _call_openai(prompt, system=system, timeout=timeout)
            else:
                continue
            parsed = parse_json_payload(raw)
            if parsed is not None:
                return parsed, provider
            logger.info("AI provider '%s' returned non-JSON response", provider)
        except Exception as exc:
            logger.info("AI provider '%s' failed: %s", provider, _redact(str(exc))[:180])
            continue
    return None, ""
