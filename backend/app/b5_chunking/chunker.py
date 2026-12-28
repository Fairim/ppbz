"""Структурный чанкинг документа (Ф6): единицы → чанки с page/page_end, content_hash, chunk_id."""

from bisect import bisect_right
from collections import Counter
from dataclasses import dataclass, field
import logging

from app.b1_core.identifiers import content_hash, make_chunk_id
from app.b1_core.models import Chunk, ChunkType, DirectoryEntry, DocMeta, FigureRef, InputDocument
from app.b5_chunking.directory_parser import directory_rows, entry_text
from app.figures import figure_key, figure_number
from app.b5_chunking.linearizer import linearize
from app.b5_chunking.point_parser import TableUnit, TextUnit, Unit, parse_units
from app.b5_chunking.splitter import split_spans
from app.b5_chunking.table_parser import Table, normalize_table, split_table, to_markdown
from app.b5_chunking.title_handler import truncate_title


MIN_CHUNK_CHARS = 60
FIGURE_CONTEXT_CHARS = 300  # текста страницы до и после рисунка во фрагменте рисунка
log = logging.getLogger(__name__)


@dataclass
class _Draft:
    chunk_type: ChunkType
    point_ref: str
    section: str | None
    text: str
    page: int
    page_end: int
    figures: list[FigureRef] = field(default_factory=list)
    id_key: str | None = None  # ключ chunk_id вместо point_ref (рисунок — по своему id)
    directory: DirectoryEntry | None = None


def _fold_headings(units: list[Unit]) -> list[Unit]:
    """Убирает единицы, состоящие только из строки-заголовка, если за ними идут вложенные пункты:
    их заголовок и так попадает в section потомков («3.2. Требования:» → 3.2.1, 3.2.2…)."""
    result: list[Unit] = []
    for i, unit in enumerate(units):
        nxt = next((u for u in units[i + 1 :] if isinstance(u, TextUnit)), None)
        if (
            isinstance(unit, TextUnit)
            and unit.heading is not None
            and len(unit.body_lines) == max(unit.heading_lines, 1)
            and nxt is not None
            and len(nxt.path) > len(unit.path)
        ):
            continue
        result.append(unit)
    return result


def _text_with_pages(unit: TextUnit) -> tuple[str, list[int], list[int]]:
    """Склеивает строки единицы; возвращает текст и карту «смещение начала строки → страница»."""
    parts: list[str] = []
    offsets: list[int] = []
    pages: list[int] = []
    pos = 0
    pending_break = False
    for line in unit.lines:
        if not line.text:
            pending_break = bool(parts)
            continue
        sep = ("\n\n" if pending_break else "\n") if parts else ""
        pos += len(sep)
        offsets.append(pos)
        pages.append(line.page)
        parts.append(sep + line.text)
        pos += len(line.text)
        pending_break = False
    return "".join(parts), offsets, pages


def _page_at(offsets: list[int], pages: list[int], pos: int) -> int:
    return pages[max(bisect_right(offsets, pos) - 1, 0)]


def _text_drafts(unit: TextUnit, target: int) -> list[_Draft]:
    text, offsets, pages = _text_with_pages(unit)
    section = " › ".join(unit.path) or None
    spans = split_spans(text, target)
    drafts = []
    for n, (start, end) in enumerate(spans, start=1):
        # Сдвигаем границы на непробельные символы, чтобы страницы считались по реальному тексту
        while start < end and text[start].isspace():
            start += 1
        while end > start and text[end - 1].isspace():
            end -= 1
        if start == end:
            continue
        ref = unit.point_ref if len(spans) == 1 else f"{unit.point_ref} (ч. {n})"
        drafts.append(
            _Draft(
                "text",
                ref,
                section,
                text[start:end],
                _page_at(offsets, pages, start),
                _page_at(offsets, pages, end - 1),
            )
        )
    return drafts


def _table_drafts(unit: TableUnit, hard_limit: int) -> list[_Draft]:
    caption = unit.caption or (f"Таблица {unit.number}" if unit.number else "Таблица")
    prefix = caption + "\n\n"
    section = " › ".join(unit.path) or None
    ref = unit.ref or f"таблица {unit.number}"
    table = unit.table or normalize_table(unit.rows)
    full = prefix + to_markdown(table)
    if len(full) <= hard_limit:
        return [_Draft("table", ref, section, full, unit.page, unit.page_end)]
    drafts = []
    for part in split_table(table, hard_limit, prefix):
        # Страницы части — по строкам, которые в неё попали (у склеенной многостраничной таблицы)
        pages = [p for p in table.row_pages[part.first_row - 1 : part.last_row] if p]
        drafts.append(_Draft(
            "table",
            f"{ref} (строки {part.first_row}–{part.last_row})",
            section,
            prefix + part.markdown,
            min(pages, default=unit.page),
            max(pages, default=unit.page_end),
        ))
    return drafts


