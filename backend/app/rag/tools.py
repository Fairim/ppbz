"""Инструменты агента: описания (JSON Schema для tool calling) и исполнение с реестром источников."""

import json
import re
from dataclasses import dataclass, field
from datetime import date

from app.b1_core.models import Chunk, DocMeta, FigureRef
from app.figures import figure_number
from app.office import SUFFIXES as OFFICE_SUFFIXES
from app.rag.catalog import stems, Catalog, DocMatch
from app.rag.index import ChunkIndex, SearchFilters
from app.rag.retriever import Retriever, fuse

_DATE = {"type": "string", "description": "Дата в формате YYYY-MM-DD"}
_DOCUMENT = {"type": "string", "description": "Документ, который назвал пользователь (и в уточняющих вопросах о нём): "
                                              "название, номер или шифр, имя файла — словами пользователя. Если "
                                              "пользователь документ не назвал — не заполняй. Поиск будет только в этом документе"}

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "search_documents",
            "description": "Поиск фрагментов (пунктов, таблиц) в базе нормативных документов. "
                           "Возвращает пронумерованные источники с текстом.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Поисковый запрос на русском: суть вопроса (что именно спрашивают) "
                                                                "и ключевые слова, самостоятельный, без местоимений. Заполняй всегда"},
                    "doc_type": {"type": "string", "description": "Вид искомого документа (Приказ, Положение, Постановление, Инструкция…) — "
                                                                  "только если пользователь его явно назвал"},
                    "doc_number": {"type": "string", "description": "Номер документа без знака №, как назвал пользователь; не назвал — не заполняй"},
                    "document": _DOCUMENT,
                    "date_from": _DATE,
                    "date_to": _DATE,
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_section",
            "description": "Прочитать пункт документа целиком (все части и таблицы пункта) или соседние фрагменты источника.",
            "parameters": {
                "type": "object",
                "properties": {
                    "source": {"type": "integer", "description": "Номер источника [N] из предыдущих результатов (или укажи document)"},
                    "point_ref": {"type": "string", "description": "Пункт того же документа, например «п. 3.2» или «таблица 2». Если не указан — соседние фрагменты источника"},
                    "document": _DOCUMENT,
                },
                # Модель часто зовёт get_section только с document и point_ref — без source это не ошибка
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_documents",
            "description": "Список документов в базе по реквизитам (вид, номер, период, слово в заголовке). "
                           "Не ищет по содержанию: для вопросов о том, что написано в документах, — search_documents.",
            "parameters": {
                "type": "object",
                "properties": {
                    "doc_type": {"type": "string"},
                    "doc_number": {"type": "string"},
                    "date_from": _DATE,
                    "date_to": _DATE,
                    "title_contains": {"type": "string", "description": "Слово или фраза из заголовка или названия организации"},
                },
            },
        },
    },
]


def _parse_date(value) -> date | None:
    try:
        return date.fromisoformat(str(value)[:10]) if value else None
    except ValueError:
        return None


def doc_label(c: Chunk | DocMeta) -> str:
    parts = [c.doc_type or "Документ"]
    if c.doc_number:
        parts.append(f"№ {c.doc_number}")
    if c.doc_date:
        parts.append(f"от {c.doc_date.strftime('%d.%m.%Y')}")
    label = " ".join(parts)
    label = f"{label} «{c.title}»" if c.title else label
    if not (c.doc_number or c.title):
        # реквизиты не извлечены (часто у сканов) — иначе все документы для модели просто «Документ»
        label = f"{label} (файл {c.source_file})"
    return f"{label} — {c.organization}" if c.organization else label


# ---------- объекты документа: «таблица 3», «рисунок Б.1», «приложение 2» ----------

_LAT2CYR = str.maketrans("ABCEHKMOPTXY", "АВСЕНКМОРТХУ")  # «B.1» латиницей = «В.1»
_NUM = r"(?:[А-ЯЁA-Z]\.\s?\d+(?:\.\d+)*|\d+(?:\.\d+)*)"
_ASK_TABLE = re.compile(r"(?<!\w)табл(?:иц[а-яё]*(?![а-яё])|\.|(?![а-яё]))\s*(?:№\s*)?(" + _NUM + r")(?![\w.]*\d)", re.IGNORECASE)
_ASK_FIGURE = re.compile(r"(?<!\w)рис(?:ун[а-яё]*(?![а-яё])|\.)\s*(?:№\s*)?([А-ЯЁA-Z]?\.?\s?\d+(?:[.\-]\d+)*)", re.IGNORECASE)
# Буква приложения строчная — не предлог: «приложение к приказу»
_ASK_APPENDIX = re.compile(r"(?<!\w)(?i:приложени[а-яё]*)(?![а-яё])\s*(?:№\s*)?(\d+|[А-ЯЁA-Z]|[а-яё](?<![квсоиуа]))(?![\w])")
_REF_TABLE = re.compile(r"таблица (" + _NUM + r")", re.IGNORECASE)
_REF_FIGURE = re.compile(r"рисунок (\S+)", re.IGNORECASE)


