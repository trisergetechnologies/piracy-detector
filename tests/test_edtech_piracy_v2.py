"""Tests for EdTech piracy v2: free AI router, official sister-channel exclusion,
thumbnail visual hashing, Netscape cookie validation, and pirate-profile scoring."""

from __future__ import annotations

import json
from pathlib import Path

import config
from core import content_analyzer, llm_client, thumbnail_match, ytdlp_opts
from core.heuristics import annotate_and_prioritize, piracy_heuristic_score
from core.official_assets import (
    discover_edtech_intel,
    extract_official_assets,
    is_official_telegram_profile,
    is_official_youtube_video,
)
from core.scorer import keep_piracy_hit, piracy_evidence


# ---------------------------------------------------------------- Netscape cookies


def test_cookies_valid_rejects_non_netscape_files(tmp_path: Path):
    bad = tmp_path / "bad.txt"
    bad.write_text('{"cookies": []}', encoding="utf-8")
    assert not ytdlp_opts.cookies_valid(str(bad))

    good = tmp_path / "good.txt"
    good.write_text(
        "# Netscape HTTP Cookie File\n"
        ".youtube.com\tTRUE\t/\tTRUE\t1893456000\tSID\tabc123\n",
        encoding="utf-8",
    )
    assert ytdlp_opts.cookies_valid(str(good))


# ---------------------------------------------------------------- Free AI router


def test_llm_provider_auto_uses_free_providers_and_skips_openai(monkeypatch):
    llm_client.reset_breakers()
    monkeypatch.setattr(config, "LLM_PROVIDER", "auto")
    monkeypatch.setattr(config, "GEMINI_API_KEY", "gem-key")
    monkeypatch.setattr(config, "GROQ_API_KEY", "groq-key")
    monkeypatch.setattr(config, "OPENAI_API_KEY", "sk-paid")
    monkeypatch.setattr(config, "OLLAMA_BASE_URL", "http://127.0.0.1:11434")

    order = llm_client.configured_providers()
    assert order == ["gemini", "groq", "ollama"]
    assert "openai" not in order
    assert llm_client.active_provider() == "gemini"


def test_llm_provider_falls_back_from_gemini_to_groq(monkeypatch):
    llm_client.reset_breakers()
    monkeypatch.setattr(config, "LLM_PROVIDER", "auto")
    monkeypatch.setattr(config, "GEMINI_API_KEY", "gem-key")
    monkeypatch.setattr(config, "GROQ_API_KEY", "groq-key")
    monkeypatch.setattr(config, "OLLAMA_BASE_URL", "")

    def fail_gemini(*a, **k):
        raise RuntimeError("Gemini HTTP 429")

    def ok_groq(*a, **k):
        return json.dumps({"results": [{"video_id": "v1", "classification": "PIRATED", "confidence": 85}]})

    monkeypatch.setattr(llm_client, "_call_gemini", fail_gemini)
    monkeypatch.setattr(llm_client, "_call_groq", ok_groq)

    parsed, used = llm_client.complete_json("test prompt")
    assert used == "groq"
    assert parsed["results"][0]["classification"] == "PIRATED"


# ---------------------------------------------------------------- Official ecosystem exclusion


