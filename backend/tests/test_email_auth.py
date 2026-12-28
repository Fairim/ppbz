import time
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import auth, chat
from app.config import Settings
from app.email_auth import CODE_TTL, EmailAuth, SESSION_COOKIE, SESSION_TTL


def test_email_code_session_controls_chat_access(tmp_path, monkeypatch):
    settings = Settings(_env_file=None, storage_dir=tmp_path, smtp_host="smtp.example.test",
                        smtp_from="chat@example.test", auth_code_secret="t" * 32)
    login = EmailAuth(settings)
    sent = {}
    monkeypatch.setattr(login, "_send", sent.__setitem__)
    modes = []

    class Agent:
        async def run(self, history, model=None, *, no_borders=False):
            modes.append(no_borders)
            yield {"type": "done"}

    app = FastAPI()
    app.include_router(auth.router)
    app.include_router(chat.router)
    app.state.app = SimpleNamespace(settings=settings, email_auth=login, agent=Agent())
    email = "tester@outlook.com"
    body = {"messages": [{"role": "user", "content": "Тест"}], "no_borders": True}
    with TestClient(app, base_url="https://testserver") as client:
        assert client.post("/api/v1/chat", json=body).status_code == 200
        assert client.post("/api/v1/auth/start", json={"email": "tester@example.test"}).status_code == 400
        start = client.post("/api/v1/auth/start", json={"email": email})
        assert start.status_code == 200 and list(start.json()) == ["challenge"]
        assert client.post("/api/v1/auth/start", json={"email": email}).status_code == 429
        data = {"challenge": start.json()["challenge"], "code": sent[email]}
        login_result = client.post("/api/v1/auth/verify", json=data)
        assert login_result.json() == {"email": email}
        cookie = login_result.headers["set-cookie"].lower()
        assert all(flag in cookie for flag in ("httponly", "secure", "samesite=strict"))
        assert client.post("/api/v1/auth/verify", json=data).status_code == 401
        assert client.get("/api/v1/auth/session").json() == {"email": email}
        assert client.post("/api/v1/chat", json=body).status_code == 200
        token = client.cookies[SESSION_COOKIE]
        assert client.post("/api/v1/auth/logout", json={}).status_code == 200
        assert login.session_email(token) is None
        assert client.get("/api/v1/auth/session").json() == {"email": None}
        assert client.post("/api/v1/chat", json=body).status_code == 200
    assert modes == [False, True, False]


def test_code_attempt_limit_and_expiration(tmp_path, monkeypatch):
    settings = Settings(_env_file=None, storage_dir=tmp_path, smtp_host="smtp.example.test",
                        smtp_from="chat@example.test", auth_code_secret="t" * 32)
    login = EmailAuth(settings)
    sent = {}
    monkeypatch.setattr(login, "_send", sent.__setitem__)
    now = int(time.time())
    monkeypatch.setattr("app.email_auth.time.time", lambda: now)
    email = "tester@outlook.com"
    challenge = login.start(email)
    wrong = "000000" if sent[email] != "000000" else "000001"
    for _ in range(5):
        assert login.verify(challenge, wrong, None) is None
    assert login.verify(challenge, sent[email], None) is None
    now += 61
    challenge = login.start(email)
    now += CODE_TTL
    assert login.verify(challenge, sent[email], None) is None
    challenge = login.start(email)
    _, token = login.verify(challenge, sent[email], None)
    now += SESSION_TTL
    assert login.session_email(token) is None
