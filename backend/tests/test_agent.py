"""Агентный цикл без сети: поддельный поток OpenAI и поддельный поиск."""

import asyncio
import json
from types import SimpleNamespace as NS

import pytest

from app.b1_core.models import Chunk, DocMeta
from app.config import Settings
from app.rag.agent import Agent
from app.rag import prompt_no_borders, prompts
from app.rag.catalog import Catalog
from app.rag.retriever import Hit
from app.rag.tools import ToolExecutor


def _chunk(n: int) -> Chunk:
    return Chunk(chunk_id=f"c{n}", doc_id="d", seq=n, chunk_type="text", point_ref=f"п. 3.{n}",
                 text=f"3.{n}. Надбавка {n * 4} % от оклада.", page=7, page_end=7, content_hash="h",
                 doc_type="Положение", doc_number="316 адм", title="Об оплате труда", source_file="x.pdf")


class FakeRetriever:
    def __init__(self):
        self.queries: list[str] = []

    def search(self, query, filters=None, top_k=None):
        self.queries.append(query)
        return [Hit(_chunk(1), 0.9), Hit(_chunk(2), 0.5)]


def _delta(content=None, tool_calls=None):
    return NS(choices=[NS(delta=NS(content=content, tool_calls=tool_calls))])


def _tool_delta(name, args):
    fn = NS(name=name, arguments=json.dumps(args, ensure_ascii=False))
    return _delta(tool_calls=[NS(index=0, id="call_1", function=fn)])


class FakeLLM:
    """Каждый вызов create() отдаёт следующий сценарий шага."""

    def __init__(self, steps, *, verdict='{"supported": true}', repairs=()):
        self.steps = list(steps)
        self.verdict = verdict
        self.repairs = list(repairs)
        self.calls: list[dict] = []
        self.chat = NS(completions=NS(create=self.create))

    async def create(self, **kwargs):
        self.calls.append(kwargs)
        if kwargs["messages"][0]["content"] == prompts.GROUNDING_PROMPT:
            verdict = self.verdict.pop(0) if isinstance(self.verdict, list) else self.verdict
            deltas = [_delta(verdict)]
        elif kwargs["messages"][0]["content"] == prompts.REPAIR_PROMPT:
            deltas = [_delta(self.repairs.pop(0))] if self.repairs else []
        else:
            deltas = self.steps.pop(0)

        async def gen():
            for d in deltas:
                yield d

        return gen()


def _run(steps, question, *, no_borders=False):
    retriever = FakeRetriever()
    agent = Agent(Settings(), lambda: ToolExecutor(retriever, None, None, 10_000))
    agent.client = FakeLLM(steps)
    events = asyncio.run(_collect(agent.run([{"role": "user", "content": question}], no_borders=no_borders)))
    return events, retriever, agent.client


async def _collect(gen):
    return [e async for e in gen]


def _text(events):
    return "".join(e["text"] for e in events if e["type"] == "token")


@pytest.mark.parametrize("direct", [False, True])
def test_selected_document_overrides_model_target_and_restricts_sources(direct, tmp_path):
    selected = _chunk(1)
    other = _chunk(2).model_copy(update={"doc_id": "other", "source_file": "other.pdf"})
    doc = DocMeta(doc_id=selected.doc_id, source_file=selected.source_file, source_sha256="", pages=7)
    other_doc = DocMeta(doc_id=other.doc_id, source_file=other.source_file, source_sha256="", pages=7)
    catalog = Catalog(tmp_path)
    catalog.docs = {doc.doc_id: doc, other_doc.doc_id: other_doc}
    filters = []

    def search(query, restriction):
        filters.append(restriction)
        return [Hit(other, 1.0), Hit(selected, 0.9)]

    def executor_factory():
        return ToolExecutor(NS(search=search), None, catalog, 10_000)

    agent = Agent(Settings(agent_direct_search=direct), executor_factory)
    question = "Какой размер надбавки в other.pdf?"
    steps = [] if direct else [[_tool_delta("search_documents", {"query": question, "document": "other.pdf"})]]
    agent.client = FakeLLM([*steps, [_delta("Надбавка — 4 % [1].")]])
    events = asyncio.run(_collect(agent.run([{"role": "user", "content": question}],
                                             no_borders=True, document=doc)))
    assert _text(events) == "Надбавка — 4 % [1]."
    assert filters and all(restriction.doc_id == doc.doc_id for restriction in filters)
    assert [source["doc_id"] for event in events if event["type"] == "sources"
            for source in event["items"]] == [doc.doc_id]

    executor = executor_factory()
    executor.selected_document = doc
    listed = executor.list_documents()
    assert selected.source_file in listed and other.source_file not in listed


