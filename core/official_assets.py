"""Official EdTech ecosystem auto-discovery & exclusion + free AI course intel.

Solves two core problems when scanning any EdTech brand without knowing all its
channels or paid courses:
  1. Official channels (main + sister + founder channels + official Telegram)
     all share official website domains, Play Store app IDs, helpline numbers,
     and official Telegram links in their descriptions. Extracting that
     fingerprint automatically excludes official sister channels without
     relying on the user to paste every channel URL.
  2. Free AI (Gemini with Google Search grounding, or Groq/Ollama + web
     snippets) learns popular & recent paid/free courses, teachers, sister
     channels, and official domains before search runs.
"""

from __future__ import annotations

import logging
import re
from collections import Counter
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple
from urllib.parse import urlparse

import requests

import config
from core.edtech_keywords import channel_is_official, channel_matches_known
from core.llm_client import active_provider, complete_json
from core.telegram.seeds import extract_telegram_seeds

logger = logging.getLogger(__name__)

# Domains that belong to third-party platforms, NOT an institution itself.
_GENERIC_DOMAINS = {
    "youtube.com", "youtu.be", "m.youtube.com", "www.youtube.com",
    "instagram.com", "facebook.com", "fb.com", "fb.me", "twitter.com", "x.com",
    "linkedin.com", "t.me", "telegram.me", "telegram.org", "telegram.dog",
    "wa.me", "whatsapp.com", "chat.whatsapp.com", "api.whatsapp.com",
    "play.google.com", "apps.apple.com", "itunes.apple.com",
    "drive.google.com", "docs.google.com", "forms.gle", "forms.google.com",
    "mega.nz", "mediafire.com", "terabox.com", "teraboxapp.com", "1024terabox.com",
    "dropbox.com", "bit.ly", "tinyurl.com", "cutt.ly", "rb.gy", "linktr.ee",
    "amzn.to", "amzn.in", "amazon.in", "amazon.com", "flipkart.com",
    "google.com", "goo.gl", "youtu.be", "wikipedia.org", "quora.com",
    "reddit.com", "pinterest.com", "threads.net", "snapchat.com",
    "spotify.com", "open.spotify.com", "github.com",
}

_URL_RE = re.compile(r"https?://[^\s<>\"'\)\]]+", re.IGNORECASE)
_PLAY_APP_RE = re.compile(
    r"play\.google\.com/store/apps/details\?[^\s]*\bid=([A-Za-z0-9._-]+)",
    re.IGNORECASE,
)
_UC_LINK_RE = re.compile(r"youtube\.com/channel/(UC[\w-]{22})", re.IGNORECASE)
_PHONE_RE = re.compile(r"(?:\+?91[\s\-]?)?([6-9]\d{9})\b")
_PIRATE_BAIT_RE = re.compile(
    r"\b(leaked|leak|pirated|pirate|paid\s+course\s+free|paid\s+batch\s+free|"
    r"free\s+paid\s+batch|batch\s+leaked|terabox|mega\.nz|mediafire|pdisk|mdisk|"
    r"free\s+download\s+link)\b",
    re.IGNORECASE,
)


def _norm_domain(url_or_domain: str) -> str:
    raw = (url_or_domain or "").strip().lower()
    if not raw:
        return ""
    if "://" not in raw:
        raw = "https://" + raw
    try:
        host = (urlparse(raw).hostname or "").lower()
    except Exception:
        return ""
    if host.startswith("www."):
        host = host[4:]
    if not host or "." not in host:
        return ""
    if host in _GENERIC_DOMAINS or any(host.endswith("." + g) for g in _GENERIC_DOMAINS):
        return ""
    return host


