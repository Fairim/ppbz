"""Контракты данных: вход от OCR, карточка документа, чанк."""

import re
from datetime import date
from typing import Literal

from pydantic import BaseModel, Field

# ---------- Вход: постраничный JSON после OCR/верификации ----------


class InputTable(BaseModel):
    # Объединённые ячейки развёрнуты: текст повторён во всех занятых позициях
    rows: list[list[str]]
    caption: str | None = None
    # Смещение (в символах) в тексте страницы, где стоит таблица. None — в конце страницы.
    position: int | None = None
    # Сколько строк сверху — шапка. None — не известно: шапка определяется по таблице (обычно 1 строка)
    header_rows: int | None = None
    # Номера строк-групп во всю ширину («Профессиональная квалификационная группа …»).
    # None — не известно (таблица без сведений об объединениях): группы угадываются по повторам текста
    group_rows: list[int] | None = None
    # table_v1: id части таблицы и id части на прошлой странице, продолжением которой она является
    id: str | None = None
    continues: str | None = None
    # table_v1.1: первая строка части (после повтора шапки) — продолжение последней строки предыдущей
    # части (строка разрезана разрывом страницы); её ячейки дописываются к ячейкам той строки
    continues_row: bool = False


class InputFigure(BaseModel):
    """table_v1.2: рисунок страницы (форма, схема)."""
    id: str  # id от OCR, «p003_f01» — уникален в документе
    caption: str | None = None  # «Рисунок В.1 – Форма карты заказа»; None — без подписи
    # Смещение в тексте страницы (после вставки подписей), где стоит рисунок; подпись начинается здесь
    position: int | None = None
    # PNG вырезки (из image_path или data URI); в дампы модели не попадает
    image: bytes | None = Field(default=None, exclude=True, repr=False)


class InputPage(BaseModel):
    page: int
    text: str = ""
    # table_v1.1: колонтитул страницы (шапка документа на каждой странице), в text не входит
    header: str | None = None
    tables: list[InputTable] = Field(default_factory=list)
    figures: list[InputFigure] = Field(default_factory=list)


def source_key(source_file: str, source_sha256: str | None, sha_given: bool = True) -> str:
    """Ключ документа в индексе и реестре: sha256 исходника, если его дал источник (OCR: один скан —
    один документ, даже если у разных сканов одно имя файла). Иначе (Word, Markdown, JSON без sha256)
    sha256 считается по самому файлу и меняется при каждой правке — ключ тогда имя файла: новая
    версия файла заменяет старую."""
    return f"sha256:{source_sha256}" if sha_given and source_sha256 else f"file:{source_file}"


class InputDocument(BaseModel):
    source_file: str  # имя исходника — для показа и ссылок на источник
    source_sha256: str
    # Ключ документа (source_key()); None — как раньше, по имени файла
    source_key: str | None = None
    # Заголовок исходника от источника (OCR: Title из свойств PDF/DOCX), если есть — запасной title
    source_title: str | None = None
    pages: list[InputPage]


# ---------- Карточка документа (Блок 4) ----------

DatePrecision = Literal["full", "month", "year"]


class DocMeta(BaseModel):
    doc_id: str
    doc_type: str | None = None
    doc_number: str | None = None
    doc_date: date | None = None
    doc_date_precision: DatePrecision | None = None
    title: str | None = None
    department: str | None = None
    organization: str | None = None  # организация, к которой относится документ (как в шапке)
    # Колонтитул документа (самый частый page.header от OCR): шифр, организация. В чанки не копируется,
    # кроме первого — иначе он шумел бы в поиске в каждом фрагменте
    page_header: str | None = None
    status: Literal["draft", "active", "repealed", "superseded"] = "active"
    superseded_by: str | None = None
    source_file: str
    source_sha256: str
    source_key: str | None = None  # см. source_key(); у карточек, записанных раньше, — None
    pages: int
    # Откуда взято каждое поле: "regex" | "llm"; запасной заголовок — "source" (заголовок исходника),
    # "file" (имя файла), "llm_topic" (тема фрагмента от LLM)
    extracted_by: dict[str, str] = Field(default_factory=dict)
    version: int = 1


# ---------- Чанк (Блок 5) ----------

ChunkType = Literal["text", "table", "figure", "directory_entry"]


class DirectoryEntry(BaseModel):
    """Поля одной записи телефонного справочника; телефоны сохраняются как текст OCR."""
    full_name: str | None = None
    contact_name: str | None = None  # общий контакт: «При пожаре», «Охрана», «Диспетчерская»
    profession: str | None = None
    phone_number: str | None = None
    backup_phone_number: str | None = None
    IP_phone_number: str | None = None
    analog_phone_number: str | None = None
    city_phone_number: str | None = None
    department: str | None = None


class FigureRef(BaseModel):
    """Ссылка фрагмента на рисунок: картинка — storage/figures/<key>/<id>.png (app/figures.py)."""
    id: str
    page: int
    caption: str | None = None
    key: str  # папка картинок документа: figure_key(source_key)
    image: bool = False  # есть ли PNG (у OCR image_path может быть null)


class Chunk(BaseModel):
    chunk_id: str
    doc_id: str
    seq: int  # порядковый номер чанка в документе
    chunk_type: ChunkType
    point_ref: str
    section: str | None = None  # путь по иерархии: «1. ОБЩИЕ ПОЛОЖЕНИЯ › п. 1.2»
    text: str
    page: int
    page_end: int
    content_hash: str
    # Денормализованные реквизиты — для фильтров в RAG
    doc_type: str | None = None
    doc_number: str | None = None
    doc_date: date | None = None
    title: str | None = None
    organization: str | None = None
    status: str = "active"
    source_file: str
    source_key: str | None = None  # см. source_key(); у чанков, записанных раньше, — None
    # Рисунки фрагмента: у chunk_type="figure" — сам рисунок, у текста — рисунки, чья подпись в нём
    figures: list[FigureRef] = Field(default_factory=list)
    full_name: str | None = None
    contact_name: str | None = None
    profession: str | None = None
    phone_number: str | None = None
    backup_phone_number: str | None = None
    IP_phone_number: str | None = None
    analog_phone_number: str | None = None
    city_phone_number: str | None = None
    department: str | None = None

    def embed_text(self) -> str:
        """Текст для эмбеддинга: контекстный заголовок + содержимое (не влияет на content_hash)."""
        return f"{self.context_header()}\n\n{self.text}"

    def context_header(self) -> str:
        # Обозначение («СТО 4.2-07-2012») — без знака №
        number = self.doc_number and (self.doc_number if re.match(r"[А-ЯЁA-Z]{2,}\s", self.doc_number)
                                      else f"№ {self.doc_number}")
        parts = [p for p in (self.doc_type, number) if p]
        if self.doc_date:
            parts.append(f"от {self.doc_date.strftime('%d.%m.%Y')}")
        head = " ".join(parts)
        if self.title:
            head = f"{head} «{self.title}»" if head else f"«{self.title}»"
        if self.organization:
            # Без организации одинаковые по смыслу пункты разных учреждений неразличимы
            head = f"{head} — {self.organization}" if head else self.organization
        path = " › ".join(p for p in (self.section, self.point_ref) if p)
        return f"{head} › {path}" if head else path

