"""Адаптер входа: выход OCR в любом из распространённых видов → InputDocument.

Чанкер, реквизиты и индексация работают только с InputDocument (постраничный текст + таблицы).
Что бы ни выдавал OCR, сюда приводится здесь — остальной код от формата OCR не зависит.

Поддерживается (формат определяется автоматически):

* JSON с постраничным текстом — наш формат или похожий, с другими именами полей:
    {"pages": [{"page": 1, "text": ..., "tables": [...]}]}
    {"pages": [{"index": 0, "markdown": ...}]}               — Mistral OCR и подобные
    [{"page_number": 1, "content": ...}, ...]               — просто список страниц
  Таблицы: table_v1 (cells/header_rows/continues, см. bench/tables/TABLE_V1.md), {"rows": [[...]]},
  список строк [[...]], Markdown- или HTML-строка.
  Рисунки table_v1.2 (page.figures): подпись идёт в текст страницы на своё место, рисунок — в
  page.figures с картинкой PNG: из image_path (относительно папки JSON, папка «<имя JSON>/» рядом)
  или из image (data URI, JSON, выгруженные раньше).
  Если отдельного списка таблиц нет, Markdown/HTML-таблицы извлекаются из текста страницы.
* Markdown / текст (.md, .txt) — весь документ одним файлом. Страницы разделяются символом
  \\f, маркерами <!-- page N --> / <!-- PageBreak --> / «--- page N ---»; без маркеров — одна страница.
* Word / RTF (.doc, .docx, .rtf, .odt) — через LibreOffice (app/office.py): текст с номерами
  пунктов и таблицами, одной страницей.

Новый формат OCR = новая ветка в load_document(), без изменений в остальном коде.
"""

import base64
import binascii
import hashlib
import json
import logging
import re
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path

from app.b1_core.models import InputDocument, InputFigure, InputPage, InputTable, source_key
from app.office import SUFFIXES as OFFICE_SUFFIXES
from app.office import office_to_text

log = logging.getLogger(__name__)

SUFFIXES = (".json", ".md", ".markdown", ".txt", *OFFICE_SUFFIXES)

_PAGE_NO_KEYS = ("page", "page_number", "page_no", "page_num", "number")
_TEXT_KEYS = ("text", "markdown", "md", "content", "page_content")
_SOURCE_KEYS = ("source_file", "original_name", "source_name", "file_name", "filename", "source", "file")
# Заголовок исходника (OCR: свойство Title PDF/DOCX) — запасной заголовок документа
_TITLE_KEYS = ("source_title", "doc_title", "title")


def load_document(path: Path) -> InputDocument:
    raw = path.read_bytes()
    if path.suffix.lower() == ".json":
        data = json.loads(raw)
        if isinstance(data, dict) and "pages" not in data:
            # одна страница или документ без разбивки: {"text": ...}
            data = {**data, "pages": [data]} if _first(data, _TEXT_KEYS) is not None else data
        pages_raw = data["pages"] if isinstance(data, dict) else data
        meta = data if isinstance(data, dict) else {}
        pages = _pages_from_json(pages_raw, path.parent)
    elif path.suffix.lower() in OFFICE_SUFFIXES:
        meta = {"source_file": path.name}  # сам файл Word и есть исходник
        pages = [_page(n, text) for n, text in enumerate(split_pages(office_to_text(path)), 1)]
    else:
        meta = {}
        pages = [_page(n, text) for n, text in enumerate(split_pages(raw.decode("utf-8")), 1)]

    source_file = str(_first(meta, _SOURCE_KEYS) or _guess_source(path))
    given = meta.get("source_sha256") or meta.get("sha256")
    sha = given or hashlib.sha256(raw).hexdigest()
    title = _first(meta, _TITLE_KEYS)
    return InputDocument(source_file=source_file, source_sha256=sha,
                         source_key=source_key(source_file, sha, sha_given=bool(given)),
                         source_title=title.strip() if isinstance(title, str) and title.strip() else None,
                         pages=pages)


def _guess_source(path: Path) -> str:
    return path.stem + ".pdf"


def _first(d: dict, keys: tuple[str, ...]):
    for k in keys:
        if k in d and d[k] is not None:
            return d[k]
    return None


