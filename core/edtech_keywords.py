"""Learn an edtech institution's courses from its public YouTube presence.

Callers usually know the institution and not the course list. Pirates title
re-uploads with the course or batch ("Arjuna JEE 2026", "CA Foundation
Fastrack") and often drop the brand. Playlist titles and repeated lecture
titles are those names.

Channel choice uses the title only. Subscriber count is not a factor, so a
small institute is matched the same way as a large one.
"""

from __future__ import annotations

import json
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
    "day", "days", "daily", "current", "affairs", "mock", "test", "tests",
    "challenge", "selection", "update", "updates", "news", "analysis", "today",
    "part", "episode", "official", "video", "videos", "pdf", "notes",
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
    # Verticals shared by every coaching brand. "Banking" alone is not a course.
    "banking", "defence", "defense", "insurance", "railway", "railways", "police",
    "teaching", "cgl", "chsl", "mts", "cpo", "ntpc", "exam", "exams",
    "vacancy", "vacancies", "notification", "form", "fill", "documents", "document",
    "cutoff", "result", "results", "admit", "card", "answer", "paper", "pyq", "pyqs",
    "mcq", "mcqs", "set", "sets", "vocab", "vocabulary", "synonym", "synonyms",
    "antonym", "antonyms", "idioms", "phrases", "grammar", "comprehension",
    "reasoning", "aptitude", "quant", "quantitative", "static", "general",
    "awareness", "knowledge", "computer", "sanskrit", "top", "most", "important",
    "expected", "previous", "year", "years", "special", "target", "mission",
    "latest", "series", "topic", "wise", "playlist", "timetable", "preparation",
    "prep", "constable", "daroga", "lekhpal", "patwari", "bharti", "pariksha",
    "sampoorn", "sampurna", "samanya", "sabse", "best", "full", "new",
    "delhi", "bihar", "rajasthan", "haryana", "state", "board", "group",
}

