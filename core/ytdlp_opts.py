"""Shared yt-dlp options. Validates Netscape cookies so invalid files never break searches."""

from __future__ import annotations

import logging
import os
from typing import Any, Dict, Optional

from config import YOUTUBE_COOKIES_FILE

logger = logging.getLogger(__name__)
_warned_bad_path: str = ""


def cookies_valid(path: Optional[str] = None) -> bool:
    """True only when *path* exists and looks like a Netscape HTTP Cookie File."""
    target = (path if path is not None else YOUTUBE_COOKIES_FILE or "").strip()
    if not target or not os.path.isfile(target):
        return False
    try:
        with open(target, "r", encoding="utf-8", errors="replace") as fh:
            for _ in range(15):
                line = fh.readline()
                if not line:
                    break
                stripped = line.lstrip("\ufeff").strip()
                if not stripped:
                    continue
                low = stripped.lower()
                if low.startswith("# netscape http cookie file") or low.startswith("# http cookie file"):
                    return True
                if stripped.startswith("#"):
                    continue
                # A Netscape cookie row has 7 tab-separated fields.
                return len(stripped.split("\t")) >= 7
    except OSError:
        return False
    return False


def cookie_opts() -> Dict[str, Any]:
    """Return {'cookiefile': path} only when the cookies file is valid Netscape format."""
    global _warned_bad_path
    path = (YOUTUBE_COOKIES_FILE or "").strip()
    if not path or not os.path.isfile(path):
        return {}
    if cookies_valid(path):
        return {"cookiefile": path}
    if _warned_bad_path != path:
        _warned_bad_path = path
        logger.warning(
            "Ignoring YOUTUBE_COOKIES_FILE '%s': not a valid Netscape cookies.txt file",
            path,
        )
    return {}