def _is_bare_heading(text: str) -> bool:
    letters = [c for c in text if c.isalpha()]
    upper = bool(letters) and sum(map(str.isupper, letters)) > 0.8 * len(letters)
    return upper or not text.rstrip().endswith((".", ";", "!", "?"))


def _same_part(prev_ref: str, ref: str) -> bool:
    """Оба чанка в основном тексте или в одном и том же приложении (и это не его заголовок)."""
    def appendix(r: str) -> str:
        return r.split(",")[0] if r.startswith("приложение") else ""
    return appendix(prev_ref) == appendix(ref) and ref != appendix(ref)


def _merge_tiny(drafts: list[_Draft], target: int) -> list[_Draft]:
    """Голые заголовки без текста («4. ФУНКЦИИ») бесполезны для поиска отдельно —
    приклеиваем их к предыдущему текстовому чанку того же раздела."""
    result: list[_Draft] = []
    for d in drafts:
        prev = result[-1] if result else None
        if (
            d.chunk_type == "text"
            and len(d.text) < MIN_CHUNK_CHARS
            and _is_bare_heading(d.text)
            and prev is not None
            and prev.chunk_type == "text"
            and _same_part(prev.point_ref, d.point_ref)
            and len(prev.text) + len(d.text) + 2 <= target
        ):
            prev.text = f"{prev.text}\n\n{d.text}"
            prev.page_end = max(prev.page_end, d.page_end)
            continue
        result.append(d)
    return result


def _flat(s: str) -> str:
    return " ".join(s.split())


def _around(text: str, pos: int, caption: str | None) -> tuple[str, str]:
    """Текст страницы до рисунка и после него (без подписи) — по FIGURE_CONTEXT_CHARS, по словам."""
    after = text[pos:].lstrip()
    if caption and after.startswith(caption):
        after = after[len(caption):]
    before, after = _flat(text[:pos]), _flat(after)
    if len(before) > FIGURE_CONTEXT_CHARS:
        before = before[-FIGURE_CONTEXT_CHARS:].split(" ", 1)[-1]
    if len(after) > FIGURE_CONTEXT_CHARS:
        after = after[:FIGURE_CONTEXT_CHARS].rsplit(" ", 1)[0]
    return before, after


def _host(drafts: list[_Draft], page: int, caption: str | None, before: str) -> int | None:
    """Фрагмент, в котором стоит рисунок: с его подписью; иначе — с последней строкой текста перед
    ним на той же странице; иначе — первый (рисунок в начале страницы) или последний на странице."""
    covering = [i for i, d in enumerate(drafts) if d.page <= page <= d.page_end and d.chunk_type == "text"]
    if caption:
        flat = _flat(caption)
        for i in covering + list(range(len(drafts))):
            if flat in _flat(drafts[i].text):
                return i
    anchor = before[-40:]
    if len(anchor) >= 10:
        for i in covering:
            if anchor in _flat(drafts[i].text):
                return i
    if covering:
        return covering[-1] if before else covering[0]
    earlier = [i for i, d in enumerate(drafts) if d.page <= page]
    return earlier[-1] if earlier else None


def _add_figures(drafts: list[_Draft], doc: InputDocument) -> list[_Draft]:
    """table_v1.2: каждый рисунок — свой фрагмент сразу после фрагмента, где он стоит (подпись или
    «Рисунок на странице N» + текст рядом, раздел — как у соседнего фрагмента); у фрагмента с подписью
    рисунка — ссылка на картинку в figures."""
    key = figure_key(doc.source_key)
    after: dict[int | None, list[_Draft]] = {}
    for page in doc.pages:
        for f in page.figures:
            ref = FigureRef(id=f.id, page=page.page, caption=f.caption, key=key, image=f.image is not None)
            pos = len(page.text) if f.position is None else f.position
            before, behind = _around(page.text, pos, f.caption)
            host = _host(drafts, page.page, f.caption, before)
            if host is not None and f.caption and _flat(f.caption) in _flat(drafts[host].text):
                drafts[host].figures.append(ref)
            lines = [f.caption, f"Рисунок на странице {page.page}."] if f.caption \
                else [f"Рисунок на странице {page.page} (без подписи)."]
            if before:
                lines.append(f"Текст перед рисунком: …{before}")
            if behind:
                lines.append(f"Текст после рисунка: {behind}…")
            number = figure_number(f.caption)
            after.setdefault(host, []).append(_Draft(
                "figure", f"рисунок {number}" if number else "рисунок" if f.caption else "рисунок без подписи",
                drafts[host].section if host is not None else None, "\n".join(lines), page.page, page.page,
                [ref], f"figure:{f.id}"))
    if not after:
        return drafts
    result = after.get(None, [])
    for i, d in enumerate(drafts):
        result += [d, *after.get(i, [])]
    return result