# ---------- JSON ----------

def _pages_from_json(items: list, base: Path) -> list[InputPage]:
    if not isinstance(items, list) or not items:
        raise ValueError("в JSON нет списка страниц")
    pages = []
    zero_based = isinstance(items[0], dict) and _first(items[0], _PAGE_NO_KEYS) is None \
        and items[0].get("index") == 0
    for i, item in enumerate(items, 1):
        if isinstance(item, str):
            pages.append(_page(i, item))
            continue
        no = _first(item, _PAGE_NO_KEYS)
        if no is None and "index" in item:
            no = item["index"] + 1 if zero_based else item["index"]
        text = _first(item, _TEXT_KEYS) or ""
        given = item.get("tables")
        if given is None:
            page = _page(int(no or i), text)
        else:
            page = InputPage(page=int(no or i), text=text, tables=[t for t in map(_table, given) if t])
        _place_figures(page, item.get("figures"), base)
        header = item.get("header")  # table_v1.1: колонтитул — отдельно от текста страницы
        if isinstance(header, str) and header.strip():
            page.header = header.strip()
        pages.append(page)
    return pages


def _place_figures(page: InputPage, figures, base: Path) -> None:
    """table_v1.2: подпись рисунка («Рисунок Б.1 – Форма карты заказа») — отдельным абзацем в текст
    страницы на место рисунка (position — как у таблицы, None — в конец); сам рисунок — в page.figures
    с позицией в новом тексте и картинкой. Таблицы после рисунка сдвигаются на длину вставок."""
    if not isinstance(figures, list):
        return
    items = []
    for n, f in enumerate(figures, 1):
        if not isinstance(f, dict):
            continue
        caption = f.get("caption")
        caption = caption.strip() if isinstance(caption, str) and caption.strip() else None
        pos = f.get("position")
        pos = len(page.text) if pos is None else min(max(int(pos), 0), len(page.text))
        items.append((pos, str(f.get("id") or f"p{page.page:03d}_f{n:02d}"), caption, _figure_image(f, base)))
    items.sort(key=lambda x: x[0])  # при равных позициях — в порядке OCR
    inserts = []
    text, shift = page.text, 0
    for pos, fid, caption, image in items:
        at = pos + shift
        page.figures.append(InputFigure(id=fid, caption=caption, position=at, image=image))
        if caption:
            insert = f"\n\n{caption}\n\n"
            text = text[:at] + insert + text[at:]
            shift += len(insert)
            inserts.append((pos, len(insert)))
    page.text = text
    for t in page.tables:  # таблица на том же месте остаётся перед рисунком
        if t.position is not None:
            t.position += sum(size for pos, size in inserts if t.position > pos)


def _figure_image(f: dict, base: Path) -> bytes | None:
    """PNG рисунка: файл image_path (относительно папки JSON, не выше неё) или data URI в image."""
    rel = f.get("image_path")
    if isinstance(rel, str) and rel:
        path = (base / rel).resolve()
        if path.is_relative_to(base.resolve()) and path.is_file():
            return path.read_bytes()
        log.warning("нет картинки рисунка %s: %s", f.get("id"), base / rel)
        return None
    uri = f.get("image")
    if isinstance(uri, str) and uri.startswith("data:") and "," in uri:
        head, data = uri.split(",", 1)
        try:
            return base64.b64decode(data) if head.endswith(";base64") else None
        except (binascii.Error, ValueError):
            log.warning("рисунок %s: data URI не раскодирован", f.get("id"))
    return None


def _table(value) -> InputTable | None:
    if isinstance(value, dict):
        if isinstance(value.get("cells"), list) and value["cells"]:
            return _cells_table(value)
        if "rows" in value:
            return InputTable.model_validate({k: value[k] for k in ("rows", "caption", "position") if k in value})
        body = _first(value, ("markdown", "html", "content", "text"))
        table = _table_from_string(body) if isinstance(body, str) else None
        if table is None:
            return None
        return table.model_copy(update={"caption": value.get("caption"), "position": value.get("position"),
                                        "id": value.get("id"), "continues": value.get("continues"),
                                        "continues_row": bool(value.get("continues_row"))})
    if isinstance(value, list):
        return InputTable(rows=[[str(c or "") for c in row] for row in value]) if value else None
    if isinstance(value, str):
        return _table_from_string(value)
    return None


