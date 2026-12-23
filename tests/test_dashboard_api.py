import pytest

import auth
import dashboard
import settings_store as store


@pytest.fixture
def client(tmp_path, monkeypatch):
    db = tmp_path / "dash.db"
    token_file = tmp_path / "dashboard.token"
    monkeypatch.setattr(store, "DB_PATH", db)
    monkeypatch.setattr(store, "SOURCES_FILE", tmp_path / "sources.json")
    monkeypatch.setattr(store, "ENV_FILE", tmp_path / ".env")
    monkeypatch.setattr(dashboard, "TOKEN_FILE", token_file)
    monkeypatch.setattr(dashboard, "DASHBOARD_TOKEN", "test-token")
    # These tests assert the open-read model, so they must not see a real
    # dashboard password — otherwise setting one on the machine breaks them.
    monkeypatch.setattr(auth, "AUTH_FILE", tmp_path / "dashboard_auth.json")
    monkeypatch.setattr(auth, "SECRET_FILE", tmp_path / "dashboard_secret")
    store.init_db()
    dashboard.app.config["TESTING"] = True
    return dashboard.app.test_client()


def test_health(client):
    r = client.get("/api/health")
    assert r.status_code == 200
    assert r.get_json()["ok"] is True


def test_get_settings(client):
    r = client.get("/api/settings")
    assert r.status_code == 200
    data = r.get_json()
    assert "ai" in data
    assert data["ai"]["ai_backend"] in ("gemini", "ollama", "antigravity")


def test_put_settings(client):
    r = client.put(
        "/api/settings",
        json={"ai_backend": "ollama"},
        headers={"Authorization": "Bearer test-token"},
    )
    assert r.status_code == 200
    assert store.load_settings().ai_backend == "ollama"


def test_sources_crud(client):
    auth = {"Authorization": "Bearer test-token"}
    r = client.post("/api/categories", json={"name": "Tech"}, headers=auth)
    assert r.status_code == 201
    cat_id = r.get_json()["id"]

    r = client.post(
        "/api/feeds",
        json={"category_id": cat_id, "name": "HN", "url": "https://hnrss.org/frontpage"},
        headers=auth,
    )
    assert r.status_code == 201
    feed_id = r.get_json()["id"]

    r = client.get("/api/sources")
    cats = r.get_json()["categories"]
    assert cats[0]["feeds"][0]["name"] == "HN"

    r = client.put("/api/feeds/" + str(feed_id), json={"enabled": False}, headers=auth)
    assert r.status_code == 200

    r = client.delete("/api/feeds/" + str(feed_id), headers=auth)
    assert r.status_code == 200


def test_kindle_test_missing_settings(client, monkeypatch):
    monkeypatch.setattr(
        dashboard,
        "send_test_email",
        lambda s: (False, "Missing settings: kindle_email"),
    )
    r = client.post("/api/kindle/test", headers={"Authorization": "Bearer test-token"})
    assert r.status_code == 400
    assert r.get_json()["ok"] is False


def test_get_settings_masks_smtp_password(client):
    store.set_setting("smtp_password", "super-secret")
    r = client.get("/api/settings")
    assert r.get_json()["kindle"]["smtp_password"] == ""
    assert r.get_json()["kindle"]["smtp_password_set"] is True


def test_put_settings_requires_token(client):
    r = client.put("/api/settings", json={"ai_backend": "ollama"})
    assert r.status_code == 401
    r = client.put(
        "/api/settings",
        json={"ai_backend": "gemini"},
        headers={"Authorization": "Bearer test-token"},
    )
    assert r.status_code == 200


def test_resolve_dashboard_token_from_file(tmp_path, monkeypatch):
    token_file = tmp_path / "dashboard.token"
    token_file.write_text("file-token\n", encoding="utf-8")
    monkeypatch.delenv("DASHBOARD_TOKEN", raising=False)
    monkeypatch.setattr(dashboard, "TOKEN_FILE", token_file)
    assert dashboard._resolve_dashboard_token() == "file-token"


