"""Shared yt-dlp options. YouTube blocks this VPS unless a cookies file is set."""

from __future__ import annotations

import os
from typing import Any, Dict

from config import YOUTUBE_COOKIES_FILE


def cookie_opts() -> Dict[str, Any]:
    path = (YOUTUBE_COOKIES_FILE or "").strip()
    if path and os.path.isfile(path):
        return {"cookiefile": path}
    return {}