def _norm_num(value: str) -> str:
    return re.sub(r"\s+", "", value).upper().translate(_LAT2CYR).replace("-", ".").rstrip(".")


@dataclass(frozen=True)
class DocObject:
    kind: str  # "table" | "figure" | "appendix"
    number: str  # нормализованный номер (у приложения — его номер)
    appendix: str | None = None  # «таблица 1 приложения 2»

    @property
    def name(self) -> str:
        word = {"table": "таблица", "figure": "рисунок", "appendix": "приложение"}[self.kind]
        tail = f" приложения {self.appendix}" if self.appendix else ""
        return f"{word} {self.number}{tail}"

    @property
    def name_gen(self) -> str:  # «таблицы 5 нет»
        word = {"table": "таблицы", "figure": "рисунка", "appendix": "приложения"}[self.kind]
        tail = f" приложения {self.appendix}" if self.appendix else ""
        return f"{word} {self.number}{tail}"


def parse_object(text: str | None) -> DocObject | None:
    """Объект, который просят показать: «таблица 3», «табл. 3», «рисунок Б.1», «рис. 2», «приложение 2»."""
    text = text or ""
    appendix = m.group(1) if (m := _ASK_APPENDIX.search(text)) else None
    appendix = _norm_num(appendix) if appendix else None
    if m := _ASK_TABLE.search(text):
        return DocObject("table", _norm_num(m.group(1)), appendix)
    if m := _ASK_FIGURE.search(text):
        return DocObject("figure", _norm_num(m.group(1)))
    return DocObject("appendix", appendix) if appendix else None


def _ref_appendix(point_ref: str) -> str | None:
    first = _base_ref(point_ref).split(", ")[0]
    return _norm_num(first[len("приложение "):]) if first.startswith("приложение ") else None


def _ref_numbers(kind: str, point_ref: str) -> set[str]:
    rx = _REF_TABLE if kind == "table" else _REF_FIGURE
    return {_norm_num(m.group(1)) for m in rx.finditer(_base_ref(point_ref))}


def ref_is(obj: DocObject, point_ref: str, chunk_type: str) -> bool:
    """Фрагмент с таким point_ref — запрошенный объект (без текста: для поиска по всей базе)."""
    if obj.kind == "appendix":
        return _ref_appendix(point_ref) == obj.number
    if chunk_type != obj.kind or obj.number not in _ref_numbers(obj.kind, point_ref):
        return False
    return obj.appendix is None or _ref_appendix(point_ref) == obj.appendix


def chunk_is(obj: DocObject, c: Chunk) -> bool:
    if ref_is(obj, c.point_ref, c.chunk_type):
        return True
    if c.chunk_type != obj.kind or obj.appendix and _ref_appendix(c.point_ref) != obj.appendix:
        return False
    # номер в подписи, а point_ref — по порядку («Таблица Б.1», ссылка «таблица 1»)
    if obj.kind == "table":
        m = _ASK_TABLE.match(c.text.lstrip())
        return bool(m) and _norm_num(m.group(1)) == obj.number
    return any(_norm_num(n) == obj.number for f in c.figures if (n := figure_number(f.caption)))


def _object_list(obj: DocObject, chunks: list[Chunk]) -> str:
    """Что из объектов этого вида в документе есть: «таблица 1, таблица 2»."""
    if obj.kind == "appendix":
        apps = [_ref_appendix(c.point_ref) for c in chunks]
        names = [f"приложение {a}" for a in dict.fromkeys(a for a in apps if a)]
        empty = "Приложений в документе нет."
    else:
        names = list(dict.fromkeys(_base_ref(c.point_ref) for c in chunks if c.chunk_type == obj.kind))
        empty = f"{'Таблиц' if obj.kind == 'table' else 'Рисунков'} в документе нет."
    if not names:
        return empty
    more = f" и ещё {len(names) - 20}" if len(names) > 20 else ""
    return "Есть: " + ", ".join(names[:20]) + more + "."