def _table_from_string(s: str) -> InputTable | None:
    _, tables = extract_tables(s)
    return tables[0] if tables else None


# ---------- Markdown / текст ----------

_PAGE_MARK = re.compile(
    r"^\s*(?:<!--\s*page(?:break|\s*\d+)?\s*-->|-{3,}\s*page\s*\d+\s*-{3,}|={3,}\s*page\s*\d+\s*={3,})\s*$",
    re.IGNORECASE | re.MULTILINE,
)


def split_pages(text: str) -> list[str]:
    if "\f" in text:
        parts = text.split("\f")
    else:
        parts = _PAGE_MARK.split(text)
    parts = [p.strip("\n") for p in parts]
    # маркер в самом начале файла даёт пустую «нулевую» страницу
    if len(parts) > 1 and not parts[0].strip():
        parts = parts[1:]
    return parts or [""]


def _page(no: int, text: str) -> InputPage:
    clean, tables = extract_tables(text)
    return InputPage(page=no, text=clean, tables=tables)


_MD_ROW = re.compile(r"^\s*\|.*\|\s*$")
_MD_SEP = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$")
_HTML_TABLE = re.compile(r"<table\b.*?</table>", re.IGNORECASE | re.DOTALL)


def extract_tables(text: str) -> tuple[str, list[InputTable]]:
    """Вырезает Markdown- и HTML-таблицы из текста; position — смещение в очищенном тексте."""
    out: list[str] = []
    tables: list[InputTable] = []
    pos = 0  # длина уже собранного очищенного текста

    def emit(s: str) -> None:
        nonlocal pos
        out.append(s)
        pos += len(s)

    for piece in re.split(f"({_HTML_TABLE.pattern})", text, flags=re.IGNORECASE | re.DOTALL):
        if _HTML_TABLE.fullmatch(piece or ""):
            table = _html_table(piece)
            if table:
                tables.append(table.model_copy(update={"position": pos}))
            continue
        lines = piece.split("\n")
        i = 0
        while i < len(lines):
            if (_MD_ROW.match(lines[i]) and i + 1 < len(lines) and _MD_SEP.match(lines[i + 1])):
                j = i + 2
                while j < len(lines) and _MD_ROW.match(lines[j]):
                    j += 1
                rows = [_md_cells(lines[i])] + [_md_cells(r) for r in lines[i + 2 : j]]
                tables.append(InputTable(rows=rows, position=pos))
                i = j
                continue
            emit(lines[i] + ("\n" if i < len(lines) - 1 else ""))
            i += 1
    clean = "".join(out)
    return clean, tables


def _md_cells(line: str) -> list[str]:
    line = line.strip()
    if line.startswith("|"):
        line = line[1:]
    if line.endswith("|"):
        line = line[:-1]
    return [c.strip().replace("<br>", "\n") for c in re.split(r"(?<!\\)\|", line)]


MAX_GUESSED_HEADER_ROWS = 4  # шапка по объединениям первой строки — не выше (ячейка «№» бывает на всю таблицу)
ROWSPAN_REPEAT_CHARS = 600
SUBGROUP_MAX_CHARS = 120  # текст подгруппы повторяется в строках под ней — длинный не повторяем  # сколько символов можно добавить повтором объединённой по вертикали ячейки
_NUMBERING = re.compile(r"^\d{1,2}(?:\.\d{1,2})*\.?$")  # «1.», «4.2.» — номер строки перед текстом группы


def _span(value) -> int:
    try:
        return max(int(value or 1), 1)
    except (TypeError, ValueError):
        return 1


@dataclass
class _Cell:
    row: int
    col: int
    rowspan: int
    colspan: int
    text: str


