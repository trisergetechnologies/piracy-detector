"""Course names are learned from the institution, then searched ahead of the brand."""

from core.edtech_keywords import (
    course_phrase,
    course_search_queries,
    find_official_channel,
    find_official_channels,
    ground_proposals,
    keywords_from_sources,
    refine_courses_with_model,
    channel_is_official,
    score_channel_title,
)
from core.heuristics import piracy_heuristic_score
from core.telegram import scanner


def test_playlist_titles_become_course_names_not_subjects():
    playlists = [
        {"title": "Arjuna JEE 2026 Physics", "item_count": 180},
        {"title": "Yakeen NEET 2.0 Biology", "item_count": 90},
        {"title": "Electrostatics One Shot", "item_count": 4},
        {"title": "Physics Wallah Motivation", "item_count": 20},
    ]
    videos = [
        "Arjuna JEE 2026 | Electrostatics L1 | Physics Wallah",
        "Arjuna JEE 2026 | Current Electricity | Alakh sir",
        "Arjuna JEE 2026 | Magnetism | Alakh sir",
        "Yakeen NEET 2.0 | Cell | Physics Wallah",
        "Yakeen NEET 2.0 | Genetics | Physics Wallah",
        "Yakeen NEET 2.0 | Ecology | Physics Wallah",
    ]
    kw = keywords_from_sources("Physics Wallah", playlists, videos)
    courses = kw["courses"]
    assert "Arjuna JEE 2026" in courses
    assert "Yakeen NEET" in courses
    assert not any("electrostatics" in c.lower() or c.lower() == "physics" or "motivation" in c.lower() for c in courses)
    assert "Physics Wallah" not in courses
    assert kw["teachers"] == ["Alakh"]

    queries = course_search_queries(courses, kw["teachers"])
    assert queries[0] == "Arjuna JEE 2026"
    assert "Arjuna JEE 2026 telegram" in queries
    assert "Alakh sir full lecture" in queries
    # The paid API consumes the front of this list, so the course itself
    # comes before the "full lecture" / "free" variants.
    assert queries.index("Arjuna JEE 2026") < queries.index("Arjuna JEE 2026 full lecture")


def test_small_institute_course_is_learned_the_same_way():
    playlists = [{"title": "CA Foundation Fastrack 2026", "item_count": 40}]
    videos = [f"CA Foundation Fastrack 2026 Accounts Lecture {i} | Sharma Commerce Classes" for i in range(6)]
    kw = keywords_from_sources("Sharma Commerce Classes", playlists, videos)
    assert kw["courses"] == ["CA Foundation Fastrack 2026"]
    assert course_phrase("Electrostatics Full Chapter", "Sharma Commerce Classes") is None


def test_spaced_and_joined_channel_names_are_the_same_institution():
    assert channel_is_official("KD Live", "KD LIVE")
    assert channel_is_official("KD Live", "KDLive")
    assert channel_is_official("KD Live", "KD Live Official")
    assert not channel_is_official("KD Live", "KD Live leaked")
    assert not channel_is_official("KD Live", "KD Live telegram")
    assert not channel_is_official("KD Live", "Physics Wallah")


def test_channel_match_uses_the_name_not_how_big_the_channel_is():
    assert score_channel_title("Physics Wallah", "Physics Wallah") == 100
    assert score_channel_title("Physics Wallah", "Physics Wallah Foundation") == 85
    assert score_channel_title("Physics Wallah", "Physics Wallah leaked lectures") == 0
    assert score_channel_title("Physics Wallah", "Physics Galaxy") == 0
    assert score_channel_title("PW", "PW") == 0  # too short to bind automatically
    assert score_channel_title("Sharma Commerce Classes", "Sharma Commerce Classes") == 100


def test_free_channel_search_wins_and_skips_the_paid_api(monkeypatch):
    official = "UC" + "b" * 22
    monkeypatch.setattr("core.edtech_keywords._ytdlp_channels", lambda *a, **k: [
        {"channel_id": "UC" + "a" * 22, "title": "Physics Wallah leaked lectures"},
        {"channel_id": official, "title": "Physics Wallah"},
        {"channel_id": "UC" + "c" * 22, "title": "Physics Galaxy"},
    ])

    class YT:
        def search(self, **_k):
            raise AssertionError("paid channel search must not run after a free match")

    found = find_official_channel("Physics Wallah", YT())
    assert found["channel_id"] == official
    assert found["source"] == "ytdlp"
    assert find_official_channel("PW", YT()) is None


def test_one_api_channel_search_when_free_search_misses(monkeypatch):
    monkeypatch.setattr("core.edtech_keywords._ytdlp_channels", lambda *a, **k: [])
    calls = []

    class YT:
        def search(self, **kwargs):
            calls.append(kwargs)
            return {"items": [
                {"id": {"channelId": "UC" + "p" * 22},
                 "snippet": {"title": "Physics Wallah telegram"}},
                {"id": {"channelId": "UC" + "f" * 22},
                 "snippet": {"title": "Physics Wallah Foundation"}},
                {"id": {"channelId": "UC" + "o" * 22},
                 "snippet": {"title": "Physics Wallah"}},
            ]}

    found = find_official_channel("Physics Wallah", YT())
    assert len(calls) == 1 and calls[0]["type"] == "channel"
    assert found["channel_id"] == "UC" + "o" * 22


