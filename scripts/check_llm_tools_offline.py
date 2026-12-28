"""Проверка связи backend с LLM и разбора вызова инструмента на тестовом вопросе."""

import asyncio

from app.config import get_settings
from app.rag.agent import Agent, _StepResult
from app.rag.prompts import SYSTEM_PROMPT


async def main():
    settings = get_settings()
    print(f"LLM API: {settings.llm_base_url}", flush=True)
    print(f"Модель backend: {settings.llm_model}", flush=True)
    agent = Agent(settings, lambda: None)
    try:
        print("Запрашиваю список моделей...", flush=True)
        client = agent.client.with_options(timeout=15, max_retries=0)
        page = await client.models.list()
        models = [item.id for item in page.data]
        print(f"Модели LLM: {', '.join(models)}", flush=True)
        if settings.llm_model not in models:
            raise SystemExit("Модель backend отсутствует в ответе /models.")

        print("Проверяю вызов search_documents...", flush=True)
        messages = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": "Найди в загруженных документах размер надбавки за вредные условия. "
                                       "Сначала вызови инструмент search_documents."},
        ]
        client = agent.client.with_options(timeout=60, max_retries=0)
        result = _StepResult()
        async for _ in agent._step(messages, result, settings.llm_model, tools=True, hold=True,
                                   max_completion_tokens=512, client=client):
            pass
        for call in result.tool_calls:
            print(f"Получен инструмент: {call.name}", flush=True)
        if not any(call.name == "search_documents" for call in result.tool_calls):
            print(f"Текст модели: {result.content[:500]}", flush=True)
            raise SystemExit("Вызов search_documents не получен.")
        print("Связь с LLM и разбор вызова инструмента: OK", flush=True)
    finally:
        await agent.client.close()


if __name__ == "__main__":
    asyncio.run(main())
