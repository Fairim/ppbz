"""Таблицы → Markdown (п. 5.3 ТЗ). Большие таблицы режутся только по границам строк.

Перед выводом таблица приводится к виду, удобному для поиска и LLM (normalize_table):
многоуровневая шапка сворачивается в одну строку («Минимальный размер оклада (руб.) / с 01.10.2013»),
строки номеров колонок («1 | 2 | 3») убираются, колонки-дубли от объединённых ячеек склеиваются,
строка-группа («Профессиональная квалификационная группа …») — заголовок секции: её текст стоит
в первой ячейке, а каждая часть большой таблицы начинается с шапки и текущей группы.
"""

from dataclasses import dataclass, field

MAX_HEADER_ROWS = 4  # где искать строку номеров колонок, когда шапка не задана
MAX_GIVEN_HEADER_ROWS = 8  # заданная шапка (header_rows от OCR) — не выше


def _cell(value: str) -> str:
    return value.replace("|", "\\|").replace("\n", " ").strip()


def _row(cells: list[str]) -> str:
    return "| " + " | ".join(_cell(c) for c in cells) + " |"


@dataclass
class Table:
    """Таблица после normalize_table: шапка одной строкой, тело, строки-группы (номера в body)."""

    header: list[str]
    body: list[list[str]]
    groups: dict[int, str] = field(default_factory=dict)  # номер строки тела → текст группы
    row_pages: list[int] = field(default_factory=list)  # страница каждой строки тела (0 — не известна)
    row_page_ends: list[int] = field(default_factory=list)

    def line(self, i: int) -> str:
        if i in self.groups:
            return _row([self.groups[i]] + [""] * (len(self.header) - 1))
        return _row(self.body[i])


def is_number_row(row: list[str]) -> bool:
    """Строка с номерами колонок «1 | 2 | 3 | 4» (повторяется под шапкой на каждой странице)."""
    values = [v.strip().rstrip(".") for v in row if v.strip()]
    return (
        len(values) >= 2
        and len(values) >= 0.6 * len(row)
        and values == [str(i) for i in range(1, len(values) + 1)]
    )


def _guess_group(row: list[str]) -> str | None:
    """Группа в таблице без сведений об объединениях: один и тот же текст во всю ширину
    (объединённая ячейка, развёрнутая повтором)."""
    values = [v for v in row if v]
    if len(values) >= max(2, len(row) - 1) and len(set(values)) == 1 and any(ch.isalpha() for ch in values[0]):
        return values[0]
    return None


def _group_text(row: list[str]) -> str:
    """Текст строки-группы: номер («1.») и текст объединённой ячейки, без повторов."""
    out: list[str] = []
    for v in row:
        if v and v not in out:
            out.append(v)
    return " ".join(out)


def _header_labels(rows: list[list[str]]) -> list[str]:
    """Многоуровневая шапка → подпись колонки «верхний / нижний» без повторов объединённых ячеек."""
    labels = []
    for col in range(len(rows[0])):
        parts: list[str] = []
        for row in rows:
            if row[col] and (not parts or parts[-1] != row[col]):
                parts.append(row[col])
        labels.append(" / ".join(parts))
    return labels


def _merge_duplicate_columns(
    header: list[str], body: list[list[str]], groups: dict[int, str]
) -> tuple[list[str], list[list[str]]]:
    """Соседние колонки с той же подписью (или без подписи), где в каждой строке текст совпадает
    или одна из ячеек пустая, — одна колонка, разрезанная объединёнными ячейками. Склеиваем."""
    cols = [[h] + [r[i] for r in body] for i, h in enumerate(header)]
    data = [i + 1 for i in range(len(body)) if i not in groups]
    merged = [cols[0]]
    for col in cols[1:]:
        prev = merged[-1]
        same_label = col[0] == prev[0] or not col[0] or not prev[0]
        if same_label and all(not col[i] or not prev[i] or col[i] == prev[i] for i in data):
            merged[-1] = [a or b for a, b in zip(prev, col)]
        else:
            merged.append(col)
    if len(merged) == len(cols):
        return header, body
    return [c[0] for c in merged], [[c[i + 1] for c in merged] for i in range(len(body))]