def _extract_links_from_text(text: str) -> Tuple[Set[str], Set[str], Set[str], Set[str]]:
    """Return (brand_domains, play_app_ids, uc_channel_ids, phones) from text."""
    blob = text or ""
    domains: Set[str] = set()
    app_ids: Set[str] = set()
    uc_ids: Set[str] = set()

    for m in _PLAY_APP_RE.finditer(blob):
        app_id = m.group(1).lower().strip(".")
        if len(app_id) >= 5 and "." in app_id:
            app_ids.add(app_id)

    for m in _UC_LINK_RE.finditer(blob):
        uc_ids.add(m.group(1))

    for m in _URL_RE.finditer(blob):
        dom = _norm_domain(m.group(0))
        if dom:
            domains.add(dom)

    phones = {m.group(1) for m in _PHONE_RE.finditer(blob)}
    return domains, app_ids, uc_ids, phones


def _has_pirate_bait(text: str) -> bool:
    return bool(_PIRATE_BAIT_RE.search(text or ""))


def extract_official_assets(
    entity_name: str,
    catalog: Optional[dict] = None,
    official_channel_meta: Optional[Dict[str, dict]] = None,
    ai_intel: Optional[dict] = None,
) -> Dict[str, Any]:
    """Build the institution's official ecosystem fingerprint from catalog + AI intel."""
    catalog = catalog or {}
    official_channel_meta = official_channel_meta or {}
    ai_intel = ai_intel or {}

    channel_ids: Set[str] = set(catalog.get("channel_ids") or set())
    video_ids: Set[str] = set(catalog.get("video_ids") or set())
    channel_titles: Set[str] = {
        str(t).strip() for t in (catalog.get("channel_titles") or set()) if str(t).strip()
    }
    domains: Set[str] = set()
    app_ids: Set[str] = set()
    telegram_handles: Set[str] = set()
    phone_counts: Counter = Counter()

    texts: List[str] = []
    for cid, meta in official_channel_meta.items():
        if cid:
            channel_ids.add(cid)
        snip = (meta or {}).get("snippet") or {}
        if snip.get("title"):
            channel_titles.add(str(snip["title"]).strip())
        if snip.get("description"):
            texts.append(str(snip["description"]))

    # Sample up to 80 official video descriptions (diverse across channels)
    entries = catalog.get("entries") or []
    for entry in entries[:80]:
        if entry.get("channel_title"):
            channel_titles.add(str(entry["channel_title"]).strip())
        desc = entry.get("description") or ""
        if desc:
            texts.append(desc)

    for text in texts:
        doms, apps, ucs, phones = _extract_links_from_text(text)
        domains.update(doms)
        app_ids.update(apps)
        channel_ids.update(ucs)
        for ph in phones:
            phone_counts[ph] += 1
        for seed in extract_telegram_seeds(text, source="official_youtube"):
            if seed.get("kind") == "public" and seed.get("value"):
                telegram_handles.add(str(seed["value"]).lstrip("@").lower())

    # Keep helpline numbers that appear at least twice across official descriptions,
    # or at least once in an official channel bio.
    bio_phones: Set[str] = set()
    for meta in official_channel_meta.values():
        desc = ((meta or {}).get("snippet") or {}).get("description") or ""
        _, _, _, phs = _extract_links_from_text(desc)
        bio_phones.update(phs)
    phones = {p for p, c in phone_counts.items() if c >= 2} | bio_phones

    # Merge AI-discovered official sister channels, domains, and Telegram handles
    for ch in ai_intel.get("official_channels") or []:
        c = str(ch).strip()
        if len(c) >= 4 and not _has_pirate_bait(c):
            channel_titles.add(c)
    for d in ai_intel.get("official_domains") or []:
        dom = _norm_domain(str(d))
        if dom:
            domains.add(dom)
    for tg in ai_intel.get("official_telegram") or []:
        h = str(tg).strip().lower()
        h = re.sub(r"^https?://(?:t\.me|telegram\.me)/", "", h).lstrip("@").split("/")[0]
        if h and re.fullmatch(r"[a-z0-9_]{4,}", h):
            telegram_handles.add(h)

    return {
        "entity_name": entity_name,
        "video_ids": video_ids,
        "channel_ids": channel_ids,
        "channel_titles": channel_titles,
        "domains": domains,
        "app_ids": app_ids,
        "phones": phones,
        "telegram_handles": telegram_handles,
    }