def test_tool_call_then_cited_answer():
    events, retriever, llm = _run(
        [[_tool_delta("search_documents", {"query": "надбавка за вредность"})],
         [_delta("Надбавка — 4 % "), _delta("[1].")]],
        "Какая надбавка за вредные условия?",
    )
    assert [e["type"] for e in events][0] == "tool"
    assert retriever.queries[0] == "надбавка за вредность"  # затем — по вопросу пользователя
    assert _text(events) == "Надбавка — 4 % [1]."
    (sources,) = [e for e in events if e["type"] == "sources"]
    assert [s["point_ref"] for s in sources["items"]] == ["п. 3.1"]  # только процитированные
    assert sources["items"][0]["document"] == "Положение № 316 адм «Об оплате труда»"
    # результат инструмента ушёл в модель с номерами источников
    tool_msg = llm.calls[1]["messages"][-1]
    assert tool_msg["role"] == "tool" and tool_msg["content"].startswith("[1] Положение № 316 адм")
    assert events[-1] == {"type": "done"}


def test_direct_search_uses_one_answer_call_and_checks_citations_on_grounding_server(monkeypatch):
    settings = Settings(agent_direct_search=True, llm_model="openai/gpt-oss-120b",
                        llm_grounding_model="openai/gpt-oss-20b", llm_grounding_base_url="http://sglang:30000/v1")
    retriever = FakeRetriever()
    agent = Agent(settings, lambda: ToolExecutor(retriever, None, None, 10_000))
    writer = FakeLLM([[_delta("Надбавка — 4 % [1].")]])
    checker = FakeLLM([])
    routes = []

    def with_options(*, base_url):
        routes.append(base_url)
        return checker

    monkeypatch.setattr(writer, "with_options", with_options, raising=False)
    agent.client = writer
    question = "Какая надбавка за вредные условия?"
    events = asyncio.run(_collect(agent.run([{"role": "user", "content": question}])))

    assert retriever.queries == [question]
    assert [e["type"] for e in events] == ["tool", "token", "sources", "done"]
    assert _text(events) == "Надбавка — 4 % [1]."
    assert [s["point_ref"] for s in events[2]["items"]] == ["п. 3.1"]
    assert routes == ["http://sglang:30000/v1"]
    assert [c["model"] for c in writer.calls + checker.calls] == ["openai/gpt-oss-120b", "openai/gpt-oss-20b"]
    assert "tools" not in writer.calls[0] and writer.calls[0]["max_completion_tokens"] == 384
    assert checker.calls[0]["messages"][0]["content"] == prompts.GROUNDING_PROMPT


@pytest.mark.parametrize("truncated", [False, True])
def test_direct_search_falls_back_without_streaming_rejected_or_truncated_answer(truncated):
    retriever = FakeRetriever()
    agent = Agent(Settings(agent_direct_search=True), lambda: ToolExecutor(retriever, None, None, 10_000))
    draft = _delta("Надбавка — 40 % [1].")
    draft.choices[0].finish_reason = "length" if truncated else "stop"
    agent.client = FakeLLM(
        [[draft], [_tool_delta("search_documents", {"query": "надбавка"})], [_delta("Надбавка — 4 % [1].")]],
        verdict=['{"supported": true}'] if truncated else ['{"supported": false}', '{"supported": true}'],
    )
    events = asyncio.run(_collect(agent.run([{"role": "user", "content": "Какая надбавка?"}])))

    assert _text(events) == "Надбавка — 4 % [1]."
    assert retriever.queries[0] == "Какая надбавка?" and "надбавка" in retriever.queries[1:]
    assert any(c.get("tools") for c in agent.client.calls)
    assert events[-1] == {"type": "done"}


def test_gpt_oss_fullwidth_refs_become_brackets():
    # gpt-oss пишет 【1】 / 【1†L5-L7】, скобка может прийти отдельным куском потока
    events, _, _ = _run(
        [[_tool_delta("search_documents", {"query": "надбавка"})],
         [_delta("Надбавка — 4 % 【"), _delta("1†L3"), _delta("-L4】, иначе 8 %【2】.")]],
        "Какая надбавка за вредные условия?",
    )
    assert _text(events) == "Надбавка — 4 % [1], иначе 8 %[2]."
    (sources,) = [e for e in events if e["type"] == "sources"]
    assert [s["point_ref"] for s in sources["items"]] == ["п. 3.1", "п. 3.2"]

def test_smalltalk_without_search():
    events, retriever, _ = _run([[_delta("Здравствуйте! "), _delta("Чем помочь?")]], "Привет!")
    assert retriever.queries == []
    assert _text(events) == "Здравствуйте! Чем помочь?"
    assert not [e for e in events if e["type"] == "tool"]


def test_forced_search_when_model_skips_tools():
    events, retriever, llm = _run(
        [[_delta("Обычно надбавка 10 %.")],  # ответ «из головы» — должен быть отброшен
         [_delta("По Положению — 4 % [1].")]],
        "Какая надбавка за вредные условия?",
    )
    assert retriever.queries == ["Какая надбавка за вредные условия?"]
    assert _text(events) == "По Положению — 4 % [1]."
    assert "Обычно" not in _text(events)
    assert llm.calls[0]["messages"][0]["content"] == prompts.SYSTEM_PROMPT


