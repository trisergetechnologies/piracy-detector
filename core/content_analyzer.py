"""Free-first AI content classification for YouTube & Telegram EdTech piracy.

Uses core.llm_client (Google Gemini Free Tier -> Groq Free Tier -> Ollama).
OpenAI is NEVER called unless LLM_PROVIDER=openai is explicitly set.
Candidates are judged in batches (default 10 per request) so free-tier quotas
stay fast and never hit per-video rate limits.
"""

from __future__ import annotations

import json
import logging
import time
from datetime import datetime
from typing import Any, Dict, List, Optional

import config
from config import (
    LLM_BATCH_SIZE,
    LLM_BREAKER_FAILURES,
    LLM_BREAKER_SECONDS,
    LLM_MAX_CANDIDATES,
    LLM_MODEL,
    OPENAI_API_KEY,
    THUMBNAIL_ANALYSIS_ENABLED,
    VISION_MODEL,
)
from core.llm_client import active_provider, complete_json

logger = logging.getLogger(__name__)

_client: Optional[Any] = None

# Circuit breaker for explicit OpenAI / fatal auth errors.
_FATAL_MARKERS = (
    "401", "incorrect api key", "invalid_api_key", "insufficient_quota",
    "no credits", "billing", "exceeded your current quota", "openai_api_key is not set",
)
_breaker = {"fatal_streak": 0, "open_until": 0.0, "last_error": ""}


def llm_unavailable_reason() -> str:
    """Non-empty while the breaker is open."""
    return _breaker["last_error"] if time.time() < _breaker["open_until"] else ""


def _record_llm_failure(exc: Exception) -> None:
    from core import funnel

    msg = str(exc)
    fatal = any(m in msg.lower() for m in _FATAL_MARKERS)
    funnel.current().error("llm_auth_or_billing" if fatal else "llm_error", msg)
    if fatal:
        _breaker["fatal_streak"] += 1
        _breaker["last_error"] = msg[:200]
        if _breaker["fatal_streak"] >= LLM_BREAKER_FAILURES:
            _breaker["open_until"] = time.time() + LLM_BREAKER_SECONDS
            logger.error("LLM disabled for %ds after repeated auth/billing errors: %s",
                         LLM_BREAKER_SECONDS, msg[:200])


def _llm_failed_result(reason: str) -> dict:
    return {
        "classification": "LEGITIMATE",
        "confidence": 0,
        "severity": "low",
        "reason": f"LLM unavailable: {reason}",
        "llm_error": True,
    }


def _default_get_client():
    global _client
    if _client is None:
        if not OPENAI_API_KEY:
            raise RuntimeError(
                "OPENAI_API_KEY is not set. Configure GEMINI_API_KEY or GROQ_API_KEY for free AI."
            )
        from openai import OpenAI

        _client = OpenAI(api_key=OPENAI_API_KEY)
    return _client


# Kept as a module attribute so tests that monkeypatch content_analyzer._get_client keep working.
_get_client = _default_get_client


def _use_legacy_openai_client() -> bool:
    """True only if LLM_PROVIDER=openai OR a test explicitly monkeypatched _get_client."""
    if _get_client is not _default_get_client:
        return True
    return (config.LLM_PROVIDER or "").strip().lower() == "openai"


def _channel_age_label(channel_info: Optional[dict]) -> str:
    created = ((channel_info or {}).get("snippet") or {}).get("publishedAt") or ""
    if not created:
        return "unknown"
    try:
        dt = datetime.fromisoformat(created.replace("Z", "+00:00"))
        days = max((datetime.now(dt.tzinfo) - dt).days, 0)
        return f"{days}d old"
    except Exception:
        return "unknown"