def has_pages(c: Chunk) -> bool:
    """У документов Word страниц нет (вёрстка зависит от принтера): весь текст — «стр. 1»."""
    return not c.source_file.lower().endswith(OFFICE_SUFFIXES)


def pages_label(c: Chunk) -> str:
    if not has_pages(c):
        return ""
    return f"стр. {c.page}" if c.page == c.page_end else f"стр. {c.page}–{c.page_end}"


@dataclass
class Source:
    n: int
    chunk: Chunk

    def to_public(self) -> dict:
        c = self.chunk
        return {
            "n": self.n, "chunk_id": c.chunk_id, "doc_id": c.doc_id, "document": doc_label(c),
            "point_ref": c.point_ref, "section": c.section,
            "page": c.page if has_pages(c) else None, "page_end": c.page_end if has_pages(c) else None,
            "chunk_type": c.chunk_type, "text": c.text, "source_file": c.source_file,
            "figures": [figure_public(f) for f in c.figures],
        }


def figure_public(f: FigureRef) -> dict:
    """Рисунок для чата: url картинки (None — картинки нет), страница, подпись."""
    return {"id": f.id, "page": f.page, "caption": f.caption,
            "url": f"/api/v1/figures/{f.key}/{f.id}.png" if f.image else None}


def mentions_figure(text: str, f: FigureRef) -> bool:
    """Рисунок назван в вопросе или ответе: «рисунок В.1», «рис. 2»; без номера — «рисунок/схема
    на странице N»."""
    number = figure_number(f.caption)
    if number:
        return bool(re.search(r"рис(?:унк?\w*|\.)\s*" + re.escape(number) + r"(?![\w.]*\d)", text, re.IGNORECASE))
    return bool(re.search(r"(?:рисун|схем|изображ)\w*\D{0,40}?(?:стр\.|страниц\w*)\s*" + str(f.page) + r"(?!\d)",
                          text, re.IGNORECASE))


