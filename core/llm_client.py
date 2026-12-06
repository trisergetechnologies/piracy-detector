"""Free-first AI client: Google Gemini Free Tier -> Groq Free Tier -> Ollama.

OpenAI is NEVER called unless LLM_PROVIDER=openai is explicitly set.
Uses plain HTTP requests so no extra provider SDKs are required.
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

_FATAL_STATUSES = (401, 403, 429)


def reset_breakers() -> None:
    """Clear cooldowns (useful in tests)."""
    _down_until.clear()
    _last_error.clear()


def _is_down(provider: str) -> bool:
    return time.time() < _down_until.get(provider, 0.0)


def _mark_down(provider: str, reason: str, seconds: int = 300) -> None:
    _down_until[provider] = time.time() + seconds
    _last_error[provider] = reason[:200]
    logger.warning("AI provider '%s' paused for %ds: %s", provider, seconds, reason[:200])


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


def _call_gemini(
    prompt: str,
    system: str = "",
    use_search: bool = False,
    timeout: int = 30,
) -> str:
    model = config.GEMINI_MODEL or "gemini-2.5-flash"
    url = (
        f"https://generativelanguage.googleapis.com/v1beta/models/"
        f"{model}:generateContent"
    )
    body: Dict[str, Any] = {
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0.1},
    }
    if system:
        body["systemInstruction"] = {"parts": [{"text": system}]}
    if use_search:
        # Built-in Google Search grounding on Gemini free tier.
        # Note: responseMimeType=application/json cannot always be combined with
        # google_search tool in all Gemini versions, so we parse JSON from text.
        body["tools"] = [{"google_search": {}}]
    else:
        body["generationConfig"]["responseMimeType"] = "application/json"

    resp = requests.post(
        url,
        params={"key": config.GEMINI_API_KEY},
        json=body,
        timeout=timeout,
    )
    if resp.status_code in _FATAL_STATUSES:
        detail = resp.text[:200]
        _mark_down("gemini", f"HTTP {resp.status_code}: {detail}",
                   seconds=90 if resp.status_code == 429 else 600)
        raise RuntimeError(f"Gemini HTTP {resp.status_code}: {detail}")
    resp.raise_for_status()
    data = resp.json()
    candidates = data.get("candidates") or []
    if not candidates:
        return ""
    parts = (candidates[0].get("content") or {}).get("parts") or []
    return "".join(str(p.get("text") or "") for p in parts)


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
            logger.info("AI provider '%s' failed: %s", provider, str(exc)[:180])
            continue
    return None, ""
