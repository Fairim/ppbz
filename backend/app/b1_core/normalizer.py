"""Нормализация текста (Приложение Д.5): NFC, кавычки, дефисы, пробелы."""

import re
import unicodedata

_DASHES = re.compile("[‐‑‒–—―−]")
_SPACES = re.compile(r"[ \t   ]+")
_QUOTES = str.maketrans({"“": "«", "”": "»", "„": "«", "‟": "»"})
_STRAIGHT_QUOTES = re.compile(r'"([^"\n]*)"')


def nfc(text: str) -> str:
    return unicodedata.normalize("NFC", text)


def unify_quotes(text: str) -> str:
    text = text.translate(_QUOTES)
    return _STRAIGHT_QUOTES.sub(r"«\1»", text)


def unify_dashes(text: str) -> str:
    return _DASHES.sub("-", text)


def collapse_spaces(text: str) -> str:
    return _SPACES.sub(" ", text).strip()


# Разрядка «И Н С Т Р У К Ц И Я» → «ИНСТРУКЦИЯ» (от 4 одиночных заглавных букв подряд)
_SPACED = re.compile(r"(?<![А-ЯЁA-Z])(?:[А-ЯЁ] ){3,}[А-ЯЁ](?![А-ЯЁA-Za-zа-яё])")


def despace(text: str) -> str:
    return _SPACED.sub(lambda m: m.group().replace(" ", ""), text)


# Маркеры списков из шрифта Symbol/Wingdings попадают в Private Use Area (U+F0xx)
_PUA_BULLETS = re.compile("[\uf000-\uf0ff]")


def normalize_text(text: str) -> str:
    """Нормализация полного текста: сохраняет переводы строк и абзацы."""
    text = _PUA_BULLETS.sub(lambda m: "-" if m.group() == "\uf02d" else "•", nfc(text))
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\u00ad", "")
    lines = [despace(collapse_spaces(line)) for line in text.split("\n")]
    text = "\n".join(lines)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def normalize_doc_number(value: str) -> str:
    value = nfc(value).replace("№", "")
    value = unify_dashes(value)
    value = re.sub(r"\s*([-/])\s*", r"\1", value)
    return collapse_spaces(value)


def normalize_title(value: str) -> str:
    value = collapse_spaces(unify_quotes(nfc(value)).replace("\n", " ")).rstrip(".").strip()
    return value[:1].upper() + value[1:]


def normalize_department(value: str) -> str:
    return collapse_spaces(nfc(value))