def _evidence_line(video: dict) -> str:
    """Catalog & heuristic evidence already computed for this video."""
    heur = video.get("heuristic") or {}
    cm = heur.get("catalog_match") or {}
    fm = video.get("fingerprint_match") or {}
    parts: List[str] = []
    if fm.get("is_match"):
        parts.append(
            f"{fm.get('backend', 'content')} match ({float(fm.get('similarity') or 0):.0%}) "
            f"to official '{fm.get('official_title', '')}'"
        )
    if cm:
        parts.append(
            f"title {float(cm.get('similarity') or 0):.0%} similar to official "
            f"'{cm.get('official_title', '')}'"
        )
    signals = heur.get("signals") or []
    if "duration_match_official" in signals:
        parts.append("exact same duration as official video")
    if "telegram_in_desc" in signals:
        parts.append("Telegram link in description")
    if "file_share_in_desc" in signals:
        parts.append("file-share link (Drive/Mega/Terabox) in description")
    if any(str(s).startswith("channel_bulk_catalog_titles") for s in signals):
        parts.append("channel hosts several official-titled lectures")
    return "; ".join(parts) or "none"


# ---------------------------------------------------------------------------
# EdTech Piracy Batch Classification (YouTube)
# ---------------------------------------------------------------------------

_BATCH_SYSTEM = (
    "You are an Indian EdTech anti-piracy analyst. Judge whether YouTube videos are "
    "unauthorized PIRATED re-uploads of an institution's paid/official courses, "
    "DEFAMATORY harassment, or LEGITIMATE content. Return ONLY valid JSON."
)


def _build_batch_prompt(
    batch: List[dict],
    entity_name: str,
    entity_type: str,
    scan_type: str,
    channel_map: Dict[str, dict],
    official_assets: Optional[dict] = None,
) -> str:
    assets = official_assets or {}
    off_channels = sorted(assets.get("channel_titles") or [])[:10]
    off_domains = sorted(assets.get("domains") or [])[:6]

    items_payload = []
    for v in batch:
        ch = channel_map.get(v.get("channel_id", "")) or {}
        stats = ch.get("statistics") or {}
        snip = ch.get("snippet") or {}
        items_payload.append({
            "video_id": v.get("video_id", ""),
            "title": (v.get("title") or "")[:180],
            "channel_title": v.get("channel_title") or snip.get("title") or "",
            "subscribers": stats.get("subscriberCount", "unknown"),
            "channel_age": _channel_age_label(ch),
            "channel_bio": (snip.get("description") or "")[:240],
            "views": v.get("view_count", "unknown"),
            "duration": v.get("duration_formatted", ""),
            "description": (v.get("description") or "")[:450],
            "evidence": _evidence_line(v),
        })

    return f"""\
Target EdTech institution: **{entity_name}** ({entity_type})
Scan focus: {scan_type}
Known official channels (NEVER pirate): {json.dumps(off_channels, ensure_ascii=False)}
Known official domains (NEVER pirate): {json.dumps(off_domains, ensure_ascii=False)}

STRICT EDTECH PIRACY RULES:
1. **Official or Sister Channels -> LEGITIMATE**: If the channel is {entity_name}, a sister/subject/founder channel of {entity_name}, or links to {entity_name}'s official website/Play Store app/helpline without leak bait, ALWAYS return LEGITIMATE.
2. **Established Rival Coaching Institutes -> LEGITIMATE**: Another big coaching channel (100K+ subscribers) teaching the same exam/syllabus (e.g. SSC/UPSC/JEE/NEET) with its own teachers and no Telegram/Drive leak links is LEGITIMATE.
3. **Real Piracy Channels -> PIRATED**:
   - Small / low-subscriber (<50K, often <10K), young, or low-view unofficial channels re-uploading {entity_name}'s lectures, paid batches, PDFs, or class recordings.
   - Videos mentioning {entity_name} or its paid batches/teachers with Telegram (`t.me/`), Google Drive, Terabox, Mega, or "free batch / paid course free / leaked / recorded class / all lectures" bait.
   - Channels with generic dump names (e.g. "Free Batch", "Study Hub", "Notes PDF", "Unofficial", "Aspirant Hub") posting full lectures or funneling viewers to Telegram.
   - Exact thumbnail/title/duration copies of official videos on a non-official channel.
4. **Reviews / News / Strategy / Interviews / Motivational clips -> LEGITIMATE** (unless scan focus includes defamatory and it is clear harassment).

Evaluate every item below and return JSON:
{{
  "results": [
    {{
      "video_id": "<exact video_id>",
      "classification": "PIRATED" | "DEFAMATORY" | "LEGITIMATE",
      "confidence": <int 0-100>,
      "severity": "critical" | "high" | "medium" | "low",
      "reason": "<short concrete one-sentence reason>"
    }}
  ]
}}

Videos to classify:
{json.dumps(items_payload, ensure_ascii=False)}
"""


