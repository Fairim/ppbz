"""Разбор дат и политика точности (доработка №8 ТЗ): full / month / year, дополнение по ГСДОУ."""

import re
from datetime import date

from app.b1_core.models import DatePrecision

MONTHS = {
    "январ": 1, "феврал": 2, "март": 3, "апрел": 4, "ма": 5, "июн": 6,
    "июл": 7, "август": 8, "сентябр": 9, "октябр": 10, "ноябр": 11, "декабр": 12,
}
_MONTH_RE = r"(январ[ья]|феврал[ья]|марта?|апрел[ья]|ма[йя]|июн[ья]|июл[ья]|августа?|сентябр[ья]|октябр[ья]|ноябр[ья]|декабр[ья])"

# 15.03.2024 / 15.03.24
_NUMERIC = re.compile(r"(?<!\d)(\d{1,2})\.\s?(\d{1,2})\.\s?(\d{4}|\d{2})(?!\d)")  # «30.08. 2024» после OCR
# «15» марта 2024 г. / 15 марта 2024 года
_VERBAL = re.compile(r"[«\"]?(\d{1,2})[»\"]?\s+" + _MONTH_RE + r"\s+(\d{4})", re.IGNORECASE)
# март 2024 г.
_MONTH_YEAR = re.compile(r"\b" + _MONTH_RE + r"\s+(\d{4})\s*(?:г|год)", re.IGNORECASE)
# 2024 г.
_YEAR = re.compile(r"(?<!\d)((?:19|20)\d{2})\s*(?:г\.|года?\b)", re.IGNORECASE)


def month_number(word: str) -> int:
    word = word.lower()
    for stem, num in sorted(MONTHS.items(), key=lambda kv: -len(kv[0])):
        if word.startswith(stem):
            return num
    raise ValueError(word)


def _safe_date(y: int, m: int, d: int) -> date | None:
    try:
        return date(y, m, d)
    except ValueError:
        return None


def find_dates(text: str) -> list[tuple[int, date, DatePrecision]]:
    """Все даты в тексте: (позиция, дата, точность), по возрастанию позиции."""
    found: list[tuple[int, date, DatePrecision]] = []
    for m in _NUMERIC.finditer(text):
        year = int(m.group(3))
        year += 2000 if year < 100 else 0
        if d := _safe_date(year, int(m.group(2)), int(m.group(1))):
            found.append((m.start(), d, "full"))
    for m in _VERBAL.finditer(text):
        if d := _safe_date(int(m.group(3)), month_number(m.group(2)), int(m.group(1))):
            found.append((m.start(), d, "full"))
    taken = [pos for pos, _, _ in found]
    for m in _MONTH_YEAR.finditer(text):
        if not any(0 <= m.start() - p < 8 for p in taken):  # не часть «15 марта 2024»
            found.append((m.start(), date(int(m.group(2)), month_number(m.group(1)), 1), "month"))
    taken = [pos for pos, _, _ in found]
    for m in _YEAR.finditer(text):
        if not any(0 <= m.start() - p < 25 for p in taken):
            found.append((m.start(), date(int(m.group(1)), 1, 1), "year"))
    return sorted(found, key=lambda x: x[0])


def parse_iso_partial(value: str | None) -> tuple[date | None, DatePrecision | None]:
    """«2024-03-15» / «2024-03» / «2024» (ответ LLM) → дата с дополнением по ГСДОУ."""
    if not value:
        return None, None
    m = re.fullmatch(r"(\d{4})(?:-(\d{2}))?(?:-(\d{2}))?", value.strip())
    if not m:
        # LLM не всегда соблюдает формат: «12.03.2021», «12 марта 2021 г.»
        found = find_dates(value)
        return (found[0][1], found[0][2]) if found else (None, None)
    y, mo, d = m.group(1), m.group(2), m.group(3)
    if d:
        return _safe_date(int(y), int(mo), int(d)), "full"
    if mo:
        return _safe_date(int(y), int(mo), 1), "month"
    return date(int(y), 1, 1), "year"