def test_inexact_channel_title_is_not_adopted(monkeypatch):
    monkeypatch.setattr("core.edtech_keywords._ytdlp_channels", lambda *a, **k: [
        {"channel_id": "UC" + "f" * 22, "title": "Physics Wallah Foundation"},
    ])
    calls = []

    class YT:
        def search(self, **kwargs):
            calls.append(kwargs)
            return {"items": [
                {"id": {"channelId": "UC" + "f" * 22},
                 "snippet": {"title": "Physics Wallah Foundation"}},
            ]}

    assert find_official_channel("Physics Wallah", YT()) is None
    assert len(calls) == 1


def test_kd_live_is_not_searched_as_the_word_live():
    terms = [t.lower() for t in scanner._entity_terms("KD LIVE")]
    assert "live" not in terms
    assert "kd live" in terms
    qs = scanner.search_queries(
        "KD LIVE",
        extra_terms=["Days", "LIVE", "Daily Current Affairs", "Arjuna JEE 2026"],
    )
    lowered = [q.lower() for q in qs]
    assert qs[0] == "Arjuna JEE 2026"
    assert "kd live" in lowered
    assert "live" not in lowered
    assert "live free" not in lowered
    assert "days" not in lowered
    assert "days free" not in lowered
    assert "daily current affairs" not in lowered


def test_telegram_searches_the_course_before_the_brand():
    plain = scanner.search_queries("Physics Wallah")
    assert plain[0] == "Physics Wallah"
    widened = scanner.search_queries("Physics Wallah", extra_terms=["Arjuna JEE 2026"])
    assert widened[0] == "Arjuna JEE 2026"
    assert "Arjuna JEE 2026 free" in widened
    assert "Physics Wallah" in widened


def test_sibling_channels_are_kept_and_leak_channels_are_not(monkeypatch):
    exact = "UC" + "e" * 22
    banking = "UC" + "b" * 22
    leaked = "UC" + "l" * 22
    monkeypatch.setattr("core.edtech_keywords._ytdlp_channels", lambda *a, **k: [
        {"channel_id": leaked, "title": "Exampur leaked"},
        {"channel_id": banking, "title": "Exampur Banking"},
        {"channel_id": exact, "title": "Exampur"},
    ])

    class YT:
        def search(self, **_k):
            raise AssertionError("paid search is unnecessary once two safe channels are known")

    found = find_official_channels("Exampur", YT())
    assert [c["channel_id"] for c in found] == [exact, banking]
    assert found[0]["score"] == 100 and found[1]["score"] == 85


def test_model_cannot_add_a_course_that_was_not_retrieved():
    source = "\n".join([
        "Exampur Banking",
        "SSC CGL 2026 Complete Batch | Exampur",
        "UPSSSC PET by Vivek sir | Exampur",
        "UPSSSC PET Maths | Vivek sir",
    ])
    grounded = ground_proposals("Exampur", {
        "courses": ["SSC CGL 2026", "Arjuna JEE", "UPSSSC PET"],
        "teachers": ["Vivek", "Gagan"],
    }, source)
    assert "Arjuna JEE" not in grounded["courses"]
    assert "Gagan" not in grounded["teachers"]
    assert "Vivek" in grounded["teachers"]
    # SSC CGL is a generic exam. It is searched with the brand attached.
    assert any(c.lower().startswith("exampur") and "ssc" in c.lower() for c in grounded["courses"])
    assert any("upsssc" in c.lower() for c in grounded["courses"])


def test_refine_uses_the_model_reply_and_drops_inventions():
    source = "Fastrack Accounts Batch | Sharma Commerce Classes\n" * 3

    def complete(_prompt):
        return '{"courses": ["Fastrack Accounts", "Quantum Physics"], "teachers": []}'

    out = refine_courses_with_model("Sharma Commerce Classes", source, complete=complete)
    assert out["used_model"] is True
    assert any("fastrack" in c.lower() for c in out["courses"])
    assert all("quantum" not in c.lower() for c in out["courses"])


def test_course_mention_ranks_a_retitle_that_drops_the_brand():
    video = {
        "video_id": "cand0000001",
        "channel_id": "UC" + "p" * 22,
        "title": "Arjuna JEE 2026 Electrostatics full lecture",
        "description": "telegram link in description",
        "duration_seconds": 3600,
    }
    without = piracy_heuristic_score(video, entity_name="Physics Wallah")
    with_course = piracy_heuristic_score(
        video, entity_name="Physics Wallah", course_terms=["Arjuna JEE 2026"],
    )
    assert "brand_mention" not in without["signals"]
    assert any(s.startswith("course_mention:") for s in with_course["signals"])
    assert with_course["heuristic_score"] > without["heuristic_score"]