def test_official_assets_auto_excludes_unknown_sister_channels_and_official_telegram():
    catalog = {
        "video_ids": {"off1"},
        "channel_ids": {"UC" + "1" * 22},
        "channel_titles": {"KD Live"},
        "entries": [
            {
                "video_id": "off1",
                "title": "SSC CGL English Special Class 1",
                "channel_id": "UC" + "1" * 22,
                "channel_title": "KD Live",
                "description": (
                    "Download KD Live App: https://play.google.com/store/apps/details?id=app.kdcampus.live\n"
                    "Website: https://kdcampus.live/courses\n"
                    "Join Official Telegram: https://t.me/kdliveofficial\n"
                    "Helpline: 9555108888"
                ),
            },
            {
                "video_id": "off2",
                "title": "SSC CGL Maths Class 2",
                "channel_id": "UC" + "1" * 22,
                "channel_title": "KD Live",
                "description": "Call 9555108888 for paid batches at https://kdcampus.live",
            },
        ],
    }
    ai_intel = {
        "official_channels": ["KD Campus", "Neetu Singh Vocab"],
        "official_domains": ["kdcampus.live"],
        "official_telegram": ["kdcampusofficial"],
    }
    assets = extract_official_assets("KD Live", catalog=catalog, ai_intel=ai_intel)

    assert "kdcampus.live" in assets["domains"]
    assert "app.kdcampus.live" in assets["app_ids"]
    assert "9555108888" in assets["phones"]
    assert "kdliveofficial" in assets["telegram_handles"]
    assert "kdcampusofficial" in assets["telegram_handles"]

    # Unknown sister channel (different UC id, different name) that links to official app/website
    sister_video = {
        "video_id": "sis1",
        "channel_id": "UC" + "9" * 22,
        "channel_title": "Neetu Maam English",
        "title": "Vocab Special Class 1",
        "description": "Buy batch on https://kdcampus.live",
    }
    sister_ch = {
        "snippet": {
            "title": "Neetu Maam English",
            "description": "Official app: https://play.google.com/store/apps/details?id=app.kdcampus.live",
        },
        "statistics": {"subscriberCount": "450000"},
    }
    is_off, why = is_official_youtube_video(sister_video, sister_ch, "KD Live", assets)
    assert is_off is True
    assert "official_" in why

    # Pirate channel mentioning KD Live with leaked/telegram bait is NOT excluded
    pirate_video = {
        "video_id": "pir1",
        "channel_id": "UC" + "8" * 22,
        "channel_title": "Free SSC Batch Hub",
        "title": "KD Live Paid Batch Free Leaked Lectures",
        "description": "Join https://t.me/kdlive_free_leaks for full batch. Website kdcampus.live",
    }
    pirate_ch = {
        "snippet": {"title": "Free SSC Batch Hub", "description": "Free paid batches here"},
        "statistics": {"subscriberCount": "1200"},
    }
    is_off_p, _ = is_official_youtube_video(pirate_video, pirate_ch, "KD Live", assets)
    assert is_off_p is False

    # Official Telegram channel extracted from YouTube description is auto-whitelisted
    assert is_official_telegram_profile(
        {"username": "kdliveofficial", "title": "KD Official Updates", "about": ""},
        None,
        "KD Live",
        assets,
    )
    assert not is_official_telegram_profile(
        {"username": "kdlive_free_leaks", "title": "KD Live Free Paid Batch", "about": "Leaked lectures"},
        None,
        "KD Live",
        assets,
    )


# ---------------------------------------------------------------- Thumbnail dHash


def test_thumbnail_dhash_matching_and_scoring(monkeypatch):
    # Non-monotonic 9x8 grayscale pattern (like a real thumbnail with edges)
    base_pixels = bytes(((i * 37 + (i % 5) * 41) % 256) for i in range(72))
    h1 = thumbnail_match._dhash_from_gray_9x8(base_pixels)
    assert h1 is not None
    assert thumbnail_match.hamming_distance(h1, h1) == 0
    assert thumbnail_match.hamming_distance(h1, h1 ^ 0b11) == 2

    monkeypatch.setattr(thumbnail_match, "THUMBNAIL_HASH_ENABLED", True)
    hashes = {"off1": h1, "copy1": h1 ^ 0b11, "diff1": h1 ^ ((1 << 40) - 1)}
    monkeypatch.setattr(thumbnail_match, "get_thumbnail_hash", lambda vid, url="": hashes.get(vid))

    catalog = {"entries": [{"video_id": "off1", "title": "Official Lecture 1", "channel_id": "UCo"}]}
    cands = [
        {"video_id": "copy1", "title": "Renamed Copy"},
        {"video_id": "diff1", "title": "Different Video"},
    ]
    summary = thumbnail_match.run_thumbnail_matching(catalog, cands)
    assert summary["confirmed"] == 1
    assert cands[0]["fingerprint_match"]["backend"] == "thumbnail"
    assert cands[0]["fingerprint_match"]["tier"] == "confirmed"
    assert "fingerprint_match" not in cands[1]

    ev = piracy_evidence(cands[0], {"llm_error": True})
    assert ev["tier"] == "confirmed"
    assert ev["confidence"] >= 90
    assert "thumbnail matches official video" in ev["reason"]


# ---------------------------------------------------------------- Pirate profile & batched AI