def is_official_youtube_video(
    video: dict,
    channel_info: Optional[dict],
    entity_name: str,
    official_assets: Optional[dict] = None,
) -> Tuple[bool, str]:
    """Return (True, reason) when a video belongs to the institution or a sister channel."""
    assets = official_assets or {}
    vid = video.get("video_id") or ""
    cid = video.get("channel_id") or ""
    ch_title = (
        (video.get("channel_title") or "").strip()
        or ((channel_info or {}).get("snippet") or {}).get("title")
        or ""
    )

    if vid and vid in (assets.get("video_ids") or set()):
        return True, "official_video_id"
    if cid and cid in (assets.get("channel_ids") or set()):
        return True, "official_channel_id"
    if channel_matches_known(entity_name, ch_title, assets.get("channel_titles")):
        return True, "official_channel_name"

    # Check if the channel bio or video description links to the institution's
    # official paid website, Play Store app, or helpline (without pirate bait).
    ch_desc = ((channel_info or {}).get("snippet") or {}).get("description") or ""
    vid_desc = video.get("description") or ""
    title = video.get("title") or ""
    combined_title_bio = f"{title} {ch_title} {ch_desc}"
    if _has_pirate_bait(combined_title_bio) or _has_pirate_bait(vid_desc):
        return False, ""

    off_domains = assets.get("domains") or set()
    off_apps = assets.get("app_ids") or set()
    off_phones = assets.get("phones") or set()
    if not (off_domains or off_apps or off_phones):
        return False, ""

    # Channel bio match is the strongest proof of a sister channel.
    for scope, blob in (("channel_bio", ch_desc), ("video_desc", vid_desc)):
        if not blob:
            continue
        doms, apps, _, phones = _extract_links_from_text(blob)
        if apps & off_apps:
            return True, f"official_app_link_in_{scope}"
        if doms & off_domains:
            return True, f"official_domain_in_{scope}"
        if phones & off_phones:
            return True, f"official_helpline_in_{scope}"

    return False, ""


def is_official_telegram_profile(
    meta: Optional[dict],
    seed: Optional[dict],
    entity_name: str,
    official_assets: Optional[dict] = None,
) -> bool:
    """True when a Telegram channel belongs to the institution or its sister brands."""
    assets = official_assets or {}
    meta = meta or {}
    seed = seed or {}

    handles = assets.get("telegram_handles") or set()
    for candidate in (meta.get("username"), seed.get("value") if seed.get("kind") == "public" else ""):
        h = str(candidate or "").lstrip("@").lower().strip()
        if h and h in handles:
            return True

    title = str(meta.get("title") or seed.get("title") or "").strip()
    about = str(meta.get("about") or "").strip()
    if _has_pirate_bait(f"{title} {about}"):
        return False

    if channel_matches_known(entity_name, title, assets.get("channel_titles")):
        return True

    if about:
        doms, apps, _, phones = _extract_links_from_text(about)
        if (doms & (assets.get("domains") or set())) or (apps & (assets.get("app_ids") or set())) or (
            phones & (assets.get("phones") or set())
        ):
            return True

    return False


# ---------------------------------------------------------------------------
# Free AI EdTech Intelligence (paid courses, teachers, official sister channels)
# ---------------------------------------------------------------------------

def _ddg_web_snippets(query: str, max_items: int = 6) -> List[str]:
    """Free zero-key web snippet lookup via DuckDuckGo HTML (fallback when not on Gemini)."""
    try:
        resp = requests.get(
            "https://html.duckduckgo.com/html/",
            params={"q": query},
            headers={"User-Agent": "Mozilla/5.0 (compatible; TrustnetEdtechBot/1.0)"},
            timeout=10,
        )
        if resp.status_code != 200:
            return []
        snippets = re.findall(
            r'class="result__snippet"[^>]*>(.*?)</a>',
            resp.text,
            flags=re.IGNORECASE | re.DOTALL,
        )
        titles = re.findall(
            r'class="result__a"[^>]*>(.*?)</a>',
            resp.text,
            flags=re.IGNORECASE | re.DOTALL,
        )
        out: List[str] = []
        for t, s in zip(titles[:max_items], snippets[:max_items]):
            clean_t = re.sub(r"<[^>]+>", "", t).strip()
            clean_s = re.sub(r"<[^>]+>", "", s).strip()
            if clean_t or clean_s:
                out.append(f"{clean_t} — {clean_s}")
        return out
    except Exception as exc:
        logger.debug("Web snippet fetch skipped for %s: %s", query, exc)
        return []


