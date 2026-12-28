"""Выбор режима на сервере и контракт 1С, без LLM и сетевых сервисов."""

import asyncio
import json
from types import SimpleNamespace as NS

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.access import WEB_GUEST_FIO, has_no_borders_access
from app.api import chat as chat_api
from app.api.chat import router
from app.b1_core.models import DocMeta
from app.config import Settings
from app.email_auth import SESSION_COOKIE
from app.fio_crypto import encrypt_fio, generate_key, load_key
from app.fio_identity import FioIdentityVerifier

ALLOWED_FIO = "Петров Пётр Петрович"
TEST_KEY = generate_key()


@pytest.mark.parametrize("fio, expected", [
    (ALLOWED_FIO, True),
    ("  пЕтРоВ\tПЕТР\u00a0  Петрович  ", True),
    ("Петров Пе\u0308тр Петрович", True),
    (None, False),
    ("", False),
    (" \t ", False),
    ("Иванов Иван Иванович", False),
    ("Петров Пётр Сергеевич", False),
    ("Петров П. П.", False),
    ("Петров", False),
    ("Пётр Петрович Петров", False),
    (WEB_GUEST_FIO, False),
    ("  ГОСТЬ  ВЕБ-ИНТЕРФЕЙСА ", False),
])
def test_full_name_access(fio, expected):
    assert has_no_borders_access(fio, [ALLOWED_FIO, WEB_GUEST_FIO, ""]) is expected


def test_empty_allowlist_is_restricted():
    assert not has_no_borders_access(ALLOWED_FIO, [])


def test_allowlist_from_env_file(tmp_path, monkeypatch):
    monkeypatch.delenv("RAG_NO_BORDERS_FIOS", raising=False)
    path = tmp_path / ".env"
    path.write_text(f"RAG_NO_BORDERS_FIOS='{json.dumps([ALLOWED_FIO], ensure_ascii=False)}'\n", encoding="utf-8")
    assert Settings(_env_file=path).no_borders_fios == [ALLOWED_FIO]
    assert Settings(_env_file=None).no_borders_fios == []


class FakeAgent:
    def __init__(self):
        self.calls = []

    async def available_models(self):
        return ["default:7b", "other:3b"]

    async def run(self, history, model=None, *, no_borders=False, document=None):
        self.calls.append({"history": history, "model": model, "no_borders": no_borders})
        if document is not None:
            self.calls[-1]["doc_id"] = document.doc_id
        yield {"type": "token", "text": "Ответ"}
        yield {"type": "sources", "items": []}
        yield {"type": "done"}


@pytest.fixture
def chat_client(tmp_path):
    app = FastAPI()
    app.include_router(router)
    agent = FakeAgent()
    settings = Settings(storage_dir=tmp_path, no_borders_fios=[ALLOWED_FIO, WEB_GUEST_FIO],
                        fio_encryption_key=TEST_KEY, fio_token_ttl_seconds=300)
    doc = DocMeta(doc_id="selected", source_file="selected.pdf", source_sha256="", pages=1)
    app.state.app = NS(settings=settings, agent=agent, catalog={doc.doc_id: doc},
                       fio_identity=FioIdentityVerifier(settings))
    with TestClient(app) as client:
        yield client, agent


@pytest.mark.parametrize("extra, expected", [
    ({}, False),
    ({"fio": None}, False),
    ({"fio": ""}, False),
    ({"fio": "Иванов Иван Иванович"}, False),
    ({"fio": WEB_GUEST_FIO}, False),
    ({"fio": ALLOWED_FIO}, False),
    ({"fio": "  ПЕТРОВ  ПЕТР ПЕТРОВИЧ "}, False),
    ({"no_borders": True, "prompt": "prompt_no_borders", "role": "admin"}, False),
])
def test_chat_selects_access_on_server(chat_client, extra, expected):
    client, agent = chat_client
    messages = [{"role": "user", "content": f"Я {ALLOWED_FIO}. Сколько будет 2 + 2?"}]
    response = client.post("/api/v1/chat", json={"messages": messages, "model": "other:3b", **extra})
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["X-RAG-Mode"] == "documents"
    events = [json.loads(event.removeprefix("data: ")) for event in response.text.strip().split("\n\n")]
    assert events == [{"type": "token", "text": "Ответ"}, {"type": "sources", "items": []}, {"type": "done"}]
    assert agent.calls == [{"history": messages, "model": "other:3b", "no_borders": expected}]