@dataclass
class ToolExecutor:
    retriever: Retriever
    index: ChunkIndex
    catalog: Catalog
    budget_chars: int
    sources: dict[str, Source] = field(default_factory=dict)  # chunk_id → Source
    used_chars: int = 0
    # Журнал вызовов для разбора ошибок (app.eval): аргументы, показанные модели источники, отрезанные лимитом
    trace: list[dict] = field(default_factory=list)
    question: str = ""  # вопрос пользователя: запрос по умолчанию, если модель передала только фильтры
    scope_question: str = ""  # только слова пользователя, включая контекст уточняющего вопроса
    selected_document: DocMeta | None = None
    # Документы, определённые по вопросу или параметру document, и объекты (таблица, рисунок),
    # выданные из них напрямую: только из этих документов cited() добавляет неупомянутое в источники
    target_docs: set[str] = field(default_factory=set)
    objects: set[str] = field(default_factory=set)  # chunk_id
    evidence: dict[int, str] = field(default_factory=dict)  # фактически показанный модели текст

    def _register(self, chunk: Chunk) -> Source:
        if chunk.chunk_id not in self.sources:
            self.sources[chunk.chunk_id] = Source(len(self.sources) + 1, chunk)
        return self.sources[chunk.chunk_id]

    def _by_number(self, n: int) -> Source | None:
        return next((s for s in self.sources.values() if s.n == n), None)

    def _model_text(self, c: Chunk, n: int) -> str:
        """Текст фрагмента для модели. Большая таблица, выданная как объект, и так видна пользователю
        под ответом целиком; модель же начинала переписывать её в ответ (Г.3 РЭ, 92 строки) и не
        успевала за таймаут — ей хватает подписи и начала таблицы."""
        if c.chunk_id not in self.objects or c.chunk_type != "table" or len(c.text) <= TABLE_PREVIEW_CHARS:
            return c.text
        lines, kept, size = c.text.splitlines(), [], 0
        for line in lines:
            if kept and size + len(line) > TABLE_PREVIEW_CHARS:
                break
            kept.append(line)
            size += len(line) + 1
        rest = sum(1 for line in lines[len(kept):] if line.startswith("|"))
        return ("\n".join(kept) + f"\n… (ещё {rest} строк. Таблица целиком показана пользователю под ответом: "
                f"не переписывай её, кратко скажи, что в ней, и поставь ссылку [{n}])")

    def _render(self, chunks: list[Chunk]) -> str:
        if self.selected_document is not None:
            chunks = [c for c in chunks if c.doc_id == self.selected_document.doc_id]
        blocks = []
        reused = []
        for position, c in enumerate(chunks):
            src = self._register(c)
            where = ", ".join(p for p in (c.point_ref, pages_label(c)) if p)
            block = f"[{src.n}] {doc_label(c)} — {where}\n{self._model_text(c, src.n)}"
            if any(f.image for f in c.figures):
                block += "\n(картинку рисунка пользователь видит под ответом)"
            if self.evidence.get(src.n) == block:
                reused.append(f"[{src.n}]")
                if self.trace:
                    self.trace[-1].setdefault("reused", []).append(src.n)
                continue
            if self.used_chars + len(block) > self.budget_chars:
                hidden = sum(1 for pending in chunks[position:] if pending.chunk_id not in self.sources
                             or self.sources[pending.chunk_id].n not in self.evidence)
                blocks.append(f"(ещё {hidden} фрагм. не показаны: исчерпан лимит контекста)")
                if self.trace:
                    self.trace[-1]["hidden"] = hidden
                break
            self.used_chars += len(block)
            self.evidence[src.n] = block
            blocks.append(block)
            if self.trace:
                self.trace[-1]["shown"].append(src.n)
        if reused:
            blocks.insert(0, "Источники " + ", ".join(reused) + " уже показаны выше; используй их текст из предыдущего результата.")
        return "\n\n".join(blocks) if blocks else "Ничего не найдено."

    def run(self, name: str, raw_args: str | dict) -> str:
        try:
            args = raw_args if isinstance(raw_args, dict) else json.loads(raw_args or "{}")
        except json.JSONDecodeError:
            return f"Ошибка: аргументы не являются JSON: {raw_args!r}"
        self.trace.append({"name": name, "args": args, "shown": [], "hidden": 0})
        try:
            if name == "search_documents":
                return self.search_documents(**args)
            if name == "get_section":
                return self.get_section(**args)
            if name == "list_documents":
                return self.list_documents(**args)
        except TypeError as exc:
            return f"Ошибка в аргументах {name}: {exc}"
        return f"Неизвестный инструмент: {name}"

    def search_documents(self, query: str = "", doc_type: str | None = None, doc_number: str | None = None,
                         date_from: str | None = None, date_to: str | None = None,
                         document: str | None = None, **_) -> str:
        scope = self.scope_question or self.question
        if doc_number and scope and not _names_doc_number(scope, doc_number):
            # Номер, придуманный моделью, не должен превращаться в жёсткий фильтр.
            if self.trace:
                self.trace[-1].setdefault("ignored_filters", []).append("doc_number")
            doc_number = None
        filters = SearchFilters(doc_type=doc_type, doc_number=doc_number,
                                date_from=_parse_date(date_from), date_to=_parse_date(date_to))
        if not (query or "").strip() and self.question:
            # Модель передала только реквизиты — ищем по вопросу пользователя внутри этих документов
            query = self.question
        target, note = self._target(document, query, doc_number)
        named = target if target and target.strong else None
        if not (query or "").strip():
            # Модель передала только реквизиты («о чём постановление № 726-ПП?») —
            # отдаём начало найденного документа: заголовок, преамбулу, первые пункты.
            docs = named.docs[:2] if named else self.catalog.find(
                doc_type, doc_number, filters.date_from, filters.date_to, limit=2)
            if docs:
                return note + self._render([c for m in docs for c in self.index.document_chunks(m.doc_id)[:3]])
            query = " ".join(v for v in (doc_type, doc_number) if v) or "документ"
        # объект из вопроса — пока его ещё не выдали (следующие поиски модели — о другом)
        obj = parse_object(query) or (None if self.objects else parse_object(self.question))
        if obj and (found := self._find_object(obj, target, query)) is not None:
            return note + found
        if named:
            # Документ определён — ищем только в нём; вид и дату модель часто угадывает неверно,
            # поэтому остальные фильтры не нужны. Слова заголовка в вопросе для этого слишком шатки
            # («условия труда» есть и в вопросе, и в заголовке чужого положения) — их не используем.
            ids = [m.doc_id for m in named.docs]
            keys = [m.source_key for m in named.docs if m.source_key]
            self.target_docs.update(ids)
            if self.trace:
                self.trace[-1]["docs"] = ids
            restriction = (SearchFilters(doc_id=self.selected_document.doc_id) if self.selected_document
                           else SearchFilters(doc_ids=ids, source_keys=keys if len(keys) == len(ids) else None))
            if restricted := self._search(query, restriction):
                return note + self._render(restricted)
            return note + "В выбранном документе ничего не найдено. Поиск по другим файлам не выполнялся."
        return note + self._render(self._search(query, filters))

    def _search(self, query: str, filters: SearchFilters) -> list[Chunk]:
        exact_search = getattr(self.index, "directory_search", None)
        if exact_search is not None:
            people = exact_search(f"{query}\n{self.question}", filters)
            if people:
                if self.trace:
                    self.trace[-1]["directory_exact"] = len(people)
                return people
        chunks = [h.chunk for h in self.retriever.search(query, filters)]
        if self.question and query.strip() != self.question.strip():
            # Запрос модели может потерять или исказить суть вопроса («склада» вместо «складом») —
            # ищем и по исходному вопросу, выдачи сливаем; при равенстве первым идёт запрос модели
            by_question = [h.chunk for h in self.retriever.search(self.question, filters)]
            chunks = fuse(chunks, by_question)[: max(len(chunks), len(by_question))]
        return chunks

    def _target(self, document: str | None, query: str = "",
                doc_number: str | None = None) -> tuple[DocMatch | None, str]:
        """Документ, названный пользователем, и пометка для модели. strong — параметр document,
        номер, имя файла: поиск ограничивается документом; по словам заголовка в вопросе — только
        объекты («таблица 2 положения о структурных подразделениях»)."""
        if self.selected_document is not None:
            return DocMatch([self.selected_document], True), ""
        match = getattr(self.catalog, "match", None)
        if match is None:
            return None, ""
        scope = self.scope_question or self.question
        asked = match(scope) if scope else None
        if asked and asked.strong:
            return asked, ""
        note = ""
        if document and document.strip():
            if scope and not _names_document(scope, document):
                if self.trace:
                    self.trace[-1].setdefault("ignored_filters", []).append("document")
                document = None
        if document and document.strip():
            if found := match(document, explicit=True):
                if not found.strong:
                    # Название модель часто сочиняет («Технический регламент … ТПУ 2.5.01-2006»): совпадение
                    # по его словам слабее номера или имени файла из самого вопроса
                    if asked and asked.strong:
                        return asked, ""
                return DocMatch(found.docs, True), ""
            note = (f"(Документ «{document}» в базе не найден ни по названию, ни по номеру, ни по имени файла. "
                    f"Не выдавай фрагменты других документов за него.)\n\n")
        if doc_number and (not scope or _names_doc_number(scope, doc_number)) and (docs := self.catalog.find(None, doc_number)):
            return DocMatch(docs, True), note
        # Сгенерированный query не является доказательством выбора файла пользователем.
        texts = (scope,) if scope else (query,)
        found = [m for text in texts if text and text.strip() and (m := match(text))]
        return next((m for m in found if m.strong), found[0] if found else None), note

    def _find_object(self, obj: DocObject, target: DocMatch | None, query: str) -> str | None:
        """Запрошен конкретный объект: из определённого документа — напрямую; документ не назван —
        из единственного документа, где он есть, или список документов для уточнения.
        None — искать обычным поиском."""
        if self.index is None:
            return None
        if target:
            ids = [m.doc_id for m in target.docs]
            if self.trace:
                self.trace[-1]["docs"] = ids
            hits = [c for m in target.docs for c in self._object_chunks(m.doc_id, obj, query)]
            if hits:
                self.target_docs.update(ids)
                self.objects.update(c.chunk_id for c in hits)
                return self._render(hits)
            missing = "\n".join(f"В документе {doc_label(m)} {obj.name_gen} нет. "
                                f"{_object_list(obj, self.index.document_chunks(m.doc_id))}" for m in target.docs)
            if obj.kind in ("table", "figure") and (unnamed := self._unnamed_like(obj, ids, query)):
                # OCR мог не распознать подпись: объект без номера, найденный по описанию из вопроса
                self.target_docs.update(ids)
                return (missing + f"\nНо есть {obj.name.split()[0]} без подписи или номера, подходящий по описанию"
                        " (подпись могла не распознаться): покажи его и скажи об этом пользователю.\n\n"
                        + self._render(unnamed))
            if not target.strong and (elsewhere := self._object_docs(obj)):
                # Документ угадан по словам вопроса и мог быть понят неверно — даём выбрать
                return missing + "\n" + self._list_docs(obj, elsewhere, query)
            self.target_docs.update(ids)
            return (missing + "\nСкажи пользователю, что такого объекта в этом документе нет. "
                    "Не показывай вместо него таблицу или рисунок из другого документа.")
        by_doc = self._object_docs(obj)
        if not by_doc:
            return None
        if len(by_doc) == 1:
            (doc_id,) = by_doc
            if hits := self._object_chunks(doc_id, obj, query):
                self.target_docs.add(doc_id)
                self.objects.update(c.chunk_id for c in hits)
                return self._render(hits)
            return None
        return self._list_docs(obj, by_doc, query)

    def _unnamed_like(self, obj: DocObject, doc_ids: list[str], query: str) -> list[Chunk]:
        """Объекты того же вида без номера в документе, найденные поиском по описанию (не по номеру)."""
        described = re.sub(r"\s+", " ", (_ASK_TABLE if obj.kind == "table" else _ASK_FIGURE).sub(" ", query or ""))
        if len(stems(described)) < 2:  # описания нет — только «покажи рисунок В.1»
            return []
        return [c for c in self._search(described, SearchFilters(doc_ids=doc_ids))
                if c.chunk_type == obj.kind and "без " in c.point_ref][:2]

    def _object_docs(self, obj: DocObject) -> dict[str, str]:
        """В каких документах базы есть объект: doc_id → chunk_id его первого фрагмента."""
        refs = getattr(self.index, "refs_of_type", None)
        if obj.kind == "appendix" or refs is None:
            return {}  # приложения есть почти везде — по всей базе их не перебираем
        by_doc: dict[str, str] = {}
        for chunk_id, doc_id, ref in refs(obj.kind):
            if ref_is(obj, ref, obj.kind):
                by_doc.setdefault(doc_id, chunk_id)
        return by_doc

    def _list_docs(self, obj: DocObject, by_doc: dict[str, str], query: str) -> str:
        """Объект есть в нескольких документах, а какой нужен — не ясно: не выбираем молча."""
        ranked = dict.fromkeys(h.chunk.doc_id for h in self.retriever.search(self.question or query, SearchFilters()))
        order = [d for d in ranked if d in by_doc] + [d for d in by_doc if d not in ranked]
        firsts = {c.doc_id: c for c in self.index.get([by_doc[d] for d in order[:10]])}
        lines = []
        for doc_id in order[:10]:
            if c := firsts.get(doc_id):
                src = self._register(c)
                if self.trace:
                    self.trace[-1]["shown"].append(src.n)
                where = ", ".join(p for p in (_base_ref(c.point_ref), pages_label(c)) if p)
                line = f"- [{src.n}] {doc_label(c)} — {where}"
                self.evidence[src.n] = line
                lines.append(line)
        more = f"\n(и ещё в {len(order) - 10} док.)" if len(order) > 10 else ""
        return (f"«{obj.name}» есть в документах ({len(order)}):\n" + "\n".join(lines) + more +
                "\nКакой документ нужен, не ясно — не выбирай сам и не показывай содержимое: перечисли "
                "пользователю эти документы и спроси, из какого показать. Когда он уточнит — вызови "
                "search_documents с параметром document.")


    def _object_chunks(self, doc_id: str, obj: DocObject, query: str = "") -> list[Chunk]:
        """Фрагменты объекта в документе по порядку. Большая таблица или приложение (больше 12
        фрагментов) — начало и части, найденные поиском по вопросу внутри документа."""
        chunks = [c for c in self.index.document_chunks(doc_id) if chunk_is(obj, c)]
        if len(chunks) <= 12:
            return chunks
        ids = {c.chunk_id for c in chunks}
        found = [h.chunk.chunk_id for h in self.retriever.search(self.question or query or obj.name,
                                                                  SearchFilters(doc_ids=[doc_id]))]
        keep = {chunks[0].chunk_id, *(cid for cid in found if cid in ids)}
        picked = [c for c in chunks if c.chunk_id in keep]
        return picked if len(picked) > 1 else chunks[:12]

    def get_section(self, source: int | None = None, point_ref: str | None = None, document: str | None = None,
                    **_) -> str:
        try:
            src = self._by_number(int(source)) if source is not None else None
        except (TypeError, ValueError):
            src = None
        point_ref = with_object_kind(point_ref, self.question)
        if point_ref and (src is None or document):
            # Источника нет (модель сразу просит «таблицу 3» у [1]) или документ назван явно —
            # пункт берём из документа, названного в вопросе или в параметре document
            target, note = self._target(document)
            obj = parse_object(point_ref)
            if target:
                wanted = [c for m in target.docs for c in self._point_chunks(m.doc_id, point_ref)]
                if wanted:
                    self.target_docs.update(m.doc_id for m in target.docs)
                    if obj:  # таблица или рисунок по номеру — под ответом, даже если модель не поставила [N]
                        self.objects.update(c.chunk_id for c in wanted[:12])
                    return note + self._render(wanted[:12])
                if obj:
                    return note + self._find_object(obj, target, point_ref)
                if target.strong:
                    return note + f"Пункт «{point_ref}» в документе {doc_label(target.docs[0])} не найден."
            elif src is None and obj and (found := self._find_object(obj, None, point_ref)) is not None:
                return note + found
        if src is None and not point_ref and document:
            # Только документ («покажи рисунок на стр. 4 файла …»): ищем по вопросу внутри него
            return self.search_documents(self.question or document, document=document)
        if src is None:
            if point_ref:
                # Документ не назван: пункт из первого документа поиска по вопросу, где он есть
                hits = self.retriever.search(self.question or point_ref, SearchFilters())
                for doc_id in dict.fromkeys(h.chunk.doc_id for h in hits):
                    if wanted := self._point_chunks(doc_id, point_ref):
                        return self._render(wanted[:12])
            if source is None:
                return "Укажи source [N] или document (название документа), либо сначала найди документ через search_documents."
            return f"Источник [{source}] не найден. Сначала найди документ через search_documents."
        if point_ref:
            wanted = self._point_chunks(src.chunk.doc_id, point_ref)
            if not wanted:
                return f"Пункт «{point_ref}» в документе не найден."
        else:
            seq = src.chunk.seq
            wanted = [c for c in self.index.document_chunks(src.chunk.doc_id) if seq - 1 <= c.seq <= seq + 1]
        return self._render(wanted[:12])

    def _point_chunks(self, doc_id: str, point_ref: str) -> list[Chunk]:
        # Сравниваем без префикса приложения: модель часто пишет просто «п. 3.2»
        base = _base_ref(point_ref).split(", ")[-1]
        # «п. 3.2» включает подпункты 3.2.1…, а «рисунок Б.1» не включает «рисунок Б.1.1»
        nested = not re.match(r"(?:таблица|рисунок) ", base)
        found = [c for c in self.index.document_chunks(doc_id)
                 if (ref := _base_ref(c.point_ref).split(", ")[-1]) == base or nested and ref.startswith(base + ".")]
        if not found and (obj := parse_object(point_ref)):
            found = self._object_chunks(doc_id, obj)  # «табл. 3», номер из подписи
        return found

    def list_documents(self, doc_type: str | None = None, doc_number: str | None = None,
                       date_from: str | None = None, date_to: str | None = None,
                       title_contains: str | None = None, **_) -> str:
        scope = {"doc_id": self.selected_document.doc_id} if self.selected_document else {}
        docs = self.catalog.find(doc_type, doc_number, _parse_date(date_from), _parse_date(date_to),
                                 title_contains, **scope)
        if not docs:
            return "Документы не найдены."
        lines = []
        for m in docs:
            when = m.doc_date.strftime("%d.%m.%Y") if m.doc_date else "без даты"
            org = f" — {m.organization}" if m.organization else ""
            lines.append(f"- {m.doc_type or 'Документ'} № {m.doc_number or 'б/н'} от {when} «{m.title or ''}»{org} "
                         f"(файл {m.source_file})")
        return f"Найдено документов: {len(docs)}\n" + "\n".join(lines)

    def cited(self, answer: str) -> list[dict]:
        nums = cited_numbers(answer, {s.n for s in self.sources.values()})
        # Рисунок, названный в вопросе или ответе, и объект, выданный напрямую (таблица по номеру),
        # показываются, даже если модель на них не сослалась, — но только из документов, на которые
        # ответ сослался или которые названы в вопросе: иначе под ответом окажется чужой рисунок
        said = f"{self.question}\n{answer}"
        extra = [s for s in self.sources.values() if s.n not in nums and (
            s.chunk.chunk_id in self.objects
            or s.chunk.chunk_type == "figure" and any(mentions_figure(said, f) for f in s.chunk.figures))]
        allowed = {s.chunk.doc_id for s in self.sources.values() if s.n in nums} | self.target_docs
        if allowed:
            extra = [s for s in extra if s.chunk.doc_id in allowed]
        elif len({s.chunk.doc_id for s in extra}) > 1:
            extra = []  # документ не определён, а рисунки из разных — не угадываем
        nums |= {s.n for s in extra}
        return [s.to_public() for s in sorted(self.sources.values(), key=lambda s: s.n) if s.n in nums]


