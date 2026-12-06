"""EdTech piracy heuristics & candidate ranking.

Ranks discovery candidates BEFORE any cut so real pirate re-uploaders
(typically small channels, low views, young accounts, piracy links/wording,
or matching official lectures) rise to the top while official/sister channels
and unrelated big rival institutes drop out.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime
from typing import Any, Dict, List, Optional

from config import (
    CATALOG_TITLE_MATCH_THRESHOLD,
    DURATION_MATCH_TOLERANCE_RATIO,
    DURATION_MATCH_TOLERANCE_SECONDS,
    PIRACY_LOW_VIEW_COPY,
    PIRACY_MIN_DURATION_SECONDS,
    PIRACY_RIVAL_CHANNEL_SUBS,
    PIRACY_SMALL_CHANNEL_SUBS,
    PIRACY_TINY_CHANNEL_SUBS,
    PIRACY_TITLE_KEYWORDS,
    PIRACY_VERY_LOW_VIEW_COPY,
)
from core.catalog import best_catalog_match
from core.edtech_keywords import channel_matches_known, is_distinctive_course
from core.youtube_client import safe_int

logger = logging.getLogger(__name__)

_TELEGRAM_RE = re.compile(r"(t\.me/|telegram\.me/|telegram|tg://)", re.IGNORECASE)
_TG_HANDLE_RE = re.compile(r"(?:t\.me|telegram\.me)/([A-Za-z][A-Za-z0-9_]{3,})", re.IGNORECASE)
_FILE_SHARE_RE = re.compile(
    r"(drive\.google\.com|mega\.nz|mediafire\.com|dropbox\.com|terabox|1024terabox|pdisk|mdisk)",
    re.IGNORECASE,
)


def _is_self_telegram_only(desc: str, channel_title: str) -> bool:
    """True when every t.me/ handle in *desc* belongs to the uploader's own channel brand
    (e.g. 'Adda247 SSC Exams' linking t.me/adda247). Own-brand links are not piracy funnels."""
    handles = [m.group(1).lower() for m in _TG_HANDLE_RE.finditer(desc or "")]
    if not handles:
        return False
    ignore = {
        "exams", "exam", "classes", "class", "official", "live", "study", "academy",
        "channel", "free", "batch", "leaked", "leak", "notes", "course", "courses",
        "lecture", "lectures", "telegram", "dump", "backup", "archive", "paid",
        "zone", "point", "hindi", "english", "maths", "science", "india", "online",
    }
    ch_tokens = [
        tok for tok in re.findall(r"[a-z0-9]{4,}", (channel_title or "").lower())
        if tok not in ignore
    ]
    if not ch_tokens:
        return False
    return all(any(tok in h for tok in ch_tokens) for h in handles)
_SHORT_LINK_RE = re.compile(r"(bit\.ly/|linktr\.ee/|cutt\.ly/|tinyurl\.com/|rb\.gy/)", re.IGNORECASE)
_PIRATE_CHANNEL_WORDS = (
    "free", "leaked", "leak", "pirate", "batch", "notes", "pdf", "telegram",
    "dump", "archive", "backup", "unofficial", "fan", "club", "study hub",
    "study point", "study zone", "free course", "paid course", "all lecture",
    "recorded", "vod", "materials", "aspirant", "aspirants",
)


def has_piracy_keyword(text: str) -> bool:
    low = (text or "").lower()
    return any(kw in low for kw in PIRACY_TITLE_KEYWORDS)


def durations_match(a: int, b: int) -> bool:
    """True when two durations are equal within re-encode tolerance."""
    if not a or not b:
        return False
    tol = max(DURATION_MATCH_TOLERANCE_SECONDS, int(max(a, b) * DURATION_MATCH_TOLERANCE_RATIO))
    return abs(a - b) <= tol


def _channel_age_days(channel_info: Optional[dict]) -> Optional[int]:
    created = ((channel_info or {}).get("snippet") or {}).get("publishedAt") or ""
    if not created:
        return None
    try:
        created_dt = datetime.fromisoformat(created.replace("Z", "+00:00"))
        return max((datetime.now(created_dt.tzinfo) - created_dt).days, 0)
    except Exception:
        return None


def piracy_heuristic_score(
    video: dict,
    catalog: Optional[dict] = None,
    channel_map: Optional[Dict[str, dict]] = None,
    entity_name: str = "",
    course_terms: Optional[List[str]] = None,
    official_assets: Optional[dict] = None,
) -> Dict[str, Any]:
    """Score how much evidence there is that a video is an EdTech piracy re-upload (0-100)."""
    catalog = catalog or {}
    official_ids = catalog.get("video_ids") or set()
    official_channels = catalog.get("channel_ids") or set()
    title_index = catalog.get("title_index") or []
    duration_map = catalog.get("duration_map") or {}

    vid = video.get("video_id", "")
    title = video.get("title") or ""
    desc = video.get("description") or ""
    channel_id = video.get("channel_id") or ""
    channel_title = video.get("channel_title") or ""
    duration = safe_int(video.get("duration_seconds"))
    channel_info = (channel_map or {}).get(channel_id) if channel_id else None

    signals: List[str] = []
    score = 0.0

    # --- Official / sister channel exclusion ---
    is_off = (
        vid in official_ids
        or channel_id in official_channels
        or channel_matches_known(entity_name, channel_title, catalog.get("channel_titles"))
    )
    if not is_off and official_assets:
        from core.official_assets import is_official_youtube_video

        is_off, _ = is_official_youtube_video(video, channel_info, entity_name, official_assets)
    if is_off:
        return {
            "heuristic_score": 0.0,
            "is_official": True,
            "signals": ["official_content"],
            "catalog_match": None,
            "priority": -1,
        }

    # --- Long-form lecture shape ---
    if duration >= PIRACY_MIN_DURATION_SECONDS:
        score += 14
        signals.append("long_duration")
    elif duration >= 300:
        score += 6
        signals.append("medium_duration")

    # --- Description bait links ---
    raw_has_tg = bool(_TELEGRAM_RE.search(desc))
    has_tg = raw_has_tg and not _is_self_telegram_only(desc, channel_title)
    has_share = bool(_FILE_SHARE_RE.search(desc))
    if has_tg:
        score += 18
        signals.append("telegram_in_desc")
    if has_share:
        score += 15
        signals.append("file_share_in_desc")
    if _SHORT_LINK_RE.search(desc) and has_piracy_keyword(f"{title} {desc}"):
        score += 8
        signals.append("short_link_with_bait")

    if has_piracy_keyword(title):
        score += 12
        signals.append("piracy_title_kw")

    blob = f"{title} {desc} {channel_title}".lower()
    blob_compact = re.sub(r"[^0-9a-z\u0900-\u097f]+", "", blob)
    name_l = " ".join((entity_name or "").strip().lower().split())
    name_compact = re.sub(r"[^0-9a-z\u0900-\u097f]+", "", name_l)
    if (name_l and name_l in blob) or (len(name_compact) >= 5 and name_compact in blob_compact):
        score += 14
        signals.append("brand_mention")
    for term in course_terms or []:
        t = " ".join(str(term).split()).lower()
        if len(t) >= 4 and is_distinctive_course(t, entity_name) and t in blob:
            score += 18
            signals.append(f"course_mention:{term.strip()}")
            break

    # --- Official catalog title & duration match ---
    catalog_match = best_catalog_match(
        title, title_index, threshold=CATALOG_TITLE_MATCH_THRESHOLD
    )
    if catalog_match:
        sim = catalog_match["similarity"]
        official_dur = safe_int(duration_map.get(catalog_match["official_video_id"]))
        same_duration = durations_match(duration, official_dur)
        if catalog_match.get("distinctive_shared", 0) >= 2 or same_duration:
            score += 20 + min(sim, 1.0) * 15
            signals.append(f"catalog_title_match:{sim}")
        else:
            score += 5
            signals.append(f"generic_title_overlap:{sim}")
        if same_duration:
            score += 25
            signals.append("duration_match_official")
    elif duration >= 300 and duration_map:
        for off_vid, off_dur in duration_map.items():
            if abs(duration - safe_int(off_dur)) <= 1:
                score += 12
                signals.append(f"duration_equals_official:{off_vid}")
                break

    # --- EdTech Pirate-Channel Profile (subscribers, views, age, channel name) ---
    subs_raw = ((channel_info or {}).get("statistics") or {}).get("subscriberCount")
    subs = safe_int(subs_raw) if subs_raw not in (None, "") else None
    views = safe_int(video.get("view_count")) if video.get("view_count") is not None else None

    is_large = False
    if subs is not None:
        if subs < PIRACY_TINY_CHANNEL_SUBS:
            score += 15
            signals.append(f"small_channel:{subs}")
        elif subs < PIRACY_SMALL_CHANNEL_SUBS:
            score += 9
            signals.append(f"small_channel:{subs}")
        elif subs >= PIRACY_RIVAL_CHANNEL_SUBS:
            is_large = True
            signals.append(f"large_channel:{subs}")
            # Large established channels are usually rivals/news unless they match
            # exact official content or post explicit file-share leaks.
            if not (has_share or "duration_match_official" in signals):
                score -= 30

    # A fresh upload on a 1M+ subscriber channel having 5K views is NOT a low-view pirate copy.
    if views is not None and not is_large:
        if views < PIRACY_VERY_LOW_VIEW_COPY:
            score += 8
            signals.append(f"low_views:{views}")
        elif views < PIRACY_LOW_VIEW_COPY:
            score += 4
            signals.append(f"low_views:{views}")

    age_days = _channel_age_days(channel_info)
    if age_days is not None and age_days < 180:
        score += 8
        signals.append(f"new_channel:{age_days}d")

    ch_low = channel_title.lower()
    if ch_low and any(w in ch_low for w in _PIRATE_CHANNEL_WORDS):
        score += 8
        signals.append("pirate_channel_name")

    if duration >= PIRACY_MIN_DURATION_SECONDS and video.get("comment_count") == 0 and views and views >= 50:
        score += 5
        signals.append("comments_disabled_or_zero")

    score = max(0.0, min(score, 100.0))
    return {
        "heuristic_score": round(score, 1),
        "is_official": False,
        "signals": signals,
        "catalog_match": catalog_match,
        "priority": score,
    }


def _mark_bulk_channels(videos: List[dict]) -> None:
    """A channel hosting several official-titled or pirate-signalled videos is a dump channel."""
    per_channel: Dict[str, int] = {}
    for v in videos:
        sigs = (v.get("heuristic") or {}).get("signals") or []
        if v.get("channel_id") and any(s.startswith("catalog_title_match") for s in sigs):
            per_channel[v["channel_id"]] = per_channel.get(v["channel_id"], 0) + 1
    for v in videos:
        n = per_channel.get(v.get("channel_id") or "", 0)
        if n >= 3:
            h = v["heuristic"]
            h["signals"].append(f"channel_bulk_catalog_titles:{n}")
            h["heuristic_score"] = round(min(h["heuristic_score"] + 10, 100.0), 1)
            h["priority"] = h["heuristic_score"]


def annotate_and_prioritize(
    videos: List[dict],
    catalog: Optional[dict] = None,
    channel_map: Optional[Dict[str, dict]] = None,
    drop_official: bool = True,
    entity_name: str = "",
    course_terms: Optional[List[str]] = None,
    official_assets: Optional[dict] = None,
) -> List[dict]:
    """Attach heuristic + pirate-profile fields and sort by piracy evidence."""
    from core import funnel

    kept: List[dict] = []
    dropped_official: List[str] = []

    for v in videos:
        h = piracy_heuristic_score(
            v,
            catalog=catalog,
            channel_map=channel_map,
            entity_name=entity_name,
            course_terms=course_terms,
            official_assets=official_assets,
        )
        if h["is_official"] and drop_official:
            dropped_official.append(v.get("video_id", ""))
            continue
        v["heuristic"] = h
        kept.append(v)

    _mark_bulk_channels(kept)
    kept.sort(key=lambda x: x.get("heuristic", {}).get("priority", 0), reverse=True)

    if dropped_official:
        funnel.current().drop_many(dropped_official, "filter", "official_content")
        logger.info("Heuristics: dropped %d official videos from analysis set", len(dropped_official))
    logger.info(
        "Heuristics: prioritized %d candidates (top score=%.1f)",
        len(kept),
        kept[0]["heuristic"]["heuristic_score"] if kept else 0,
    )
    return kept


def select_channels_for_deep_crawl(
    videos: List[dict],
    channel_map: Optional[Dict[str, dict]] = None,
    official_channel_ids: Optional[set] = None,
    max_channels: int = 25,
    max_subscribers: int = 0,
    catalog: Optional[dict] = None,
    entity_name: str = "",
    official_assets: Optional[dict] = None,
) -> List[str]:
    """Pick suspicious channels to crawl (preferring small dump channels & evidence)."""
    official_channel_ids = official_channel_ids or set()
    best: Dict[str, float] = {}
    count: Dict[str, int] = {}

    for v in videos:
        cid = v.get("channel_id") or ""
        if not cid or cid in official_channel_ids:
            continue
        h = v.get("heuristic") or piracy_heuristic_score(
            v,
            catalog=catalog,
            channel_map=channel_map,
            entity_name=entity_name,
            official_assets=official_assets,
        )
        if h.get("is_official"):
            continue
        s = float(h.get("heuristic_score") or 0)
        best[cid] = max(best.get(cid, 0.0), s)
        if s >= 20:
            count[cid] = count.get(cid, 0) + 1

    ranked = sorted(
        best.items(),
        key=lambda x: x[1] + min(count.get(x[0], 0), 5) * 6,
        reverse=True,
    )
    selected = [cid for cid, s in ranked if s > 0][:max_channels]
    logger.info("Deep-crawl channel shortlist: %d channels", len(selected))
    return selected