def _directory_row_drafts(unit: TableUnit, table: Table, source: str) -> list[_Draft]:
    """Явный справочник с неизвестной шапкой: сохранить все колонки каждой строки без догадок."""
    drafts = []
    group = None
    for i, row in enumerate(table.body):
        if not any(row):
            continue
        if i in table.groups:
            group = table.groups[i]
        body = [row]
        groups = {0: group} if i in table.groups else {}
        if group and i not in table.groups:
            body = [[group] + [""] * (len(table.header) - 1), row]
            groups = {0: group}
        page = (table.row_pages[i] if i < len(table.row_pages) else 0) or unit.page
        end = (table.row_page_ends[i] if i < len(table.row_page_ends) else 0) or page
        text = to_markdown(Table(table.header, body, groups))
        if unit.caption:
            text = f"{unit.caption}\n\n{text}"
        drafts.append(_Draft(
            "table", f"{unit.ref or 'таблица'}, строка {i + 1}", " › ".join(unit.path) or None,
            text, page, end,
            id_key=f"directory-unparsed:{source}:{unit.order}:{i + 1}"))
    return drafts


def chunk_document(
    doc: InputDocument, meta: DocMeta, target: int = 2000, hard_limit: int = 8000,
    title_limit: int = 512, table_limit: int | None = None,
    *, directory_mode: bool = False, trace_directory: bool = False,
) -> list[Chunk]:
    units = _fold_headings(parse_units(linearize(doc)))
    drafts: list[_Draft] = []
    for unit in units:
        if isinstance(unit, TableUnit):
            table = unit.table or normalize_table(unit.rows)
            people = directory_rows(table, trace=trace_directory)
            if people:
                for person in people:
                    page = person.page or unit.page
                    if person.entry is None:
                        # Keep the original ambiguous row without inventing an employee
                        # or disabling exact lookup for the rest of the directory.
                        body = [table.body[person.row - 1]]
                        groups = {}
                        if person.department:
                            body.insert(0, [person.department] + [""] * (len(table.header) - 1))
                            groups[0] = person.department
                        drafts.append(_Draft(
                            "table", f"{unit.ref or 'таблица'}, неразобранная строка {person.row}",
                            " › ".join(unit.path) or None, to_markdown(Table(table.header, body, groups)),
                            page, person.page_end or page,
                            id_key=f"directory-unparsed:{doc.source_key or doc.source_sha256}:{unit.order}:{person.row}"))
                        continue
                    drafts.append(_Draft(
                        "directory_entry", f"{unit.ref or 'таблица'}, строка {person.row}",
                        " › ".join(unit.path) or None, entry_text(person.entry), page, person.page_end or page,
                        id_key=f"directory:{doc.source_key or doc.source_sha256}:{unit.order}:{person.row}",
                        directory=person.entry,
                    ))
            elif directory_mode:
                log.warning("Справочник: шапка %r не распознана; сохраняю %d строк отдельно",
                            table.header, len(table.body))
                drafts += _directory_row_drafts(unit, table, doc.source_key or doc.source_sha256)
            else:
                drafts += _table_drafts(unit, table_limit or hard_limit)
        else:
            drafts += _text_drafts(unit, target)

    drafts = _merge_tiny(drafts, target)

    # Колонтитул (шифр документа, организация) — один раз, в первом чанке, а не в каждом
    if drafts and meta.page_header and meta.page_header not in drafts[0].text:
        drafts[0].text = f"{meta.page_header}\n\n{drafts[0].text}"

    # Полный заголовок обязан целиком присутствовать в тексте первого (шапочного) чанка
    if drafts and meta.title and len(meta.title) > title_limit and meta.title not in drafts[0].text:
        drafts[0].text = f"{meta.title}\n\n{drafts[0].text}"

    drafts = _add_figures(drafts, doc)

    title = truncate_title(meta.title, title_limit)
    seen: Counter[str] = Counter()
    chunks = []
    for seq, d in enumerate(drafts):
        if d.id_key:
            occurrence = 0
        else:
            occurrence = seen[d.point_ref]
            seen[d.point_ref] += 1
        chunks.append(
            Chunk(
                chunk_id=make_chunk_id(meta.doc_id, d.id_key or d.point_ref, occurrence),
                doc_id=meta.doc_id,
                seq=seq,
                chunk_type=d.chunk_type,
                point_ref=d.point_ref,
                section=d.section,
                text=d.text,
                page=d.page,
                page_end=d.page_end,
                content_hash=content_hash(d.text),
                doc_type=meta.doc_type,
                doc_number=meta.doc_number,
                doc_date=meta.doc_date,
                title=title,
                organization=meta.organization,
                status=meta.status,
                source_file=meta.source_file,
                source_key=meta.source_key,
                figures=d.figures,
                **(d.directory.model_dump() if d.directory else {}),
            )
        )
    return chunks