@pytest.mark.parametrize("direct", [False, True])
def test_no_borders_answers_general_questions_without_search(direct):
    retriever = FakeRetriever()
    agent = Agent(Settings(agent_direct_search=direct), lambda: ToolExecutor(retriever, None, None, 10_000))
    code = "```cpp\nint board[20][10] = {};\n```"
    agent.client = FakeLLM([[_delta(code)]])
    events = asyncio.run(_collect(agent.run([{"role": "user", "content": "Напиши тетрис на C++"}],
                                          no_borders=True)))
    assert _text(events) == code
    assert not retriever.queries
    assert not [e for e in events if e["type"] == "tool"]
    assert not [e for e in events if e["type"] == "error"]
    assert len(agent.client.calls) == 1
    assert agent.client.calls[0]["messages"][0]["content"] == prompt_no_borders.SYSTEM_PROMPT
    assert [e for e in events if e["type"] == "sources"] == [{"type": "sources", "items": []}]


def test_agent_supports_settings_from_before_direct_search():
    settings = Settings()
    for field in ("agent_direct_search", "agent_direct_max_completion_tokens",
                  "llm_grounding_model", "llm_grounding_base_url"):
        delattr(settings, field)
    retriever = FakeRetriever()
    agent = Agent(settings, lambda: ToolExecutor(retriever, None, None, 10_000))
    answer = "Надбавка — 4 % [1]."
    agent.client = FakeLLM([
        [_delta("2 + 2 = 4.")],
        [_tool_delta("search_documents", {"query": "надбавка"})], [_delta(answer)],
        [_tool_delta("search_documents", {"query": "надбавка"})], [_delta(answer)],
    ])

    async def run():
        general = await _collect(agent.run([{"role": "user", "content": "Сколько будет 2 + 2?"}], no_borders=True))
        assert _text(general) == "2 + 2 = 4."
        assert not retriever.queries
        for no_borders in (True, False):
            events = await _collect(agent.run([{"role": "user", "content": "Какая надбавка?"}], no_borders=no_borders))
            assert _text(events) == answer
            assert not [event for event in events if event["type"] == "error"]
            assert next(event["items"] for event in events if event["type"] == "sources")[0]["n"] == 1

    asyncio.run(run())


def test_documents_do_not_release_general_answer_after_empty_search():
    retriever = FakeRetriever()
    retriever.search = lambda *args, **kwargs: []
    agent = Agent(Settings(), lambda: ToolExecutor(retriever, None, None, 10_000))
    agent.client = FakeLLM([[_delta("2 + 2 = 4.")], [_delta("2 + 2 = 4.")]])
    events = asyncio.run(_collect(agent.run([{"role": "user", "content": "Сколько будет 2 + 2?"}])))
    assert _text(events) == prompts.NOT_FOUND_ANSWER
    assert not [event for event in events if event["type"] == "error"]
    assert next(event["items"] for event in events if event["type"] == "sources") == []


def test_documents_do_not_stream_uncited_answer_after_retrieval():
    events, _, _ = _run(
        [[_tool_delta("search_documents", {"query": "арифметика"})],
         [_delta("2 + 2 = "), _delta("4.")]],
        "Сколько будет 2 + 2?",
    )
    assert _text(events) == prompts.NOT_FOUND_ANSWER
    assert not [event for event in events if event["type"] == "error"]


def test_documents_cannot_disable_grounding_with_force_search_setting():
    retriever = FakeRetriever()
    agent = Agent(Settings(agent_force_search=False), lambda: ToolExecutor(retriever, None, None, 10_000))
    agent.client = FakeLLM([[_delta("2 + 2 = 4.")], [_delta("2 + 2 = 4.")]])
    events = asyncio.run(_collect(agent.run([{"role": "user", "content": "Сколько будет 2 + 2?"}])))
    assert _text(events) == prompts.NOT_FOUND_ANSWER
    assert retriever.queries


def test_documents_do_not_leak_last_step_tool_call_text():
    events, _, _ = _run_steps(
        [[_tool_delta("search_documents", {"query": "арифметика"})],
         [_delta("2 + 2 = 4."), _tool_delta("search_documents", {"query": "арифметика"})]], max_steps=1)
    assert _text(events) == prompts.NOT_FOUND_ANSWER


def test_documents_reject_citation_to_missing_source():
    events, _, _ = _run(
        [[_tool_delta("search_documents", {"query": "арифметика"})], [_delta("2 + 2 = 4 [999].")]],
        "Сколько будет 2 + 2?",
    )
    assert _text(events) == prompts.NOT_FOUND_ANSWER