def discover_edtech_intel(
    entity_name: str,
    catalog_text: str = "",
) -> Dict[str, Any]:
    """Use free AI to discover popular/recent paid courses, teachers, and official channels."""
    empty: Dict[str, Any] = {
        "paid_courses": [],
        "teachers": [],
        "official_channels": [],
        "official_domains": [],
        "official_telegram": [],
        "used_ai": False,
        "provider": "none",
    }
    if not config.AI_WEB_DISCOVERY_ENABLED or not (entity_name or "").strip():
        return empty

    provider = active_provider()
    if provider == "none":
        return empty

    web_context = ""
    use_search = provider == "gemini"
    if not use_search:
        # Groq/Ollama don't have native web search; pull a few free web snippets.
        snips = (
            _ddg_web_snippets(f'"{entity_name}" paid courses batches 2025 2026', max_items=5)
            + _ddg_web_snippets(f'"{entity_name}" official youtube channels website', max_items=4)
        )
        if snips:
            web_context = "\nWeb search results:\n" + "\n".join(f"- {s}" for s in snips[:9])

    catalog_block = ""
    if catalog_text.strip():
        catalog_block = "\nRecent official YouTube playlist & video titles:\n" + catalog_text[:3500]

    system = (
        "You are an Indian EdTech anti-piracy analyst. Return ONLY a valid JSON object "
        "with no markdown or extra commentary."
    )
    prompt = f"""\
Research the EdTech institution / educator: **{entity_name}**.

We want TWO things:
1. Their **most popular and recent paid/free batch & course names** (e.g., SSC Foundation,
   English Special, VOD Batch, Arjuna JEE, Yakeen NEET, etc.) and **flagship teachers** so we
   can search YouTube & Telegram for pirated re-uploads of those courses.
   - Do NOT return bare generic words like "Daily Current Affairs", "Days", "Mock Test",
     "Live", "Hindi", or "SSC" alone. Return specific batch/course names or "{entity_name} <course>".
2. Their **official sister YouTube channels, founder channels, official websites, and official
   Telegram channels** so we NEVER mistakenly flag their own official channels as piracy.
{web_context}{catalog_block}

Return JSON with this exact schema:
{{
  "paid_courses": ["up to 12 specific popular/recent batch or course names"],
  "teachers": ["up to 6 main teacher names (first+last or famous name, without 'Sir/Mam')"],
  "official_channels": ["up to 10 official YouTube channel names including main, sister, subject, and founder channels"],
  "official_domains": ["official website domain(s) like kdcampus.live"],
  "official_telegram": ["official telegram channel usernames without @ if known"]
}}
"""
    parsed, used = complete_json(prompt, system=system, use_search=use_search, timeout=30)
    if not isinstance(parsed, dict):
        return empty

    def _clean_list(key: str, limit: int) -> List[str]:
        seen: Set[str] = set()
        out: List[str] = []
        for item in parsed.get(key) or []:
            val = " ".join(str(item).split()).strip()
            if len(val) < 3 or val.lower() in seen:
                continue
            seen.add(val.lower())
            out.append(val)
            if len(out) >= limit:
                break
        return out

    return {
        "paid_courses": _clean_list("paid_courses", 12),
        "teachers": _clean_list("teachers", 6),
        "official_channels": _clean_list("official_channels", 10),
        "official_domains": _clean_list("official_domains", 6),
        "official_telegram": _clean_list("official_telegram", 6),
        "used_ai": True,
        "provider": used,
    }