def test_small_pirate_channel_outranks_large_rival_and_is_kept():
    catalog = {
        "video_ids": {"off1"},
        "channel_ids": {"UC" + "1" * 22},
        "channel_titles": {"KD Live"},
        "title_index": [],
        "duration_map": {},
    }
    pirate = {
        "video_id": "pir1",
        "channel_id": "UC" + "2" * 22,
        "channel_title": "Free SSC Batch Hub",
        "title": "KD Live English Special Paid Batch Full Lecture Free",
        "description": "Download notes & all lectures: https://t.me/kdfreebatch",
        "duration_seconds": 3600,
        "view_count": 320,
    }
    rival = {
        "video_id": "riv1",
        "channel_id": "UC" + "3" * 22,
        "channel_title": "Big Rival Academy",
        "title": "KD Live vs Our SSC Strategy",
        "description": "Subscribe to our channel",
        "duration_seconds": 900,
        "view_count": 250_000,
    }
    ch_map = {
        pirate["channel_id"]: {
            "statistics": {"subscriberCount": "1800"},
            "snippet": {"title": "Free SSC Batch Hub", "description": ""},
        },
        rival["channel_id"]: {
            "statistics": {"subscriberCount": "950000"},
            "snippet": {"title": "Big Rival Academy", "description": ""},
        },
    }
    ranked = annotate_and_prioritize(
        [rival, pirate], catalog=catalog, channel_map=ch_map, entity_name="KD Live"
    )
    assert ranked[0]["video_id"] == "pir1"
    assert ranked[0]["heuristic"]["heuristic_score"] > ranked[1]["heuristic"]["heuristic_score"]

    # Pirate with Telegram link + small channel becomes LIKELY even without audio fingerprint
    ev = piracy_evidence(ranked[0], {"llm_error": True})
    assert ev["tier"] == "likely" and ev["confidence"] >= 70
    ranked[0]["score_result"] = {"classification": "PIRATED", "reason": f"LIKELY: {ev['reason']}"}
    assert keep_piracy_hit(ranked[0], "KD Live", ch_map[pirate["channel_id"]])[0] is True

    # Large rival on a weak hit is rejected
    ranked[1]["score_result"] = {"classification": "PIRATED", "reason": "WEAK: heuristics only"}
    assert keep_piracy_hit(ranked[1], "KD Live", ch_map[rival["channel_id"]])[0] is False


def test_batched_free_ai_and_telegram_judge(monkeypatch):
    monkeypatch.setattr(config, "LLM_PROVIDER", "gemini")
    monkeypatch.setattr(config, "GEMINI_API_KEY", "test-key")
    monkeypatch.setattr(config, "AI_WEB_DISCOVERY_ENABLED", True)
    llm_client.reset_breakers()

    # 1. AI EdTech intel discovery
    monkeypatch.setattr(
        "core.official_assets.complete_json",
        lambda *a, **k: (
            {
                "paid_courses": ["English Special by Neetu Mam", "SSC Foundation 2026"],
                "teachers": ["Neetu Singh", "Pushpendra"],
                "official_channels": ["KD Live", "KD Campus"],
                "official_domains": ["kdcampus.live"],
                "official_telegram": ["kdliveofficial"],
            },
            "gemini",
        ),
    )
    intel = discover_edtech_intel("KD Live")
    assert intel["used_ai"] is True
    assert "English Special by Neetu Mam" in intel["paid_courses"]
    assert "KD Campus" in intel["official_channels"]

    # 2. Batched YouTube classification uses 1 call for 2 videos
    calls = []

    def fake_complete(prompt, system="", use_search=False, timeout=30):
        calls.append(prompt)
        return (
            {
                "results": [
                    {"video_id": "v1", "classification": "PIRATED", "confidence": 88, "severity": "high", "reason": "small dump channel"},
                    {"video_id": "v2", "classification": "LEGITIMATE", "confidence": 92, "severity": "low", "reason": "rival institute"},
                ]
            },
            "gemini",
        )

    monkeypatch.setattr(content_analyzer, "complete_json", fake_complete)
    res = content_analyzer.batch_classify_text(
        [{"video_id": "v1", "title": "KD Live Paid Batch Free"}, {"video_id": "v2", "title": "Rival Maths"}],
        "KD Live",
        "educator",
        "piracy",
    )
    assert len(calls) == 1
    assert res[0]["classification"] == "PIRATED" and res[0]["confidence"] == 88
    assert res[1]["classification"] == "LEGITIMATE"

    # 3. Telegram AI judge drops movie/official channels and keeps pirate dump
    monkeypatch.setattr(
        content_analyzer,
        "complete_json",
        lambda *a, **k: (
            {
                "channels": [
                    {"channel_id": "c1", "verdict": "PIRATED", "confidence": 85, "reason": "shares KD Live paid batch"},
                    {"channel_id": "c2", "verdict": "UNRELATED", "confidence": 95, "reason": "movie channel"},
                ]
            },
            "gemini",
        ),
    )
    hits = [
        {"channel_id": "c1", "channel_title": "KD Free Batch", "confidence": 66, "reason": "WEAK: dump"},
        {"channel_id": "c2", "channel_title": "Movie Hub", "confidence": 60, "reason": "WEAK: mention"},
    ]
    filtered = content_analyzer.judge_telegram_hits(hits, "KD Live", ["English Special"])
    assert [h["channel_id"] for h in filtered] == ["c1"]
    assert filtered[0]["confidence"] >= 85