def _normalize_result(raw: Any) -> dict:
    if not isinstance(raw, dict):
        return {"classification": "LEGITIMATE", "confidence": 0, "severity": "low", "reason": "parse error"}
    cls = str(raw.get("classification") or "LEGITIMATE").strip().upper()
    if cls not in ("PIRATED", "DEFAMATORY", "LEGITIMATE"):
        cls = "LEGITIMATE"
    try:
        conf = max(0, min(100, int(float(raw.get("confidence") or 0))))
    except (TypeError, ValueError):
        conf = 0
    sev = str(raw.get("severity") or "low").strip().lower()
    if sev not in ("critical", "high", "medium", "low"):
        sev = "medium" if cls == "PIRATED" else "low"
    return {
        "classification": cls,
        "confidence": conf,
        "severity": sev,
        "reason": str(raw.get("reason") or "")[:240],
    }


def classify_text(
    video: dict,
    entity_name: str,
    entity_type: str = "generic",
    scan_type: str = "both",
    channel_info: Optional[dict] = None,
    official_assets: Optional[dict] = None,
) -> dict:
    """Classify a single video via free AI (or legacy OpenAI when explicitly set)."""
    down = llm_unavailable_reason()
    if down:
        from core import funnel

        funnel.current().error("llm_skipped_breaker_open", down)
        return _llm_failed_result(down)

    ch_map = {video.get("channel_id", ""): channel_info} if channel_info else {}
    prompt = _build_batch_prompt(
        [video], entity_name, entity_type, scan_type, ch_map, official_assets
    )

    if _use_legacy_openai_client():
        try:
            resp = _get_client().chat.completions.create(
                model=LLM_MODEL,
                temperature=0.1,
                messages=[
                    {"role": "system", "content": _BATCH_SYSTEM},
                    {"role": "user", "content": prompt},
                ],
                response_format={"type": "json_object"},
            )
            parsed = json.loads(resp.choices[0].message.content or "{}")
            rows = parsed.get("results") if isinstance(parsed, dict) else None
            item = rows[0] if isinstance(rows, list) and rows else parsed
            _breaker["fatal_streak"] = 0
            return _normalize_result(item)
        except Exception as exc:
            logger.error("LLM text classification failed: %s", exc)
            _record_llm_failure(exc)
            return _llm_failed_result(str(exc)[:200])

    if active_provider() == "none":
        return _llm_failed_result("no free AI key configured (set GEMINI_API_KEY or GROQ_API_KEY)")

    parsed, provider = complete_json(prompt, system=_BATCH_SYSTEM, timeout=30)
    if not isinstance(parsed, dict):
        return _llm_failed_result("AI provider returned no JSON")
    rows = parsed.get("results")
    item = rows[0] if isinstance(rows, list) and rows else parsed
    res = _normalize_result(item)
    res["provider"] = provider
    return res


