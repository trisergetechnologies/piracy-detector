"""Visual thumbnail matching (dHash) via YouTube's static CDN (i.ytimg.com).

Why: YouTube aggressively blocks yt-dlp audio downloads on datacenter VPS IPs,
requiring rotating browser cookies. Thumbnail JPEGs on i.ytimg.com are public
CDN files that NEVER require cookies or JS challenges. Pirates frequently reuse
or slightly crop/re-upload the official lecture thumbnail or course banner.

Uses Pillow when installed, and falls back to ffmpeg (already on the VPS) so
thumbnail hashing works even without extra Python packages.
"""

from __future__ import annotations

import io
import json
import logging
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import requests

from config import (
    FINGERPRINT_CACHE_DIR,
    THUMBNAIL_HASH_CONFIRMED_DIST,
    THUMBNAIL_HASH_ENABLED,
    THUMBNAIL_HASH_LIKELY_DIST,
    THUMBNAIL_HASH_MAX_CANDIDATES,
    THUMBNAIL_HASH_MAX_CATALOG,
)

logger = logging.getLogger(__name__)
ProgressCb = Optional[Callable[[str], None]]


def _dhash_from_gray_9x8(pixels: bytes) -> Optional[int]:
    """Compute 64-bit difference hash from 72 raw grayscale bytes (9 cols x 8 rows)."""
    if len(pixels) < 72:
        return None
    bits = 0
    for row in range(8):
        offset = row * 9
        for col in range(8):
            bits = (bits << 1) | (1 if pixels[offset + col] > pixels[offset + col + 1] else 0)
    # Reject flat/blank frames (solid color produces 0 or all 1s)
    if bits == 0 or bits == (1 << 64) - 1:
        return None
    return bits


def compute_dhash_from_bytes(image_bytes: bytes) -> Optional[int]:
    """Compute 64-bit dHash from JPEG/PNG/WebP bytes (Pillow first, ffmpeg fallback)."""
    if not image_bytes:
        return None
    try:
        from PIL import Image  # type: ignore

        with Image.open(io.BytesIO(image_bytes)) as img:
            gray = img.convert("L").resize((9, 8), Image.Resampling.BILINEAR)
            return _dhash_from_gray_9x8(gray.tobytes())
    except ImportError:
        pass
    except Exception as exc:
        logger.debug("Pillow dHash failed: %s", exc)

    # Fallback: ffmpeg pipe to 9x8 raw grayscale bytes
    try:
        proc = subprocess.run(
            [
                "ffmpeg", "-v", "error", "-i", "pipe:0",
                "-vf", "scale=9:8,format=gray",
                "-f", "rawvideo", "-pix_fmt", "gray", "pipe:1",
            ],
            input=image_bytes,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=10,
            check=False,
        )
        if proc.returncode == 0 and len(proc.stdout) >= 72:
            return _dhash_from_gray_9x8(proc.stdout[:72])
    except (FileNotFoundError, subprocess.SubprocessError, OSError):
        pass
    return None


def hamming_distance(a: int, b: int) -> int:
    return (int(a) ^ int(b)).bit_count()


def _cache_path(video_id: str) -> Path:
    root = Path(FINGERPRINT_CACHE_DIR) / "thumbs"
    root.mkdir(parents=True, exist_ok=True)
    return root / f"{video_id}.json"


def _thumb_url(video_id: str, url: str = "") -> str:
    if url and url.startswith("http"):
        return url
    return f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg"


def get_thumbnail_hash(video_id: str, thumbnail_url: str = "") -> Optional[int]:
    """Return cached 64-bit dHash for a YouTube video thumbnail, or None."""
    if not video_id:
        return None
    path = _cache_path(video_id)
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            val = data.get("dhash")
            return int(val) if val is not None else None
        except Exception:
            pass

    url = _thumb_url(video_id, thumbnail_url)
    try:
        resp = requests.get(url, timeout=8)
        if resp.status_code != 200:
            # Fallback to default YouTube CDN URL if custom URL 404s
            fallback = f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg"
            if fallback != url:
                resp = requests.get(fallback, timeout=8)
        if resp.status_code != 200 or len(resp.content) < 500:
            return None
        h = compute_dhash_from_bytes(resp.content)
    except Exception as exc:
        logger.debug("Thumbnail fetch failed for %s: %s", video_id, exc)
        return None

    try:
        path.write_text(json.dumps({"dhash": h}), encoding="utf-8")
    except OSError:
        pass
    return h


def run_thumbnail_matching(
    catalog: dict,
    candidates: List[dict],
    max_catalog: int = THUMBNAIL_HASH_MAX_CATALOG,
    max_candidates: int = THUMBNAIL_HASH_MAX_CANDIDATES,
    progress_cb: ProgressCb = None,
) -> Dict[str, Any]:
    """Match candidate thumbnails against official catalog thumbnails (no cookies needed)."""
    summary: Dict[str, Any] = {
        "enabled": bool(THUMBNAIL_HASH_ENABLED),
        "catalog_hashed": 0,
        "candidates_tested": 0,
        "confirmed": 0,
        "likely": 0,
    }
    if not THUMBNAIL_HASH_ENABLED:
        return summary
    entries = (catalog or {}).get("entries") or []
    if not entries or not candidates:
        return summary

    if progress_cb:
        try:
            progress_cb("Matching video thumbnails against official catalog...")
        except Exception:
            pass

    cat_slice = entries[:max_catalog]
    cand_slice = [
        v for v in candidates[:max_candidates]
        if not (v.get("fingerprint_match") or {}).get("is_match")
    ]

    def _fetch_one(item: dict) -> Optional[tuple]:
        vid = item.get("video_id") or ""
        h = get_thumbnail_hash(vid, item.get("thumbnail_url") or "")
        return (item, h) if h is not None else None

    official_index: List[Dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=8) as pool:
        for res in pool.map(_fetch_one, cat_slice):
            if res is None:
                continue
            item, h = res
            official_index.append({
                "video_id": item.get("video_id", ""),
                "title": item.get("title", ""),
                "channel_id": item.get("channel_id", ""),
                "dhash": h,
            })
    summary["catalog_hashed"] = len(official_index)
    if not official_index:
        return summary

    with ThreadPoolExecutor(max_workers=8) as pool:
        cand_hashes = list(pool.map(_fetch_one, cand_slice))

    for res in cand_hashes:
        if res is None:
            continue
        video, chash = res
        summary["candidates_tested"] += 1
        best_dist = 65
        best_off: Optional[dict] = None
        for off in official_index:
            d = hamming_distance(chash, off["dhash"])
            if d < best_dist:
                best_dist = d
                best_off = off
                if d == 0:
                    break
        if best_off is None or best_dist > THUMBNAIL_HASH_LIKELY_DIST:
            continue
        sim = round(1.0 - best_dist / 64.0, 4)
        is_confirmed = best_dist <= THUMBNAIL_HASH_CONFIRMED_DIST
        tier = "confirmed" if is_confirmed else "likely"
        if is_confirmed:
            summary["confirmed"] += 1
        else:
            summary["likely"] += 1
        video["fingerprint_match"] = {
            "is_match": True,
            "is_strong": is_confirmed,
            "tier": tier,
            "backend": "thumbnail",
            "similarity": sim,
            "hamming_distance": best_dist,
            "official_video_id": best_off["video_id"],
            "official_title": best_off["title"],
            "official_channel_id": best_off["channel_id"],
        }

    logger.info("Thumbnail visual matching: %s", summary)
    return summary
