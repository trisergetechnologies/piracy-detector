"""Login gate and paged list responses."""

from werkzeug.security import generate_password_hash


def _client(monkeypatch):
    import app
    import config

    monkeypatch.setattr(config, "AUTH_EMAIL", "ops@example.com")
    monkeypatch.setattr(config, "AUTH_PASSWORD", "")
    monkeypatch.setattr(config, "AUTH_PASSWORD_HASH", generate_password_hash("s3cret"))
    app.app.config["SESSION_COOKIE_SECURE"] = False
    return app.app.test_client()


def _login(client):
    response = client.post(
        "/auth/login",
        json={"email": "ops@example.com", "password": "s3cret"},
    )
    assert response.status_code == 200, response.get_json()
    return response


def test_health_is_public():
    import app

    response = app.app.test_client().get("/health")
    assert response.status_code == 200
    assert response.get_json()["ok"] is True


def test_lists_require_login(monkeypatch):
    client = _client(monkeypatch)
    denied = client.get("/history")
    assert denied.status_code == 401

    bad = client.post("/auth/login", json={"email": "ops@example.com", "password": "nope"})
    assert bad.status_code == 401

    _login(client)
    allowed = client.get("/history")
    assert allowed.status_code == 200
    body = allowed.get_json()
    assert "scans" in body
    assert body["page"] == 1
    assert "total" in body


def test_results_return_one_page(monkeypatch):
    import db

    client = _client(monkeypatch)
    _login(client)

    scan_id = db.create_scan("Paged Brand", "educator", "piracy", {})
    for i in range(25):
        db.save_detected_video(scan_id, {
            "video_id": f"vid{i}",
            "title": f"Copy {i}",
            "entity_name": "Paged Brand",
            "score_result": {"classification": "PIRATED", "confidence": 80},
        })
    db.save_detected_video(scan_id, {
        "video_id": "def1",
        "title": "Roast",
        "entity_name": "Paged Brand",
        "score_result": {"classification": "DEFAMATORY", "confidence": 70},
    })

    page = client.get(f"/results/{scan_id}?page=2&page_size=10&classification=PIRATED")
    assert page.status_code == 200
    body = page.get_json()
    assert body["page"] == 2
    assert body["page_size"] == 10
    assert body["total"] == 25
    assert len(body["detected_videos"]) == 10
    assert body["counts"]["PIRATED"] == 25
    assert body["counts"]["DEFAMATORY"] == 1
    assert body["counts"]["ALL"] == 26
    assert all(v["classification"] == "PIRATED" for v in body["detected_videos"])


def test_plain_password_signs_in(monkeypatch):
    import app
    import config

    monkeypatch.setattr(config, "AUTH_EMAIL", "admin@gmail.com")
    monkeypatch.setattr(config, "AUTH_PASSWORD", "letmein")
    monkeypatch.setattr(config, "AUTH_PASSWORD_HASH", "letmein")
    app.app.config["SESSION_COOKIE_SECURE"] = False
    client = app.app.test_client()
    ok = client.post("/auth/login", json={"email": "admin@gmail.com", "password": "letmein"})
    assert ok.status_code == 200, ok.get_json()


def test_unconfigured_auth_blocks_data(monkeypatch):
    import app
    import config

    monkeypatch.setattr(config, "AUTH_EMAIL", "")
    monkeypatch.setattr(config, "AUTH_PASSWORD", "")
    monkeypatch.setattr(config, "AUTH_PASSWORD_HASH", "")
    response = app.app.test_client().get("/history")
    assert response.status_code == 503
