"""Агентный цикл: LLM сама решает, когда искать в документах (tool calling), ответ стримится.

События (контракт SSE /api/v1/chat, см. frontend/src/api.js):
    {"type": "tool", "name": ..., "args": {...}}
    {"type": "token", "text": ...}
    {"type": "sources", "items": [...]}
    {"type": "error", "message": ...}
    {"type": "done"}
"""

import asyncio
import json
import logging
import re
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field

import httpx
from openai import AsyncOpenAI

from app.b1_core.models import DocMeta
from app.config import Settings
from app.rag import prompt_no_borders, prompts
from app.rag.tools import TOOLS, ToolExecutor, parse_object, ref_numbers, resolve_ref

log = logging.getLogger(__name__)

# Small talk, на который поиск не нужен — страховка «принудительного поиска» его не трогает
_ASKED_WHICH = re.compile(r"уточн|как(?:ой|ого)\s+(?:именно\s+)?документ|из\s+какого", re.IGNORECASE)
_FOLLOWUP = re.compile(r"^\s*(?:а\b|и\b|ещ[её]\b|тогда\b)|\b(?:там|него|н[её]м)\b|"
                       r"\b(?:этом|этому|этого|указанном|данном)\s+(?:документ|файл|положени|приказ|пункт|таблиц)\w*",
                       re.IGNORECASE)
_NEW_DOCUMENT = re.compile(r"\.(?:pdf|docx?|rtf|odt|txt)\b|№\s*\S+|"
                           r"\b(?:в|из|по|согласно)\s+(?:документ|файл|приказ|постановлени|положени|инструкци|регламент|стандарт)\w*",
                           re.IGNORECASE)
_CATALOG_NOUN = r"(?:документ|приказ|постановлени|положени|инструкци|регламент|стандарт)\w*"
_CATALOG_REQUEST = re.compile(
    r"^\s*(?:(?:покажи|выведи|дай|предоставь|перечисли)\s+)?(?:список|перечень)\b|"
    r"^\s*(?:перечисли|покажи|выведи)\s+(?:все\s+)?" + _CATALOG_NOUN + r"\b|"
    r"^\s*какие\s+(?:есть\s+)?" + _CATALOG_NOUN + r"\b.*(?:в\s+базе|загружен|доступн|\bесть\b)",
    re.IGNORECASE,
)


def document_scope(history: list[dict]) -> str:
    """Выбор документа берём из слов пользователя; имя из ответа модели не становится фильтром."""
    questions = [m["content"] for m in history if m.get("role") == "user"]
    if not questions:
        return ""
    start = len(questions) - 1
    while start > 0 and _FOLLOWUP.search(questions[start]) and not _NEW_DOCUMENT.search(questions[start]):
        start -= 1
    return "\n".join(questions[start:])


def effective_question(history: list[dict]) -> str:
    """Вопрос этого хода. На «Рисунок 2 есть в документах …, уточните, из какого» пользователь отвечает
    одним названием документа — без «рисунок 2» ни поиск, ни выбор объекта не знают, что показать.
    Тогда вопрос — исходная просьба с этим документом."""
    if not history:
        return ""
    last = history[-1]["content"]
    if len(history) < 3 or parse_object(last):
        return last
    asked, prev = history[-2], history[-3]
    if asked.get("role") != "assistant" or prev.get("role") != "user" or not _ASKED_WHICH.search(asked["content"]):
        return last
    if not parse_object(prev["content"]):
        return last
    return f"{prev['content'].strip().rstrip('?.!')} из документа: {last.strip()}"


_SMALLTALK = re.compile(
    r"^\W*(привет|здравствуй\w*|добр\w+ (утро|день|вечер)|спасибо|благодарю|пока|до свидания|"
    r"кто ты|что ты умеешь|как дела|ок|окей|понятно|хорошо)\W*$",
    re.IGNORECASE,
)
# Некоторые модели (Qwen) при сбое шаблона пишут вызов инструмента прямо в текст
_TEXT_TOOL_CALL = re.compile(r"<tool_call>\s*(\{.*?\})\s*</tool_call>", re.DOTALL)
_TOOL_TAG = "<tool_call>"
# gpt-oss ставит ссылки в своём формате: 【2】, 【2†L5-L7】, 【1, 3】 — приводим к [N],
# иначе источник не распознаётся (tools.ref_numbers) и интерфейс не связывает ссылку с файлом
_FW_REF = re.compile(r"【\s*(\d{1,3}(?:\s*,\s*\d{1,3})*)[^】\n]{0,40}】")


def _fw_refs(text: str) -> str:
    return _FW_REF.sub(r"[\1]", text)


def _stable_len(text: str) -> int:
    """Сколько символов можно отдать: незакрытая 【 в конце ещё может стать ссылкой [N]."""
    i = text.rfind("【")
    return i if i != -1 and "】" not in text[i:] and len(text) - i <= 48 else len(text)


