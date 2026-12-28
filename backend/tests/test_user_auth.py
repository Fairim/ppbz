import sqlite3
import time
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import accounts, auth, chat
from app.config import Settings
from app.email_auth import EmailAuth, SESSION_TTL
from app.fio_crypto import InvalidFioToken
from app.user_auth import ACCOUNT_COOKIE, AuthError, UserAuth

ADMIN_PASSWORD = "test-admin-password-123"
USER_PASSWORD = "test-user-password-123"
CHAT = {"messages": [{"role": "user", "content": "Вопрос"}], "no_borders": True, "role": "admin"}


@pytest.fixture
def app(tmp_path):
    settings = Settings(_env_file=None, storage_dir=tmp_path)
    users = UserAuth(settings)
    users.bootstrap_admin("admin", ADMIN_PASSWORD)

    class Agent:
        async def run(self, history, model=None, *, no_borders=False):
            yield {"type": "token", "text": "extended" if no_borders else "documents"}

    class Identity:
        def verify(self, *args):
            raise InvalidFioToken("invalid")

    app = FastAPI()
    for router in (accounts.router, auth.router, chat.router):
        app.include_router(router)
    app.state.app = SimpleNamespace(settings=settings, user_auth=users, email_auth=EmailAuth(settings),
                                    agent=Agent(), fio_identity=Identity())
    return app


def sign_in(client, username="admin", password=ADMIN_PASSWORD):
    result = client.post("/api/v1/auth/login", json={"username": username, "password": password})
    assert result.status_code == 200, result.text
    return result


def create_user(client):
    response = client.post("/api/v1/admin/users", json={"username": "tester", "password": USER_PASSWORD, "role": "admin"})
    assert response.status_code == 201, response.text
    assert response.json()["user"]["role"] == "user"
    return response.json()["user"]["id"]


def test_create_login_and_delete_revokes_all_sessions(app):
    with TestClient(app, base_url="https://testserver") as admin, TestClient(app, base_url="https://testserver") as user:
        assert user.post("/api/v1/chat", json=CHAT).headers["X-RAG-Mode"] == "documents"
        result = sign_in(admin)
        assert "password" not in result.text
        assert all(flag in result.headers["set-cookie"].lower() for flag in ("httponly", "secure", "samesite=strict"))
        user_id = create_user(admin)
        sign_in(user, "  TESTER  ", USER_PASSWORD)
        stale = user.cookies.get(ACCOUNT_COOKIE)
        assert user.get("/api/v1/auth/session").json()["user"]["username"] == "tester"
        assert user.post("/api/v1/chat", json=CHAT).headers["X-RAG-Mode"] == "no_borders"
        # Идентификатор 1С сохраняет приоритет над веб-сессией.
        assert user.post("/api/v1/chat", json={**CHAT, "fio_encrypted": "v1.invalid"}).headers["X-RAG-Mode"] == "documents"
        assert admin.delete(f"/api/v1/admin/users/{user_id}").status_code == 200
        assert user.get("/api/v1/auth/session").json()["user"] is None
        assert user.post("/api/v1/chat", json=CHAT).headers["X-RAG-Mode"] == "documents"
        assert user.get("/api/v1/admin/users").status_code == 401
        assert user.post("/api/v1/auth/login", json={"username": "tester", "password": USER_PASSWORD}).status_code == 401
        # Повторное создание того же логина не оживляет старый cookie.
        assert create_user(admin) != user_id
        assert app.state.app.user_auth.session_user(stale) is None


def test_admin_routes_reject_guests_and_regular_users(app):
    with TestClient(app, base_url="https://testserver") as admin, TestClient(app, base_url="https://testserver") as user:
        assert user.get("/api/v1/admin/users").status_code == 401
        sign_in(admin)
        user_id = create_user(admin)
        sign_in(user, "tester", USER_PASSWORD)
        for method, path, data in [
            ("GET", "/api/v1/admin/users", None),
            ("POST", "/api/v1/admin/users", {"username": "hacker", "password": USER_PASSWORD}),
            ("POST", f"/api/v1/admin/users/{user_id}/password", {}),
            ("DELETE", f"/api/v1/admin/users/{user_id}", None),
        ]:
            assert user.request(method, path, json=data).status_code == 403
        admin_id = admin.get("/api/v1/auth/session").json()["user"]["id"]
        assert admin.delete(f"/api/v1/admin/users/{admin_id}").status_code == 400
        assert admin.post(f"/api/v1/admin/users/{admin_id}/password", json={}).status_code == 400


def test_change_password_rotates_current_session_and_revokes_others(app):
    with TestClient(app, base_url="https://testserver") as client, TestClient(app, base_url="https://testserver") as other:
        sign_in(client)
        sign_in(other)
        old_token = client.cookies.get(ACCOUNT_COOKIE)
        new = "новая длинная парольная фраза"
        assert client.post("/api/v1/auth/password", json={"current_password": "incorrect", "new_password": new}).status_code == 401
        changed = client.post("/api/v1/auth/password", json={"current_password": ADMIN_PASSWORD, "new_password": new})
        assert changed.status_code == 200
        assert client.cookies.get(ACCOUNT_COOKIE) != old_token
        assert app.state.app.user_auth.session_user(old_token) is None
        assert other.post("/api/v1/chat", json=CHAT).headers["X-RAG-Mode"] == "documents"
        assert client.post("/api/v1/chat", json=CHAT).headers["X-RAG-Mode"] == "no_borders"
        assert client.post("/api/v1/auth/logout", json={}).status_code == 200
        assert client.post("/api/v1/auth/login", json={"username": "admin", "password": ADMIN_PASSWORD}).status_code == 401
        sign_in(client, password=new)