# Exam labels that belong in a course name but are not a course by themselves.
_LEVEL = {
    "jee", "neet", "upsc", "cat", "gate", "ssc", "ibps", "rrb", "nda", "cuet",
    "foundation", "mains", "advanced", "prelims", "inter", "final",
    "ca", "cs", "cma", "cgl", "chsl", "mts", "gd", "cpo", "steno", "stenographer",
    "upsi", "si", "vdo", "pet", "tet", "ctet", "uptet", "supertet", "dsssb",
    "kvs", "nvs", "bpsc", "uppsc", "mppsc", "rpsc", "ras", "pcs", "cds", "afcat",
    "agniveer", "airforce", "navy", "army", "clerk", "sbi", "rbi", "lic", "alp",
    "rpf", "upsssc",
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


def _compact(text: str) -> str:
    return re.sub(r"[^0-9a-z\u0900-\u097f]+", "", (text or "").lower())


def channel_is_official(entity_name: str, channel_title: str) -> bool:
    """True when this channel is the institution, including 'KDLive' for 'KD Live'.

    A leak, telegram, or roast channel that only contains the name is not official.
    """
    if score_channel_title(entity_name, channel_title) >= 85:
        return True
    ne = _compact(entity_name)
    nt = _compact(channel_title)
    if len(ne) < 5 or not nt:
        return False
    if nt == ne:
        return True
    if not nt.startswith(ne):
        return False
    extra = nt[len(ne):]
    if not extra or len(extra) > 16:
        return False
    if any(bad in extra for bad in _REJECT_EXTRA):
        return False
    return True


def channel_matches_known(
    entity_name: str,
    channel_title: str,
    official_titles: Optional[List[str]] = None,
) -> bool:
    """Official by the institution name, or by a channel title already in the catalog."""
    if channel_is_official(entity_name, channel_title):
        return True
    nt = _compact(channel_title)
    if len(nt) < 5:
        return False
    for title in official_titles or []:
        if _compact(title) == nt:
            return True
    return False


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
    entity_name: str = "",
) -> List[str]:
    """Search strings for those courses. Bare distinctive names first, then telegram bait.

    Generic exam names (e.g. "SSC GD 2026") are bound to *entity_name* so YouTube
    search finds target piracy instead of unrelated rival coaching institutes.
    """
    brand = " ".join((entity_name or "").split()).strip()
    bound_courses: List[str] = []
    for raw in courses or []:
        c = " ".join(str(raw).split()).strip()
        if not c:
            continue
        if brand:
            c = _display_phrase(bind_to_brand(brand, c))
        if c and c.lower() not in (x.lower() for x in bound_courses):
            bound_courses.append(c)
    courses = bound_courses[:8]
    teachers = [t.strip() for t in (teachers or []) if t and t.strip()][:4]
    ordered: List[str] = []
    ordered.extend(courses)
    ordered.extend(f"{c} telegram" for c in courses)
    ordered.extend(f"{c} full lecture" for c in courses)
    ordered.extend(f"{c} free" for c in courses)
    ordered.extend(f"{c} free me" for c in courses[:4])
    for teacher in teachers:
        prefix = f"{brand} {teacher}" if brand and brand.lower() not in teacher.lower() else teacher
        ordered.append(f"{prefix} sir full lecture")
        ordered.append(f"{prefix} sir telegram")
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
    from core.ytdlp_opts import cookie_opts

    opts = {
        "extract_flat": True,
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "ignoreerrors": True,
        **cookie_opts(),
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


def is_distinctive_course(phrase: str, entity_name: str = "") -> bool:
    """True when *phrase* is either bound to the brand or has a distinctive batch word
    (not merely generic Indian exam words like 'SSC GD 2026' or 'UP SI Vacancy')."""
    folded = _fold(phrase)
    if len(folded) < 4:
        return False
    brand = _fold(entity_name)
    if brand and (folded == brand or brand in folded):
        return True
    tokens = [tok for tok in folded.split() if tok]
    return any(_is_distinctive(tok) for tok in tokens)


def bind_to_brand(entity_name: str, phrase: str) -> str:
    """Keep a distinctive batch name. Glue a generic exam name to the brand.

    "arjuna jee 2026" stays. "ssc cgl" becomes "exampur ssc cgl", because every
    institute teaches SSC CGL and a bare search returns their channels.
    """
    folded = _fold(phrase)
    brand = _fold(entity_name)
    if not folded:
        return ""
    if brand and (folded == brand or folded.startswith(brand + " ")):
        return folded
    tokens = folded.split()
    if any(_is_distinctive(tok) for tok in tokens):
        return folded
    return f"{brand} {folded}".strip()


def ground_proposals(
    entity_name: str,
    proposals: Dict[str, Any],
    source_text: str,
) -> Dict[str, List[str]]:
    """Drop any course or teacher the model did not see in the retrieved titles."""
    blob = _fold(source_text)
    courses: List[str] = []
    for raw in (proposals or {}).get("courses") or []:
        folded = _fold(str(raw))
        tokens = [tok for tok in folded.split() if tok]
        if not tokens:
            continue
        # The brand token is allowed even when the source line is a playlist
        # title that already had the brand removed.
        check = [tok for tok in tokens if tok not in entity_tokens(entity_name)]
        if check and not all(tok in blob for tok in check if len(tok) >= 3):
            continue
        if not check:
            continue
        bound = bind_to_brand(entity_name, folded)
        if bound:
            _add_course(courses, bound)
    teachers: List[str] = []
    for raw in (proposals or {}).get("teachers") or []:
        parts = _fold(str(raw)).split()
        name = parts[0] if parts else ""
        if len(name) < 4 or name not in blob or not _is_distinctive(name):
            continue
        if name not in teachers:
            teachers.append(name.capitalize())
    return {"courses": courses[:8], "teachers": teachers[:4]}


def _parse_json_object(text: str) -> dict:
    raw = (text or "").strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```(?:json)?", "", raw, flags=re.IGNORECASE).strip()
        raw = raw.rstrip("`").strip()
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", raw, re.DOTALL)
        if not match:
            return {}
        try:
            data = json.loads(match.group(0))
        except json.JSONDecodeError:
            return {}
    return data if isinstance(data, dict) else {}


def _ollama_complete(prompt: str) -> str:
    """One non-streaming call to a local Ollama model. Raises if it is down."""
    import requests

    from config import OLLAMA_BASE_URL, OLLAMA_MODEL

    resp = requests.post(
        f"{OLLAMA_BASE_URL}/api/chat",
        json={
            "model": OLLAMA_MODEL,
            "stream": False,
            "format": "json",
            "messages": [{"role": "user", "content": prompt}],
        },
        timeout=25,
    )
    resp.raise_for_status()
    body = resp.json()
    return ((body.get("message") or {}).get("content")) or ""


def _free_ai_complete(prompt: str) -> str:
    """Use free AI provider (Gemini Free -> Groq Free -> Ollama)."""
    from core.llm_client import complete_json

    parsed, provider = complete_json(prompt, timeout=25)
    if parsed is None:
        raise RuntimeError("No free AI provider available")
    return json.dumps(parsed)


def refine_courses_with_model(
    entity_name: str,
    source_text: str,
    complete=None,
) -> Dict[str, Any]:
    """Ask a free AI model to name courses that are already in *source_text*.

    complete is injectable for tests. When omitted, uses the free AI router
    (Gemini Free -> Groq Free -> Ollama). A failure leaves raw titles intact.
    """
    from config import QUERY_EXPAND_ENABLED

    text = (source_text or "").strip()
    empty = {"courses": [], "teachers": [], "used_model": False}
    if len(text) < 20 or not QUERY_EXPAND_ENABLED:
        return empty
    if complete is None:
        complete = _free_ai_complete
    prompt = (
        f"Institution: {entity_name}\n"
        "The lines below are real public titles from this institution. "
        "List the course or batch names and the teacher names that are written in them. "
        "Do not add a course, exam, or teacher that is not in the lines. "
        "Do not list a generic exam by itself (SSC, NEET, banking).\n"
        'Return JSON {"courses": ["..."], "teachers": ["..."]} '
        "with at most 8 courses and 4 teachers.\n\n"
        f"{text[:6000]}"
    )
    try:
        raw = complete(prompt)
    except Exception as exc:
        logger.info("Free query model unavailable, using retrieved titles only: %s", exc)
        return empty
    grounded = ground_proposals(entity_name, _parse_json_object(raw), text)
    grounded["used_model"] = True
    return grounded


def sibling_channel_courses(entity_name: str, channels: List[dict]) -> List[str]:
    """'Exampur Banking' is a course search. The extra word alone is not."""
    out: List[str] = []
    for ch in channels or []:
        title = (ch.get("title") or "").strip()
        if score_channel_title(entity_name, title) == 85 and title:
            _add_course(out, title)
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


def _channels_from_api(entity_name: str, yt_client) -> List[dict]:
    if yt_client is None or not hasattr(yt_client, "search"):
        return []
    try:
        resp = yt_client.search(
            q=entity_name,
            part="id,snippet",
            type="channel",
            maxResults=15,
            order="relevance",
        )
    except Exception as exc:
        logger.warning("Channel search API failed for %s: %s", entity_name, exc)
        return []
    rows = []
    for item in resp.get("items") or []:
        cid = (item.get("id") or {}).get("channelId") or ""
        title = (item.get("snippet") or {}).get("title") or ""
        if cid and title:
            rows.append({"channel_id": cid, "title": title})
    return rows


def find_official_channels(entity_name: str, yt_client, limit: int = 5) -> List[dict]:
    """Every public channel that is this institution, including sibling brands.

    "Exampur" and "Exampur Banking" both qualify. "Exampur leaked" does not.
    Subscriber count is not used. One paid channel search runs only when the
    free results found fewer than two safe channels.
    """
    from config import OFFICIAL_CHANNEL_LIMIT

    name = " ".join((entity_name or "").split())
    if score_channel_title(name, name) < 100:
        return []
    cap = max(int(limit or OFFICIAL_CHANNEL_LIMIT), 1)

    seen = set()
    ranked: List[dict] = []

    def _take(rows: List[dict], source: str) -> None:
        for row in rows or []:
            cid = row.get("channel_id") or ""
            title = row.get("title") or ""
            score = score_channel_title(name, title)
            if score < 85 and channel_is_official(name, title):
                score = 90
            if not cid or cid in seen or score < 85:
                continue
            seen.add(cid)
            ranked.append({**row, "score": score, "source": source})

    _take(_ytdlp_channels(name, limit=15), "ytdlp")
    if sum(1 for row in ranked if row["score"] >= 85) < 2:
        _take(_channels_from_api(name, yt_client), "youtube_api")
    ranked.sort(key=lambda row: (int(row["score"]), -len(row.get("title") or "")), reverse=True)
    return ranked[:cap]
