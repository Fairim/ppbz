"""Страницы OCR → единый поток блоков (строки текста и таблицы) с номерами страниц."""

import re
from dataclasses import dataclass, field

from app.b1_core.models import InputDocument, InputTable
from app.b1_core.normalizer import normalize_text
from app.b5_chunking.directory_parser import directory_columns
from app.b5_chunking.table_parser import Table, normalize_table


@dataclass
class Line:
    text: str  # пустая строка = граница абзаца
    page: int
    line_no: int = 0  # номер непустой строки на странице (после удаления колонтитулов)


@dataclass
class TableBlock:
    rows: list[list[str]]
    caption: str | None
    page: int
    page_end: int
    header_rows: int | None = None
    group_rows: list[int] | None = None
    row_pages: list[int] = field(default_factory=list)
    tid: str | None = None  # id части table_v1: тогда склейка — только по continues, без догадок
    # После склейки частей — таблица со свёрнутой шапкой и группами (её и выводит чанкер)
    table: Table | None = None
    continues: str | None = None
    row_page_ends: list[int] = field(default_factory=list)

    def append(self, rows: list[list[str]], group_rows: list[int] | None, page: int,
               continues_row: bool = False, header_rows: int | None = None) -> None:
        """Продолжение таблицы с новой страницы: повтор шапки отбрасывается, строки добавляются.
        continues_row — первая строка после повтора шапки дописывается к последней строке таблицы
        (строка, разрезанная разрывом страницы): текст ячеек через перевод строки.
        header_rows — сколько строк повторённой шапки в начале части (от OCR); None — повтор ищется
        сравнением со шапкой таблицы."""
        if header_rows is not None:
            skip = min(header_rows, len(rows))
        else:
            head = self.rows[: max(self.header_rows or 1, 1)]
            skip = 0
            while skip < len(rows) and skip < len(head) and rows[skip] in head:
                skip += 1
        width = max(len(self.rows[0]), len(rows[0]) if rows else 0)
        if not self.row_page_ends:
            self.row_page_ends = list(self.row_pages)
        self.rows = [r + [""] * (width - len(r)) for r in self.rows]
        merge = continues_row and skip < len(rows) and bool(self.rows)
        if merge:
            self.row_page_ends[-1] = page
            last = self.rows[-1]
            top = list(last)
            for k, text in enumerate(rows[skip]):
                if text and text != last[k]:  # повтор объединённой сверху ячейки не дублируем
                    last[k] = _join_cut(last[k], text)
            # Верх разрезанной строки (одна непустая ячейка) мог сойти за строку-группу: группа,
            # только если и низ лёг в её же колонки
            if self.group_rows and len(self.rows) - 1 in self.group_rows and any(
                    text and not before for text, before in zip(rows[skip], top)):
                self.group_rows.remove(len(self.rows) - 1)
        consumed = skip + merge
        offset = len(self.rows) - consumed
        self.rows += [r + [""] * (width - len(r)) for r in rows[consumed:]]
        if self.group_rows is not None and group_rows is not None:
            self.group_rows += [g + offset for g in group_rows if g >= consumed]
        self.row_pages += [page] * (len(rows) - consumed)
        self.row_page_ends += [page] * (len(rows) - consumed)
        self.page_end = page


def _join_cut(top: str, bottom: str) -> str:
    """Текст ячейки, разрезанной разрывом страницы: перенос по слогам («долж-» + «ность») склеивается."""
    if not top:
        return bottom
    if top.endswith("-") and bottom[:1].islower():
        return top[:-1] + bottom
    return f"{top}\n{bottom}"


Block = Line | TableBlock

_HYPHEN_WRAP = re.compile(r"(\w)-\n(?=[а-яёa-z])")
_PAGE_NUMBER = re.compile(r"^[-–— ]*\d{1,3}[-–— ]*$")
# Гриф в шапке, свёрстанный таблицей: «УТВЕРЖДЕНО приказом…», «СОГЛАСОВАНО…», «ПРИЛОЖЕНИЕ к…»
_STAMP_CELL = re.compile(r"^(утвержд|согласован|принят|рассмотрен|приложение)", re.IGNORECASE)
STAMP_ZONE = 1500  # гриф ищем только в начале первой страницы (символов)
STAMP_MAX_CHARS = 600


def _text_lines(raw: str, page: int) -> list[Line]:
    text = _HYPHEN_WRAP.sub(r"\1", normalize_text(raw))
    return [Line(line, page) for line in text.split("\n")] if text else []


def _strip_page_numbers(blocks: list[Block]) -> list[Block]:
    """Колонтитул с номером страницы («12», «- 3 -») в первой/последней строке страницы."""
    content = [i for i, b in enumerate(blocks) if isinstance(b, Line) and b.text]
    for i in {content[0], content[-1]} if content else ():
        if _PAGE_NUMBER.match(blocks[i].text):
            blocks[i] = Line("", blocks[i].page)
    return blocks