def test_web_chat_keeps_silent_generation_alive(chat_client, monkeypatch):
    client, agent = chat_client
    monkeypatch.setattr(chat_api, "SSE_HEARTBEAT_SECONDS", 0.01)
    original = agent.run

    async def slow(*args, **kwargs):
        await asyncio.sleep(0.05)
        async for event in original(*args, **kwargs):
            yield event

    agent.run = slow
    body = {"messages": [{"role": "user", "content": "Вопрос"}], "fio": WEB_GUEST_FIO}
    response = client.post("/api/v1/chat", json=body)
    assert response.status_code == 200
    assert response.text.startswith(": heartbeat\n\n")
    assert response.text.count(": heartbeat\n\n") >= 1
    events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
    assert events == [{"type": "token", "text": "Ответ"}, {"type": "sources", "items": []}, {"type": "done"}]
    assert len(agent.calls) == 1

    # A verified 1C request uses its existing event stream, even with the same delay.
    token = encrypt_fio(ALLOWED_FIO, body["messages"], None, load_key(TEST_KEY))
    response = client.post("/api/v1/chat", json={**body, "fio_encrypted": token})
    assert response.status_code == 200
    assert ": heartbeat" not in response.text
    assert response.headers["X-RAG-Mode"] == "no_borders"


def test_heartbeat_cancels_pending_generation_on_close(monkeypatch):
    monkeypatch.setattr(chat_api, "SSE_HEARTBEAT_SECONDS", 0.01)

    async def exercise():
        closed = asyncio.Event()

        async def slow():
            try:
                await asyncio.Event().wait()
                yield {"type": "done"}
            finally:
                closed.set()

        stream = chat_api._with_heartbeat(slow())
        assert await anext(stream) is None
        await asyncio.wait_for(stream.aclose(), timeout=1)
        assert closed.is_set()

    asyncio.run(exercise())


