"""Проверка веб-входа и реального агента без рабочих данных, LLM и Qdrant."""

import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import accounts, auth, chat
from app.b1_core.models import Chunk, DocMeta
from app.config import Settings
from app.email_auth import EmailAuth
from app.fio_identity import FioIdentityVerifier
from app.rag import prompt_no_borders, prompts
from app.rag.agent import Agent
from app.rag.catalog import Catalog
from app.rag.retriever import Hit
from app.rag.tools import ToolExecutor
from app.user_auth import UserAuth


def main():
    with TemporaryDirectory() as directory:
        settings = Settings(_env_file=None, storage_dir=Path(directory), auth_cookie_secure=False)
        settings = settings.model_copy(update={"agent_max_steps": 3, "agent_direct_search": False})
        catalog = Catalog(settings.meta_dir)
        document = DocMeta(doc_id="test-doc", source_file="test.pdf", source_sha256="test", pages=1)
        other = DocMeta(doc_id="other-doc", source_file="other.pdf", source_sha256="other", pages=1)
        catalog.docs = {document.doc_id: document, other.doc_id: other}
        chunk = Chunk(chunk_id="test-chunk", doc_id=document.doc_id, seq=1, chunk_type="text",
                      point_ref="п. 1", text="Надбавка 4 % от оклада.", page=1, page_end=1,
                      content_hash="test", title="Тестовое положение", source_file=document.source_file)
        other_chunk = chunk.model_copy(update={"chunk_id": "other-chunk", "doc_id": other.doc_id,
                                               "source_file": other.source_file, "text": "Надбавка 9 % от оклада."})
        searches = []
        calls = []
        tool_results = []
        model_checks = []

        def search(query, filters=None, top_k=None):
            searches.append((query, filters))
            return [Hit(chunk, 1.0), Hit(other_chunk, 0.9)] if "надбавка" in query.lower() else []

        agent = Agent(settings, lambda: ToolExecutor(NS(search=search), None, catalog, 10_000))
        asyncio.run(agent.client.close())
        code = "```cpp\nint board[20][10] = {};\n```"
        answer = "Надбавка — 4 % [1]."
        function = NS(name="search_documents", arguments=json.dumps({"query": "надбавка"}))
        tool_call = NS(index=0, id="test-call", function=function)
        responses = iter(((code, []), (code, []), (None, [tool_call]), (answer, []),
                          ('{"supported": true}', []), (code, []), (None, [tool_call]),
                          (answer, []), ('{"supported": true}', []), (code, [])))

        async def create(**kwargs):
            system_prompt = kwargs["messages"][0]["content"]
            calls.append(system_prompt)
            tool_results.extend(message["content"] for message in kwargs["messages"] if message["role"] == "tool")
            content, tool_calls = next(responses)

            async def stream():
                if system_prompt == prompt_no_borders.SYSTEM_PROMPT and content == code:
                    await asyncio.sleep(0.05)
                yield NS(choices=[NS(delta=NS(content=content, tool_calls=tool_calls))])

            return stream()

        async def list_models():
            model_checks.append(settings.llm_model)
            return NS(data=[NS(id=settings.llm_model)])

        client = NS(chat=NS(completions=NS(create=create)), models=NS(list=list_models))
        client.with_options = lambda **kwargs: client
        agent.client = client

        users = UserAuth(settings)
        password = "offline-test-password-123"
        assert users.bootstrap_admin("test-admin", password)
        app = FastAPI()
        for router in (accounts.router, auth.router, chat.router):
            app.include_router(router)
        app.state.app = NS(settings=settings, agent=agent, catalog=catalog, user_auth=users,
                           email_auth=EmailAuth(settings), fio_identity=FioIdentityVerifier(settings))

        def ask(browser, question, mode, expected, source_docs=(), doc_id=None):
            # Этот payload соответствует веб-клиенту; флаг из запроса не может повысить доступ.
            body = {"messages": [{"role": "user", "content": question}],
                    "model": settings.llm_model, "fio": "Гость веб-интерфейса", "no_borders": True}
            if doc_id is not None:
                body["doc_id"] = doc_id
            response = browser.post("/api/v1/chat", json=body)
            assert response.status_code == 200, response.text
            assert response.headers["X-RAG-Mode"] == mode
            events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
            assert not [event for event in events if event["type"] == "error"], events
            assert "".join(event["text"] for event in events if event["type"] == "token") == expected, events
            sources = next(event["items"] for event in events if event["type"] == "sources")
            assert tuple(source["doc_id"] for source in sources) == source_docs, sources
            assert events[-1] == {"type": "done"}
            return response

        with TestClient(app) as admin, TestClient(app) as browser:
            assert browser.get("/api/v1/models").json()["default"] == settings.llm_model
            assert admin.post("/api/v1/auth/login", json={"username": "test-admin", "password": password}).status_code == 200
            assert admin.post("/api/v1/admin/users", json={"username": "employee", "password": password}).status_code == 201
            ask(browser, "Напиши тетрис на C++", "documents", prompts.NOT_FOUND_ANSWER)
            assert calls[-1] == prompts.SYSTEM_PROMPT and searches
            searches.clear()

            assert browser.post("/api/v1/auth/login", json={"username": "employee", "password": password}).status_code == 200
            assert browser.get("/api/v1/auth/session").json()["user"]["username"] == "employee"
            with patch.object(chat, "SSE_HEARTBEAT_SECONDS", 0.01, create=True):
                response = ask(browser, "Напиши тетрис на C++", "no_borders", code)
                assert response.text.startswith(": heartbeat\n\n"), response.text
            assert calls[-1] == prompt_no_borders.SYSTEM_PROMPT and not searches

            ask(browser, "Какая надбавка?", "no_borders", answer, (document.doc_id,))
            assert searches and calls[-1] == prompts.GROUNDING_PROMPT
            ask(browser, "Напиши тетрис на C++", "no_borders", prompts.NOT_FOUND_ANSWER, doc_id=document.doc_id)
            assert calls[-1].startswith(prompts.SYSTEM_PROMPT)

            searches.clear()
            tool_results.clear()
            ask(browser, "Какая надбавка в other.pdf?", "no_borders", answer, (document.doc_id,), document.doc_id)
            assert searches and all(filters and filters.doc_id == document.doc_id for _, filters in searches)
            assert tool_results and all("9 %" not in result for result in tool_results)
            executor = ToolExecutor(NS(search=search), None, catalog, 10_000)
            executor.selected_document = document
            listed = executor.list_documents()
            assert document.source_file in listed and other.source_file not in listed

            invalid = browser.post("/api/v1/chat", json={
                "messages": [{"role": "user", "content": "Напиши тетрис на C++"}], "doc_id": "missing-doc"})
            assert invalid.status_code == 404
            assert browser.post("/api/v1/auth/logout", json={}).status_code == 200
            ask(browser, "Напиши тетрис на C++", "documents", prompts.NOT_FOUND_ANSWER)
            assert next(responses, None) is None
            assert model_checks == [settings.llm_model], model_checks

        print("Веб-вход, расширенный ответ, heartbeat, источники, фильтр документа и гостевой режим: OK")


if __name__ == "__main__":
    main()