def _clean_rows(table: InputTable) -> tuple[list[list[str]], int | None, list[int] | None]:
    """Нормализует текст ячеек и выкидывает пустые строки; номера строк шапки и групп пересчитываются."""
    rows = [[" ".join(normalize_text(c).split()) for c in row] for row in table.rows]
    kept = [i for i, r in enumerate(rows) if any(r)]
    new = {old: n for n, old in enumerate(kept)}
    width = max((len(rows[i]) for i in kept), default=0)
    header = sum(1 for i in kept if i < table.header_rows) if table.header_rows is not None else None
    groups = [new[g] for g in table.group_rows if g in new] if table.group_rows is not None else None
    return [rows[i] + [""] * (width - len(rows[i])) for i in kept], header, groups


def _is_stamp(rows: list[list[str]], page: int, first_page: int, pos: int) -> bool:
    """Таблица-гриф в шапке документа: не больше трёх строк, каждая непустая ячейка начинается
    со слова грифа. Отдельным табличным чанком она только шумит в поиске и сдвигает нумерацию
    таблиц, поэтому её ячейки идут в текст преамбулы (реквизиты утверждения остаются в поиске)."""
    cells = [c for row in rows for c in row if c]
    return (
        page == first_page
        and pos <= STAMP_ZONE
        and 0 < len(rows) <= 3
        and sum(map(len, cells)) <= STAMP_MAX_CHARS
        and all(_STAMP_CELL.match(c) for c in cells)
    )


def _is_continuation(prev: Block | None, rows: list[list[str]], first_on_page: bool) -> bool:
    """Таблица в начале страницы с тем же числом колонок — продолжение таблицы с прошлой страницы."""
    return (
        first_on_page
        and isinstance(prev, TableBlock)
        and bool(rows)
        and len(rows[0]) == len(prev.rows[0])
    )


def _directory_continuation(prev: Block | None, block: TableBlock) -> bool:
    """An adjacent-page directory with the identical repeated header can carry its
    department even if OCR emitted new table IDs without a continues link.
    Explicit links, changed captions/columns, and intervening text keep tables separate.
    """
    if (not isinstance(prev, TableBlock) or block.page != prev.page_end + 1
            or block.continues or block.header_rows == 0
            or (block.caption and block.caption != prev.caption)):
        return False
    before = normalize_table(prev.rows, prev.header_rows, prev.group_rows)
    after = normalize_table(block.rows, block.header_rows, block.group_rows)
    columns = directory_columns(before.header)
    return (columns is not None and columns == directory_columns(after.header)
            and len(before.header) == len(after.header)
            and all(re.sub(r"\W", "", a).casefold() == re.sub(r"\W", "", b).casefold()
                    for i, (a, b) in enumerate(zip(before.header, after.header)) if i not in columns.values()))


def linearize(doc: InputDocument) -> list[Block]:
    blocks: list[Block] = []
    by_id: dict[str, TableBlock] = {}
    first_page = min((p.page for p in doc.pages), default=0)
    for page in sorted(doc.pages, key=lambda p: p.page):
        tables = sorted(
            page.tables, key=lambda t: len(page.text) if t.position is None else t.position
        )
        cursor = 0
        page_blocks: list[Block] = []
        for table in tables:
            pos = len(page.text) if table.position is None else min(table.position, len(page.text))
            page_blocks += _text_lines(page.text[cursor:pos], page.page)
            page_blocks.append(Line("", page.page))
            rows, header_rows, group_rows = _clean_rows(table)
            target = by_id.get(table.continues) if table.continues else None
            if target is not None and rows:
                # Часть многостраничной таблицы (table_v1 continues) — к своей таблице, где бы та ни была
                target.append(rows, group_rows, page.page, table.continues_row, header_rows)
                by_id[table.id or ""] = target
            elif _is_stamp(rows, page.page, first_page, pos):
                for cell in (c for row in rows for c in row if c):
                    page_blocks += [Line(cell, page.page), Line("", page.page)]
            elif rows:
                caption = normalize_text(table.caption) if table.caption else None
                block = TableBlock(rows, caption, page.page, page.page, header_rows, group_rows,
                                   [page.page] * len(rows), table.id or table.continues,
                                   continues=table.continues)
                if table.id:
                    by_id[table.id] = block
                page_blocks.append(block)
            page_blocks.append(Line("", page.page))
            cursor = pos
        page_blocks += _text_lines(page.text[cursor:], page.page)
        page_blocks = _strip_page_numbers(page_blocks)
        n = 0
        for b in page_blocks:
            if isinstance(b, Line) and b.text:
                b.line_no, n = n, n + 1

        first_content = next((b for b in page_blocks if not (isinstance(b, Line) and not b.text)), None)
        prev_content = next(
            (b for b in reversed(blocks) if not (isinstance(b, Line) and not b.text)), None
        )
        for block in page_blocks:
            if (
                isinstance(block, TableBlock)
                and block is first_content
                and (block.tid is None or _directory_continuation(prev_content, block))
                and _is_continuation(prev_content, block.rows, True)
            ):
                assert isinstance(prev_content, TableBlock)
                prev_content.append(block.rows, block.group_rows, block.page, header_rows=block.header_rows)
                if block.tid:
                    by_id[block.tid] = prev_content
                continue
            blocks.append(block)
        blocks.append(Line("", page.page))  # разрыв страницы = граница абзаца
    for block in blocks:
        if isinstance(block, TableBlock):
            block.table = normalize_table(block.rows, block.header_rows, block.group_rows, block.row_pages,
                                          block.row_page_ends)
    return blocks