def batch_classify_text(
    videos: List[dict],
    entity_name: str,
    entity_type: str = "generic",
    scan_type: str = "both",
    channel_map: Optional[Dict[str, dict]] = None,
    official_assets: Optional[dict] = None,
) -> List[dict]:
    """Classify videos in efficient batches (10 per request, capped at LLM_MAX_CANDIDATES)."""
    channel_map = channel_map or {}
    if not videos:
        return []

    # Legacy OpenAI path (kept for explicit LLM_PROVIDER=openai or unit tests).
    if _use_legacy_openai_client():
        return [
            classify_text(
                v, entity_name, entity_type, scan_type,
                channel_map.get(v.get("channel_id", "")),
                official_assets=official_assets,
            )
            for v in videos
        ]

    provider = active_provider()
    if provider == "none":
        reason = "no free AI key configured (set GEMINI_API_KEY or GROQ_API_KEY)"
        return [_llm_failed_result(reason) for _ in videos]

    cap = max(int(LLM_MAX_CANDIDATES or 60), 1)
    batch_size = max(int(LLM_BATCH_SIZE or 10), 1)
    results: List[dict] = [_llm_failed_result("beyond AI candidate budget") for _ in videos]

    to_judge = videos[:cap]
    for start in range(0, len(to_judge), batch_size):
        chunk = to_judge[start : start + batch_size]
        if active_provider() == "none":
            for idx in range(start, start + len(chunk)):
                results[idx] = _llm_failed_result("AI provider paused")
            continue
        prompt = _build_batch_prompt(
            chunk, entity_name, entity_type, scan_type, channel_map, official_assets
        )
        parsed, used = complete_json(prompt, system=_BATCH_SYSTEM, timeout=35)
        by_id: Dict[str, dict] = {}
        if isinstance(parsed, dict) and isinstance(parsed.get("results"), list):
            for row in parsed["results"]:
                if isinstance(row, dict) and row.get("video_id"):
                    norm = _normalize_result(row)
                    norm["provider"] = used
                    by_id[str(row["video_id"])] = norm
        for offset, v in enumerate(chunk):
            vid = str(v.get("video_id") or "")
            if vid in by_id:
                results[start + offset] = by_id[vid]
            else:
                results[start + offset] = _llm_failed_result("missing from AI batch response")

    return results


# ---------------------------------------------------------------------------
# Telegram Piracy AI Verification (free batched judge)
# ---------------------------------------------------------------------------

def judge_telegram_hits(
    hits: List[dict],
    entity_name: str,
    courses: Optional[List[str]] = None,
    official_assets: Optional[dict] = None,
) -> List[dict]:
    """Filter Telegram hits using free AI so official/unrelated/movie channels are dropped."""
    if not hits or _use_legacy_openai_client() or active_provider() == "none":
        return hits

    assets = official_assets or {}
    # Group hits by channel so we judge each unique Telegram channel once (fast & cheap).
    by_channel: Dict[str, List[dict]] = {}
    for h in hits:
        cid = str(h.get("channel_id") or h.get("channel_title") or "")
        by_channel.setdefault(cid, []).append(h)

    channel_items = []
    for cid, ch_hits in list(by_channel.items())[:30]:
        sample = ch_hits[0]
        # Never drop a channel that already has an audio/exact catalog match.
        if any(str(x.get("reason") or "").startswith("CONFIRMED:") for x in ch_hits):
            continue
        channel_items.append({
            "channel_id": cid,
            "channel_title": sample.get("channel_title") or "",
            "channel_url": sample.get("channel_url") or "",
            "hit_count": len(ch_hits),
            "sample_posts": [
                {
                    "title": (x.get("title") or "")[:140],
                    "text": (x.get("description") or "")[:240],
                    "media": (x.get("media") or {}).get("filename") if isinstance(x.get("media"), dict) else "",
                }
                for x in ch_hits[:3]
            ],
        })

    if not channel_items:
        return hits

    prompt = f"""\
Target EdTech institution: **{entity_name}**
Known paid/popular courses: {json.dumps((courses or [])[:12], ensure_ascii=False)}
Official channels (NEVER flag): {json.dumps(sorted(assets.get("channel_titles") or [])[:8], ensure_ascii=False)}
Official Telegram handles (NEVER flag): {json.dumps(sorted(assets.get("telegram_handles") or [])[:8], ensure_ascii=False)}

For each Telegram channel below, decide whether it is genuinely distributing PIRATED
lectures, paid batches, notes, PDFs, or download links of **{entity_name}**.

Return verdict:
- "PIRATED" -> unauthorized channel sharing {entity_name}'s courses, lectures, paid batches, PDFs, or leaked files.
- "OFFICIAL" -> {entity_name}'s own official or sister Telegram channel.
- "UNRELATED" -> movies, anime, betting, crypto, news, generic memes, or another unrelated institute.

Return JSON:
{{
  "channels": [
    {{
      "channel_id": "<exact channel_id>",
      "verdict": "PIRATED" | "OFFICIAL" | "UNRELATED",
      "confidence": <int 0-100>,
      "reason": "<short reason>"
    }}
  ]
}}

Channels:
{json.dumps(channel_items, ensure_ascii=False)}
"""
    parsed, provider = complete_json(prompt, system=_BATCH_SYSTEM, timeout=30)
    if not isinstance(parsed, dict) or not isinstance(parsed.get("channels"), list):
        return hits

    verdicts: Dict[str, dict] = {}
    for row in parsed["channels"]:
        if isinstance(row, dict) and row.get("channel_id"):
            verdicts[str(row["channel_id"])] = row

    kept: List[dict] = []
    for h in hits:
        cid = str(h.get("channel_id") or h.get("channel_title") or "")
        v = verdicts.get(cid)
        if not v:
            kept.append(h)
            continue
        verdict = str(v.get("verdict") or "PIRATED").strip().upper()
        conf = int(float(v.get("confidence") or 0))
        if verdict in ("OFFICIAL", "UNRELATED") and conf >= 65:
            logger.info(
                "AI dropped Telegram hit from '%s' (%s, conf=%d): %s",
                h.get("channel_title"), verdict, conf, v.get("reason", ""),
            )
            continue
        if verdict == "PIRATED" and conf >= 70:
            h["confidence"] = max(int(h.get("confidence") or 0), min(conf, 88))
            ai_reason = str(v.get("reason") or "").strip()
            if ai_reason and ai_reason.lower() not in (h.get("reason") or "").lower():
                h["reason"] = f"{h.get('reason', '')} | AI ({provider}): {ai_reason}"
        kept.append(h)
    return kept


