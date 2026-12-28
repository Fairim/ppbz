"""Разбор иерархии документа: разделы, пункты, приложения, таблицы (п. 5.1 ТЗ).

Результат — список структурных единиц (TextUnit / TableUnit) в порядке следования.
Подпункты («а)», «-») не выделяются в отдельные единицы: они остаются внутри пункта
и служат границами при нарезке длинного пункта.
"""

import re
from dataclasses import dataclass, field

from app.b5_chunking.linearizer import Block, Line, TableBlock
from app.b5_chunking.table_parser import Table

PREAMBLE = "преамбула"

_SECTION_WORD = re.compile(r"^(?:раздел|глава)\s+([IVXLC]+|\d+)\.?\s*(.*)$", re.IGNORECASE)
_APPENDIX = re.compile(
    r"^приложение\s*(?:№\s*)?([0-9]+|[А-ЯЁA-Z])?(?:\s|$|\.)(.*)$", re.IGNORECASE
)
# Приложение начинается с новой страницы; «Приложение 2» посреди страницы — это
# ссылка или образец реквизита «отметка о приложении»
_APPENDIX_MAX_LINE = 2
# В документах без страниц (Word) приложение узнаём по строке-заголовку: «Приложение 2»,
# «ПРИЛОЖЕНИЕ № 1 к Положению …» — только номер или номер и «к …»
_APPENDIX_HEADING = re.compile(
    r"^приложение\s*(?:№\s*)?(?:[0-9]+|[А-ЯЁA-Z])?\.?\s*(?:к\s.*)?$", re.IGNORECASE
)
# «1.», «3.2», «3.2.1.», «п. 3. 2» — дальше обязательно заглавная буква/кавычка:
# так отсекаются даты («01.02.2024 г.») и числа в переносах («2.5 мм»).
_POINT = re.compile(
    r"^(?:п\.\s*)?(\d{1,3}(?:\s?\.\s?\d{1,3})*)(\.)?\s+([А-ЯЁA-Z«\"(].*)$"
)
# Заголовок раздела капсом: «1. ОБЩИЕ ПОЛОЖЕНИЯ», «1 ОБЩИЕ ПОЛОЖЕНИЯ», «1 .ОБЩИЕ ПОЛОЖЕНИЯ»
_SECTION_NUM = re.compile(r"^(\d{1,2})(\s*\.\s*|\s+)([А-ЯЁA-Z].*)$")
_SUBPOINT = re.compile(r"^(?:[а-яё]\)|\d{1,2}\)|[-–—•]\s)")
_TOC_TITLE = re.compile(r"^(?:содержание|оглавление)\s*:?$", re.IGNORECASE)
# Строка оглавления: заголовок + номер страницы в конце («3.2. Бланки документов ...... 8»)
_TOC_ENTRY = re.compile(r"^.{3,}?(?:\s*\.{3,}\s*|\s+)\d{1,3}$")
TOC = "оглавление"
# «Таблипа» — частая ошибка OCR в слове «Таблица»
# Номер — как в подписи: «6.2», «Б.1» (иначе 6.2 и 6.3 сливаются в «таблицу 6»)
_TABLE_CAPTION = re.compile(r"^табли[цп]а\s*(?:№\s*)?((?:[А-ЯЁA-Z]\.\s?)?\d+(?:\.\d+)*)?", re.IGNORECASE)
# OCR склеивает подпись с абзацем над таблицей: «…согласно таблице 3. Таблица 3»
_TAIL_CAPTION = re.compile(r"(?<=[.:;!?»\"])\s+(табли[цп]а\s*(?:№\s*)?\d+.*)$", re.IGNORECASE)
_CAPTION_LINES = 6  # подпись: «Таблица №1» и несколько строк названия и пояснения под ней
_CAPTION_CHARS = 1200

_HEADING_MAX = 200


@dataclass
class TextUnit:
    order: int
    point_ref: str
    path: list[str]  # заголовки предков
    heading: str | None  # строка-заголовок самой единицы (если есть)
    lines: list[Line] = field(default_factory=list)
    heading_lines: int = 0  # сколько первых строк занимает заголовок
    is_section: bool = False

    @property
    def body_lines(self) -> list[Line]:
        return [ln for ln in self.lines if ln.text]