@dataclass
class _ToolCall:
    id: str
    name: str = ""
    arguments: str = ""


@dataclass
class _StepResult:
    content: str = ""
    shown: int = 0  # сколько символов content уже отдано пользователю
    tool_calls: list[_ToolCall] = field(default_factory=list)
    truncated: bool = False


class Agent:
    def __init__(self, settings: Settings, executor_factory):
        self.settings = settings
        self.client = AsyncOpenAI(
            base_url=settings.llm_base_url, api_key=settings.llm_api_key, timeout=settings.llm_timeout,
            http_client=httpx.AsyncClient(trust_env=settings.llm_trust_env),
        )
        self.executor_factory = executor_factory  # () -> ToolExecutor, новый на каждый запрос

    def _executor_for(self, question: str, scope: str, document: DocMeta | None) -> ToolExecutor:
        executor = self.executor_factory()
        executor.question = question
        executor.scope_question = scope
        executor.selected_document = document
        return executor

    async def available_models(self) -> list[str]:
        """Модели чата, скачанные в Ollama (эмбеддинг-модели исключаем). Модель по умолчанию — всегда в списке."""
        try:
            page = await self.client.models.list()
            names = sorted(m.id for m in page.data if "embed" not in m.id.lower())
        except Exception:
            log.warning("не удалось получить список моделей", exc_info=True)
            names = []
        if self.settings.llm_model not in names:
            names.insert(0, self.settings.llm_model)
        return names

    async def run(self, history: list[dict], model: str | None = None, *,
                  no_borders: bool = False, document: DocMeta | None = None) -> AsyncIterator[dict]:
        model = model or self.settings.llm_model
        no_borders = no_borders and document is None
        prompt = prompt_no_borders if no_borders else prompts
        system_prompt = prompt.SYSTEM_PROMPT
        if document is not None:
            system_prompt += "\nПользователь выбрал документ. Отвечай только по его фрагментам."
        messages = [{"role": "system", "content": system_prompt},
                    *history[-self.settings.history_messages :]]
        question = effective_question(history)
        if history and question != history[-1]["content"]:
            messages[-1] = {**messages[-1], "content": question}
        scope = document_scope(history)
        executor = self._executor_for(question, scope, document)
        documents_answer = document is not None or (not no_borders and not _SMALLTALK.match(question))
        answer = ""
        answer_sources = []
        try:
            # В офлайн-установках модуль агента может быть новее модуля настроек.
            if (documents_answer and getattr(self.settings, "agent_direct_search", False) and question.strip()
                    and not (_FOLLOWUP.search(question) or _CATALOG_REQUEST.search(question) or parse_object(question))):
                args = {"query": question}
                yield {"type": "tool", "name": "search_documents", "args": args}
                found = await asyncio.to_thread(executor.run, "search_documents", args)
                if executor.evidence:
                    request = (f"{prompts.FORCED_SEARCH_NOTE}\n\n{found}\n\n{prompt.FINAL_ANSWER_NOTE} "
                               f"Ответь кратко, сохранив существенные условия. Вопрос: {question}")
                    direct_messages = [*messages, {"role": "user", "content": request}]
                    result = _StepResult()
                    async for _ in self._step(direct_messages, result, model, tools=False, hold=True,
                                              max_completion_tokens=getattr(self.settings, "agent_direct_max_completion_tokens", 384)):
                        pass
                    sources = executor.cited(result.content)
                    if (sources and not result.truncated and not result.tool_calls
                            and await self._is_grounded(question, history, result.content, executor, model) is True):
                        yield {"type": "token", "text": result.content}
                        yield {"type": "sources", "items": sources}
                        yield {"type": "done"}
                        return
                # Полный агентный поиск ведёт собственную нумерацию показанных фрагментов.
                executor = self._executor_for(question, scope, document)
            final_asked = False
            catalog_answer = ""
            forced_search_done = False
            for step in range(self.settings.agent_max_steps + 1):
                last = step == self.settings.agent_max_steps
                if last:
                    messages.append({"role": "user", "content": prompt.FINAL_ANSWER_NOTE})
                    final_asked = True
                # В расширенном режиме ждём решения модели о вызове инструмента,
                # чтобы текст, подготовленный до поиска, не обошёл проверку источников.
                hold = documents_answer or no_borders
                result = _StepResult()
                async for event in self._step(messages, result, model, tools=not last, hold=hold):
                    yield event
                if no_borders and result.tool_calls:
                    documents_answer = True
                if last and result.tool_calls:
                    # Инструментов на последнем шаге нет, но gpt-oss и др. всё равно зовут поиск:
                    # такой вызов не выполняем — иначе цикл кончится без ответа
                    result.tool_calls = []
                    if not hold and (leftover := result.content[result.shown:]):
                        yield {"type": "token", "text": leftover}

                if not result.tool_calls:
                    if documents_answer and not executor.sources:
                        if catalog_answer or forced_search_done:
                            answer = catalog_answer or prompts.NOT_FOUND_ANSWER
                            break
                        yield {"type": "tool", "name": "search_documents", "args": {"query": question}}
                        found = await asyncio.to_thread(executor.run, "search_documents", {"query": question})
                        forced_search_done = True
                        if not executor.sources:
                            answer = prompts.NOT_FOUND_ANSWER
                            break
                        messages.append({"role": "user", "content":
                                         f"{prompts.FORCED_SEARCH_NOTE}\n\n{found}\n\nОтветь на вопрос: {question}"})
                        if last:
                            result = _StepResult()
                            async for event in self._step(messages, result, model, tools=False, hold=True):
                                yield event
                            answer = "" if result.tool_calls else result.content
                            break
                        continue
                    answer = result.content
                    break

                messages.append({
                    "role": "assistant",
                    "content": result.content or None,
                    "tool_calls": [{"id": c.id, "type": "function",
                                    "function": {"name": c.name, "arguments": c.arguments or "{}"}}
                                   for c in result.tool_calls],
                })
                for call in result.tool_calls:
                    yield {"type": "tool", "name": call.name, "args": _safe_json(call.arguments)}
                    output = await asyncio.to_thread(executor.run, call.name, call.arguments)
                    if call.name == "list_documents" and _CATALOG_REQUEST.search(question):
                        # Фактический список из каталога можно показать без выдуманного
                        # пересказа модели и без запуска поиска по содержимому документов.
                        catalog_answer = output
                    messages.append({"role": "tool", "tool_call_id": call.id, "content": output})
            if (not answer.strip() and not final_asked
                    and (executor.sources or (no_borders and not documents_answer))):
                # Пустой ответ (всё ушло в размышления) — ещё один шаг без инструментов
                messages.append({"role": "user", "content": prompt.FINAL_ANSWER_NOTE})
                result = _StepResult()
                async for event in self._step(messages, result, model, tools=False, hold=documents_answer or no_borders):
                    yield event
                answer = "" if result.tool_calls else result.content
            if not answer.strip():
                answer = prompt.NOT_FOUND_ANSWER
                if not documents_answer and not no_borders:
                    yield {"type": "token", "text": answer}
            if documents_answer:
                supported = await self._is_grounded(question, history, answer, executor, model) if executor.cited(answer) else False
                # Сохраняем найденные факты при неудачном черновике: один повторный ответ по тем же
                # источникам, затем та же проверка. Ни один непроверенный текст не стримится.
                refs = ref_numbers(answer)
                repairable = executor.evidence and all(resolve_ref(n, executor.evidence) is not None for n in refs)
                if supported is False and repairable and not catalog_answer:
                    repaired = await self._repair_answer(question, history, answer, executor, model)
                    if repaired and executor.cited(repaired) and await self._is_grounded(question, history, repaired, executor, model) is True:
                        answer, supported = repaired, True
                if supported is True:
                    answer_sources = executor.cited(answer)
                elif catalog_answer:
                    answer = catalog_answer
                elif no_borders:
                    answer = await self._general_explanation(history, question, model)
                else:
                    answer = prompts.NOT_FOUND_ANSWER
                yield {"type": "token", "text": answer}
            elif no_borders:
                yield {"type": "token", "text": answer}
        except Exception as exc:
            log.exception("agent failed")
            yield {"type": "error", "message": f"{type(exc).__name__}: {exc}"}
        yield {"type": "sources", "items": answer_sources}
        yield {"type": "done"}

    async def _is_grounded(self, question: str, history: list[dict], answer: str,
                           executor: ToolExecutor, model: str) -> bool | None:
        """True/False — результат проверки; None — проверка недоступна или не дала валидного решения."""
        # Передаём только то, что действительно было показано модели, с теми же номерами.
        # Регистрация/ссылка на фрагмент за пределами бюджета не является подтверждением.
        cited = {s["n"] for s in executor.cited(answer)}
        evidence = {n: text for n, text in executor.evidence.items() if n in cited}
        if (not evidence or cited - evidence.keys()
                or any(resolve_ref(n, evidence) is None for n in ref_numbers(answer))):
            return False
        messages = [
            {"role": "system", "content": prompts.GROUNDING_PROMPT},
            {"role": "user", "content": json.dumps({
                "question": question, "conversation": history[-self.settings.history_messages:],
                "answer": answer, "sources": evidence,
            }, ensure_ascii=False)},
        ]
        result = _StepResult()
        try:
            client = self.client
            if base_url := getattr(self.settings, "llm_grounding_base_url", None):
                client = client.with_options(base_url=base_url)
            async for _ in self._step(messages, result, getattr(self.settings, "llm_grounding_model", None) or model,
                                      tools=False, hold=True, client=client):
                pass
            raw = result.content.strip()
            if fenced := re.fullmatch(r"```(?:json)?\s*([\s\S]*?)\s*```", raw, re.IGNORECASE):
                raw = fenced.group(1)
            verdict = _safe_json(raw).get("supported")
            return verdict if not result.tool_calls and not result.truncated and type(verdict) is bool else None
        except Exception:
            log.warning("grounding check failed", exc_info=True)
            return None

    async def _repair_answer(self, question: str, history: list[dict], draft: str,
                             executor: ToolExecutor, model: str) -> str:
        messages = [
            {"role": "system", "content": prompts.REPAIR_PROMPT},
            {"role": "user", "content": json.dumps({
                "question": question, "conversation": history[-self.settings.history_messages:],
                "draft": draft, "sources": executor.evidence,
            }, ensure_ascii=False)},
        ]
        result = _StepResult()
        try:
            async for _ in self._step(messages, result, model, tools=False, hold=True):
                pass
        except Exception:
            log.warning("document answer repair failed", exc_info=True)
            return ""
        return result.content if not result.tool_calls else ""

    async def _general_explanation(self, history: list[dict], question: str, model: str) -> str:
        messages = [{"role": "system", "content": prompt_no_borders.GENERAL_EXPLANATION_PROMPT},
                    *history[-self.settings.history_messages:]]
        if history:
            messages[-1] = {**messages[-1], "content": question}
        result = _StepResult()
        try:
            async for _ in self._step(messages, result, model, tools=False, hold=True):
                pass
        except Exception:
            log.warning("general explanation failed", exc_info=True)
            return prompt_no_borders.GENERAL_EXPLANATION_OFFER
        # Общим знаниям нельзя приписывать ссылки на найденные внутренние документы.
        explanation = re.sub(r"(```[\s\S]*?(?:```|$)|`[^`\n]*`)|\[[\d,\s]+\]", r"\1", result.content).strip()
        if result.tool_calls or not explanation:
            return prompt_no_borders.GENERAL_EXPLANATION_OFFER
        return prompt_no_borders.GENERAL_EXPLANATION_PREFIX + explanation

    async def _step(self, messages: list[dict], result: _StepResult, model: str, tools: bool,
                    hold: bool, *, max_completion_tokens: int | None = None,
                    client: AsyncOpenAI | None = None) -> AsyncIterator[dict]:
        kwargs = {"tools": TOOLS} if tools else {}
        if max_completion_tokens is not None:
            kwargs["max_completion_tokens"] = max_completion_tokens
        stream = await (client or self.client).chat.completions.create(
            model=model, messages=messages, temperature=0.1, stream=True,
            extra_body=self.settings.llm_extra_body, **kwargs,
        )
        calls: dict[int, _ToolCall] = {}
        flushed = 0
        raw = ""
        async for chunk in stream:
            if not chunk.choices:
                continue
            choice = chunk.choices[0]
            if getattr(choice, "finish_reason", None) == "length":
                result.truncated = True
            delta = choice.delta
            for tc in delta.tool_calls or []:
                call = calls.setdefault(tc.index, _ToolCall(tc.id or f"call_{uuid.uuid4().hex[:8]}"))
                if tc.function and tc.function.name:
                    call.name += tc.function.name
                if tc.function and tc.function.arguments:
                    call.arguments += tc.function.arguments
            if delta.content:
                raw += delta.content
                result.content = _fw_refs(raw)
                # Не стримим, пока текст может оказаться текстовым вызовом инструмента
                head = result.content.lstrip()
                if hold or calls or _TOOL_TAG.startswith(head[: len(_TOOL_TAG)]):
                    continue
                end = _stable_len(result.content)
                if end > flushed:
                    yield {"type": "token", "text": result.content[flushed:end]}
                    flushed = result.shown = end

        result.tool_calls = list(calls.values())
        if not result.tool_calls and (m := _TEXT_TOOL_CALL.findall(result.content)):
            for raw in m:
                data = _safe_json(raw)
                result.tool_calls.append(_ToolCall(f"call_{uuid.uuid4().hex[:8]}", data.get("name", ""),
                                                   json.dumps(data.get("arguments", {}), ensure_ascii=False)))
            result.content = _TEXT_TOOL_CALL.sub("", result.content).strip()
        elif not result.tool_calls and not hold and flushed < len(result.content):
            yield {"type": "token", "text": result.content[flushed:]}


def _safe_json(raw: str) -> dict:
    try:
        value = json.loads(raw or "{}")
        return value if isinstance(value, dict) else {}
    except json.JSONDecodeError:
        return {}
