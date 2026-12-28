"""Блок 4: regex → добор LLM → нормализация → doc_id → storage/meta/<doc_id>/v1.json."""

import json
import re
from collections import Counter
from pathlib import Path

from app.b1_core.identifiers import make_doc_id
from app.b1_core.models import DocMeta, InputDocument, InputPage
from app.b1_core.normalizer import (
    normalize_department,
    normalize_doc_number,
    normalize_text,
    normalize_title,
    unify_quotes,
)
from app.b4_extract import fallback, regex_rules
from app.b4_extract.date_policy import find_dates, parse_iso_partial
from app.config import Settings

HEADER_PAGES = 2


def _with_tables(page: InputPage) -> str:
    """Текст страницы с таблицами на своих местах, по ячейке на абзац. В документах Word гриф
    «УТВЕРЖДЕНО приказом от … № …» часто оформлен таблицей — без неё реквизитов в шапке нет."""
    text, parts, start = page.text, [], 0
    for table in sorted(page.tables, key=lambda t: len(text) if t.position is None else t.position):
        pos = len(text) if table.position is None else min(table.position, len(text))
        cells = "\n\n".join(c.strip() for row in table.rows for c in row if c and c.strip())
        parts += [text[start:pos], f"\n\n{cells}\n\n"]
        start = pos
    parts.append(text[start:])
    return "".join(parts)


# Служебные надписи титульного листа и рамки по ЕСКД (ГОСТ 2.104, 2.105): не заголовок и не
# реквизиты. «Код продукции при поставке на экспорт» над ОКПД LLM принимала за заголовок РЭ.
_ESKD_SERVICE = re.compile(
    r"^[ \t]*код\s+продукции\s+при\s+поставке\s+на\s+экспорт[ \t]*$"
    r"|^[ \t]*утвержд[её]н\w*[ \t]+[^\n]*-[ \t]*ЛУ\d*[ \t]*$"           # «Утвержден ПРМР.…РЭ1-ЛУ» — лист утверждения
    r"|(?:\bлитера[ \t]+\S{1,3}[ \t]+)?\bлистов[ \t]+\d+[ \t]+формат[ \t]+а\d\b"
    r"|\b(?:инв\.?[ \t]*№[ \t]*(?:подл|дубл)\b\.?|подп\.?[ \t]+и[ \t]+дата\b|взам\.?[ \t]+инв\.?[ \t]*№"
    r"|перв\.?[ \t]+примен\b\.?|справ\.?[ \t]*№)",
    re.IGNORECASE | re.MULTILINE)


def header_text(doc: InputDocument) -> str:
    pages = sorted(doc.pages, key=lambda p: p.page)[:HEADER_PAGES]
    # Колонтитул первой страницы (организация, шифр) — тоже шапка документа, один раз
    head = [pages[0].header] if pages and pages[0].header else []
    text = normalize_text("\n\n".join(head + [_with_tables(p) for p in pages]))
    return _ESKD_SERVICE.sub("", text)[: regex_rules.HEADER_CHARS]


def page_header(doc: InputDocument) -> str | None:
    """Колонтитул документа: самый частый page.header (на титульной странице его может не быть)."""
    found = Counter(normalize_text(p.header).strip() for p in doc.pages if p.header)
    found.pop("", None)
    return found.most_common(1)[0][0] if found else None


def _in_text(value: str, text: str) -> bool:
    squash = lambda s: "".join(s.lower().split())  # noqa: E731
    return squash(value) in squash(text)


def _mostly_in_text(value: str, text: str, share: float = 0.5) -> bool:
    """Не меньше половины слов значения есть в тексте, порядок не важен: в шапке в две колонки
    наименование разорвано («МБДОУ «Учебный пример» / … / г. Примерного»), а LLM раскрывает
    аббревиатуры («ФГБОУ ВО» → «федеральное государственное бюджетное…»)."""
    words = lambda s: set(re.findall(r"\w+(?:-\w+)*", s.lower().replace("ё", "е")))  # noqa: E731
    found = words(value) & words(text)
    return bool(found) and len(found) >= share * len(words(value))


SELF_REF_CHARS = 50_000  # где искать самоссылки «настоящего Положения» — начало документа


def _without_title_page(doc: InputDocument, header: str, rx: regex_rules.RegexResult,
                        fields: dict, by: dict) -> None:
    """Добор реквизитов, когда шапки нет (фрагмент от OCR): шифр и заголовок из колонтитула, вид по
    ссылке приложения или самоссылке (см. fallback.py). Найденное regex по шапке не заменяется,
    кроме номера стандарта: у СТО/ГОСТ номер — обозначение, а не номер приказа из грифа."""
    pages = sorted(doc.pages, key=lambda p: p.page)
    headers = [p.header for p in pages if p.header]
    if code := fallback.own_code(headers, [p.text for p in pages]):
        kind, designation = code
        if kind and (not fields["doc_type"] or fields["doc_type"] == "Стандарт"):
            fields["doc_type"], by["doc_type"] = kind, "regex"
        if not fields["doc_number"] or (rx.number_source != "own" and fields["doc_type"] in fallback.STANDARD_TYPES):
            fields["doc_number"], by["doc_number"] = designation, "regex"
    title, org = fallback.header_title_org(headers)
    if title and not fields["title"]:
        fields["title"], by["title"] = title, "regex"
    if org and not fields["organization"]:
        fields["organization"], by["organization"] = org, "regex"
    if not fields["doc_type"] and (parent := fallback.parent_document(header)):
        fields["doc_type"], by["doc_type"] = parent[0], "regex"
        if parent[1] and not fields["title"]:
            fields["title"], by["title"] = parent[1], "regex"
    if not fields["doc_type"]:
        text = "\n".join(p.text for p in pages)[:SELF_REF_CHARS]
        if kind := fallback.self_reference_type(text):
            fields["doc_type"], by["doc_type"] = kind, "regex"