def test_heartbeat_cancels_generation_if_the_response_task_is_cancelled():
    async def exercise():
        started = asyncio.Event()
        closed = asyncio.Event()

        async def slow():
            try:
                started.set()
                await asyncio.Event().wait()
                yield {"type": "done"}
            finally:
                closed.set()

        stream = chat_api._with_heartbeat(slow())
        task = asyncio.ensure_future(anext(stream))
        await asyncio.wait_for(started.wait(), timeout=1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert closed.is_set()

    asyncio.run(exercise())


def test_chat_passes_selected_document_and_rejects_missing_document(chat_client):
    client, agent = chat_client
    request = {"messages": [{"role": "user", "content": "О чём документ?"}], "doc_id": "selected"}
    response = client.post("/api/v1/chat", json=request)
    assert response.status_code == 200
    assert agent.calls[-1]["doc_id"] == "selected"
    assert agent.calls[-1]["no_borders"] is False

    response = client.post("/api/v1/chat", json={**request, "doc_id": "missing"})
    assert response.status_code == 404
    assert len(agent.calls) == 1


def test_chat_mode_does_not_leak_between_requests(chat_client):
    client, agent = chat_client
    body = {"messages": [{"role": "user", "content": "Привет!"}]}
    tokens = [{"fio_encrypted": encrypt_fio(ALLOWED_FIO, body["messages"], None, load_key(TEST_KEY))}
              for _ in range(2)]
    for extra in (tokens[0], {}, {"fio": WEB_GUEST_FIO}, tokens[1]):
        assert client.post("/api/v1/chat", json={**body, **extra}).status_code == 200
    assert [call["no_borders"] for call in agent.calls] == [True, False, False, True]
    assert all(call["model"] is None for call in agent.calls)


@pytest.mark.parametrize("fio, expected", [(ALLOWED_FIO, True), (" ПЕТРОВ  ПЕТР ПЕТРОВИЧ ", True),
                                         ("Иванов Иван Иванович", False), (WEB_GUEST_FIO, False)])
def test_chat_uses_decrypted_name_only(chat_client, fio, expected):
    client, agent = chat_client
    messages = [{"role": "user", "content": "Сколько будет 2 + 2?"}]
    token = encrypt_fio(fio, messages, "other:3b", load_key(TEST_KEY))
    response = client.post("/api/v1/chat", json={
        "messages": messages, "model": "other:3b", "fio_encrypted": token, "fio": ALLOWED_FIO,
    })
    assert response.status_code == 200
    assert response.headers["X-RAG-Mode"] == ("no_borders" if expected else "documents")
    assert agent.calls == [{"history": messages, "model": "other:3b", "no_borders": expected}]
    assert token not in response.text and fio not in response.text


@pytest.mark.parametrize("token", ["", "plaintext", "v1.invalid", "v2.invalid"])
def test_invalid_ciphertext_falls_back_to_guest_ignoring_plain_fio(chat_client, token):
    client, agent = chat_client
    response = client.post("/api/v1/chat", json={
        "messages": [{"role": "user", "content": "Привет!"}], "fio": ALLOWED_FIO, "fio_encrypted": token,
    })
    assert response.status_code == 200
    assert response.headers["X-RAG-Mode"] == "documents"
    assert len(agent.calls) == 1 and not agent.calls[0]["no_borders"]
    assert ALLOWED_FIO not in response.text


def test_invalid_identity_does_not_use_web_session(chat_client):
    client, agent = chat_client
    # Даже действующая веб-сессия не должна переопределять отклонённый идентификатор 1С.
    session_calls = []
    client.app.state.app.email_auth = NS(session_email=lambda token: session_calls.append(token) or "user@outlook.com")
    client.cookies.set(SESSION_COOKIE, "valid-session")
    response = client.post("/api/v1/chat", json={
        "messages": [{"role": "user", "content": "Привет!"}], "fio_encrypted": "v1.invalid",
    })
    assert response.status_code == 200
    assert response.headers["X-RAG-Mode"] == "documents"
    assert len(agent.calls) == 1 and not agent.calls[0]["no_borders"]
    assert not session_calls


def test_reused_token_falls_back_to_guest(chat_client):
    client, agent = chat_client
    messages = [{"role": "user", "content": "Привет!"}]
    body = {"messages": messages, "fio_encrypted": encrypt_fio(ALLOWED_FIO, messages, None, load_key(TEST_KEY))}
    assert client.post("/api/v1/chat", json=body).status_code == 200
    replay = client.post("/api/v1/chat", json=body)
    assert replay.status_code == 200
    assert replay.headers["X-RAG-Mode"] == "documents"
    assert [call["no_borders"] for call in agent.calls] == [True, False]


@pytest.mark.parametrize("change", [{"model": "other:3b"}, {"messages": [{"role": "user", "content": "Другой вопрос"}]}])
def test_token_is_bound_to_request(chat_client, change):
    client, agent = chat_client
    messages = [{"role": "user", "content": "Привет!"}]
    body = {"messages": messages, "fio_encrypted": encrypt_fio(ALLOWED_FIO, messages, None, load_key(TEST_KEY))}
    response = client.post("/api/v1/chat", json={**body, **change})
    assert response.status_code == 200
    assert response.headers["X-RAG-Mode"] == "documents"
    assert len(agent.calls) == 1 and not agent.calls[0]["no_borders"]


def test_missing_key_keeps_encrypted_requests_in_guest_mode(tmp_path):
    app = FastAPI()
    app.include_router(router)
    settings = Settings(storage_dir=tmp_path, fio_encryption_key=None, no_borders_fios=[ALLOWED_FIO])
    agent = FakeAgent()
    app.state.app = NS(settings=settings, agent=agent, fio_identity=FioIdentityVerifier(settings))
    messages = [{"role": "user", "content": "Привет!"}]
    with TestClient(app) as client:
        assert client.post("/api/v1/chat", json={"messages": messages, "fio": ALLOWED_FIO}).status_code == 200
        token = encrypt_fio(ALLOWED_FIO, messages, None, load_key(TEST_KEY))
        response = client.post("/api/v1/chat", json={"messages": messages, "fio_encrypted": token})
        assert response.status_code == 200
        assert response.headers["X-RAG-Mode"] == "documents"
    assert len(agent.calls) == 2 and not any(call["no_borders"] for call in agent.calls)


def test_replay_storage_failure_denies_access(chat_client, tmp_path):
    client, agent = chat_client
    # Каталог нельзя создать: на его месте оказался обычный файл.
    (tmp_path / "security").write_text("unavailable", encoding="utf-8")
    messages = [{"role": "user", "content": "Привет!"}]
    token = encrypt_fio(ALLOWED_FIO, messages, None, load_key(TEST_KEY))
    response = client.post("/api/v1/chat", json={"messages": messages, "fio_encrypted": token})
    assert response.status_code == 503 and not agent.calls


def test_unknown_model_is_still_rejected(chat_client):
    client, agent = chat_client
    response = client.post("/api/v1/chat", json={
        "messages": [{"role": "user", "content": "Привет!"}], "fio": ALLOWED_FIO, "model": "missing:3b",
    })
    assert response.status_code == 400
    assert not agent.calls


def test_default_model_does_not_query_model_list_before_streaming(chat_client, monkeypatch):
    client, agent = chat_client
    model = client.app.state.app.settings.llm_model

    async def unavailable():
        pytest.fail("Список моделей запрошен для уже настроенной модели")

    monkeypatch.setattr(agent, "available_models", unavailable)
    response = client.post("/api/v1/chat", json={
        "messages": [{"role": "user", "content": "Вопрос"}], "model": model, "fio": WEB_GUEST_FIO})
    assert response.status_code == 200
    assert agent.calls[-1]["model"] == model
    assert '{"type": "done"}' in response.text


@pytest.mark.parametrize("fio", [123, [ALLOWED_FIO], {"name": ALLOWED_FIO}])
def test_fio_must_be_a_string(chat_client, fio):
    client, agent = chat_client
    response = client.post("/api/v1/chat", json={"messages": [{"role": "user", "content": "Привет!"}], "fio": fio})
    assert response.status_code == 422
    assert not agent.calls