def _expand(cells: list[_Cell], n_rows: int | None = None, header_rows: int | None = None) -> InputTable | None:
    """Объединённые ячейки → прямоугольная сетка строк.

    По горизонтали текст повторяется, чтобы колонки не съезжали; по вертикали — тоже (иначе строки
    «80-95% | 40» теряют показатель), но длинный текст на много строк — пустыми ячейками, чтобы не
    раздувать таблицу. Заодно определяются шапка (header_rows от OCR, 0 — шапки нет; если не задан —
    по ячейкам первой строки, объединённым по вертикали, — многоуровневая шапка) и строки-группы
    («Профессиональная квалификационная группа …» во всю ширину).
    """
    if not cells:
        return None
    height = max(n_rows or 0, max(c.row + c.rowspan for c in cells))
    width = max(c.col + c.colspan for c in cells)
    grid = [[""] * width for _ in range(height)]
    for c in cells:
        below = c.text if len(c.text) * (c.rowspan - 1) <= ROWSPAN_REPEAT_CHARS else ""
        for r in range(c.row, min(c.row + c.rowspan, height)):
            for k in range(c.col, c.col + c.colspan):
                grid[r][k] = c.text if r == c.row else below
    origin: dict[int, list[_Cell]] = {}
    covered: dict[int, list[_Cell]] = {}  # объединения, пришедшие в строку сверху
    for c in cells:
        origin.setdefault(c.row, []).append(c)
        for r in range(c.row + 1, c.row + c.rowspan):
            covered.setdefault(r, []).append(c)
    if header_rows is None:
        head = min(max((c.rowspan for c in origin.get(0, [])), default=1), MAX_GUESSED_HEADER_ROWS)
        given = head if head > 1 else None
    else:
        head = given = min(max(header_rows, 0), height)
    groups = [r for r in range(head, height) if _is_group(origin.get(r, []), covered.get(r, []), width)]
    _mark_subgroups(cells, grid, head)
    return InputTable(rows=grid, header_rows=given, group_rows=groups)


def _is_group(own: list[_Cell], above: list[_Cell], width: int) -> bool:
    """Строка-группа: непустая ровно одна ячейка (перед ней может стоять номер «1.»), остальные ячейки
    строки пустые — не только объединённая на всю ширину: в PDF объединение бывает разрезано линией
    (p_murmansk: colspan=3 и пустая 4-я ячейка). Текст не в первой колонке — не группа (пропущенные
    значения в строке данных, бланк «☐ | вариант ответа»), как и строка рядом с объединённой сверху
    ячейкой с текстом (это подгруппа, см. _mark_subgroups)."""
    filled = [c for c in own if c.text]
    numbered = bool(filled) and _NUMBERING.match(filled[0].text) is not None and filled[0].colspan == 1
    if numbered:
        filled = filled[1:]
    if len(filled) != 1 or any(c.text for c in above) or width < 2:
        return False
    group = filled[0]
    first = min((c.col for c in own), default=0)
    return any(ch.isalpha() for ch in group.text) and group.col == first + numbered


def _mark_subgroups(cells: list[_Cell], grid: list[list[str]], head: int) -> list[int]:
    """Подгруппа: строка внутри блока, объединённого по вертикали (№ и «Участие в «Ворлдскилс»» на 15
    строк), где среди остальных ячеек непустая ровно одна и объединённая по горизонтали
    («Всероссийский уровень»). Строки блока ниже неё до следующей подгруппы получают её текст перед
    своей ячейкой в тех же колонках: «Всероссийский уровень: 2 место | 250» — иначе уровень теряется.
    Возвращает номера строк-подгрупп."""
    marked = []
    by_row: dict[int, list[_Cell]] = {}
    for c in cells:
        by_row.setdefault(c.row, []).append(c)
    for r in range(head, len(grid)):
        vertical = [c for c in cells if c.rowspan > 1 and c.row <= r < c.row + c.rowspan]
        if not vertical:
            continue
        free = [c for c in by_row.get(r, []) if c.rowspan == 1]
        filled = [c for c in free if c.text]
        if (len(filled) != 1 or filled[0].colspan < 2 or len(filled[0].text) > SUBGROUP_MAX_CHARS
                or not any(ch.isalpha() for ch in filled[0].text)):
            continue
        label = filled[0]
        marked.append(r)
        end = min(c.row + c.rowspan for c in vertical)
        for rr in range(r + 1, min(end, len(grid))):
            if rr in marked or _is_subgroup_start(by_row.get(rr, []), label):
                break
            target = next((c for c in by_row.get(rr, []) if c.col <= label.col < c.col + c.colspan), None)
            if target is None or not target.text:
                continue
            for k in range(target.col, target.col + target.colspan):
                grid[rr][k] = f"{label.text}: {target.text}"
    return marked


