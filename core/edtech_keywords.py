"""Learn an edtech institution's courses from its public YouTube presence.

Callers usually know the institution and not the course list. Pirates title
re-uploads with the course or batch ("Arjuna JEE 2026", "CA Foundation
Fastrack") and often drop the brand. Playlist titles and repeated lecture
titles are those names.

Channel choice uses the title only. Subscriber count is not a factor, so a
small institute is matched the same way as a large one.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Dict, List, Optional
from urllib.parse import quote_plus

from core.catalog import normalize_title

logger = logging.getLogger(__name__)

_UC = re.compile(r"UC[\w-]{22}")
_YEAR = re.compile(r"20\d{2}$")
_SIR = re.compile(r"(?i)\b([a-z]{3,15})\s+sir\b")

# Words that describe a video, not a product name.
_GENERIC = {
    "the", "and", "for", "with", "from", "your", "our", "new", "all", "full",
    "complete", "free", "paid", "premium", "online", "offline", "live",
    "recorded", "record", "recording", "lecture", "lectures", "class", "classes",
    "batch", "course", "courses", "chapter", "chapters", "session", "sessions",
    "day", "part", "episode", "official", "video", "videos", "pdf", "notes",
    "note", "sir", "mam", "crash", "revision", "marathon", "practice",
    "question", "questions", "solution", "solutions", "explained", "explanation",
    "introduction", "intro", "numerical", "numericals", "one", "shot", "oneshot",
    "syllabus", "medium", "hindi", "english", "urdu", "hinglish", "tamil",
    "telugu", "coaching", "academy", "institute", "institution", "education",
    "tutorial", "tutorials", "study", "learning", "first", "second", "third",
    "law", "laws", "rule", "rules", "basic", "lec", "motivation", "motivational",
    "podcast", "vlog", "shorts", "trailer", "announcement", "strategy", "how",
    "what", "when", "this", "that", "into", "over", "under", "pw", "unacademy",
    "vedantu", "byjus", "byju",
}

# Exam labels that belong in a course name but are not a course by themselves.
_LEVEL = {
    "jee", "neet", "upsc", "cat", "gate", "ssc", "ibps", "rrb", "nda", "cuet",
    "foundation", "mains", "advanced", "prelims", "inter", "final",
    "ca", "cs", "cma",
}

# School subjects and chapter topics. They match every coaching channel.
_SUBJECTS = {
    "physics", "chemistry", "biology", "maths", "math", "mathematics", "science",
    "accounts", "accountancy", "economics", "history", "geography", "polity",
    "botany", "zoology", "organic", "inorganic", "physical", "algebra",
    "calculus", "trigonometry", "statistics", "commerce", "electrostatics",
    "thermodynamics", "kinematics", "optics", "gravitation", "probability",
    "reproduction", "cell", "genetics", "ecology", "biology",
}

_REJECT_EXTRA = {
    "meme", "memes", "roast", "troll", "leaked", "leak", "free", "telegram",
    "pirated", "pirate", "compilation", "exposed", "scam", "funny", "parody",
    "download", "mega",
}

_CHANNEL_FILTER = "EgIQAg%3D%3D"  # YouTube results filtered to channels


def _fold(text: str) -> str:
    t = re.sub(r"[^0-9a-z\u0900-\u097f]+", " ", (text or "").lower())
    return " ".join(t.split())


def entity_tokens(name: str) -> set:
    return {t for t in _fold(name).split() if len(t) > 2}


def score_channel_title(entity_name: str, channel_title: str) -> int:
    """How safely this channel title is the institution itself.

    100 exact, 85 the name plus up to three extra words, 0 otherwise.
    A roast, leak, or telegram channel that merely contains the name scores 0
    so it is never ingested as the official catalog.
    """
    ne = _fold(entity_name)
    nt = _fold(channel_title)
    if len(ne) < 5 or not nt:
        return 0
    if ne == nt:
        return 100
    if ne not in nt:
        return 0
    extra = [w for w in nt.replace(ne, " ").split() if w]
    if any(w in _REJECT_EXTRA for w in extra):
        return 0
    if len(extra) <= 3:
        return 85
    return 0


def _is_distinctive(token: str) -> bool:
    return (
        len(token) >= 4
        and token not in _GENERIC
        and token not in _SUBJECTS
        and token not in _LEVEL
        and not _YEAR.match(token)
    )


def _content_tokens(title: str, banned: set) -> List[str]:
    out: List[str] = []
    for tok in normalize_title(title).split():
        if tok in banned:
            continue
        if tok.isdigit() and not _YEAR.match(tok):
            continue
        out.append(tok)
    return out


def course_phrase(title: str, entity_name: str) -> Optional[str]:
    """Pull the course/batch span out of one playlist or lecture title.

    "Arjuna JEE 2026 | Electrostatics L1 | Physics Wallah" -> "arjuna jee 2026".
    A bare subject ("Electrostatics One Shot") returns None.
    """
    tokens = _content_tokens(title, entity_tokens(entity_name))
    idxs = [i for i, tok in enumerate(tokens) if _is_distinctive(tok)]
    if not idxs:
        return None
    i0 = idxs[0]
    start = i0
    pulled = 0
    while start > 0 and tokens[start - 1] in _LEVEL and pulled < 2:
        start -= 1
        pulled += 1
    end = i0 + 1
    while end < len(tokens) and end < i0 + 4:
        tok = tokens[end]
        if tok in _SUBJECTS or tok in _GENERIC:
            break
        if _is_distinctive(tok) or tok in _LEVEL or _YEAR.match(tok):
            end += 1
            continue
        break
    phrase = " ".join(tokens[start:end]).strip()
    if len(phrase) < 4 or not any(_is_distinctive(t) for t in phrase.split()):
        return None
    return phrase


_ACRONYMS = {
    "jee", "neet", "upsc", "cat", "gate", "ssc", "ibps", "rrb", "nda", "cuet",
    "ca", "cs", "cma",
}


def _display_phrase(phrase: str) -> str:
    """'arjuna jee 2026' -> 'Arjuna JEE 2026' for the scan report."""
    parts = []
    for tok in phrase.split():
        if tok in _ACRONYMS:
            parts.append(tok.upper())
        elif _YEAR.match(tok):
            parts.append(tok)
        else:
            parts.append(tok[:1].upper() + tok[1:])
    return " ".join(parts)


def _subsumed(short: str, long: str) -> bool:
    if short == long:
        return True
    return long.startswith(short + " ") or long.endswith(" " + short) or f" {short} " in f" {long} "


def _add_course(courses: List[str], phrase: str) -> None:
    phrase = _display_phrase(" ".join(phrase.split()))
    low = phrase.lower()
    if not low:
        return
    for i, existing in enumerate(courses):
        el = existing.lower()
        if low == el or _subsumed(low, el):
            return
        if _subsumed(el, low):
            courses[i] = phrase
            return
    courses.append(phrase)


def keywords_from_sources(
    entity_name: str,
    playlists: Optional[List[Any]] = None,
    video_titles: Optional[List[str]] = None,
    max_courses: int = 12,
) -> Dict[str, List[str]]:
    """Course and teacher names from playlist titles plus lecture titles.

    Playlist titles are trusted (a playlist is a course). A phrase mined from
    lecture titles must be repeated, so one chapter name does not become a
    search for the whole institution.
    """
    courses: List[str] = []
    rows: List[tuple] = []
    for item in playlists or []:
        if isinstance(item, str):
            rows.append((item, 0))
        else:
            rows.append((item.get("title") or "", int(item.get("item_count") or 0)))
    rows.sort(key=lambda r: r[1], reverse=True)
    for title, count in rows:
        if count and count < 3:
            continue
        phrase = course_phrase(title, entity_name)
        if phrase:
            _add_course(courses, phrase)
        if len(courses) >= max_courses:
            break

    counts: Dict[str, int] = {}
    titles = list(video_titles or [])
    for title in titles:
        phrase = course_phrase(title, entity_name)
        if phrase:
            counts[phrase] = counts.get(phrase, 0) + 1
    min_df = 3
    for phrase, df in sorted(counts.items(), key=lambda kv: (-kv[1], -len(kv[0]))):
        if df < min_df or len(courses) >= max_courses:
            break
        _add_course(courses, phrase)

    banned = entity_tokens(entity_name) | _GENERIC | _SUBJECTS | _LEVEL
    teacher_counts: Dict[str, int] = {}
    for title in titles:
        for match in _SIR.findall(title or ""):
            name = match.lower()
            if name in banned or len(name) < 4:
                continue
            teacher_counts[name] = teacher_counts.get(name, 0) + 1
    teachers = [
        name.capitalize()
        for name, n in sorted(teacher_counts.items(), key=lambda kv: -kv[1])
        if n >= 2
    ][:6]

    return {"courses": courses[:max_courses], "teachers": teachers}


def course_search_queries(
    courses: List[str],
    teachers: Optional[List[str]] = None,
    limit: int = 24,
) -> List[str]:
    """Search strings for those courses. Bare names first, then telegram bait.

    The paid YouTube API takes the front of this list, so the course name
    itself is searched before "full lecture" / "free" variants.
    """
    courses = [c.strip() for c in courses if c and c.strip()][:8]
    teachers = [t.strip() for t in (teachers or []) if t and t.strip()][:4]
    ordered: List[str] = []
    ordered.extend(courses)
    ordered.extend(f"{c} telegram" for c in courses)
    ordered.extend(f"{c} full lecture" for c in courses)
    ordered.extend(f"{c} free" for c in courses)
    ordered.extend(f"{c} free me" for c in courses[:4])
    for teacher in teachers:
        ordered.append(f"{teacher} sir full lecture")
        ordered.append(f"{teacher} sir telegram")
    out: List[str] = []
    seen = set()
    for q in ordered:
        key = q.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(q)
        if len(out) >= limit:
            break
    return out


def fetch_playlist_titles(yt_client, channel_ids: List[str]) -> List[dict]:
    """Playlist title + size for the given channels. One API unit per page.

    Missing the method (tests, older clients) yields an empty list.
    """
    if yt_client is None or not hasattr(yt_client, "list_channel_playlists"):
        return []
    rows: List[dict] = []
    for cid in channel_ids:
        if not cid:
            continue
        try:
            found = yt_client.list_channel_playlists(cid) or []
        except Exception as exc:
            logger.warning("Playlist list failed for %s: %s", cid, exc)
            continue
        rows.extend(found)
    rows.sort(key=lambda r: int(r.get("item_count") or 0), reverse=True)
    return rows


def _ytdlp_channels(query: str, limit: int = 8) -> List[dict]:
    """Channel-filtered YouTube search via yt-dlp. Costs no Data API quota."""
    try:
        import yt_dlp
    except ImportError:
        return []
    url = (
        "https://www.youtube.com/results?search_query="
        + quote_plus(query)
        + "&sp="
        + _CHANNEL_FILTER
    )
    opts = {
        "extract_flat": True,
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "ignoreerrors": True,
    }
    out: List[dict] = []
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            data = ydl.extract_info(url, download=False) or {}
        for entry in data.get("entries") or []:
            if not entry:
                continue
            cid = str(entry.get("channel_id") or entry.get("id") or "")
            page = entry.get("url") or entry.get("webpage_url") or ""
            if not _UC.fullmatch(cid):
                found = _UC.search(str(page))
                cid = found.group(0) if found else ""
            title = entry.get("title") or entry.get("channel") or ""
            if cid and title:
                out.append({"channel_id": cid, "title": title})
            if len(out) >= limit:
                break
    except Exception as exc:
        logger.info("yt-dlp channel search failed for %s: %s", query, exc)
    return out


def _best_channel(candidates: List[dict]) -> Optional[dict]:
    # Exact title only. "Brand Classes" or "Brand leaked" must not become the
    # official catalog, or that channel's own copies would be hidden.
    ranked = [c for c in candidates if c.get("channel_id") and int(c.get("score") or 0) >= 100]
    if not ranked:
        return None
    ranked.sort(key=lambda c: (int(c["score"]), -len(c.get("title") or "")), reverse=True)
    return ranked[0]


def find_official_channel(entity_name: str, yt_client) -> Optional[dict]:
    """Match the institution name to its own YouTube channel.

    Free channel search first. One search.list call (100 units) only when that
    finds nothing with the exact institution name. A longer title ("Brand
    Foundation", "Brand Classes") is not adopted: paste that channel URL if it
    is the real one. Returns None for short names ("PW").
    """
    name = " ".join((entity_name or "").split())
    if score_channel_title(name, name) < 100:
        return None

    free = []
    for row in _ytdlp_channels(name):
        score = score_channel_title(name, row.get("title") or "")
        if score:
            free.append({**row, "score": score, "source": "ytdlp"})
    best = _best_channel(free)
    if best:
        return best

    if yt_client is None or not hasattr(yt_client, "search"):
        return None
    try:
        resp = yt_client.search(
            q=name,
            part="id,snippet",
            type="channel",
            maxResults=5,
            order="relevance",
        )
    except Exception as exc:
        logger.warning("Channel search API failed for %s: %s", name, exc)
        return None
    api_rows = []
    for item in resp.get("items") or []:
        cid = (item.get("id") or {}).get("channelId") or ""
        title = (item.get("snippet") or {}).get("title") or ""
        score = score_channel_title(name, title)
        if cid and score:
            api_rows.append({
                "channel_id": cid,
                "title": title,
                "score": score,
                "source": "youtube_api",
            })
    return _best_channel(api_rows)