def normalize_table(
    rows: list[list[str]],
    header_rows: int | None = None,
    group_rows: list[int] | None = None,
    row_pages: list[int] | None = None,
    row_page_ends: list[int] | None = None,
) -> Table:
    """Строки таблицы (объединения развёрнуты повтором, ширина одинаковая) → Table.

    header_rows — сколько строк шапки (0 — шапки нет; None — по строке номеров колонок, иначе одна);
    group_rows — номера строк-групп (None — угадать по повтору текста во всю ширину).
    """
    pages = list(row_pages) if row_pages else [0] * len(rows)
    ends = list(row_page_ends) if row_page_ends else pages
    width = max((len(row) for row in rows), default=0)
    rows = [row + [""] * (width - len(row)) for row in rows]

    # Строки номеров колонок убираем везде; первая такая строка вверху отделяет шапку
    numbers = {i for i, r in enumerate(rows) if is_number_row(r)}
    first_number = min(numbers) if numbers and min(numbers) < MAX_HEADER_ROWS else None
    if header_rows is None:
        header_rows = first_number or 1  # строка номеров первой — шапка под ней
        if first_number == 0:
            header_rows = 2
    header_rows = min(header_rows, MAX_GIVEN_HEADER_ROWS)
    head = [i for i in range(min(header_rows, len(rows))) if i not in numbers]
    body_idx = [i for i in range(header_rows, len(rows)) if i not in numbers]

    header = _header_labels([rows[i] for i in head]) if head else [""] * width
    body = [rows[i] for i in body_idx]
    groups: dict[int, str] = {}
    known = set(group_rows) if group_rows is not None else None
    for n, i in enumerate(body_idx):
        text = _guess_group(rows[i]) if known is None else _group_text(rows[i]) if i in known else None
        if text:
            groups[n] = text
    header, body = _merge_duplicate_columns(header, body, groups)
    return Table(header, body, groups, [pages[i] for i in body_idx], [ends[i] for i in body_idx])


def to_markdown(table: Table) -> str:
    lines = [_row(table.header), "|" + "|".join(" --- " for _ in table.header) + "|"]
    lines += [table.line(i) for i in range(len(table.body))]
    return "\n".join(lines)


@dataclass
class TablePart:
    markdown: str
    first_row: int  # номера строк данных, 1-based, без шапки
    last_row: int


def _current_group(table: Table, i: int) -> int | None:
    """Строка-группа, в которой стоит строка i (последняя группа выше неё)."""
    return next((g for g in range(i - 1, -1, -1) if g in table.groups), None)


def split_table(table: Table, limit: int, prefix: str = "") -> list[TablePart]:
    """Режет таблицу на части ≤ limit знаков (с учётом prefix — подписи), повторяя шапку
    и текущую строку-группу, если часть начинается внутри группы.

    Строку не режем никогда: если одна строка длиннее лимита, она уходит в отдельную часть.
    Строка-группа не остаётся последней в части — она уходит в следующую вместе со своими строками.
    """
    head_md = to_markdown(Table(table.header, []))
    if not table.body:
        return [TablePart(head_md, 0, 0)]
    budget = limit - len(prefix) - len(head_md) - 1

    def context(first: int) -> list[str]:
        group = _current_group(table, first)
        return [table.line(group)] if group is not None and first not in table.groups else []

    parts: list[TablePart] = []
    first, rows = 0, []  # rows — номера строк текущей части
    for i in range(len(table.body)):
        size = sum(len(table.line(r)) + 1 for r in [*rows, i]) + sum(len(c) + 1 for c in context(first))
        if rows and size > budget:
            carry = [rows.pop()] if rows[-1] in table.groups and len(rows) > 1 else []
            lines = context(first) + [table.line(r) for r in rows]
            parts.append(TablePart("\n".join([head_md, *lines]), first + 1, rows[-1] + 1))
            rows = carry
            first = rows[0] if rows else i
        rows.append(i)
    lines = context(first) + [table.line(r) for r in rows]
    parts.append(TablePart("\n".join([head_md, *lines]), first + 1, len(table.body)))
    return parts