@pytest.mark.parametrize("verdict", [
    '{"supported": false}', '{}', '{"supported": "true"}',
    '{"supported": 1}', 'не удалось проверить',
])
def test_rejects_unsupported_claim_even_with_existing_citation(verdict):
    # Поиск вернул надбавки 4/8 %, а модель приписала источнику отсутствующее правило.
    agent = Agent(Settings(), lambda: ToolExecutor(FakeRetriever(), None, None, 10_000))
    agent.client = FakeLLM([
        [_tool_delta("search_documents", {"query": "надбавка"})],
        [_delta("Надбавка 4 % [1]. Также положена ежегодная премия 100 % [1].")],
    ], verdict=verdict)
    events = asyncio.run(_collect(agent.run([{"role": "user", "content": "Какая надбавка и премия?"}])))
    assert _text(events) == prompts.NOT_FOUND_ANSWER
    assert next(e["items"] for e in events if e["type"] == "sources") == []
    check = next(c for c in agent.client.calls if c["messages"][0]["content"] == prompts.GROUNDING_PROMPT)
    assert check["messages"][0]["content"] == prompts.GROUNDING_PROMPT
    payload = json.loads(check["messages"][1]["content"])
    assert list(payload["sources"]) == ["1"]
    assert "Надбавка 4 %" in payload["sources"]["1"]
    assert "премия" not in payload["sources"]["1"]
    assert "tools" not in check
    assert not [e for e in events if e["type"] == "error"]


def test_grounding_failure_does_not_release_candidate():
    agent = Agent(Settings(), lambda: ToolExecutor(FakeRetriever(), None, None, 10_000))
    fake = FakeLLM([[_tool_delta("search_documents", {"query": "надбавка"})],
                    [_delta("Надбавка 10 % [1].")]])

    async def create(**kwargs):
        if kwargs["messages"][0]["content"] == prompts.GROUNDING_PROMPT:
            raise ConnectionError("verifier unavailable")
        return await fake.create(**kwargs)

    agent.client = NS(chat=NS(completions=NS(create=create)))
    events = asyncio.run(_collect(agent.run([{"role": "user", "content": "Какая надбавка?"}])))
    assert _text(events) == prompts.NOT_FOUND_ANSWER
    assert not [e for e in events if e["type"] == "error"]


def test_mixed_real_and_missing_citations_are_rejected():
    events, _, llm = _run([
        [_tool_delta("search_documents", {"query": "надбавка"})],
        [_delta("Надбавка 4 % [1], премия 100 % [999].")],
    ], "Какая надбавка?")
    assert _text(events) == prompts.NOT_FOUND_ANSWER
    assert len(llm.calls) == 2  # ошибка номера выявляется без LLM-проверки


def test_unseen_source_cannot_support_answer():
    # При бюджете 120 символов второй фрагмент зарегистрирован, но не показан модели.
    agent = Agent(Settings(), lambda: ToolExecutor(FakeRetriever(), None, None, 120))
    agent.client = FakeLLM([[_tool_delta("search_documents", {"query": "надбавка"})],
                            [_delta("Надбавка 8 % [2].")]])
    events = asyncio.run(_collect(agent.run([{"role": "user", "content": "Какая надбавка?"}])))
    assert _text(events) == prompts.NOT_FOUND_ANSWER
    assert len(agent.client.calls) == 2


def test_no_borders_empty_search_labels_general_explanation():
    agent = Agent(Settings(), lambda: ToolExecutor(NS(search=lambda *a, **k: []), None, None, 1000))
    code = "```cpp\nint values[10] = {};\n```"
    agent.client = FakeLLM([
        [_tool_delta("search_documents", {"query": "нейросети"})],
        [_delta("В документах есть требование использовать нейросети.")],
        [_delta("Нейросети обучаются на данных [1].\n\n" + code)],
    ])
    events = asyncio.run(_collect(agent.run([{"role": "user", "content": "Как организация применяет нейросети?"}], no_borders=True)))
    assert _text(events) == prompt_no_borders.GENERAL_EXPLANATION_PREFIX + "Нейросети обучаются на данных .\n\n" + code
    assert next(e["items"] for e in events if e["type"] == "sources") == []
    assert not [e for e in events if e["type"] == "error"]
    assert "tools" not in agent.client.calls[-1]


def test_no_borders_rejected_claim_is_replaced_with_separate_explanation():
    agent = Agent(Settings(), lambda: ToolExecutor(FakeRetriever(), None, None, 10_000))
    agent.client = FakeLLM([
        [_tool_delta("search_documents", {"query": "премия"})],
        [_delta("По документам премия 100 % [1].")],
        [_delta("Условия премирования нужно уточнить в положении о премировании.")],
    ], verdict='{"supported": false}')
    events = asyncio.run(_collect(agent.run([{"role": "user", "content": "Какая премия?"}], no_borders=True)))
    assert _text(events) == (prompt_no_borders.GENERAL_EXPLANATION_PREFIX
                            + "Условия премирования нужно уточнить в положении о премировании.")
    assert "100 %" not in _text(events)
    assert next(e["items"] for e in events if e["type"] == "sources") == []


