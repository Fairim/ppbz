"""Документы Word и RTF (.doc, .docx, .rtf, .odt) → текст с HTML-таблицами для app.loader.

LibreOffice конвертирует файл в XHTML: номера пунктов автонумерации («3.2.1.») попадают в текст,
таблицы остаются таблицами. Текст собирается абзацами через пустую строку (по ним режутся длинные
пункты), таблицы вставляются HTML-разметкой — их вырезает loader.extract_tables.

Страниц у таких файлов нет (вёрстка зависит от принтера и шрифтов) — документ получается одной
страницей; разрывы страниц в XHTML LibreOffice не выгружает.
"""

import html
import re
import shutil
import subprocess
import tempfile
from html.parser import HTMLParser
from pathlib import Path

SUFFIXES = (".doc", ".docx", ".rtf", ".odt")
CONVERT_TIMEOUT = 300  # с; большие документы с картинками конвертируются десятки секунд

_BLOCK = {"p", "div", "li", "h1", "h2", "h3", "h4", "h5", "h6", "blockquote", "pre", "dt", "dd"}
_SKIP = {"head", "style", "script", "title"}


def _is_label(attrs: dict) -> bool:
    """Номер пункта автонумерации (<span style="float:left">1.</span>) или заголовка
    (<span class="heading_numbering">1</span>) — после него нужен пробел, иначе «1Общие положения»."""
    return ("float:left" in (attrs.get("style") or "").replace(" ", "")
            or attrs.get("class") == "heading_numbering")


def office_to_text(path: Path) -> str:
    return html_to_text(office_to_html(path))


def office_to_html(path: Path) -> str:
    soffice = shutil.which("soffice") or shutil.which("libreoffice")
    if not soffice:
        raise RuntimeError(f"{path.name}: для {path.suffix} нужен LibreOffice (soffice) — "
                           "он установлен в Docker-образе backend")
    with tempfile.TemporaryDirectory() as tmp:
        # Свой профиль на каждый вызов: общий профиль LibreOffice блокируется параллельными запусками
        cmd = [soffice, "--headless", "--norestore", f"-env:UserInstallation={Path(tmp, 'profile').as_uri()}",
               "--convert-to", "html:XHTML Writer File:UTF8", "--outdir", tmp, str(path.resolve())]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=CONVERT_TIMEOUT)
        out = Path(tmp) / f"{path.stem}.html"
        if not out.exists():
            raise RuntimeError(f"LibreOffice не сконвертировал {path.name}: "
                               f"{(res.stderr or res.stdout).strip() or f'код {res.returncode}'}")
        return out.read_text("utf-8")


def html_to_text(markup: str) -> str:
    p = _TextParser()
    p.feed(markup)
    p.close()
    text = "".join(p.out)
    text = re.sub(r"[ \t]+\n", "\n", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip("\n")


class _TextParser(HTMLParser):
    """Абзацы — через пустую строку; таблицы — HTML-разметкой (ячейка: абзацы через <br>)."""

    def __init__(self):
        super().__init__()
        self.out: list[str] = []
        self.skip = 0
        self.table_depth = 0
        self.table: list[str] = []
        self.cell_paragraphs = 0
        self.label_span = False  # номер пункта: <span style="…float:left…">1.</span>Текст
        self.label_at: int | None = None  # где в out начался номер текущего абзаца
        self.block_text = False  # в текущем абзаце есть текст кроме номера

    def handle_starttag(self, tag, attrs):
        if tag in _SKIP:
            self.skip += 1
        elif tag == "table":
            self.table_depth += 1
            if self.table_depth == 1:
                self.table = ["<table>"]
        elif self.table_depth:
            self._table_start(tag, dict(attrs))
        elif tag in _BLOCK:
            self._end_block()
            self.out.append("\n\n")
        elif tag == "br":
            self.out.append("\n")
        elif tag == "span" and _is_label(dict(attrs)):
            self.label_span = True
            if self.label_at is None:
                self.label_at = len(self.out)

    def handle_endtag(self, tag):
        if tag in _SKIP:
            self.skip = max(self.skip - 1, 0)
        elif tag == "table" and self.table_depth:
            self.table_depth -= 1
            if self.table_depth == 0:
                self.out.append("\n\n" + "".join(self.table) + "</table>\n\n")
        elif self.table_depth:
            self._table_end(tag)
        elif tag in _BLOCK:
            self._end_block()
            self.out.append("\n\n")
        elif tag == "span" and self.label_span:
            self.out.append(" ")
            self.label_span = False

    def handle_startendtag(self, tag, attrs):
        if tag == "br":
            (self.table if self.table_depth else self.out).append("<br>" if self.table_depth else "\n")

    def handle_data(self, data):
        if self.skip:
            return
        data = re.sub(r"\s+", " ", data)
        if self.table_depth:
            self.table.append(html.escape(data))
        elif data.strip() or (self.out and not self.out[-1].endswith(("\n", " "))):
            self.out.append(data)
            if data.strip() and not self.label_span:
                self.block_text = True

    def close(self):
        super().close()
        self._end_block()

    def _end_block(self):
        """Пустой пункт автонумерации («7.3.» без текста) — LibreOffice выгружает только номер."""
        if self.label_at is not None and not self.block_text:
            del self.out[self.label_at:]
        self.label_at, self.block_text = None, False

    def _table_start(self, tag, attrs):
        if self.table_depth > 1:
            return  # вложенная таблица: её ячейки остаются текстом ячейки внешней
        if tag == "tr":
            self.table.append("<tr>")
        elif tag in ("td", "th"):
            spans = "".join(f' {a}="{attrs[a]}"' for a in ("colspan", "rowspan") if attrs.get(a))
            self.table.append(f"<{tag}{spans}>")
            self.cell_paragraphs = 0
        elif tag in _BLOCK:
            if self.cell_paragraphs:
                if self.table and self.table[-1].endswith(" "):
                    self.table[-1] = self.table[-1].rstrip()
                self.table.append("<br>")
            self.cell_paragraphs += 1
        elif tag == "br":
            self.table.append("<br>")

    def _table_end(self, tag):
        if self.table_depth > 1:
            if tag in ("td", "th", *_BLOCK):
                self.table.append(" ")
            elif tag == "tr":
                self.table.append("<br>")
        elif tag in ("tr", "td", "th"):
            self.table.append(f"</{tag}>")