@dataclass
class TableUnit:
    order: int
    number: str | None  # «2», «6.2», «Б.1»; None — подписи с номером нет, а другие таблицы документа пронумерованы
    path: list[str]
    caption: str | None
    rows: list[list[str]]
    page: int
    page_end: int
    parent_ref: str | None  # пункт, внутри которого стоит таблица
    ref: str = ""  # «приложение 2, таблица 1»: номер из подписи, если он есть
    table: Table | None = None  # шапка одной строкой, группы, страницы строк (см. table_parser)
    numbered: bool = True  # номер взят из подписи, а не по порядку


Unit = TextUnit | TableUnit


def _is_upper_heading(text: str) -> bool:
    letters = [c for c in text if c.isalpha()]
    return bool(letters) and sum(c.isupper() for c in letters) / len(letters) > 0.8


def _section_heading(text: str) -> tuple[str, str] | None:
    """Строка — заголовок раздела с одноуровневым номером? Возвращает (номер, текст)."""
    m = _SECTION_NUM.match(text)
    if not m or len(text) > _HEADING_MAX:
        return None
    num, _, rest = m.groups()
    # Строчный «1. Общие положения» по одной строке не отличить от пункта «1. Утвердить …»
    # или строки таблицы — он разбирается как пункт и сворачивается в section потомков.
    return (num, rest) if _is_upper_heading(rest) and len(rest) >= 4 else None


def _short(text: str, limit: int = 80) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


@dataclass
class _Frame:
    depth: int  # 0 — приложение, 1 — раздел, 2.. — пункт с N уровнями нумерации (+1)
    label: str
    num: str | None  # «3.2» для пунктов