def _is_subgroup_start(own: list[_Cell], label: _Cell) -> bool:
    """Следующая подгруппа того же уровня: одна непустая ячейка на месте текущей подгруппы."""
    free = [c for c in own if c.rowspan == 1 and c.text]
    return len(free) == 1 and free[0].col == label.col and free[0].colspan == label.colspan


_CELL_BLOCK_TAGS = {"p", "div", "li"}


class _TableParser(HTMLParser):
    """HTML-таблица → ячейки с номерами строки и колонки (с учётом занятых объединениями мест)."""

    def __init__(self):
        super().__init__()
        self.cells: list[_Cell] = []
        self.row = -1
        self.col = 0
        self.busy: set[tuple[int, int]] = set()
        self.text: list[str] | None = None
        self.spans = (1, 1)

    def handle_starttag(self, tag, attrs):
        if tag == "tr":
            self.row += 1
            self.col = 0
        elif tag in ("td", "th") and self.row >= 0:
            attrs = dict(attrs)
            self.text = []
            self.spans = (_span(attrs.get("rowspan")), _span(attrs.get("colspan")))
        elif tag == "br" and self.text is not None:
            self.text.append("\n")
        elif tag in _CELL_BLOCK_TAGS:
            self._end_cell_line()

    def handle_endtag(self, tag):
        if tag in ("td", "th") and self.text is not None:
            text = re.sub(r"[ \t]+", " ", "".join(self.text)).strip()
            while (self.row, self.col) in self.busy:
                self.col += 1
            rowspan, colspan = self.spans
            self.cells.append(_Cell(self.row, self.col, rowspan, colspan, text))
            self.busy |= {(r, k) for r in range(self.row, self.row + rowspan)
                          for k in range(self.col, self.col + colspan)}
            self.col += colspan
            self.text = None
        elif tag in _CELL_BLOCK_TAGS:
            self._end_cell_line()

    def _end_cell_line(self) -> None:
        if self.text and self.text[-1].strip():
            self.text.append("\n")

    def handle_data(self, data):
        if self.text is not None:
            self.text.append(data)


def _html_table(html: str) -> InputTable | None:
    p = _TableParser()
    p.feed(html)
    # Пустые строки (<tr></tr>) и rowspan за последнюю строку не нужны; номера строк сдвигаем
    used = sorted({r for c in p.cells for r in range(c.row, c.row + c.rowspan) if r <= p.row})
    renum = {r: i for i, r in enumerate(used)}
    cells = [_Cell(renum[c.row], c.col, sum(1 for r in used if c.row <= r < c.row + c.rowspan),
                   c.colspan, c.text) for c in p.cells]
    return _expand(cells)


def _html_rows(html: str) -> list[list[str]]:
    table = _html_table(html)
    return table.rows if table else []


def _cells_table(value: dict) -> InputTable | None:
    """Таблица table_v1: ячейки с row/col/rowspan/colspan — источник истины (html из них же)."""
    cells = [_Cell(int(c["row"]), int(c["col"]), _span(c.get("rowspan")), _span(c.get("colspan")),
                   re.sub(r"[ \t]+", " ", str(c.get("text") or "")).strip())
             for c in value["cells"]]
    # header_rows от OCR — верим (0 — шапки нет: таблица «ключ — значение»); null — угадываем
    try:
        given = None if value.get("header_rows") is None else int(value["header_rows"])
    except (TypeError, ValueError):
        given = None
    table = _expand(cells, value.get("n_rows"), given)
    if table is None:
        return None
    table.caption = value.get("caption")
    table.position = value.get("position")
    table.id = value.get("id")
    table.continues = value.get("continues")
    table.continues_row = bool(value.get("continues_row")) and table.continues is not None
    return table