def test_zero_tool_steps_still_searches_before_answering():
    agent = Agent(Settings(agent_max_steps=0), lambda: ToolExecutor(FakeRetriever(), None, None, 10_000))
    agent.client = FakeLLM([[_delta("Надбавка 100 %.")], [_delta("Надбавка 4 % [1].")]])
    events = asyncio.run(_collect(agent.run([{"role": "user", "content": "Какая надбавка?"}])))
    assert _text(events) == "Надбавка 4 % [1]."
    assert len([e for e in events if e["type"] == "tool"]) == 1


def test_documents_can_return_factual_catalog_without_uncited_llm_answer():
    doc = NS(doc_type="Приказ", doc_number="123", doc_date=None,
             title="Хранение документов", organization=None, source_file="order.docx")
    catalog = NS(find=lambda *args: [doc])
    retriever = FakeRetriever()
    agent = Agent(Settings(), lambda: ToolExecutor(retriever, None, catalog, 10_000))
    agent.client = FakeLLM([[_tool_delta("list_documents", {})], [_delta("2 + 2 = 4.")]])
    events = asyncio.run(_collect(agent.run([{"role": "user", "content": "Перечисли приказы"}])))
    assert "Найдено документов: 1" in _text(events)
    assert "Хранение документов" in _text(events)
    assert "2 + 2" not in _text(events)
    assert not retriever.queries


def test_catalog_lookup_does_not_replace_content_search_with_filename_request():
    doc = NS(doc_type="Положение", doc_number="316 адм", doc_date=None,
             title="Об оплате труда", organization=None, source_file="payroll.pdf")
    retriever = FakeRetriever()
    agent = Agent(Settings(), lambda: ToolExecutor(retriever, None, NS(find=lambda *a: [doc]), 10_000))
    agent.client = FakeLLM([
        [_tool_delta("list_documents", {})], [_delta("Назовите имя файла с надбавками.")],
        [_delta("Надбавка 4 % от оклада [1].")],
    ])
    events = asyncio.run(_collect(agent.run([{"role": "user", "content": "Сколько доплачивают за вредность?"}])))
    assert retriever.queries == ["Сколько доплачивают за вредность?"]
    assert _text(events) == "Надбавка 4 % от оклада [1]."


def test_no_borders_can_still_search_documents():
    events, retriever, _ = _run(
        [[_tool_delta("search_documents", {"query": "надбавка"})], [_delta("Надбавка — 4 % [1].")]],
        "Какая надбавка?", no_borders=True,
    )
    assert retriever.queries
    assert _text(events) == "Надбавка — 4 % [1]."
    sources = next(e["items"] for e in events if e["type"] == "sources")
    assert [s["n"] for s in sources] == [1]


@pytest.mark.parametrize("no_borders, prompt", [(False, prompts), (True, prompt_no_borders)])
def test_final_step_and_empty_answer_use_selected_prompt(no_borders, prompt):
    agent = Agent(Settings(agent_max_steps=1), lambda: ToolExecutor(FakeRetriever(), None, None, 10_000))
    agent.client = FakeLLM([[_tool_delta("search_documents", {"query": "надбавка"})], [], []])
    events = asyncio.run(_collect(agent.run([{"role": "user", "content": "Какая надбавка?"}],
                                          no_borders=no_borders)))
    messages = agent.client.calls[1]["messages"]
    assert messages[0]["content"] == prompt.SYSTEM_PROMPT
    assert messages[-1]["content"] == prompt.FINAL_ANSWER_NOTE
    assert "tools" not in agent.client.calls[1]
    assert _text(events) == (prompt_no_borders.GENERAL_EXPLANATION_OFFER if no_borders else prompt.NOT_FOUND_ANSWER)


def test_agent_mode_is_scoped_to_one_run():
    retriever = FakeRetriever()
    agent = Agent(Settings(), lambda: ToolExecutor(retriever, None, None, 10_000))
    agent.client = FakeLLM([[_delta("4.")], [_delta("Ответ без поиска.")],
                            [_delta("Ответ по документам [1].")]])
    history = [{"role": "user", "content": "Сколько будет 2 + 2?"}]
    open_events = asyncio.run(_collect(agent.run(history, no_borders=True)))
    restricted_events = asyncio.run(_collect(agent.run(history)))
    assert _text(open_events) == "4."
    assert _text(restricted_events) == "Ответ по документам [1]."
    assert retriever.queries == [history[-1]["content"]]
    assert agent.client.calls[0]["messages"][0]["content"] == prompt_no_borders.SYSTEM_PROMPT
    assert prompts.SYSTEM_PROMPT in [c["messages"][0]["content"] for c in agent.client.calls]


def test_text_tool_call_is_parsed():
    raw = '<tool_call>{"name": "search_documents", "arguments": {"query": "оклад"}}</tool_call>'
    events, retriever, _ = _run([[_delta(raw[:15]), _delta(raw[15:])], [_delta("Ответ [2].")]],
                                "Какой оклад?")
    assert retriever.queries[0] == "оклад"
    assert _text(events) == "Ответ [2]."  # текст вызова не утёк пользователю


