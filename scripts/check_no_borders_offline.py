"""Проверка установленного Python-агента без обращений к LLM и Qdrant."""

import asyncio
import json
from types import SimpleNamespace

from app.b1_core.models import Chunk
from app.config import Settings
from app.rag import prompts
from app.rag.agent import Agent
from app.rag.retriever import Hit
from app.rag.tools import ToolExecutor


async def main():
    settings = Settings().model_copy(update={"agent_max_steps": 3, "history_messages": 10})
    queries = []
    chunk = Chunk(chunk_id="test-chunk", doc_id="test-doc", seq=1, chunk_type="text",
                  point_ref="п. 1", text="Надбавка 4 % от оклада.", page=1, page_end=1,
                  content_hash="test", title="Тестовое положение", source_file="test.pdf")

    def search(query, *args, **kwargs):
        queries.append(query)
        return [] if "тетрис" in query.lower() else [Hit(chunk, 1.0)]

    agent = Agent(settings, lambda: ToolExecutor(SimpleNamespace(search=search), None, None, 10_000))
    await agent.client.close()

    code = "```cpp\nint board[20][10] = {};\n```"
    answer = "Надбавка — 4 % [1]."
    function = SimpleNamespace(name="search_documents", arguments=json.dumps({"query": "надбавка"}))
    tool_call = SimpleNamespace(index=0, id="test-call", function=function)
    responses = iter((
        (code, []),
        (None, [tool_call]),
        (answer, []),
        ('{"supported": true}', []),
        (code, []),
    ))

    async def create(**kwargs):
        content, tool_calls = next(responses)

        async def stream():
            delta = SimpleNamespace(content=content, tool_calls=tool_calls)
            yield SimpleNamespace(choices=[SimpleNamespace(delta=delta)])

        return stream()

    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    client.with_options = lambda **kwargs: client
    agent.client = client

    async def check(question, no_borders, expected, source_count):
        events = [event async for event in agent.run([{"role": "user", "content": question}],
                                                      no_borders=no_borders)]
        errors = [event["message"] for event in events if event["type"] == "error"]
        text = "".join(event["text"] for event in events if event["type"] == "token")
        sources = next(event["items"] for event in events if event["type"] == "sources")
        if errors or text != expected or len(sources) != source_count:
            raise RuntimeError(f"Проверка запроса {question!r} не прошла: {errors or text}")

    await check("Напиши тетрис на C++", True, code, 0)
    if queries:
        raise RuntimeError("Общий вопрос запустил поиск по документам")
    await check("Какая надбавка?", True, answer, 1)
    await check("Напиши тетрис на C++", False, prompts.NOT_FOUND_ANSWER, 0)
    print("Проверены общий режим, ответ по документам и гостевой режим: OK")


if __name__ == "__main__":
    asyncio.run(main())