def test_reset_issues_new_password_and_revokes_sessions(app):
    with TestClient(app, base_url="https://testserver") as admin, TestClient(app, base_url="https://testserver") as user:
        sign_in(admin)
        user_id = create_user(admin)
        sign_in(user, "tester", USER_PASSWORD)
        response = admin.post(f"/api/v1/admin/users/{user_id}/password", json={})
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"
        password = response.json()["password"]
        assert len(password) >= 20 and password != USER_PASSWORD
        assert "password" not in admin.get("/api/v1/admin/users").text
        assert user.post("/api/v1/chat", json=CHAT).headers["X-RAG-Mode"] == "documents"
        assert user.post("/api/v1/auth/login", json={"username": "tester", "password": USER_PASSWORD}).status_code == 401
        sign_in(user, "tester", password)


def test_validation_duplicate_and_generated_credentials(app):
    with TestClient(app, base_url="https://testserver") as client:
        sign_in(client)
        for name, password in [("ab", USER_PASSWORD), ("not a login", USER_PASSWORD), ("tester", "short")]:
            assert client.post("/api/v1/admin/users", json={"username": name, "password": password}).status_code == 400
        created = client.post("/api/v1/admin/users", json={"username": "  Auto.User  "})
        assert created.status_code == 201
        assert created.json()["user"]["username"] == "auto.user"
        assert len(created.json()["password"]) >= 20
        assert client.post("/api/v1/admin/users", json={"username": "AUTO.USER"}).status_code == 409
        assert client.delete("/api/v1/admin/users/99999").status_code == 404
        raw = app.state.app.user_auth.db.read_bytes()
        assert ADMIN_PASSWORD.encode() not in raw
        assert created.json()["password"].encode() not in raw
        assert client.cookies.get(ACCOUNT_COOKIE).encode() not in raw


def test_origin_protection(app):
    with TestClient(app, base_url="https://testserver") as client:
        data = {"username": "admin", "password": ADMIN_PASSWORD}
        assert client.post("/api/v1/auth/login", json=data, headers={"Origin": "https://evil.test"}).status_code == 403
        assert client.post("/api/v1/auth/login", json=data, headers={"Origin": "http://testserver"}).status_code == 403
        assert client.post("/api/v1/auth/login", json=data, headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
        assert client.post("/api/v1/auth/login", json=data, headers={"Origin": "https://testserver"}).status_code == 200
        assert client.delete("/api/v1/admin/users/10", headers={"Origin": "https://evil.test"}).status_code == 403
        assert client.post("/api/v1/auth/logout", json={}, headers={"Origin": "https://evil.test"}).status_code == 403


def test_rate_limits_expiration_and_persistence(app, monkeypatch):
    users = app.state.app.user_auth
    now = int(time.time())
    monkeypatch.setattr("app.user_auth.time.time", lambda: now)
    with TestClient(app, base_url="https://testserver") as client:
        for _ in range(10):
            assert client.post("/api/v1/auth/login", json={"username": "admin", "password": "bad"}).status_code == 401
        assert client.post("/api/v1/auth/login", json={"username": "admin", "password": ADMIN_PASSWORD}).status_code == 429
        now += 901
        sign_in(client)
        token = client.cookies.get(ACCOUNT_COOKIE)
        fresh = UserAuth(users.settings)
        assert fresh.session_user(token)["role"] == "admin"
        assert not fresh.bootstrap_admin("replacement", "replacement-long-password")
        now += SESSION_TTL
        assert fresh.session_user(token) is None


def test_storage_failure_fails_closed(app, monkeypatch):
    with TestClient(app, base_url="https://testserver") as client:
        sign_in(client)
        def unavailable(*args):
            raise sqlite3.OperationalError("unavailable")
        monkeypatch.setattr(app.state.app.user_auth, "session_user", unavailable)
        assert client.get("/api/v1/auth/session").status_code == 503
        assert client.post("/api/v1/chat", json=CHAT).status_code == 503


def test_ip_limit_covers_many_unknown_usernames(app):
    users = app.state.app.user_auth
    # Не тратим 50 вычислений PBKDF2: проверяем общий лимит хранилища попыток.
    for i in range(50):
        users._attempt(f"login:unknown-{i}", "192.0.2.1")
    with pytest.raises(AuthError) as error:
        users.login("admin", ADMIN_PASSWORD, "192.0.2.1")
    assert error.value.status == 429


def test_admin_cli_generates_password_once(tmp_path, monkeypatch, capsys):
    from app.user_auth import main

    settings = Settings(_env_file=None, storage_dir=tmp_path)
    monkeypatch.setattr("app.config.get_settings", lambda: settings)
    monkeypatch.setattr("sys.argv", ["user_auth", "create-admin", "--username", "admin"])
    main()
    output = capsys.readouterr().out
    password = output.split("Пароль: ")[1].splitlines()[0]
    assert len(password) == 24
    users = UserAuth(settings)
    user, _ = users.login("admin", password, "local")
    assert user["role"] == "admin"
    with pytest.raises(SystemExit) as error:
        main()
    assert error.value.code == 1
    assert "Пароль:" not in capsys.readouterr().out
    assert users.login("admin", password, "local")[0] == user