def test_last_step_has_no_tools():
    s = Settings(agent_max_steps=1)
    retriever = FakeRetriever()
    agent = Agent(s, lambda: ToolExecutor(retriever, None, None, 10_000))
    agent.client = FakeLLM([[_tool_delta("search_documents", {"query": "x"})], [_delta("Итог [1].")]])
    events = asyncio.run(_collect(agent.run([{"role": "user", "content": "Вопрос про оклад"}])))
    assert "tools" in agent.client.calls[0] and "tools" not in agent.client.calls[1]
    assert _text(events) == "Итог [1]."


def test_search_without_query_returns_document_start():
    from types import SimpleNamespace

    from app.rag.tools import ToolExecutor

    chunk = SimpleNamespace(doc_id="d1", seq=0)
    meta = SimpleNamespace(doc_id="d1")
    catalog = SimpleNamespace(find=lambda *a, **k: [meta])
    index = SimpleNamespace(document_chunks=lambda doc_id: [chunk] * 5)
    ex = ToolExecutor(retriever=None, index=index, catalog=catalog, budget_chars=1000)
    rendered = []
    ex._render = lambda chunks: rendered.append(chunks) or "ok"
    assert ex.run("search_documents", {"doc_number": "726-ПП"}) == "ok"
    assert len(rendered[0]) == 3


def test_model_override_reaches_llm():
    agent = Agent(Settings(llm_model="default:7b"), lambda: ToolExecutor(FakeRetriever(), None, None, 10_000))
    agent.client = FakeLLM([[_delta("Привет!")]])
    asyncio.run(_collect(agent.run([{"role": "user", "content": "Привет"}], model="other:3b")))
    assert agent.client.calls[0]["model"] == "other:3b"


def test_available_models_filters_and_keeps_default():
    agent = Agent(Settings(llm_model="qwen:7b"), lambda: None)

    async def listing():
        return NS(data=[NS(id="qwen:3b"), NS(id="bge-m3-embed"), NS(id="llama:8b")])

    agent.client = NS(models=NS(list=listing))
    assert asyncio.run(agent.available_models()) == ["qwen:7b", "llama:8b", "qwen:3b"]

    async def broken():
        raise ConnectionError

    agent.client = NS(models=NS(list=broken))
    assert asyncio.run(agent.available_models()) == ["qwen:7b"]


def test_executor_trace_records_shown_and_hidden():
    ex = ToolExecutor(FakeRetriever(), None, None, budget_chars=120)
    ex.run("search_documents", {"query": "надбавка", "doc_number": "316"})
    (call,) = ex.trace
    assert call["name"] == "search_documents" and call["args"]["doc_number"] == "316"
    assert call["shown"] == [1] and call["hidden"] == 1  # второй фрагмент не влез в лимит


def test_forced_search_is_traced():
    retriever = FakeRetriever()
    executors = []
    agent = Agent(Settings(), lambda: executors.append(ToolExecutor(retriever, None, None, 10_000)) or executors[-1])
    agent.client = FakeLLM([[_delta("Отвечу по памяти.")], [_delta("Надбавка 4 % [1].")]])
    asyncio.run(_collect(agent.run([{"role": "user", "content": "Какая надбавка?"}])))
    assert [c["args"] for c in executors[0].trace] == [{"query": "Какая надбавка?"}]


def test_filters_only_search_uses_user_question():
    retriever = FakeRetriever()
    ex = ToolExecutor(retriever, None, None, 10_000, question="Кто размещает постановление № 433 на сайте?")
    ex.run("search_documents", {"doc_number": "433"})
    assert retriever.queries == ["Кто размещает постановление № 433 на сайте?"]


def test_search_also_uses_user_question():
    retriever = FakeRetriever()
    ex = ToolExecutor(retriever, None, None, 10_000, question="Оклад заведующего складом в ДОУ")
    ex.run("search_documents", {"query": "оклад заведующего склада"})
    assert retriever.queries == ["оклад заведующего склада", "Оклад заведующего складом в ДОУ"]
    assert ex.trace[0]["shown"] == [1, 2]  # одинаковые фрагменты из двух выдач не дублируются
    retriever.queries.clear()
    ex.run("search_documents", {"query": "Оклад заведующего складом в ДОУ"})
    assert retriever.queries == ["Оклад заведующего складом в ДОУ"]  # запрос совпал с вопросом — один поиск


def test_query_rewrite_does_not_cut_original_question_hits_to_one():
    retriever = NS(search=lambda query, filters: [Hit(_chunk(1), 1)] if query == "кратко"
                   else [Hit(_chunk(n), 1) for n in (2, 3, 4)])
    ex = ToolExecutor(retriever, None, None, 10_000, question="Какой размер надбавки за вредность?")
    result = ex._search("кратко", None)
    assert len(result) == 3
    assert {c.chunk_id for c in result} >= {"c1", "c2"}