_REF_GROUP = re.compile(r"\[([\d,\s]+)\]")  # [1], [1, 3], [11 ]

_DOC_KIND_WORD = r"(?:документ|файл|приказ|постановлени|положени|инструкци|регламент|стандарт|распоряжени)\w*"
_NAMED_DOCUMENT = re.compile(r"\b(?:в|из|по|согласно)\s+" + _DOC_KIND_WORD, re.IGNORECASE)


def _names_doc_number(question: str, number: str) -> bool:
    value = re.escape(str(number).strip().casefold()).replace(r"\-", r"[-–—]\s*")
    value = value.replace(r"\ ", r"\s*")
    if not str(number).strip().isdigit():
        return bool(re.search(r"(?<![\w./-])" + value + r"(?![\w/-]|[.,]\d)", question.casefold()))
    return bool(re.search(r"(?:№|номер\w*|" + _DOC_KIND_WORD + r")\s*(?:№\s*)?" + value + r"(?!\d)",
                          question, re.IGNORECASE))


def _names_document(question: str, document: str) -> bool:
    normalize = lambda value: " ".join(value.casefold().replace("ё", "е").split())
    value, asked = normalize(document).strip('«»"\' '), normalize(question)
    if not value:
        return False
    # Имя файла, цитированное название или явное указание «в положении …».
    if value in asked and (re.search(r"\.(?:pdf|docx?|rtf|odt|txt)\b", value)
                           or f"«{value}»" in asked or f'"{value}"' in asked):
        return True
    words = stems(value)
    return bool(_NAMED_DOCUMENT.search(question) and words and words <= stems(question))


