"""Слой 2: LLM-нормализатор реквизитов. temperature=0, ответ строго по JSON-схеме (guided decoding)."""

import json
import logging
import threading

import httpx
from openai import OpenAI

from app.config import Settings

log = logging.getLogger(__name__)

# Загрузка документов идёт в несколько потоков (RAG_INGEST_WORKERS), а Ollama отвечает только на
# OLLAMA_NUM_PARALLEL запросов сразу: лишние ждали в её очереди, ловили таймаут, и документ оставался
# без реквизитов. Поэтому запросов к LLM одновременно — не больше, чем она обрабатывает.
_slots: threading.BoundedSemaphore | None = None
_slots_lock = threading.Lock()


def _llm_slots(settings: Settings) -> threading.BoundedSemaphore:
    global _slots
    with _slots_lock:
        if _slots is None:
            _slots = threading.BoundedSemaphore(max(1, settings.llm_parallel))
        return _slots

META_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["doc_type", "doc_number", "doc_date", "title", "department", "organization"],
    "properties": {
        "doc_type": {"type": ["string", "null"]},
        "doc_number": {"type": ["string", "null"]},
        # без "pattern": Ollama (llama.cpp grammar) с ним генерирует сам шаблон вместо даты;
        # формат проверяет parse_iso_partial
        "doc_date": {"type": ["string", "null"]},
        "title": {"type": ["string", "null"]},
        "department": {"type": ["string", "null"]},
        "organization": {"type": ["string", "null"]},
    },
}

SYSTEM = """Ты извлекаешь реквизиты организационно-распорядительного документа из текста его первых страниц.
Верни JSON:
- doc_type: вид документа (Приказ, Распоряжение, Положение, Инструкция, Стандарт, Регламент и т.п.) или null;
- doc_number: регистрационный номер без знака «№», как в тексте, или null;
- doc_date: дата документа в формате YYYY-MM-DD; если указан только месяц и год — YYYY-MM; только год — YYYY; нет даты — null;
- title: заголовок к тексту (о чём документ), без вида документа, без точки в конце, или null;
- department: подразделение/орган, издавший документ, или null;
- organization: чей это документ — учреждение, вуз или орган власти, который его издал или утвердил (например, «администрация города N», «ФНС России», «МБОУ СОШ № 1 г. N»). Бери самый конкретный уровень: министерство, а не правительство региона; служба, а не министерство над ней. Слова — как в тексте, с городом, если он указан рядом; null, если не указано.
Номер и дату бери у самого документа или из грифа УТВЕРЖДЕН(О) (приказ/постановление об утверждении).
Не бери номер и дату протокола из грифа СОГЛАСОВАНО (педсовет, профком и т.п.) — это не реквизиты документа.
Ничего не придумывай: если реквизита нет в тексте — null."""


def extract_meta_llm(header: str, settings: Settings) -> dict | None:
    client = OpenAI(base_url=settings.llm_base_url, api_key=settings.llm_api_key,
                    timeout=settings.llm_timeout,
                    http_client=httpx.Client(trust_env=settings.llm_trust_env))
    try:
        with _llm_slots(settings):
            resp = client.chat.completions.create(
                model=settings.llm_extract_model or settings.llm_model,
                temperature=0,
                extra_body=settings.llm_extra_body,
                messages=[
                    {"role": "system", "content": SYSTEM},
                    {"role": "user", "content": header},
                ],
                response_format={
                    "type": "json_schema",
                    "json_schema": {"name": "doc_meta", "schema": META_SCHEMA, "strict": True},
                },
            )
        return json.loads(resp.choices[0].message.content or "null")
    except Exception as exc:  # LLM недоступна или вернула мусор — работаем на regex
        log.warning("LLM meta extraction failed: %s", exc)
        return None


TOPIC_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["topic"],
    "properties": {"topic": {"type": ["string", "null"]}},
}

TOPIC_SYSTEM = """Перед тобой страницы документа без титульного листа и заголовка (фрагмент из середины).
Назови кратко, о чём этот документ в целом: 3–10 слов, как заголовок (например, «Об оформлении пропусков на территорию предприятия»).
Если вид документа указан — не повторяй его. Без номеров пунктов, страниц и таблиц, без точки в конце.
Только то, что следует из текста; если понять нельзя — null.
Верни JSON {"topic": ...}."""


def describe_topic_llm(text: str, doc_type: str | None, settings: Settings) -> str | None:
    """Тема фрагмента без заголовка — запасной title (не дословно из текста, поэтому отдельно от реквизитов)."""
    client = OpenAI(base_url=settings.llm_base_url, api_key=settings.llm_api_key,
                    timeout=settings.llm_timeout,
                    http_client=httpx.Client(trust_env=settings.llm_trust_env))
    user = (f"Вид документа: {doc_type}\n\n" if doc_type else "") + text
    try:
        with _llm_slots(settings):
            resp = client.chat.completions.create(
                model=settings.llm_extract_model or settings.llm_model,
                temperature=0,
                extra_body=settings.llm_extra_body,
                messages=[{"role": "system", "content": TOPIC_SYSTEM}, {"role": "user", "content": user}],
                response_format={
                    "type": "json_schema",
                    "json_schema": {"name": "doc_topic", "schema": TOPIC_SCHEMA, "strict": True},
                },
            )
        topic = (json.loads(resp.choices[0].message.content or "null") or {}).get("topic")
    except Exception as exc:  # LLM недоступна — без запасного заголовка
        log.warning("LLM topic failed: %s", exc)
        return None
    if not isinstance(topic, str):
        return None
    topic = topic.strip().strip("«»\"'").rstrip(".").strip()
    return topic if 8 <= len(topic) <= 200 and len(topic.split()) >= 2 else None