def test_repeated_search_does_not_spend_context_budget_on_same_source():
    retriever = NS(search=lambda *a: [Hit(_chunk(1), 1)])
    ex = ToolExecutor(retriever, None, None, 260)
    ex.run("search_documents", {"query": "первый"})
    first_cost = ex.used_chars
    retriever.search = lambda *a: [Hit(_chunk(1), 1), Hit(_chunk(2), 1)]
    result = ex.run("search_documents", {"query": "синонимы"})
    assert "уже показаны" in result
    assert set(ex.evidence) == {1, 2}
    assert ex.used_chars == first_cost * 2
    assert ex.trace[-1]["reused"] == [1]
    assert ex.trace[-1]["hidden"] == 0


@pytest.mark.parametrize("no_borders", [False, True])
def test_supported_partial_answer_is_repaired_in_both_modes_without_filename(no_borders):
    agent = Agent(Settings(), lambda: ToolExecutor(FakeRetriever(), None, None, 10_000))
    agent.client = FakeLLM([
        [_tool_delta("search_documents", {"query": "надбавка премия"})],
        [_delta("Надбавка 4 % и премия 100 % [1].")],
    ], verdict=['{"supported": false}', '{"supported": true}'],
        repairs=["Надбавка — 4 % от оклада [1]. Сведений о премии в найденных фрагментах нет."])
    events = asyncio.run(_collect(agent.run([{"role": "user", "content": "Какая надбавка и премия?"}],
                                          no_borders=no_borders)))
    assert "4 %" in _text(events) and "100 %" not in _text(events)
    assert "премии" in _text(events)
    assert "вне документов" not in _text(events)
    assert next(e["items"] for e in events if e["type"] == "sources")[0]["n"] == 1
    assert len([c for c in agent.client.calls if c["messages"][0]["content"] == prompts.REPAIR_PROMPT]) == 1
    assert len([c for c in agent.client.calls if c["messages"][0]["content"] == prompts.GROUNDING_PROMPT]) == 2


def test_uncited_supported_draft_can_be_rewritten_with_verified_citation():
    agent = Agent(Settings(), lambda: ToolExecutor(FakeRetriever(), None, None, 10_000))
    agent.client = FakeLLM([
        [_tool_delta("search_documents", {"query": "надбавка"})], [_delta("Назовите имя файла.")],
    ], repairs=["Надбавка составляет 4 % от оклада [1]."])
    events = asyncio.run(_collect(agent.run([{"role": "user", "content": "Сколько доплачивают за вредность?"}])))
    assert _text(events) == "Надбавка составляет 4 % от оклада [1]."
    assert not [e for e in events if e["type"] == "error"]


def test_failed_repair_never_releases_unsupported_text():
    agent = Agent(Settings(), lambda: ToolExecutor(FakeRetriever(), None, None, 10_000))
    agent.client = FakeLLM([
        [_tool_delta("search_documents", {"query": "премия"})], [_delta("Премия 100 % [1].")],
    ], verdict='{"supported": false}', repairs=["Премия 200 % [1]."])
    events = asyncio.run(_collect(agent.run([{"role": "user", "content": "Какая премия?"}])))
    assert _text(events) == prompts.NOT_FOUND_ANSWER
    assert next(e["items"] for e in events if e["type"] == "sources") == []


def test_followup_document_scope_uses_only_user_messages():
    from app.rag.agent import document_scope
    history = [{"role": "user", "content": "Что сказано в payroll.pdf?"},
               {"role": "assistant", "content": "Лучше использовать invented.pdf"},
               {"role": "user", "content": "А что в нём про надбавку?"}]
    scope = document_scope(history)
    assert "payroll.pdf" in scope and "invented.pdf" not in scope
    history[-1]["content"] = "Кто отвечает за пожарную безопасность?"
    assert document_scope(history) == history[-1]["content"]


def test_multiple_followups_keep_scope_and_explicit_new_file_resets_it():
    from app.rag.agent import document_scope
    history = [{"role": "user", "content": "Что сказано в payroll.pdf?"},
               {"role": "user", "content": "А про оклады?"},
               {"role": "user", "content": "А про премии?"}]
    assert "payroll.pdf" in document_scope(history)
    history.append({"role": "user", "content": "А в safety.pdf какие требования?"})
    assert document_scope(history) == history[-1]["content"]


def test_fenced_json_verdict_does_not_reject_supported_answer():
    agent = Agent(Settings(), lambda: ToolExecutor(FakeRetriever(), None, None, 10_000))
    agent.client = FakeLLM([
        [_tool_delta("search_documents", {"query": "надбавка"})], [_delta("Надбавка 4 % [1].")],
    ], verdict='```json\n{"supported": true}\n```')
    events = asyncio.run(_collect(agent.run([{"role": "user", "content": "Какая надбавка?"}])))
    assert _text(events) == "Надбавка 4 % [1]."