def _name_titles(doc: InputDocument) -> list[tuple[str, str]]:
    """Запасные заголовки по исходнику: (заголовок, откуда) — заголовок от OCR, имя файла."""
    found = []
    for value, src in ((doc.source_title, "source"), (doc.source_file, "file")):
        if t := fallback.name_title(value):
            found.append((t, src))
    return found


def extract_meta(doc: InputDocument, settings: Settings, use_llm: bool | None = None) -> DocMeta:
    header = header_text(doc)
    rx = regex_rules.extract(header)
    fields = {
        "doc_type": rx.doc_type,
        "doc_number": rx.doc_number,
        "doc_date": rx.doc_date,
        "doc_date_precision": rx.doc_date_precision,
        "title": rx.title,
        "department": None,
        "organization": None,
    }
    by = {f: "regex" for f in rx.found}
    _without_title_page(doc, header, rx, fields, by)
    running = page_header(doc)
    if running and not _in_text(running, header):
        header = f"{running}\n\n{header}"  # колонтитул (организация, шифр) — и для LLM

    use_llm = settings.llm_use_for_meta if use_llm is None else use_llm
    # LLM добирает то, что regex не нашёл, и всегда — организацию (регулярками её не выделить)
    if use_llm:
        from app.b4_extract.llm_client import extract_meta_llm

        llm = extract_meta_llm(header, settings) or {}
        # Номер и дату regex находит надёжнее — LLM только дополняет пропуски.
        # Значения LLM, которых нет в тексте, отбрасываем (защита от галлюцинаций).
        if not fields["doc_number"] and llm.get("doc_number") and _in_text(llm["doc_number"], header):
            fields["doc_number"], by["doc_number"] = llm["doc_number"], "llm"
        if not fields["doc_date"] and llm.get("doc_date"):
            d, prec = parse_iso_partial(llm["doc_date"])
            if d and any(found == d for _, found, _ in find_dates(header)):
                fields["doc_date"], fields["doc_date_precision"], by["doc_date"] = d, prec, "llm"
        if not fields["doc_type"] and llm.get("doc_type"):
            fields["doc_type"], by["doc_type"] = llm["doc_type"].strip().capitalize(), "llm"
        # Заголовок LLM формулирует точнее эвристики, если он действительно взят из текста
        if llm.get("title") and _in_text(llm["title"][:40], header):
            fields["title"], by["title"] = llm["title"], "llm"
        if llm.get("department"):
            fields["department"], by["department"] = llm["department"], "llm"
        # Если организацию LLM не назвала — это издавший орган («администрация города …»)
        org = llm.get("organization") or llm.get("department")
        if org and _mostly_in_text(org, header):
            fields["organization"], by["organization"] = org, "llm"

    # Заголовка нет нигде (фрагмент): заголовок исходника или имя файла по-русски, затем тема от LLM,
    # затем имя файла латиницей («demo_polozhenie_oplata_truda_2020»)
    if not fields["title"]:
        names = _name_titles(doc)
        own = [(t, src) for t, src in names if src == "source" or fallback.is_cyrillic(t)]
        if own:
            fields["title"], by["title"] = own[0]
        elif use_llm:
            from app.b4_extract.llm_client import describe_topic_llm

            topic = describe_topic_llm(header, fields["doc_type"], settings)
            kind = fields["doc_type"]
            if topic and kind and topic.lower().startswith(kind.lower() + " "):
                topic = topic[len(kind):].strip()  # «Технические условия на соединители» → «На соединители»
            if topic and len(topic) >= 8:
                fields["title"], by["title"] = topic, "llm_topic"
        if not fields["title"] and names:
            fields["title"], by["title"] = names[0]

    if fields["doc_number"]:
        fields["doc_number"] = normalize_doc_number(fields["doc_number"])
    if fields["title"]:
        fields["title"] = normalize_title(fields["title"])
    if fields["department"]:
        fields["department"] = normalize_department(fields["department"])
    if fields["organization"]:
        fields["organization"] = normalize_department(unify_quotes(fields["organization"]))

    doc_id = make_doc_id(fields["doc_type"], fields["doc_number"], fields["doc_date"],
                         doc.source_sha256)
    return DocMeta(
        doc_id=doc_id,
        source_file=doc.source_file,
        source_sha256=doc.source_sha256,
        source_key=doc.source_key,
        pages=len(doc.pages),
        extracted_by=by,
        page_header=page_header(doc),
        **fields,
    )


def save_meta(meta: DocMeta, meta_dir: Path) -> Path:
    """Пишет новую версию карточки, только если она отличается от последней."""
    doc_dir = meta_dir / meta.doc_id
    doc_dir.mkdir(parents=True, exist_ok=True)
    versions = sorted(doc_dir.glob("v*.json"), key=lambda p: int(p.stem[1:]))
    if versions:
        last = DocMeta.model_validate_json(versions[-1].read_text("utf-8"))
        if last.model_dump(exclude={"version"}) == meta.model_dump(exclude={"version"}):
            return versions[-1]
        meta.version = last.version + 1
    path = doc_dir / f"v{meta.version}.json"
    path.write_text(json.dumps(meta.model_dump(mode="json"), ensure_ascii=False, indent=2), "utf-8")
    return path