def ref_numbers(text: str) -> list[int]:
    """Все номера из ссылок [N] / [N, M] в тексте, как написала модель."""
    return [int(n) for group in _REF_GROUP.findall(text) for n in re.findall(r"\d+", group)]


def resolve_ref(n: int, valid: set[int] | dict) -> int | None:
    """Номер ссылки → существующий источник или None. Модель изредка «заикается» на цифре
    и пишет [11] вместо [1] (токены «[», «1», «1», «]»), — такие номера сводим к одной цифре.
    То же правило — во frontend/src/markdown.js (resolveRef)."""
    if n in valid:
        return n
    digits = str(n)
    if len(digits) > 1 and len(set(digits)) == 1 and int(digits[0]) in valid:
        return int(digits[0])
    return None


def cited_numbers(text: str, valid: set[int] | dict) -> set[int]:
    return {r for n in ref_numbers(text) if (r := resolve_ref(n, valid)) is not None}


TABLE_PREVIEW_CHARS = 1500  # таблица-объект длиннее — модели только начало (см. _model_text)
_BARE_NUMBER = re.compile(r"[А-ЯЁA-Z]?\.?\d+(?:\.\d+)*\.?", re.IGNORECASE)


def with_object_kind(point_ref: str | None, question: str | None) -> str | None:
    """Модель передаёт «В.1» вместо «таблица В.1», хотя вопрос про таблицу, — и ищется пункт В.1.
    Голый номер, который в вопросе стоит после «таблица»/«рисунок», получает этот вид."""
    if not point_ref or not question or not _BARE_NUMBER.fullmatch(ref := point_ref.strip()):
        return point_ref
    num = re.escape(ref.rstrip("."))
    m = re.search(rf"\b(табл|рис)\w*\.?\s*(?:№\s*)?{num}(?![\w.]*\d)", question, re.IGNORECASE)
    if not m:
        return point_ref
    return ("таблица " if m.group(1).lower() == "табл" else "рисунок ") + ref.rstrip(".")


def _base_ref(ref: str) -> str:
    """«приложение 1, п. 3.2 (ч. 2)» → «приложение 1, п. 3.2»; «3.2» → «п. 3.2»."""
    ref = re.sub(r"\s*\((?:ч\.|строки)[^)]*\)$", "", ref.strip().lower())
    ref = re.sub(r"\s+", " ", ref)
    if re.fullmatch(r"\d+(\.\d+)*\.?", ref):
        ref = "п. " + ref.rstrip(".")
    return re.sub(r"п\.\s*", "п. ", ref)

