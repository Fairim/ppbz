"""Нарезка длинного пункта (п. 5.2 ТЗ): абзацы → строки/подпункты → предложения → слова.

Работает со смещениями, чтобы по ним восстановить страницы частей.
"""

import re

_SENTENCE_END = re.compile(r"(?<=[.!?;:])\s+(?=[«\"(]?[А-ЯЁA-Z0-9])")
# Порядок важен: от самых «крупных» границ к самым мелким
_SEPARATORS: list[re.Pattern[str]] = [
    re.compile(r"\n\s*\n"),  # абзацы
    re.compile(r"\n(?=\s*(?:[а-яё]\)|\d{1,2}\)|[-–—•]\s))"),  # подпункты «а)», «1)», «-»
    re.compile(r"\n"),  # строки
    _SENTENCE_END,  # предложения
    re.compile(r"\s+"),  # слова
]


def _pieces(text: str, start: int, end: int, limit: int, level: int = 0) -> list[tuple[int, int]]:
    """Делит [start, end) на атомарные куски ≤ limit по самой крупной возможной границе."""
    if end - start <= limit:
        return [(start, end)]
    if level >= len(_SEPARATORS):
        return [(i, min(i + limit, end)) for i in range(start, end, limit)]
    result: list[tuple[int, int]] = []
    cursor = start
    for m in _SEPARATORS[level].finditer(text, start, end):
        if m.start() > cursor:
            result.extend(_pieces(text, cursor, m.start(), limit, level + 1))
        cursor = m.end()
    if cursor < end:
        result.extend(_pieces(text, cursor, end, limit, level + 1))
    return result


def split_spans(text: str, limit: int) -> list[tuple[int, int]]:
    """Возвращает границы частей текста, каждая ≤ limit, с жадной упаковкой соседних кусков."""
    if len(text) <= limit:
        return [(0, len(text))]
    spans: list[tuple[int, int]] = []
    for start, end in _pieces(text, 0, len(text), limit):
        if spans and end - spans[-1][0] <= limit:
            spans[-1] = (spans[-1][0], end)
        else:
            spans.append((start, end))
    return spans
