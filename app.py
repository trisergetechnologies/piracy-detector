"""Unified YouTube Piracy + Defamatory Content Detection API.

Phase A discovery upgrades (piracy):
  - Official catalog ingest (channel / playlist IDs)
  - Anti-viral search (date/relevance + long duration; no viewCount)
  - Obfuscated / brand-light query expansion
  - Deep-crawl of suspicious small channels
  - Cheap title/duration/channel heuristics to prioritize low-view copies

Phase B proof layer:
  - Audio fingerprint catalog index + suspect matching
  - Strong matches override LLM → PIRATED with match% confidence

Phase C Telegram (sibling platform):
  - Seed harvest from YouTube descriptions + manual seeds
  - Telethon channel scan, invite graph expansion, risk scores
  - Same fingerprint DB for Telegram media dumps

Phase D product layer:
  - Continuous monitors + alerts
  - False-positive review queue
  - Multi-platform DMCA / takedown packs

Endpoints
---------
POST /scan                 – full scan (piracy + defamatory)  [async]
POST /scan/defamatory      – defamatory-only [async]
POST /scan/piracy          – piracy-only [async]
POST /scan/telegram        – Telegram piracy scan [async]
GET  /scan/status/<scan_id>– poll scan progress
GET  /results/<scan_id>    – fetch results of a past scan
GET  /history              – list recent scans
GET  /telegram/seeds       – list harvested Telegram seeds
POST /report/takedown      – generate takedown report for flagged videos
GET/POST /monitors         – list / create continuous monitors
PATCH/DELETE /monitors/<id>
GET  /alerts               – list alerts
POST /alerts/read          – mark alerts read
GET  /review               – review queue (pending hits)
POST /review               – confirm / reject hit
GET  /health               – service health
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import threading
import time
import traceback
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from flask import Flask, Response, jsonify, request, session
from flask_cors import CORS
from werkzeug.security import check_password_hash

import config
import db
from config import (
    BENCHMARK_RESULT_FILE,
    DEFAMATORY_BIG_CHANNEL_MIN_CONFIDENCE,
    DEFAMATORY_BIG_CHANNEL_THRESHOLD,
    DEFAULT_MAX_RESULTS,
    ENRICH_MAX_VIDEOS,
    FEEDBACK_MAX_CHANNELS,
    FEEDBACK_MAX_TITLE_QUERIES,
    FINGERPRINT_ENABLED,
    MIN_CONFIDENCE,
    MONITOR_DEFAULT_INTERVAL_HOURS,
    TAKEDOWN_REQUIRE_CONFIRMED,
    THUMBNAIL_ANALYSIS_ENABLED,
)
from core import funnel
from core.catalog import ingest_official_catalog
from core.content_analyzer import (
    analyze_thumbnail,
    batch_classify_text,
)
from core.fingerprint_match import build_catalog_fingerprints, run_fingerprint_matching
from core.heuristics import annotate_and_prioritize
from core.monitor import (
    create_entity_monitor,
    emit_new_hit_alerts,
    filter_truly_new_hits,
    start_scheduler,
)
from core.scorer import keep_piracy_hit, score_videos
from core.search_engine import discover_videos
from core.telegram.client import telegram_status
from core.telegram.scanner import run_telegram_scan
from core.telegram.seeds import seeds_from_videos
from core.youtube_client import (
    YouTubeClient,
    format_duration,
    parse_duration,
    safe_int,
)
from report_generator import generate_takedown_report

# ---------------------------------------------------------------------------
# App setup
# ---------------------------------------------------------------------------

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

app = Flask(__name__)
CORS(app, supports_credentials=True)


def _session_secret() -> str:
    if config.SECRET_KEY:
        return config.SECRET_KEY
    material = config.AUTH_PASSWORD_HASH or config.AUTH_PASSWORD
    if material:
        return hashlib.sha256(b"piracy-session:" + material.encode()).hexdigest()
    return hashlib.sha256(os.urandom(32)).hexdigest()


app.secret_key = _session_secret()
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=config.AUTH_COOKIE_SECURE,
    SESSION_COOKIE_NAME="piracy_session",
    PERMANENT_SESSION_LIFETIME=timedelta(days=7),
)

_LOGIN_WINDOW_SECONDS = 15 * 60
_LOGIN_MAX_ATTEMPTS = 8
_login_failures: Dict[str, List[float]] = {}
_login_guard = threading.Lock()

# Public routes. Everything else requires the seeded operator session.
_PUBLIC_PATHS = {"/health", "/auth/login", "/auth/logout"}


def _auth_configured() -> bool:
    return bool(config.AUTH_EMAIL and (config.AUTH_PASSWORD or config.AUTH_PASSWORD_HASH))


def _password_matches(typed: str) -> bool:
    """True when the typed password matches AUTH_PASSWORD or a real hash.

    A plain password saved in AUTH_PASSWORD_HASH (no hash method) is accepted
    so a mistaken seed still signs in.
    """
    plain = config.AUTH_PASSWORD or ""
    if plain and hmac.compare_digest(plain, typed):
        return True
    stored = config.AUTH_PASSWORD_HASH or ""
    if not stored:
        return False
    try:
        if check_password_hash(stored, typed):
            return True
    except (TypeError, ValueError):
        if ":" not in stored and hmac.compare_digest(stored, typed):
            return True
    return False


def _client_ip() -> str:
    forwarded = request.headers.get("X-Forwarded-For", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.remote_addr or ""


def _login_blocked(ip: str) -> bool:
    now = time.time()
    with _login_guard:
        recent = [t for t in _login_failures.get(ip, []) if now - t < _LOGIN_WINDOW_SECONDS]
        _login_failures[ip] = recent
        return len(recent) >= _LOGIN_MAX_ATTEMPTS


def _login_failed(ip: str) -> None:
    now = time.time()
    with _login_guard:
        recent = [t for t in _login_failures.get(ip, []) if now - t < _LOGIN_WINDOW_SECONDS]
        recent.append(now)
        _login_failures[ip] = recent


def _login_succeeded(ip: str) -> None:
    with _login_guard:
        _login_failures.pop(ip, None)


@app.before_request
def _require_login():
    if request.method == "OPTIONS":
        return None
    path = request.path.rstrip("/") or "/"
    if path in _PUBLIC_PATHS:
        return None
    if not _auth_configured():
        return jsonify({
            "ok": False,
            "error": "Set AUTH_EMAIL and AUTH_PASSWORD in the server .env, then restart piracy-api.",
        }), 503
    if session.get("user") != config.AUTH_EMAIL:
        return jsonify({"ok": False, "error": "Login required"}), 401
    return None


def _page_params(default: int = 25, maximum: int = 50) -> tuple:
    try:
        page = int(request.args.get("page", 1))
    except (TypeError, ValueError):
        page = 1
    raw_size = request.args.get("page_size")
    if raw_size is None and request.args.get("limit") is not None:
        raw_size = request.args.get("limit")
    try:
        page_size = int(raw_size if raw_size is not None else default)
    except (TypeError, ValueError):
        page_size = default
    page = max(1, page)
    page_size = max(1, min(page_size, maximum))
    return page, page_size


def _page_meta(page: int, page_size: int, total: int) -> dict:
    total_pages = max(1, (total + page_size - 1) // page_size) if total else 1
    return {
        "page": page,
        "page_size": page_size,
        "total": total,
        "total_pages": total_pages,
    }


yt_client = YouTubeClient()

# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _parse_date(raw: Optional[str]) -> Optional[str]:
    """Accept ISO date, 'today', 'yesterday', '1 week', '1 month', etc."""
    if not raw:
        return None
    low = raw.strip().lower()
    now = datetime.utcnow()
    from datetime import timedelta

    shortcuts = {
        "today": now,
        "yesterday": now - timedelta(days=1),
        "1 week": now - timedelta(weeks=1),
        "1 week ago": now - timedelta(weeks=1),
        "1 month": now - timedelta(days=30),
        "1 month ago": now - timedelta(days=30),
    }
    if low in shortcuts:
        return shortcuts[low].strftime("%Y-%m-%dT00:00:00Z")
    # Try ISO parse
    for fmt in ("%Y-%m-%d", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M:%SZ"):
        try:
            dt = datetime.strptime(raw.strip(), fmt)
            return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        except ValueError:
            continue
    return None


def _feedback_from_confirmed(entity_name: str) -> Dict[str, List[str]]:
    """Search-set feedback: channels and titles of hits already confirmed
    (by content match or by a reviewer) feed the next scan. Read-only use of
    the existing detected_videos collection."""
    channels: List[str] = []
    titles: List[str] = []
    tg_channels: List[str] = []
    try:
        rows = db.list_detected_for_entity(entity_name, limit=500)
    except Exception as exc:
        logger.warning("Feedback lookup failed: %s", exc)
        return {"channels": [], "titles": [], "telegram": []}
    for row in rows:
        if row.get("review_status") == "false_positive":
            continue
        reason = str((row.get("score_result") or {}).get("reason") or "")
        if row.get("review_status") != "confirmed" and not reason.startswith("CONFIRMED:"):
            continue
        if (row.get("platform") or "youtube") == "telegram":
            url = row.get("channel_url") or ""
            if url and url not in tg_channels:
                tg_channels.append(url)
            continue
        cid = row.get("channel_id") or ""
        if cid and cid not in channels:
            channels.append(cid)
        title = " ".join(str(row.get("title") or "").split()[:8])
        if len(title) >= 8 and title not in titles:
            titles.append(title)
    return {
        "channels": channels[:FEEDBACK_MAX_CHANNELS],
        "titles": titles[:FEEDBACK_MAX_TITLE_QUERIES],
        "telegram": tg_channels[:FEEDBACK_MAX_CHANNELS],
    }


def _benchmark_snapshot() -> dict:
    """Last benchmark result (written by scripts/benchmark.py), if any."""
    try:
        with open(BENCHMARK_RESULT_FILE, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return {k: data.get(k) for k in ("run_at", "recall", "precision", "positives", "negatives")}
    except Exception:
        return {"recall": None, "note": "not measured yet - see scripts/benchmark.py"}


def _empty_edtech() -> dict:
    return {
        "courses": [],
        "teachers": [],
        "queries": [],
        "official_channel_id": "",
        "official_channel_title": "",
        "auto_channel": False,
        "playlists": [],
    }


def _public_edtech(profile: Optional[dict]) -> dict:
    profile = profile or {}
    return {
        "courses": list(profile.get("courses") or []),
        "teachers": list(profile.get("teachers") or []),
        "queries": list(profile.get("queries") or [])[:12],
        "official_channel_id": profile.get("official_channel_id") or "",
        "official_channel_title": profile.get("official_channel_title") or "",
        "auto_channel": bool(profile.get("auto_channel")),
        "expanded_by_model": bool(profile.get("expanded_by_model")),
    }


def _is_youtube_channel_ref(ref: str) -> bool:
    """A Telegram link pasted into the YouTube box is not a channel id."""
    low = (ref or "").strip().lower()
    if not low:
        return False
    return "t.me/" not in low and "telegram." not in low


def _match_official_channel(
    entity_name: str,
    official_channel_ids: Optional[List[str]],
) -> tuple:
    """Resolve the institution channel and its largest course playlists.

    Playlist ids are returned so the catalog is real lectures, not only the
    latest uploads. Subscriber count is not used.
    """
    from config import OFFICIAL_CHANNEL_LIMIT
    from core.edtech_keywords import fetch_playlist_titles, find_official_channels
    from core.youtube_client import is_resolvable_channel_ref, parse_channel_ref

    supplied = [c.strip() for c in (official_channel_ids or []) if c and str(c).strip()]
    profile = _empty_edtech()
    profile["skipped_refs"] = [c for c in supplied if not _is_youtube_channel_ref(c)]
    # A typed name ("KD Live") is not a channel id. Resolve handles and URLs,
    # and let the name search below find the real channel.
    ids: List[str] = []
    name_hints: List[str] = []
    for ref in supplied:
        if not _is_youtube_channel_ref(ref):
            continue
        if is_resolvable_channel_ref(ref):
            kind, value = parse_channel_ref(ref)
            cid = value if kind == "id" else None
            if not cid and yt_client is not None:
                try:
                    cid = yt_client.resolve_channel_id(ref)
                except Exception as exc:
                    logger.info("Official channel resolve failed for %s: %s", ref, exc)
            if cid and cid not in ids:
                ids.append(cid)
            elif ref not in name_hints:
                name_hints.append(ref)
        else:
            name_hints.append(ref)
    discovered = find_official_channels(
        entity_name, yt_client, limit=OFFICIAL_CHANNEL_LIMIT,
    )
    entity_key = " ".join((entity_name or "").lower().split())
    seen = {ch.get("channel_id") for ch in discovered}
    for hint in name_hints:
        if " ".join(hint.lower().split()) == entity_key:
            continue
        for ch in find_official_channels(hint, yt_client, limit=2):
            cid = ch.get("channel_id") or ""
            if cid and cid not in seen:
                seen.add(cid)
                discovered.append(ch)
    for ch in discovered:
        cid = ch.get("channel_id") or ""
        if cid and cid not in ids and len(ids) < OFFICIAL_CHANNEL_LIMIT:
            ids.append(cid)
    profile["channels"] = discovered
    if ids:
        profile["official_channel_id"] = ids[0]
    titles = [ch.get("title") for ch in discovered if ch.get("title")]
    if titles:
        profile["official_channel_title"] = ", ".join(titles)
        profile["auto_channel"] = not any(is_resolvable_channel_ref(c) for c in supplied)
    playlists = fetch_playlist_titles(yt_client, ids[:OFFICIAL_CHANNEL_LIMIT]) if ids else []
    profile["playlists"] = playlists
    extra_playlists: List[str] = []
    for row in playlists:
        if int(row.get("item_count") or 0) < 8:
            continue
        pid = row.get("playlist_id") or ""
        if pid and pid not in extra_playlists:
            extra_playlists.append(pid)
        if len(extra_playlists) >= 4:
            break
    return ids, extra_playlists, profile


def _learn_course_keywords(
    entity_name: str,
    catalog: Optional[dict],
    profile: dict,
    ai_intel: Optional[dict] = None,
) -> dict:
    from core.edtech_keywords import (
        course_search_queries,
        keywords_from_sources,
        refine_courses_with_model,
        sibling_channel_courses,
    )

    ai_intel = ai_intel or {}
    titles = [e.get("title") or "" for e in (catalog or {}).get("entries") or []]
    playlists = profile.get("playlists") or []
    kw = keywords_from_sources(entity_name, playlists, titles)

    # Put AI-discovered popular & recent paid courses FIRST so search prioritizes
    # real paid batches instead of noisy YouTube livestream fragments.
    courses: List[str] = []
    seen_c: set = set()
    for name in list(ai_intel.get("paid_courses") or []) + list(kw["courses"]) + list(
        sibling_channel_courses(entity_name, profile.get("channels") or [])
    ):
        clean = " ".join(str(name).split()).strip()
        if clean and clean.lower() not in seen_c:
            seen_c.add(clean.lower())
            courses.append(clean)

    playlist_titles = [
        (p.get("title") if isinstance(p, dict) else str(p)) for p in playlists
    ]
    source = "\n".join(
        t for t in playlist_titles + titles + [
            c.get("title") or "" for c in (profile.get("channels") or [])
        ] if t
    )
    expanded = refine_courses_with_model(entity_name, source)
    for name in expanded.get("courses") or []:
        clean = " ".join(str(name).split()).strip()
        if clean and clean.lower() not in seen_c:
            seen_c.add(clean.lower())
            courses.append(clean)

    teachers: List[str] = []
    seen_t: set = set()
    for name in list(ai_intel.get("teachers") or []) + list(kw["teachers"]) + list(
        expanded.get("teachers") or []
    ):
        clean = " ".join(str(name).split()).strip()
        if clean and clean.lower() not in seen_t:
            seen_t.add(clean.lower())
            teachers.append(clean)

    profile = dict(profile)
    profile["courses"] = courses[:12]
    profile["teachers"] = teachers[:6]
    profile["queries"] = course_search_queries(
        profile["courses"], profile["teachers"], entity_name=entity_name
    )
    profile["expanded_by_model"] = bool(ai_intel.get("used_ai") or expanded.get("used_model"))
    return profile


def _build_official_assets(
    entity_name: str,
    catalog: Optional[dict],
    edtech_profile: dict,
) -> tuple:
    """Discover free-AI EdTech intel + build the official ecosystem exclusion fingerprint."""
    from core.official_assets import discover_edtech_intel, extract_official_assets

    catalog = catalog or {}
    titles = [e.get("title") or "" for e in (catalog.get("entries") or [])[:60]]
    playlists = [
        (p.get("title") if isinstance(p, dict) else str(p))
        for p in (edtech_profile.get("playlists") or [])[:30]
    ]
    catalog_text = "\n".join(t for t in playlists + titles if t)

    ai_intel: Dict[str, Any] = {}
    try:
        ai_intel = discover_edtech_intel(entity_name, catalog_text=catalog_text)
        if ai_intel.get("used_ai"):
            logger.info(
                "AI EdTech intel (%s): %d paid courses, %d teachers, %d official channels, %d domains",
                ai_intel.get("provider"),
                len(ai_intel.get("paid_courses") or []),
                len(ai_intel.get("teachers") or []),
                len(ai_intel.get("official_channels") or []),
                len(ai_intel.get("official_domains") or []),
            )
    except Exception as exc:
        logger.warning("AI EdTech intel discovery skipped: %s", exc)

    official_ch_meta: Dict[str, dict] = {}
    off_ids = list(catalog.get("channel_ids") or [])
    if off_ids and yt_client is not None and hasattr(yt_client, "get_channels_batch"):
        try:
            official_ch_meta = yt_client.get_channels_batch(off_ids) or {}
        except Exception as exc:
            logger.info("Official channel metadata lookup skipped: %s", exc)

    assets = extract_official_assets(
        entity_name=entity_name,
        catalog=catalog,
        official_channel_meta=official_ch_meta,
        ai_intel=ai_intel,
    )
    for ch in edtech_profile.get("channels") or []:
        if ch.get("title"):
            assets["channel_titles"].add(str(ch["title"]).strip())
    return assets, ai_intel


def _telegram_terms(profile: dict) -> List[str]:
    terms = list(profile.get("courses") or [])
    for teacher in profile.get("teachers") or []:
        terms.append(f"{teacher} sir")
    return terms


def _scan_warnings(
    fn: funnel.Funnel,
    catalog: dict,
    wanted_catalog: bool,
    edtech: Optional[dict] = None,
) -> List[str]:
    """Plain-language reasons a scan may have missed content."""
    out: List[str] = []
    edtech = edtech or {}
    errors = fn.errors
    if errors.get("llm_auth_or_billing") or errors.get("llm_skipped_breaker_open"):
        out.append(
            "AI classifier unavailable (OpenAI key invalid or out of credits): "
            + fn.error_samples.get("llm_auth_or_billing", "")[:160]
            + " - results rely on catalog/content evidence only."
        )
    skipped = edtech.get("skipped_refs") or []
    if skipped:
        out.append(
            "These are not YouTube channels and were not used as the reference library: "
            + ", ".join(skipped[:4])
            + ". Put a Telegram link in the official Telegram field."
        )
    if catalog.get("unresolved"):
        out.append("Official channels/playlists not found: " + ", ".join(catalog["unresolved"]))
    if wanted_catalog and not catalog.get("entries"):
        out.append("Official catalog is empty, so content matching (transcript/audio) could not run.")
    elif not wanted_catalog:
        courses = edtech.get("courses") or []
        if courses:
            out.append(
                "No official YouTube channel matched this name, so copies could not be checked "
                "against real lectures. Search still used course names found next to the institution: "
                + ", ".join(courses[:6]) + "."
            )
        else:
            out.append(
                "No official YouTube channel matched this name, and no course list could be learned. "
                "Only the institution name was searched. Paste the official channel URL so lecture "
                "titles can be learned and copies checked against them."
            )
    if errors.get("transcript_rate_limited"):
        out.append(
            "YouTube rate-limited caption downloads (HTTP 429): some transcript checks were "
            "skipped this run. Fetched transcripts are cached, so the next scan continues."
        )
    if errors.get("youtube_api_quota"):
        out.append("YouTube API quota/rate limit hit; paid search was cut short (free sources still ran).")
    if errors.get("telegram_floodwait"):
        out.append("Telegram rate limit (FloodWait): remaining channels are scanned first on the next run.")
    return out


def _do_scan_work(
    scan_id: str,
    entity_name: str,
    entity_type: str,
    scan_type: str,
    max_results: int,
    min_conf: int,
    date_from: Optional[str],
    date_to: Optional[str],
    known_channels: List[str],
    do_thumbnails: bool,
    official_channel_ids: Optional[List[str]] = None,
    official_playlist_ids: Optional[List[str]] = None,
    enable_deep_crawl: bool = True,
    enable_fingerprinting: bool = True,
) -> None:
    """Heavy scan work that runs in a background thread."""
    fn = funnel.start(scan_id, "youtube", entity_name)
    try:
        logger.info("=== Scan %s started: %s (%s) [%s] ===", scan_id, entity_name, entity_type, scan_type)
        fp_summary: dict = {"enabled": False, "matches": 0}
        want_defamatory = scan_type in ("both", "defamatory")
        want_piracy = scan_type in ("both", "piracy")
        official_channel_ids = list(official_channel_ids or [])
        official_playlist_ids = list(official_playlist_ids or [])
        edtech_profile = _empty_edtech()
        if want_piracy:
            db.update_scan_progress(
                scan_id,
                "Learning courses and the official channel from the institution name...",
            )
            try:
                official_channel_ids, extra_playlists, edtech_profile = _match_official_channel(
                    entity_name, official_channel_ids
                )
                for pid in extra_playlists:
                    if pid not in official_playlist_ids:
                        official_playlist_ids.append(pid)
                if edtech_profile.get("auto_channel"):
                    fn.note("official_channel_auto", {
                        "channel_id": edtech_profile.get("official_channel_id"),
                        "title": edtech_profile.get("official_channel_title"),
                    })
            except Exception as exc:
                logger.warning("Edtech channel match failed: %s", exc)
                fn.error("edtech_channel", str(exc))
        wanted_catalog = bool(official_channel_ids or official_playlist_ids)

        # ----- Phase 0: Official catalog (rights-holder reference) -----
        catalog: dict = {
            "video_ids": set(),
            "channel_ids": set(),
            "entries": [],
            "title_index": [],
            "duration_map": {},
            "unresolved": [],
        }
        if want_piracy and wanted_catalog:
            db.update_scan_progress(scan_id, "Ingesting official content catalog...")
            catalog = ingest_official_catalog(
                yt_client,
                official_channel_ids=official_channel_ids,
                official_playlist_ids=official_playlist_ids,
            )
            logger.info(
                "Catalog: %d official videos, %d owned channels",
                len(catalog.get("video_ids") or []),
                len(catalog.get("channel_ids") or []),
            )

        official_assets: dict = {}
        if want_piracy:
            db.update_scan_progress(scan_id, "Learning paid courses and official sister channels with AI...")
            official_assets, ai_intel = _build_official_assets(entity_name, catalog, edtech_profile)
            # Keep catalog synced with discovered official sister channel IDs & titles
            catalog["channel_ids"] = set(catalog.get("channel_ids") or set()) | set(
                official_assets.get("channel_ids") or set()
            )
            catalog["channel_titles"] = set(catalog.get("channel_titles") or set()) | set(
                official_assets.get("channel_titles") or set()
            )
            fn.note("official_ecosystem", {
                "channel_ids": len(official_assets.get("channel_ids") or []),
                "channel_titles": sorted(official_assets.get("channel_titles") or [])[:12],
                "domains": sorted(official_assets.get("domains") or [])[:6],
                "telegram_whitelisted": sorted(official_assets.get("telegram_handles") or [])[:8],
            })
            try:
                edtech_profile = _learn_course_keywords(
                    entity_name, catalog, edtech_profile, ai_intel=ai_intel
                )
                fn.note("edtech_keywords", {
                    "courses": edtech_profile["courses"][:12],
                    "teachers": edtech_profile["teachers"][:6],
                    "query_count": len(edtech_profile["queries"]),
                    "expanded_by_model": bool(edtech_profile.get("expanded_by_model")),
                    "channels": edtech_profile.get("official_channel_title") or "",
                })
                logger.info(
                    "Edtech keywords: %d courses, %d teachers, %d queries",
                    len(edtech_profile["courses"]),
                    len(edtech_profile["teachers"]),
                    len(edtech_profile["queries"]),
                )
            except Exception as exc:
                logger.warning("Course keyword learning failed: %s", exc)
                fn.error("edtech_keywords", str(exc))

        # ----- Feedback: confirmed hits widen the search set -----
        feedback = _feedback_from_confirmed(entity_name) if want_piracy else {"channels": [], "titles": []}
        known_all = list(known_channels or [])
        known_all += [c for c in feedback["channels"] if c not in known_all]
        fn.note("feedback", {"channels": len(feedback["channels"]), "title_queries": len(feedback["titles"])})

        # ----- Phase 1: Discovery -----
        learned = edtech_profile.get("courses") or []
        discover_msg = "Discovering videos (course names first, then the institution name)..."
        if learned:
            discover_msg = "Searching courses: " + ", ".join(learned[:6]) + "..."
        db.update_scan_progress(scan_id, discover_msg)
        raw_videos = discover_videos(
            entity_name=entity_name,
            entity_type=entity_type,
            scan_type=scan_type,
            date_from=date_from,
            date_to=date_to,
            max_results_per_query=30,
            known_channel_ids=known_all or None,
            yt_client=yt_client,
            catalog=catalog,
            enable_deep_crawl=enable_deep_crawl and want_piracy,
            extra_queries=feedback["titles"],
            priority_queries=edtech_profile.get("queries") or None,
        )
        logger.info("Phase 1 complete: %d raw videos discovered", len(raw_videos))

        if not raw_videos:
            summary = {
                "total_analyzed": 0,
                "defamatory_found": 0,
                "pirated_found": 0,
                "legitimate_filtered": 0,
                "catalog_videos": len(catalog.get("video_ids") or []),
                "warnings": _scan_warnings(fn, catalog, wanted_catalog, edtech_profile)
                + ["No candidate videos were returned by any search source."],
                "edtech": _public_edtech(edtech_profile),
                "diagnostics": fn.compact(),
                "benchmark": _benchmark_snapshot(),
            }
            db.complete_scan(scan_id, summary)
            return

        # ----- Phase 1a: rank by evidence BEFORE any cut (never by discovery order) -----
        raw_videos = annotate_and_prioritize(
            raw_videos, catalog=catalog, drop_official=want_piracy, entity_name=entity_name,
            course_terms=edtech_profile.get("courses") or None,
            official_assets=official_assets or None,
        )
        if len(raw_videos) > ENRICH_MAX_VIDEOS:
            fn.drop_many([v["video_id"] for v in raw_videos[ENRICH_MAX_VIDEOS:]], "cap", "enrich_cap")
            raw_videos = raw_videos[:ENRICH_MAX_VIDEOS]

        # ----- Phase 1b: Enrich via YouTube Data API (1 unit per 50 videos) -----
        db.update_scan_progress(scan_id, f"Enriching {len(raw_videos)} videos...")
        video_ids = [v["video_id"] for v in raw_videos]
        enrich_ok = True
        try:
            video_details_list = yt_client.get_video_details(video_ids)
        except Exception as exc:
            # Keep going on search metadata rather than losing the whole scan.
            enrich_ok = False
            video_details_list = []
            logger.error("Enrichment failed, continuing with search metadata: %s", exc)
            fn.error("youtube_api_enrich", str(exc))
        video_details_map: Dict[str, dict] = {v["id"]: v for v in video_details_list}

        channel_ids_needed: set[str] = set()
        enriched: List[dict] = []
        for v in raw_videos:
            detail = video_details_map.get(v["video_id"])
            if detail is None and enrich_ok:
                fn.drop(v["video_id"], "enrich", "video_unavailable")  # deleted / private
                continue
            detail = detail or {}
            snippet = detail.get("snippet", {})
            stats = detail.get("statistics", {})
            cd = detail.get("contentDetails", {})

            v["title"] = v.get("title") or snippet.get("title", "")
            v["channel_id"] = v.get("channel_id") or snippet.get("channelId", "")
            v["channel_title"] = v.get("channel_title") or snippet.get("channelTitle", "")
            # Search results carry a truncated description; prefer the full one.
            v["description"] = snippet.get("description") or v.get("description") or ""
            v["tags"] = snippet.get("tags", [])
            v["published_at"] = snippet.get("publishedAt") or v.get("published_at") or ""
            v["thumbnail_url"] = v.get("thumbnail_url") or snippet.get("thumbnails", {}).get("high", {}).get("url", "")
            v["view_count"] = safe_int(stats.get("viewCount"))
            v["like_count"] = safe_int(stats.get("likeCount"))
            v["comment_count"] = safe_int(stats.get("commentCount"))
            dur = parse_duration(cd.get("duration", "")) or safe_int(v.get("duration_seconds"))
            v["duration_seconds"] = dur
            v["duration_formatted"] = format_duration(dur)

            if v["channel_id"]:
                channel_ids_needed.add(v["channel_id"])
            enriched.append(v)
        raw_videos = enriched

        try:
            channel_map: Dict[str, dict] = yt_client.get_channels_batch(list(channel_ids_needed))
        except Exception as exc:
            channel_map = {}
            fn.error("youtube_api_channels", str(exc))
        logger.info("Phase 1b complete: enriched %d videos, %d channels", len(raw_videos), len(channel_map))
        fn.stage("enriched", len(raw_videos))

        # ----- Phase 1c: re-rank with full metadata + pirate channel profile (subs/views/age) -----
        db.update_scan_progress(scan_id, "Ranking candidates by pirate profile (subs, views, links, titles)...")
        raw_videos = annotate_and_prioritize(
            raw_videos, catalog=catalog, channel_map=channel_map, drop_official=want_piracy,
            entity_name=entity_name, course_terms=edtech_profile.get("courses") or None,
            official_assets=official_assets or None,
        )
        if len(raw_videos) > max_results:
            for v in raw_videos[max_results:]:
                fn.drop(v["video_id"], "cap", "max_results",
                        heuristic_score=(v.get("heuristic") or {}).get("heuristic_score"))
            raw_videos = raw_videos[:max_results]
        fn.stage("after_filters", len(raw_videos))
        # Keep video_details_map aligned with trimmed set
        keep_ids = {v["video_id"] for v in raw_videos}
        video_details_map = {k: v for k, v in video_details_map.items() if k in keep_ids}

        # ----- Phase 1d: content verification (transcript, then audio fingerprint) -----
        if want_piracy and catalog.get("entries"):
            def _fp_progress(msg: str) -> None:
                db.update_scan_progress(scan_id, msg)

            fp_summary = run_fingerprint_matching(
                catalog=catalog,
                candidates=raw_videos,
                progress_cb=_fp_progress,
                audio=enable_fingerprinting and FINGERPRINT_ENABLED,
            )
            # Persist fingerprints for reuse across scans
            for v in raw_videos:
                fp = v.get("fingerprint")
                if fp and v.get("video_id"):
                    try:
                        db.save_fingerprint(v["video_id"], fp)
                    except Exception:
                        pass
            logger.info("Phase 1d content matching: %s", fp_summary)
        else:
            fp_summary = {
                "enabled": False,
                "matches": 0,
                "skipped_reason": "no_official_catalog" if want_piracy else "not_a_piracy_scan",
            }
        fn.stage("verified", sum(1 for v in raw_videos if (v.get("fingerprint_match") or {}).get("is_match")))

        # ----- Phase 2: Free AI Classification (batched EdTech piracy judge) -----
        db.update_scan_progress(scan_id, f"Classifying top candidates with AI...")
        text_results = batch_classify_text(
            raw_videos, entity_name, entity_type, scan_type, channel_map,
            official_assets=official_assets or None,
        )

        thumb_results: List[dict] = []
        for i, v in enumerate(raw_videos):
            txt = text_results[i]
            if (
                do_thumbnails
                and want_defamatory
                and txt.get("classification") == "DEFAMATORY"
                and v.get("thumbnail_url")
            ):
                db.update_scan_progress(scan_id, f"Analyzing thumbnails ({i+1}/{len(raw_videos)})...")
                tr = analyze_thumbnail(v["thumbnail_url"], entity_name)
            else:
                tr = {"is_negative_thumbnail": False, "confidence": 0, "description": "skipped"}
            thumb_results.append(tr)

        logger.info("Phase 2 complete: classified %d videos", len(raw_videos))

        # ----- Phase 3: Scoring -----
        db.update_scan_progress(scan_id, "Scoring and filtering results...")
        scored = score_videos(raw_videos, text_results, thumb_results, video_details_map, channel_map)

        defamatory: List[dict] = []
        pirated: List[dict] = []
        legitimate_count = 0
        tiers = {"confirmed": 0, "likely": 0, "weak": 0}
        weak_not_saved = 0

        for v, txt in zip(scored, text_results):
            sr = v.get("score_result", {})
            cls = sr.get("classification", "LEGITIMATE")
            conf = sr.get("confidence", 0)
            tier = str(sr.get("reason") or "").split(":", 1)[0].lower() if cls == "PIRATED" else ""

            # Skip classifications that don't match the requested scan_type
            if cls == "DEFAMATORY" and not want_defamatory:
                legitimate_count += 1
                fn.drop(v["video_id"], "classify", "defamatory_not_requested")
                continue
            if cls == "PIRATED" and not want_piracy:
                legitimate_count += 1
                fn.drop(v["video_id"], "classify", "piracy_not_requested")
                continue

            # Safety net: if the channel is large and the LLM said DEFAMATORY,
            # require a much higher confidence before treating it as defamatory.
            if cls == "DEFAMATORY":
                ch_info = channel_map.get(v.get("channel_id", ""))
                ch_subs = safe_int(
                    (ch_info or {}).get("statistics", {}).get("subscriberCount")
                )
                if ch_subs >= DEFAMATORY_BIG_CHANNEL_THRESHOLD:
                    if conf < DEFAMATORY_BIG_CHANNEL_MIN_CONFIDENCE:
                        logger.info(
                            "Skipping DEFAMATORY for big channel %s (%d subs, conf=%d < %d)",
                            v.get("channel_title", "?"), ch_subs, conf,
                            DEFAMATORY_BIG_CHANNEL_MIN_CONFIDENCE,
                        )
                        legitimate_count += 1
                        fn.drop(v["video_id"], "classify", "defamatory_big_channel")
                        continue

            if cls == "DEFAMATORY" and conf >= min_conf:
                v["platform"] = v.get("platform") or "youtube"
                v["review_status"] = v.get("review_status") or "pending"
                defamatory.append(v)
                db.save_detected_video(scan_id, {**v, "entity_name": entity_name})
                if v.get("channel_id"):
                    db.upsert_channel(v["channel_id"], {
                        "channel_title": v.get("channel_title", ""),
                        "platform": "youtube",
                        "last_offence": datetime.utcnow().isoformat() + "Z",
                    })
            elif cls == "PIRATED" and conf >= min_conf:
                ch_info = channel_map.get(v.get("channel_id", ""))
                keep, why = keep_piracy_hit(
                    v, entity_name, ch_info, catalog.get("channel_titles"),
                    official_assets=official_assets or None,
                )
                if not keep:
                    legitimate_count += 1
                    kind = "filter" if why == "official_channel" else "threshold"
                    fn.drop(v["video_id"], kind, why, confidence=conf)
                    continue
                v["platform"] = v.get("platform") or "youtube"
                v["review_status"] = v.get("review_status") or "pending"
                pirated.append(v)
                if tier in tiers:
                    tiers[tier] += 1
                db.save_detected_video(scan_id, {**v, "entity_name": entity_name})
                if v.get("channel_id"):
                    db.upsert_channel(v["channel_id"], {
                        "channel_title": v.get("channel_title", ""),
                        "platform": "youtube",
                        "last_offence": datetime.utcnow().isoformat() + "Z",
                    })
            else:
                legitimate_count += 1
                if cls == "PIRATED":
                    # Weak match under the confidence threshold: not saved, but never silent.
                    weak_not_saved += 1
                    fn.drop(v["video_id"], "threshold", "below_min_confidence", confidence=conf)
                    fn.weak_match({
                        "video_id": v["video_id"], "title": v.get("title"),
                        "channel_title": v.get("channel_title"),
                        "confidence": conf, "reason": sr.get("reason"),
                    })
                elif txt.get("llm_error"):
                    fn.drop(v["video_id"], "classify", "llm_unavailable_and_no_other_evidence")
                elif cls == "DEFAMATORY":
                    fn.drop(v["video_id"], "threshold", "below_min_confidence", confidence=conf)
                else:
                    fn.drop(v["video_id"], "classify", "no_piracy_evidence")

        # Phase C bridge: harvest Telegram seeds from non-official piracy videos only
        tg_seed_count = 0
        if want_piracy:
            bridge_pool = pirated + [
                v for v in scored
                if (v.get("heuristic") or {}).get("heuristic_score", 0) >= 40
            ]
            off_tg = set(official_assets.get("telegram_handles") or set())
            tg_seeds = [
                s for s in seeds_from_videos(bridge_pool or scored)
                if not (s.get("kind") == "public" and str(s.get("value") or "").lstrip("@").lower() in off_tg)
            ]
            if tg_seeds:
                db.save_telegram_seeds(entity_name, tg_seeds, scan_id=scan_id)
                tg_seed_count = len(tg_seeds)
                logger.info("Phase C bridge: harvested %d Telegram seeds", tg_seed_count)

        # Phase D: alert on first-seen hits
        all_flagged = defamatory + pirated
        fresh = filter_truly_new_hits(entity_name, all_flagged, scan_id)
        alerts_created = emit_new_hit_alerts(scan_id, entity_name, fresh, platform="youtube")

        fn.stage("confirmed", tiers["confirmed"])
        fn.stage("flagged", len(all_flagged))
        summary = {
            "total_analyzed": len(scored),
            "defamatory_found": len(defamatory),
            "pirated_found": len(pirated),
            "legitimate_filtered": legitimate_count,
            "catalog_videos": len(catalog.get("video_ids") or []),
            "deep_crawl_enabled": bool(enable_deep_crawl and want_piracy),
            "fingerprint": fp_summary,
            "telegram_seeds_harvested": tg_seed_count,
            "new_alerts": alerts_created,
            "tiers": {**tiers, "weak_below_threshold": weak_not_saved},
            "warnings": _scan_warnings(fn, catalog, wanted_catalog, edtech_profile) if want_piracy else [],
            "diagnostics": fn.compact(),
            "edtech": _public_edtech(edtech_profile) if want_piracy else {},
        }
        if not pirated and want_piracy:
            summary["benchmark"] = _benchmark_snapshot()
        db.complete_scan(scan_id, summary)

        logger.info("=== Scan %s done: %d defamatory, %d pirated %s, %d legitimate ===",
                     scan_id, len(defamatory), len(pirated), tiers, legitimate_count)

    except Exception as exc:
        logger.error("Scan %s failed: %s\n%s", scan_id, exc, traceback.format_exc())
        fn.error("scan_failed", str(exc))
        db.complete_scan(scan_id, {"error": str(exc), "diagnostics": fn.compact()})
    finally:
        fn.save()


def _do_telegram_scan_work(
    scan_id: str,
    entity_name: str,
    manual_seeds: Any,
    official_channel_ids: List[str],
    official_playlist_ids: List[str],
    enable_fingerprinting: bool,
    bridge_youtube_scan_id: Optional[str],
    min_conf: int,
    official_telegram: Any = None,
) -> None:
    """Background Telegram scan (Phase C)."""
    fn = funnel.start(scan_id, "telegram", entity_name)
    try:
        logger.info("=== Telegram scan %s started: %s ===", scan_id, entity_name)
        db.update_scan_progress(scan_id, "Preparing Telegram seeds...")

        youtube_videos: List[dict] = []
        if bridge_youtube_scan_id:
            youtube_videos = db.get_detected_videos(bridge_youtube_scan_id)
            db.update_scan_progress(
                scan_id,
                f"Bridging {len(youtube_videos)} YouTube hits → Telegram seeds...",
            )

        # Channels of earlier confirmed Telegram hits are always re-checked (feedback).
        feedback = _feedback_from_confirmed(entity_name)
        if feedback["telegram"]:
            if isinstance(manual_seeds, str):
                manual_seeds = [manual_seeds]
            manual_seeds = list(manual_seeds or []) + feedback["telegram"]

        # Same course list as YouTube: learned from the institution name, then
        # used as Telegram channel-search terms. File names are still matched
        # against the official catalog.
        official_channel_ids = list(official_channel_ids or [])
        official_playlist_ids = list(official_playlist_ids or [])
        edtech_profile = _empty_edtech()
        db.update_scan_progress(scan_id, "Learning course names for Telegram search...")
        try:
            official_channel_ids, extra_playlists, edtech_profile = _match_official_channel(
                entity_name, official_channel_ids
            )
            for pid in extra_playlists:
                if pid not in official_playlist_ids:
                    official_playlist_ids.append(pid)
        except Exception as exc:
            logger.warning("Edtech channel match failed: %s", exc)
            fn.error("edtech_channel", str(exc))

        catalog: Optional[dict] = None
        catalog_fp_index: List[dict] = []
        if official_channel_ids or official_playlist_ids:
            db.update_scan_progress(scan_id, "Loading official catalog (titles, durations)...")
            catalog = ingest_official_catalog(
                yt_client,
                official_channel_ids=official_channel_ids,
                official_playlist_ids=official_playlist_ids,
            )
            from core.ytdlp_opts import cookie_opts
            if enable_fingerprinting and FINGERPRINT_ENABLED and catalog.get("entries"):
                if cookie_opts():
                    db.update_scan_progress(scan_id, "Building official fingerprint index for TG media...")
                    catalog_fp_index = build_catalog_fingerprints(catalog)
                else:
                    logger.info(
                        "Skipping audio fingerprints: set YOUTUBE_COOKIES_FILE. "
                        "Title and duration matching still run."
                    )
                    db.update_scan_progress(
                        scan_id,
                        "YouTube cookies not set; matching Telegram files by title and duration...",
                    )
        official_assets, ai_intel = _build_official_assets(entity_name, catalog, edtech_profile)
        try:
            edtech_profile = _learn_course_keywords(
                entity_name, catalog, edtech_profile, ai_intel=ai_intel
            )
            fn.note("edtech_keywords", {
                "courses": edtech_profile["courses"][:12],
                "teachers": edtech_profile["teachers"][:6],
            })
        except Exception as exc:
            logger.warning("Course keyword learning failed: %s", exc)
            fn.error("edtech_keywords", str(exc))

        def _prog(msg: str) -> None:
            db.update_scan_progress(scan_id, msg)

        result = run_telegram_scan(
            entity_name=entity_name,
            manual_seeds=manual_seeds,
            youtube_videos=youtube_videos,
            catalog_fp_index=catalog_fp_index or None,
            enable_fingerprinting=enable_fingerprinting,
            official_telegram=official_telegram,
            progress_cb=_prog,
            catalog=catalog,
            extra_terms=_telegram_terms(edtech_profile),
            official_assets=official_assets,
        )

        if result.get("seeds"):
            db.save_telegram_seeds(entity_name, result["seeds"], scan_id=scan_id)
        if result.get("discovered_seeds"):
            db.save_telegram_seeds(entity_name, result["discovered_seeds"], scan_id=scan_id)

        hits = result.get("hits") or []
        saved = 0
        saved_hits: List[dict] = []
        tiers = {"confirmed": 0, "likely": 0, "weak": 0}
        for hit in hits:
            tier = str(hit.get("reason") or "").split(":", 1)[0].lower()
            if int(hit.get("confidence") or 0) < min_conf:
                # Weak match under the threshold: logged with its reason, not saved.
                fn.drop(hit.get("video_id"), "threshold", "below_min_confidence",
                        confidence=hit.get("confidence"))
                fn.weak_match({
                    "video_id": hit.get("video_id"), "url": hit.get("url"),
                    "channel_title": hit.get("channel_title"),
                    "confidence": hit.get("confidence"), "reason": hit.get("reason"),
                })
                continue
            if tier in tiers:
                tiers[tier] += 1
            # Normalize into detected_videos shape
            record = {
                **hit,
                "entity_name": entity_name,
                "platform": "telegram",
                "review_status": "pending",
                "score_result": {
                    "classification": hit.get("classification", "PIRATED"),
                    "confidence": hit.get("confidence", 0),
                    "severity": hit.get("severity", "medium"),
                    "reason": hit.get("reason", ""),
                    "final_score": float(hit.get("confidence") or 0),
                    "fingerprint_match": hit.get("fingerprint_match"),
                },
            }
            db.save_detected_video(scan_id, record)
            saved_hits.append(record)
            if hit.get("channel_id"):
                db.upsert_channel(str(hit["channel_id"]), {
                    "channel_title": hit.get("channel_title", ""),
                    "platform": "telegram",
                    "last_offence": datetime.utcnow().isoformat() + "Z",
                })
            saved += 1

        fresh = filter_truly_new_hits(entity_name, saved_hits, scan_id)
        alerts_created = emit_new_hit_alerts(
            scan_id, entity_name, fresh, platform="telegram"
        )

        stats = result.get("stats") or {}
        fn.stage("after_filters", stats.get("channels_scanned", 0))
        fn.stage("verified", stats.get("fingerprint_matches", 0))
        fn.stage("confirmed", tiers["confirmed"])
        fn.stage("flagged", saved)
        warnings = _scan_warnings(
            fn, catalog or {}, bool(official_channel_ids or official_playlist_ids), edtech_profile
        )
        if result.get("warning"):
            warnings.append(result["warning"])

        summary = {
            "platform": "telegram",
            "mode": result.get("mode"),
            "total_analyzed": stats.get("messages_scanned", 0),
            "defamatory_found": 0,
            "pirated_found": saved,
            "legitimate_filtered": max(len(hits) - saved, 0),
            "new_alerts": alerts_created,
            "tiers": {**tiers, "weak_below_threshold": max(len(hits) - saved, 0)},
            "warnings": warnings,
            "diagnostics": fn.compact(),
            "catalog_videos": len((catalog or {}).get("video_ids") or []),
            "edtech": _public_edtech(edtech_profile),
            "telegram": {
                "seeds": len(result.get("seeds") or []),
                "discovered_seeds": len(result.get("discovered_seeds") or []),
                "official_telegram": result.get("official_telegram") or [],
                "channels_scanned": stats.get("channels_scanned", 0),
                "channels_inaccessible": stats.get("channels_inaccessible", 0),
                "channels_deferred": stats.get("channels_deferred", 0),
                "search_queries": stats.get("search_queries", 0),
                "search_channels_found": stats.get("search_channels_found", 0),
                "stopped_reason": stats.get("stopped_reason"),
                "fingerprint_matches": stats.get("fingerprint_matches", 0),
                "official_channels_skipped_hits": stats.get(
                    "official_channels_skipped_hits", 0
                ),
                "soft_signals_ignored": stats.get("soft_signals_ignored", 0),
                "youtube_bridge_seeds": result.get("youtube_bridge_seeds", 0),
                "warning": result.get("warning"),
                "error": result.get("error"),
                "top_channels": [
                    {
                        "title": (c.get("meta") or {}).get("title"),
                        "username": (c.get("meta") or {}).get("username"),
                        "url": (c.get("meta") or {}).get("url") or (c.get("seed") or {}).get("url"),
                        "risk_score": (c.get("risk") or {}).get("risk_score"),
                        "severity": (c.get("risk") or {}).get("severity"),
                        "signals": (c.get("risk") or {}).get("signals"),
                        "hits_count": c.get("hits_count", 0),
                    }
                    for c in (result.get("channels") or [])[:20]
                ],
            },
        }
        if not saved:
            summary["benchmark"] = _benchmark_snapshot()
        if result.get("error") and result.get("mode") != "seeds_only":
            summary["error"] = result["error"]

        db.complete_scan(scan_id, summary)
        logger.info(
            "=== Telegram scan %s done: mode=%s hits=%d saved=%d %s ===",
            scan_id, result.get("mode"), len(hits), saved, tiers,
        )
    except Exception as exc:
        logger.error("Telegram scan %s failed: %s\n%s", scan_id, exc, traceback.format_exc())
        fn.error("scan_failed", str(exc))
        db.complete_scan(scan_id, {"error": str(exc), "platform": "telegram",
                                   "diagnostics": fn.compact()})
    finally:
        fn.save()


def _start_scan(scan_type: str) -> tuple[Response, int]:
    """Parse request, create scan record, kick off background thread, return immediately."""
    data: dict = request.get_json(force=True)

    entity_name = data.get("entity_name", "").strip()
    if not entity_name:
        return jsonify({"ok": False, "error": "Missing 'entity_name'"}), 400

    entity_type = data.get("entity_type", "generic")
    max_results = min(int(data.get("max_results", DEFAULT_MAX_RESULTS)), 500)
    min_conf = int(data.get("min_confidence", MIN_CONFIDENCE))
    date_from = _parse_date(data.get("date_from"))
    date_to = _parse_date(data.get("date_to"))
    known_channels: List[str] = data.get("known_channels_to_monitor", []) or []
    do_thumbnails: bool = data.get("analyze_thumbnails", THUMBNAIL_ANALYSIS_ENABLED)

    # Phase A inputs – official catalog + deep crawl
    official_channel_ids: List[str] = data.get("official_channel_ids", []) or []
    official_playlist_ids: List[str] = data.get("official_playlist_ids", []) or []
    # Also accept comma/newline-separated strings from the dashboard
    if isinstance(official_channel_ids, str):
        official_channel_ids = [x.strip() for x in official_channel_ids.replace("\n", ",").split(",") if x.strip()]
    if isinstance(official_playlist_ids, str):
        official_playlist_ids = [x.strip() for x in official_playlist_ids.replace("\n", ",").split(",") if x.strip()]
    if isinstance(known_channels, str):
        known_channels = [x.strip() for x in known_channels.replace("\n", ",").split(",") if x.strip()]

    enable_deep_crawl: bool = bool(data.get("enable_deep_crawl", True))
    enable_fingerprinting: bool = bool(data.get("enable_fingerprinting", FINGERPRINT_ENABLED))

    scan_id = db.create_scan(entity_name, entity_type, scan_type, {
        "max_results": max_results,
        "min_confidence": min_conf,
        "date_from": date_from,
        "date_to": date_to,
        "official_channel_ids": official_channel_ids,
        "official_playlist_ids": official_playlist_ids,
        "enable_deep_crawl": enable_deep_crawl,
        "enable_fingerprinting": enable_fingerprinting,
        "known_channels_to_monitor": known_channels,
    })

    thread = threading.Thread(
        target=_do_scan_work,
        args=(
            scan_id, entity_name, entity_type, scan_type,
            max_results, min_conf, date_from, date_to,
            known_channels, do_thumbnails,
            official_channel_ids, official_playlist_ids, enable_deep_crawl,
            enable_fingerprinting,
        ),
        daemon=True,
    )
    thread.start()

    return jsonify({
        "ok": True,
        "scan_id": scan_id,
        "entity_name": entity_name,
        "status": "running",
        "message": "Scan started. Poll GET /scan/status/<scan_id> for progress.",
    }), 202


def _serialize_video(v: dict) -> dict:
    """Flatten a video dict for the JSON response."""
    sr = v.get("score_result", {})
    heur = v.get("heuristic") or {}
    return {
        "video_id": v.get("video_id"),
        "title": v.get("title"),
        "url": v.get("url") or f"https://www.youtube.com/watch?v={v.get('video_id', '')}",
        "channel_title": v.get("channel_title"),
        "channel_id": v.get("channel_id"),
        "channel_url": v.get("channel_url") or f"https://www.youtube.com/channel/{v.get('channel_id', '')}",
        "published_at": v.get("published_at"),
        "views": v.get("view_count"),
        "likes": v.get("like_count"),
        "comments": v.get("comment_count"),
        "duration": v.get("duration_formatted"),
        "thumbnail_url": v.get("thumbnail_url"),
        "classification": sr.get("classification") or v.get("classification"),
        "confidence": sr.get("confidence") if sr.get("confidence") is not None else v.get("confidence"),
        "severity": sr.get("severity") or v.get("severity"),
        "reason": sr.get("reason") or v.get("reason"),
        "final_score": sr.get("final_score") if sr.get("final_score") is not None else v.get("final_score"),
        "thumbnail_analysis": sr.get("thumbnail_analysis", {}).get("description", ""),
        "sub_scores": sr.get("sub_scores"),
        "heuristic_score": heur.get("heuristic_score"),
        "heuristic_signals": heur.get("signals"),
        "catalog_match": heur.get("catalog_match"),
        "discovery_source": v.get("source"),
        "fingerprint_match": v.get("fingerprint_match") or sr.get("fingerprint_match"),
        "platform": v.get("platform") or "youtube",
        "message_id": v.get("message_id"),
        "review_status": v.get("review_status") or "pending",
        "review_note": v.get("review_note") or "",
        "scan_id": v.get("scan_id"),
    }


def _serialize_list(videos: List[dict]) -> List[dict]:
    return [_serialize_video(v) for v in videos]


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@app.route("/scan", methods=["POST"])
def scan_both():
    """Unified scan – detects both piracy and defamatory content (async)."""
    resp, code = _start_scan("both")
    return resp, code


@app.route("/scan/defamatory", methods=["POST"])
def scan_defamatory():
    """Scan only for defamatory / meme / troll content (async)."""
    resp, code = _start_scan("defamatory")
    return resp, code


@app.route("/scan/piracy", methods=["POST"])
def scan_piracy():
    """Scan only for pirated / unauthorized re-uploads (async)."""
    resp, code = _start_scan("piracy")
    return resp, code


@app.route("/scan/telegram", methods=["POST"])
def scan_telegram():
    """Phase C – Telegram piracy scan (async).

    Body:
      entity_name (required)
      telegram_seeds: list/string of @channels / t.me links
      official_telegram: list/string of rights-holder Telegram channels (whitelist)
      bridge_youtube_scan_id: optional prior YouTube scan to harvest t.me seeds
      official_channel_ids / official_playlist_ids: for fingerprint proof
      enable_fingerprinting: bool
      min_confidence: int
    """
    data: dict = request.get_json(force=True)
    entity_name = (data.get("entity_name") or "").strip()
    if not entity_name:
        return jsonify({"ok": False, "error": "Missing 'entity_name'"}), 400

    manual_seeds = data.get("telegram_seeds") or data.get("seeds") or []
    official_telegram = (
        data.get("official_telegram")
        or data.get("official_telegram_seeds")
        or data.get("official_telegram_channels")
        or []
    )
    official_channel_ids = data.get("official_channel_ids", []) or []
    official_playlist_ids = data.get("official_playlist_ids", []) or []
    if isinstance(official_channel_ids, str):
        official_channel_ids = [x.strip() for x in official_channel_ids.replace("\n", ",").split(",") if x.strip()]
    if isinstance(official_playlist_ids, str):
        official_playlist_ids = [x.strip() for x in official_playlist_ids.replace("\n", ",").split(",") if x.strip()]

    enable_fingerprinting = bool(data.get("enable_fingerprinting", FINGERPRINT_ENABLED))
    bridge_youtube_scan_id = (data.get("bridge_youtube_scan_id") or "").strip() or None
    min_conf = int(data.get("min_confidence", MIN_CONFIDENCE))

    # Also pull stored seeds for this entity if requested
    if data.get("include_stored_seeds", True):
        stored = db.list_telegram_seeds(entity_name)
        if stored:
            if isinstance(manual_seeds, str):
                manual_seeds = [manual_seeds] + [s.get("url") or s.get("value") for s in stored]
            elif isinstance(manual_seeds, list):
                manual_seeds = list(manual_seeds) + [s.get("url") or s.get("value") for s in stored]

    scan_id = db.create_scan(entity_name, data.get("entity_type", "educator"), "telegram", {
        "min_confidence": min_conf,
        "enable_fingerprinting": enable_fingerprinting,
        "bridge_youtube_scan_id": bridge_youtube_scan_id,
        "official_channel_ids": official_channel_ids,
        "official_playlist_ids": official_playlist_ids,
        "official_telegram": official_telegram,
    })

    thread = threading.Thread(
        target=_do_telegram_scan_work,
        args=(
            scan_id,
            entity_name,
            manual_seeds,
            official_channel_ids,
            official_playlist_ids,
            enable_fingerprinting,
            bridge_youtube_scan_id,
            min_conf,
            official_telegram,
        ),
        daemon=True,
    )
    thread.start()

    return jsonify({
        "ok": True,
        "scan_id": scan_id,
        "entity_name": entity_name,
        "status": "running",
        "message": "Telegram scan started. Poll GET /scan/status/<scan_id>.",
        "telegram": telegram_status(),
    }), 202


@app.route("/telegram/seeds", methods=["GET"])
def telegram_seeds():
    """List harvested Telegram seeds (optionally filter by entity_name)."""
    entity_name = request.args.get("entity_name")
    page, page_size = _page_params(default=50, maximum=50)
    seeds, total = db.page_telegram_seeds(
        entity_name=entity_name,
        skip=(page - 1) * page_size,
        limit=page_size,
    )
    return jsonify({
        "ok": True,
        "seeds": seeds,
        "telegram": telegram_status(),
        **_page_meta(page, page_size, total),
    })


@app.route("/scan/status/<scan_id>", methods=["GET"])
def scan_status(scan_id: str):
    """Poll scan progress. Returns status, progress message, and summary when done."""
    scan = db.get_scan(scan_id)
    if not scan:
        return jsonify({"ok": False, "error": "Scan not found"}), 404

    result: dict = {
        "ok": True,
        "scan_id": scan_id,
        "status": scan.get("status", "running"),
        "progress": scan.get("progress", "Starting..."),
    }

    if scan.get("status") == "completed":
        result["summary"] = scan.get("summary", {})

    return jsonify(result)


@app.route("/results/<scan_id>", methods=["GET"])
def get_results(scan_id: str):
    """One page of hits for a previous scan.

    Query: page, page_size (max 48), classification=ALL|DEFAMATORY|PIRATED.
    """
    scan = db.get_scan(scan_id)
    if not scan:
        return jsonify({"ok": False, "error": "Scan not found"}), 404
    page, page_size = _page_params(default=24, maximum=48)
    classification = (request.args.get("classification") or "ALL").strip().upper()
    videos, total = db.page_detected_videos(
        scan_id,
        skip=(page - 1) * page_size,
        limit=page_size,
        classification=classification,
    )
    return jsonify({
        "ok": True,
        "scan": scan,
        "detected_videos": _serialize_list(videos),
        "counts": db.count_detected_classes(scan_id),
        **_page_meta(page, page_size, total),
    })


@app.route("/history", methods=["GET"])
def history():
    """List scans, one page at a time. Optional q= filters entity name."""
    page, page_size = _page_params(default=25, maximum=50)
    scans, total = db.page_scans(
        skip=(page - 1) * page_size,
        limit=page_size,
        entity_query=request.args.get("q") or "",
    )
    return jsonify({"ok": True, "scans": scans, **_page_meta(page, page_size, total)})


@app.route("/channels", methods=["GET"])
def channels():
    """List channels that have been flagged for offending content."""
    page, page_size = _page_params(default=25, maximum=50)
    chs, total = db.page_channels(skip=(page - 1) * page_size, limit=page_size)
    return jsonify({"ok": True, "channels": chs, **_page_meta(page, page_size, total)})


@app.route("/report/takedown", methods=["POST"])
def takedown_report():
    """Generate DMCA + defamation takedown reports (YouTube + Telegram).

    Body: { "scan_id": "...", "entity_name": "...", "complainant_name": "...",
            "contact_email": "...", "entity_type": "...",
            "require_confirmed": bool (optional) }
    """
    data = request.get_json(force=True)
    scan_id = data.get("scan_id")
    if not scan_id:
        return jsonify({"ok": False, "error": "Missing 'scan_id'"}), 400

    videos = db.get_detected_videos(scan_id)
    if not videos:
        return jsonify({"ok": False, "error": "No detected videos for this scan"}), 404

    require_confirmed = bool(data.get("require_confirmed", TAKEDOWN_REQUIRE_CONFIRMED))
    report = generate_takedown_report(
        videos=videos,
        entity_name=data.get("entity_name", ""),
        entity_type=data.get("entity_type", "individual"),
        complainant_name=data.get("complainant_name", ""),
        contact_email=data.get("contact_email", ""),
        require_confirmed=require_confirmed,
    )

    report_id = db.save_takedown_report({
        "scan_id": scan_id,
        **report,
    })
    report["report_id"] = report_id

    return jsonify({"ok": True, **report})


# ---------------------------------------------------------------------------
# Phase D – monitors, alerts, review queue
# ---------------------------------------------------------------------------


@app.route("/monitors", methods=["GET"])
def monitors_list():
    return jsonify({"ok": True, "monitors": db.list_monitors()})


@app.route("/monitors", methods=["POST"])
def monitors_create():
    data = request.get_json(force=True)
    entity_name = (data.get("entity_name") or "").strip()
    if not entity_name:
        return jsonify({"ok": False, "error": "Missing entity_name"}), 400

    platforms = data.get("platforms") or ["youtube"]
    if isinstance(platforms, str):
        platforms = [p.strip() for p in platforms.split(",") if p.strip()]

    monitor_id = create_entity_monitor(
        entity_name=entity_name,
        entity_type=data.get("entity_type", "educator"),
        platforms=platforms,
        interval_hours=float(data.get("interval_hours", MONITOR_DEFAULT_INTERVAL_HOURS)),
        scan_params=data.get("scan_params") or {
            "official_channel_ids": data.get("official_channel_ids") or [],
            "official_playlist_ids": data.get("official_playlist_ids") or [],
            "known_channels_to_monitor": data.get("known_channels_to_monitor") or [],
            "telegram_seeds": data.get("telegram_seeds") or [],
            "max_results": data.get("max_results", 100),
            "min_confidence": data.get("min_confidence", MIN_CONFIDENCE),
            "enable_deep_crawl": data.get("enable_deep_crawl", True),
            "enable_fingerprinting": data.get("enable_fingerprinting", True),
        },
        enabled=bool(data.get("enabled", True)),
    )
    return jsonify({"ok": True, "monitor_id": monitor_id, "monitor": db.get_monitor(monitor_id)}), 201


@app.route("/monitors/<monitor_id>", methods=["PATCH"])
def monitors_update(monitor_id: str):
    data = request.get_json(force=True) or {}
    allowed = {
        k: data[k]
        for k in (
            "enabled", "interval_hours", "platforms", "scan_params",
            "entity_type", "next_run_at",
        )
        if k in data
    }
    if not allowed:
        return jsonify({"ok": False, "error": "No updatable fields"}), 400
    mon = db.update_monitor(monitor_id, allowed)
    if not mon:
        return jsonify({"ok": False, "error": "Monitor not found"}), 404
    return jsonify({"ok": True, "monitor": mon})


@app.route("/monitors/<monitor_id>", methods=["DELETE"])
def monitors_delete(monitor_id: str):
    if not db.delete_monitor(monitor_id):
        return jsonify({"ok": False, "error": "Monitor not found"}), 404
    return jsonify({"ok": True})


@app.route("/monitors/<monitor_id>/run", methods=["POST"])
def monitors_run_now(monitor_id: str):
    """Force a monitor due immediately (scheduler picks it up on next tick)."""
    mon = db.get_monitor(monitor_id)
    if not mon:
        return jsonify({"ok": False, "error": "Monitor not found"}), 404
    db.update_monitor(monitor_id, {
        "next_run_at": datetime.utcnow().isoformat() + "Z",
        "enabled": True,
    })
    return jsonify({"ok": True, "message": "Monitor queued for next scheduler tick"})


@app.route("/alerts", methods=["GET"])
def alerts_list():
    unread_only = request.args.get("unread", "false").lower() in ("1", "true", "yes")
    page, page_size = _page_params(default=20, maximum=50)
    alerts, total = db.page_alerts(
        skip=(page - 1) * page_size,
        limit=page_size,
        unread_only=unread_only,
    )
    return jsonify({"ok": True, "alerts": alerts, **_page_meta(page, page_size, total)})


@app.route("/alerts/read", methods=["POST"])
def alerts_mark_read():
    data = request.get_json(force=True) or {}
    if data.get("all"):
        n = db.mark_all_alerts_read()
        return jsonify({"ok": True, "marked": n})
    alert_id = data.get("alert_id")
    if not alert_id:
        return jsonify({"ok": False, "error": "Missing alert_id"}), 400
    alert = db.mark_alert_read(alert_id, read=bool(data.get("read", True)))
    if not alert:
        return jsonify({"ok": False, "error": "Alert not found"}), 404
    return jsonify({"ok": True, "alert": alert})


@app.route("/review", methods=["GET"])
def review_queue():
    status = request.args.get("status", "pending")
    entity_name = request.args.get("entity_name")
    page, page_size = _page_params(default=20, maximum=50)
    items, total = db.page_review_queue(
        status=status,
        entity_name=entity_name,
        skip=(page - 1) * page_size,
        limit=page_size,
    )
    return jsonify({
        "ok": True,
        "items": [_serialize_video(v) for v in items],
        **_page_meta(page, page_size, total),
    })


@app.route("/review", methods=["POST"])
def review_decide():
    """Confirm or reject a detected hit.

    Body: { scan_id, video_id, decision: confirmed|false_positive, note? }
    """
    data = request.get_json(force=True) or {}
    scan_id = data.get("scan_id")
    video_id = data.get("video_id")
    decision = data.get("decision") or data.get("review_status")
    if not scan_id or not video_id or decision not in ("confirmed", "false_positive", "pending"):
        return jsonify({
            "ok": False,
            "error": "Need scan_id, video_id, decision in confirmed|false_positive|pending",
        }), 400
    updated = db.update_review_status(
        scan_id, video_id, decision, note=data.get("note") or ""
    )
    if not updated:
        return jsonify({"ok": False, "error": "Hit not found"}), 404
    return jsonify({"ok": True, "item": _serialize_video(updated)})


@app.route("/auth/login", methods=["POST"])
def auth_login():
    """Sign in with the seeded operator email and password."""
    if not _auth_configured():
        return jsonify({
            "ok": False,
            "error": "Set AUTH_EMAIL and AUTH_PASSWORD in the server .env, then restart piracy-api.",
        }), 503
    data = request.get_json(silent=True) or {}
    email = (data.get("email") or "").strip().lower()
    password = data.get("password") or ""
    ip = _client_ip()
    if _login_blocked(ip):
        return jsonify({
            "ok": False,
            "error": "Too many attempts. Try again in a few minutes.",
        }), 429
    if email != config.AUTH_EMAIL or not _password_matches(password):
        _login_failed(ip)
        return jsonify({"ok": False, "error": "Invalid email or password"}), 401
    _login_succeeded(ip)
    session.clear()
    session.permanent = True
    session["user"] = email
    return jsonify({"ok": True, "email": email})


@app.route("/auth/logout", methods=["POST"])
def auth_logout():
    session.clear()
    return jsonify({"ok": True})


@app.route("/auth/me", methods=["GET"])
def auth_me():
    if not _auth_configured():
        return jsonify({
            "ok": False,
            "error": "Set AUTH_EMAIL and AUTH_PASSWORD in the server .env, then restart piracy-api.",
        }), 503
    if session.get("user") != config.AUTH_EMAIL:
        return jsonify({"ok": False, "error": "Login required"}), 401
    return jsonify({"ok": True, "email": session.get("user")})


@app.route("/health", methods=["GET"])
def health():
    from core.llm_client import provider_status

    return jsonify({
        "ok": True,
        "service": "Unified Content Detection System",
        "database": db.db_status(),
        "youtube_api": yt_client.quota_status,
        "telegram": telegram_status(),
        "ai": provider_status(),
        "monitors": len(db.list_monitors()),
        "alerts_unread": db.count_alerts(unread_only=True),
        "auth_configured": _auth_configured(),
        "timestamp": datetime.utcnow().isoformat() + "Z",
    })


# ---------------------------------------------------------------------------
# Error handlers
# ---------------------------------------------------------------------------

@app.errorhandler(404)
def not_found(e):
    return jsonify({"ok": False, "error": "Endpoint not found"}), 404


@app.errorhandler(500)
def server_error(e):
    return jsonify({"ok": False, "error": "Internal server error"}), 500


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    print("=" * 64)
    print("  UNIFIED CONTENT DETECTION SYSTEM")
    print("  Piracy + Defamatory Content Detection")
    print("=" * 64)
    print(f"  Database  : {db.db_status()}")
    print(f"  YT Keys   : {len(yt_client.api_keys)}")
    print("=" * 64)
    print("  POST /scan               – full scan (piracy + defamatory) [async]")
    print("  POST /scan/defamatory    – defamatory-only [async]")
    print("  POST /scan/piracy        – piracy-only [async]")
    print("  POST /scan/telegram      – Telegram piracy scan [async]")
    print("  GET  /scan/status/<id>   – poll scan progress")
    print("  GET  /results/<scan_id>  – past scan results")
    print("  GET  /telegram/seeds     – harvested Telegram seeds")
    print("  GET  /history            – list recent scans")
    print("  GET  /channels           – flagged channels")
    print("  POST /report/takedown    – generate takedown report")
    print("  GET/POST /monitors       – continuous monitors")
    print("  GET  /alerts             – alert feed")
    print("  GET/POST /review         – false-positive review queue")
    print("  GET  /health             – service health")
    print("=" * 64)
    print(f"  Telegram : {telegram_status()}")
    print("  Starting on http://0.0.0.0:5000 ...")
    print("=" * 64)

    start_scheduler(_do_scan_work, _do_telegram_scan_work)
    app.run(host="0.0.0.0", port=5000, debug=False)


# Also start scheduler when imported under a WSGI server
start_scheduler(_do_scan_work, _do_telegram_scan_work)