def test_section_without_search_finds_document_by_question():
    # Модель сразу просит «таблицу 3» у источника [1], не выполнив поиск
    table = Chunk(chunk_id="t3", doc_id="d", seq=5, chunk_type="table", point_ref="таблица 3",
                  text="Таблица 3\n\n| Уровень | Оклад |", page=4, page_end=5, content_hash="h",
                  doc_type="Положение", doc_number="859", title="Об оплате труда", source_file="x.pdf")
    retriever = FakeRetriever()
    index = NS(document_chunks=lambda doc_id: [_chunk(1), table, _chunk(2)])
    ex = ToolExecutor(retriever, index, None, 10_000, question="Покажи таблицу 3 положения об оплате труда")
    out = ex.run("get_section", {"source": 1, "point_ref": "таблица 3"})
    assert retriever.queries == ["Покажи таблицу 3 положения об оплате труда"]
    assert out.startswith("[1] ") and "Таблица 3" in out and "Надбавка" not in out
    assert "search_documents" in ex.run("get_section", {"source": 7})
    assert "search_documents" in ex.run("get_section", {"source": 7, "point_ref": "таблица 99"})


def test_cited_resolves_stuttered_and_grouped_refs():
    ex = ToolExecutor(FakeRetriever(), None, None, 10_000)
    ex.run("search_documents", {"query": "надбавка"})  # источники [1] и [2]
    assert [s["n"] for s in ex.cited("Надбавка 4 % [11 ], 8 % [2].")] == [1, 2]
    assert [s["n"] for s in ex.cited("Надбавки [1, 2].")] == [1, 2]
    assert ex.cited("Надбавка [33].") == []  # несуществующий номер не выдаёт источник


def test_word_documents_have_no_page_label():
    from app.rag.tools import Source, pages_label

    pdf, word = _chunk(1), _chunk(2).model_copy(update={"source_file": "x.DOC"})
    assert pages_label(pdf) == "стр. 7"
    assert pages_label(word) == ""
    assert Source(1, word).to_public()["page"] is None



def test_clarification_answer_keeps_requested_object():
    """Ответ на «уточните, из какого документа» — только название: объект берётся из прежней просьбы."""
    from app.rag.agent import effective_question
    asked = {"role": "assistant", "content": "Рисунок 2 есть в документах: … Пожалуйста, уточните, из какого документа."}
    h = [{"role": "user", "content": "Покажи рисунок 2"}, asked,
         {"role": "user", "content": "Руководство по эксплуатации блока защиты"}]
    assert effective_question(h) == "Покажи рисунок 2 из документа: Руководство по эксплуатации блока защиты"
    h[-1] = {"role": "user", "content": "А таблицу 3 из СТО 005-2026?"}   # новая просьба — как есть
    assert effective_question(h) == "А таблицу 3 из СТО 005-2026?"
    plain = [{"role": "user", "content": "Покажи рисунок 2"}, {"role": "assistant", "content": "Вот рисунок 2 [1]."},
             {"role": "user", "content": "Спасибо"}]
    assert effective_question(plain) == "Спасибо"
    assert effective_question([{"role": "user", "content": "Привет"}]) == "Привет"


def _run_steps(steps, max_steps):
    retriever = FakeRetriever()
    agent = Agent(Settings(agent_max_steps=max_steps), lambda: ToolExecutor(retriever, None, None, 10_000))
    agent.client = FakeLLM(steps)
    events = asyncio.run(_collect(agent.run([{"role": "user", "content": "Кто отвечает за хранение документов?"}])))
    return events, retriever, agent.client


def test_tool_call_on_last_step_is_not_run_and_answer_comes():
    # gpt-oss зовёт поиск и на последнем шаге, где инструментов нет: раньше вызов выполнялся,
    # цикл кончался, и пользователь не получал ничего
    events, retriever, llm = _run_steps(
        [[_tool_delta("search_documents", {"query": "хранение документов"})],
         [_tool_delta("search_documents", {"query": "хранение документов"})]], max_steps=1)
    assert len(retriever.queries) >= 1 and "tools" not in llm.calls[1]
    assert "Поиск закончен" in llm.calls[1]["messages"][-1]["content"]
    assert len([e for e in events if e["type"] == "tool"]) == 1
    assert _text(events) == prompts.NOT_FOUND_ANSWER


def test_empty_answer_gets_final_step_then_text():
    events, _, llm = _run_steps(
        [[_tool_delta("search_documents", {"query": "хранение документов"})],
         [_delta("")],                                   # всё ушло в размышления
         [_delta("В документах это не найдено.")]], max_steps=4)
    assert "tools" not in llm.calls[2] and "Поиск закончен" in llm.calls[2]["messages"][-1]["content"]
    assert _text(events) == prompts.NOT_FOUND_ANSWER