# ---------------------------------------------------------------------------
# Thumbnail analysis (defamation meme check — skipped for piracy-only scans)
# ---------------------------------------------------------------------------

_THUMB_SYSTEM = (
    "You analyse YouTube video thumbnails for signs of defamatory or meme content "
    "targeting a specific person.  Return ONLY valid JSON – no markdown fences."
)

_THUMB_USER = """\
Does this YouTube thumbnail appear to be a meme, troll, or defamatory image \
targeting **{entity_name}**?

Return JSON:
{{
  "is_negative_thumbnail": true | false,
  "confidence": <int 0-100>,
  "description": "<brief description of what you see>"
}}
"""


def analyze_thumbnail(
    thumbnail_url: str,
    entity_name: str,
) -> dict:
    """Analyse a single thumbnail (only when OpenAI vision is explicitly enabled)."""
    if (
        not THUMBNAIL_ANALYSIS_ENABLED
        or not thumbnail_url
        or llm_unavailable_reason()
        or not _use_legacy_openai_client()
    ):
        return {"is_negative_thumbnail": False, "confidence": 0, "description": "skipped"}

    try:
        resp = _get_client().chat.completions.create(
            model=VISION_MODEL,
            temperature=0.1,
            max_tokens=300,
            messages=[
                {"role": "system", "content": _THUMB_SYSTEM},
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": _THUMB_USER.format(entity_name=entity_name)},
                        {"type": "image_url", "image_url": {"url": thumbnail_url, "detail": "low"}},
                    ],
                },
            ],
            response_format={"type": "json_object"},
        )
        raw = resp.choices[0].message.content or "{}"
        result = json.loads(raw)
        return {
            "is_negative_thumbnail": result.get("is_negative_thumbnail", False),
            "confidence": result.get("confidence", 0),
            "description": result.get("description", ""),
        }
    except Exception as exc:
        logger.error("Thumbnail analysis failed for %s: %s", thumbnail_url[:80], exc)
        return {"is_negative_thumbnail": False, "confidence": 0, "description": f"error: {exc}"}