def test_preview_returns_headlines(client, monkeypatch):
    auth = {"Authorization": "Bearer test-token"}
    r = client.post("/api/categories", json={"name": "Brazil"}, headers=auth)
    cat_id = r.get_json()["id"]
    client.post(
        "/api/feeds",
        json={
            "category_id": cat_id,
            "name": "Veja",
            "url": "https://veja.abril.com.br/feed/",
        },
        headers=auth,
    )

    def fake_preview(sources, fetch_fn=None, max_headlines=5):
        assert max_headlines == 5
        return {
            "categories": [
                {
                    "id": cat_id,
                    "name": "Brazil",
                    "feeds": [
                        {
                            "id": 1,
                            "name": "Veja",
                            "enabled": True,
                            "headlines": [{"title": "Capa", "url": "https://x", "published": "09:00"}],
                            "error": "",
                        }
                    ],
                }
            ]
        }

    monkeypatch.setattr(dashboard, "build_source_preview", fake_preview)
    r = client.get("/api/preview")
    assert r.status_code == 200
    assert r.get_json()["categories"][0]["feeds"][0]["headlines"][0]["title"] == "Capa"


def test_put_settings_skips_blank_smtp_password(client):
    store.set_setting("smtp_password", "keep-me")
    r = client.put(
        "/api/settings",
        json={"smtp_password": ""},
        headers={"Authorization": "Bearer test-token"},
    )
    assert r.status_code == 200
    assert store.load_settings().smtp_password == "keep-me"


AUTH = {"Authorization": "Bearer test-token"}


@pytest.mark.parametrize("key", sorted(store.SECRET_KEYS))
def test_secrets_never_leave_through_the_settings_api(client, key):
    store.set_setting(key, "super-secret")
    read = client.get("/api/settings")
    written = client.put("/api/settings", json={"feed_timeout": 20}, headers=AUTH)
    replaced = client.put("/api/settings", json={key: "other-secret"}, headers=AUTH)
    group = store.SETTINGS_DEFAULTS[key][0]
    for r in (read, written, replaced):
        assert r.status_code == 200
        assert "-secret" not in r.get_data(as_text=True)
        assert r.get_json()[group][key] == ""
        assert r.get_json()[group][f"{key}_set"] is True


@pytest.mark.parametrize("key", sorted(store.SECRET_KEYS))
@pytest.mark.parametrize("blank", ["", "   "])
def test_blank_secret_keeps_the_stored_one(client, key, blank):
    store.set_setting(key, "keep-me")
    r = client.put(
        "/api/settings", json={key: blank, "feed_timeout": 21}, headers=AUTH
    )
    assert r.status_code == 200
    assert getattr(store.load_settings(), key) == "keep-me"
    assert store.load_settings().feed_timeout == 21


@pytest.mark.parametrize("key", sorted(store.SECRET_KEYS))
def test_secret_can_be_replaced_then_cleared_with_null(client, key):
    store.set_setting(key, "old")
    client.put("/api/settings", json={key: "new"}, headers=AUTH)
    assert getattr(store.load_settings(), key) == "new"

    r = client.put("/api/settings", json={key: None}, headers=AUTH)
    assert getattr(store.load_settings(), key) == ""
    group = store.SETTINGS_DEFAULTS[key][0]
    assert r.get_json()[group][f"{key}_set"] is False


def test_every_credential_setting_is_listed_as_secret():
    looks_secret = {
        k for k in store.SETTINGS_DEFAULTS
        if k.endswith(("_api_key", "_password", "_secret"))
    }
    assert looks_secret == set(store.SECRET_KEYS)


def test_reader_never_inserts_article_text_as_html(client):
    """Article text and URLs come from other sites, into a page holding the token."""
    r = client.get("/reader.js")
    assert r.status_code == 200
    js = r.get_data(as_text=True)
    for sink in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write"):
        assert sink not in js
    assert "webUrl(story.url)" in js
    assert '<script src="/reader.js">' in client.get("/").get_data(as_text=True)