class _Parser:
    def __init__(self, paged: bool = True) -> None:
        self.paged = paged  # у документа есть страницы (PDF/OCR); у Word весь текст — одна «страница»
        self.units: list[Unit] = []
        self.stack: list[_Frame] = []
        self.appendix: str | None = None
        self.order = 0
        self.current = TextUnit(self._next(), PREAMBLE, [], None)
        self.table_count = 0
        self.seen_points = False
        self.in_toc = False

    def _next(self) -> int:
        self.order += 1
        return self.order

    # --- иерархия ---
    def _path(self) -> list[str]:
        return [f.label for f in self.stack]

    def _push(self, frame: _Frame) -> list[str]:
        while self.stack and self.stack[-1].depth >= frame.depth:
            self.stack.pop()
        path = self._path()
        self.stack.append(frame)
        return path

    def _ref(self, ref: str) -> str:
        return f"{self.appendix}, {ref}" if self.appendix else ref

    def _start(self, point_ref: str, path: list[str], heading: str, line: Line,
               is_section: bool = False) -> None:
        self.units.append(self.current)
        self.current = TextUnit(self._next(), point_ref, path, heading, [line], 1, is_section)
        self.seen_points = True

    def _continues_heading(self, text: str) -> bool:
        """Перенос заголовка раздела/приложения на следующую строку (капсом)."""
        cur = self.current
        return (cur.is_section and len(cur.body_lines) == cur.heading_lines
                and _is_upper_heading(text) and len(text) <= _HEADING_MAX
                and not _POINT.match(text))

    # --- распознавание заголовков ---
    def feed_line(self, line: Line) -> None:
        text = line.text
        if not text:
            self.current.lines.append(line)
            return

        if _TOC_TITLE.match(text):
            self.in_toc = True
            self.units.append(self.current)
            self.current = TextUnit(self._next(), self._ref(TOC), self._path(), text, [line], 1)
            return
        if self.in_toc:
            prev = self.current.lines[-1].text
            if _TOC_ENTRY.match(text) or (len(text) <= 120 and not _POINT.match(text)
                                         and prev and _TOC_ENTRY.match(prev)):
                # строка оглавления или перенос длинного заголовка в нём
                self.current.lines.append(line)
                return
            self.in_toc = False

        if self._continues_heading(text):
            cur = self.current
            cur.lines.append(line)
            cur.heading_lines += 1
            cur.heading = f"{cur.heading} {text}"
            self.stack[-1].label = _short(cur.heading)
            return

        # «Приложение № 1 к приказу …» в шапке титульного листа — ещё не приложение
        at_top = line.line_no < _APPENDIX_MAX_LINE or (not self.paged and _APPENDIX_HEADING.match(text))
        if (m := _APPENDIX.match(text)) and self.seen_points and at_top:
            if len(text) <= _HEADING_MAX:
                label = (m.group(1) or "").lower()
                self.appendix = f"приложение {label}".strip()
                self.stack.clear()
                path = self._push(_Frame(0, _short(text), None))
                self._start(self.appendix, path, text, line, is_section=True)
                return

        if (m := _SECTION_WORD.match(text)) and len(text) <= _HEADING_MAX:
            num = m.group(1)
            path = self._push(_Frame(1, _short(text), num))
            self._start(self._ref(f"раздел {num}"), path, text, line, is_section=True)
            return

        if section := _section_heading(text):
            num, rest = section
            path = self._push(_Frame(1, _short(f"{num}. {rest}"), num))
            self._start(self._ref(f"раздел {num}"), path, text, line, is_section=True)
            return

        if m := _POINT.match(text):
            num = re.sub(r"\s", "", m.group(1))
            rest = m.group(3)
            levels = num.count(".") + 1
            if self._plausible_point(num):
                path = self._push(_Frame(1 + levels, f"п. {num} {_short(rest, 60)}", num))
                self._start(self._ref(f"п. {num}"), path, text, line)
                return

        self.current.lines.append(line)

    def _plausible_point(self, num: str) -> bool:
        """Отсекаем ложные срабатывания внутри текста: многоуровневый номер «3.2.1» допустим,
        если он продолжает текущую нумерацию (тот же верхний номер или следующий) либо открывает
        новую серию (оканчивается на «.1»)."""
        parts = num.split(".")
        if len(parts) == 1 or parts[-1] == "1":
            return True
        tops = {f.num.split(".")[0] for f in self.stack if f.num}
        if not tops:
            return True
        top = int(parts[0])
        return any(t.isdigit() and int(t) in (top, top - 1) for t in tops)

    def feed_table(self, block: TableBlock) -> None:
        self.table_count += 1
        caption = block.caption or self._take_caption()
        if caption:
            caption = re.sub(r"^(табли)п(а)", r"\1ц\2", caption, flags=re.IGNORECASE)
        own = _TABLE_CAPTION.match(caption or "")
        numbered = bool(own and own.group(1))
        number = re.sub(r"\s+", "", own.group(1)) if numbered else str(self.table_count)
        self.units.append(
            TableUnit(
                order=self._next(),
                number=number,
                path=self._path(),
                caption=caption,
                rows=block.rows,
                page=block.page,
                page_end=block.page_end,
                parent_ref=self.current.point_ref,
                ref=self._ref(f"таблица {number}"),
                table=block.table,
                numbered=numbered,
            )
        )

    def _take_caption(self) -> str | None:
        """Подпись «Таблица 2 — …» стоит над таблицей; под строкой «Таблица №1» бывает
        ещё название и пояснение («(для руководителей …)») — забираем их вместе."""
        body = self.current.lines
        filled = [i for i in range(len(body)) if body[i].text][-_CAPTION_LINES:]
        for k, i in enumerate(filled):
            tail = [body[j].text for j in filled[k:]]
            if sum(map(len, tail)) > _CAPTION_CHARS:
                continue
            if _TABLE_CAPTION.match(body[i].text):
                del body[i:]
                return " ".join(tail)
            if glued := _TAIL_CAPTION.search(body[i].text):
                body[i].text = body[i].text[: glued.start()]
                del body[i + 1 :]
                return " ".join([glued.group(1), *tail[1:]])
        return None

    def finish(self) -> list[Unit]:
        self.units.append(self.current)
        tables = [u for u in self.units if isinstance(u, TableUnit)]
        if any(t.numbered for t in tables):
            # Номер по порядку совпал бы с номером из чужой подписи («таблица 5» — сноски,
            # а настоящая таблица 5 ниже): в пронумерованном документе таблица без подписи — без номера
            for t in tables:
                if not t.numbered:
                    t.number = None
                    where = f", стр. {t.page}" if self.paged else ""  # у Word страниц нет
                    t.ref = t.ref.rsplit("таблица ", 1)[0] + "таблица без номера" + where
        return sorted(self.units, key=lambda u: u.order)


def parse_units(blocks: list[Block]) -> list[Unit]:
    parser = _Parser(paged=len({b.page for b in blocks}) > 1)
    for block in blocks:
        if isinstance(block, TableBlock):
            parser.feed_table(block)
        else:
            parser.feed_line(block)
    return [u for u in parser.finish() if isinstance(u, TableUnit) or u.body_lines]
