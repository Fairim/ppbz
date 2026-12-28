"""Слой 1: детерминированное извлечение реквизитов из шапки документа.

Шапка разбирается построчно:
1. строка вида документа («ПРИКАЗ», «ПОЛОЖЕНИЕ об …», «И Н С Т Р У К Ц И Я»);
2. регистрационные данные — дата и номер в ближайших строках после вида документа;
3. если своих нет — гриф утверждения («УТВЕРЖДЕНО приказом ректора от 03.03.2020 № 316 адм»)
   или ссылка приложения («Приложение № 1 к постановлению … от 20.02.2014 № 433»);
4. заголовок — строки после вида документа, пропуская дату/номер/место издания.
"""

import re
from dataclasses import dataclass, field
from datetime import date

from app.b1_core.models import DatePrecision
from app.b1_core.normalizer import despace
from app.b4_extract.date_policy import find_dates

DOC_TYPES = {
    "ПРИКАЗ": "Приказ",
    "РАСПОРЯЖЕНИЕ": "Распоряжение",
    "ПОСТАНОВЛЕНИЕ": "Постановление",
    "РЕШЕНИЕ": "Решение",
    "СТАНДАРТ": "Стандарт",
    "ИНСТРУКЦИЯ": "Инструкция",
    "ПОЛОЖЕНИЕ": "Положение",
    "РЕГЛАМЕНТ": "Регламент",
    "ПОРЯДОК": "Порядок",
    "ПРАВИЛА": "Правила",
    "МЕТОДИКА": "Методика",
    # Титульный лист стандарта: вид — несколько слов, обозначение (СТО …) — отдельной строкой рядом
    "СТАНДАРТ ОРГАНИЗАЦИИ": "Стандарт организации",
    "НАЦИОНАЛЬНЫЙ СТАНДАРТ РОССИЙСКОЙ ФЕДЕРАЦИИ": "Стандарт",
    "НАЦИОНАЛЬНЫЙ СТАНДАРТ": "Стандарт",
    "МЕЖГОСУДАРСТВЕННЫЙ СТАНДАРТ": "Стандарт",
    "ТЕХНИЧЕСКИЕ УСЛОВИЯ": "Технические условия",
    "СВОД ПРАВИЛ": "Свод правил",
    "РУКОВОДЯЩИЙ ДОКУМЕНТ": "Руководящий документ",
    "МЕТОДИЧЕСКИЕ УКАЗАНИЯ": "Методические указания",
    "МЕТОДИЧЕСКИЕ РЕКОМЕНДАЦИИ": "Методические рекомендации",
}
_KEYS = sorted(DOC_TYPES, key=len, reverse=True)  # «СТАНДАРТ ОРГАНИЗАЦИИ» раньше «СТАНДАРТ»
_TYPE_LINE = re.compile(r"^(" + "|".join(_KEYS) + r")(?![А-ЯЁа-яё])\s*(.*)$")
# В Word заголовок набран не капсом: «Положение», «Примерное положение об оплате труда».
# Чтобы не принять за вид фразу «Положение разработано…», после вида — только «о/об/по…» или ничего.
_TYPE_LINE_TITLE = re.compile(
    r"^(?:(?:Примерное|Типовое|Временное)\s+)?(" + "|".join(t.lower() for t in _KEYS) + r")"
    r"(?![а-яё])\s*((?:о|об|обо|по|на)\s.*)?$",
    re.IGNORECASE,
)


def _type_line(line: str) -> tuple[str, str] | None:
    """Строка с видом документа → (ключ DOC_TYPES, заголовок в той же строке)."""
    if m := _TYPE_LINE.match(line):
        return m.group(1), m.group(2).strip()
    if m := _TYPE_LINE_TITLE.match(line):
        return m.group(1).upper(), (m.group(2) or "").strip()
    return None

# Знак номера и его OCR-искажения: №, N, N2, Nq, No, Nº
_NUM_SIGN = r"(?:№|N[2qoº°]?(?=[ \t]*\d))"
_NUMBER = re.compile(
    _NUM_SIGN + r"[ \t]*(\d[0-9A-Za-zА-Яа-яЁё\-–—/.]*[0-9A-Za-zА-Яа-яЁё]|\d)"
    r"(?:[ \t]+([а-яё]{2,4})\b)?"
)
_NUMBER_SUFFIX_STOP = {"от", "год", "года", "и", "в", "на", "по", "об", "о"}
_LAW_NUMBER = re.compile(r"-\s*(?:ФЗ|ФКЗ|ОЗ|0З|КЗ)$", re.IGNORECASE)

_APPROVAL = re.compile(r"\bУТВЕРЖДЕН[АОЫ]?\b|\bУтвержден[аоы]?\b")
_PARENT_REF = re.compile(
    r"\bк\s+(приказу|постановлению|распоряжению|решению)\b", re.IGNORECASE
)
_PARENT_TYPES = {"приказу": "Приказ", "постановлению": "Постановление",
                 "распоряжению": "Распоряжение", "решению": "Решение"}

_CITY = re.compile(r"^(?:г\.\s*)?[А-ЯЁ][а-яё]+(?:-[А-ЯЁ][а-яё]+)*$")
# Ключевое слово распорядительного документа в грифе: номер и дата рядом с ним — нужные
_ACT_WORD = re.compile(r"приказ|постановлен|распоряжен|решени", re.IGNORECASE)
_TITLE_STOP = re.compile(
    r"^(?:\d+(?:\.\d+)*\.?\s|В\s+(?:целях|соответствии|связи)|ПРИКАЗЫВАЮ|ПОСТАНОВЛЯЮ|"
    r"Принят|СОГЛАСОВАН|УТВЕРЖДЕН|Раздел|Глава|ОБЩИЕ)",
    re.IGNORECASE,
)

HEADER_CHARS = 3000


@dataclass
class RegexResult:
    doc_type: str | None = None
    doc_number: str | None = None
    doc_date: date | None = None
    doc_date_precision: DatePrecision | None = None
    title: str | None = None
    found: set[str] = field(default_factory=set)
    number_source: str | None = None  # "own" | "approval" | "parent"


def find_number(text: str) -> str | None:
    for m in _NUMBER.finditer(text):
        value = m.group(1).rstrip(".")
        if _LAW_NUMBER.search(value) or _LAW_NUMBER.search(f"{value}-{m.group(2) or ''}"):
            continue
        suffix = m.group(2)
        if suffix and suffix not in _NUMBER_SUFFIX_STOP:
            value = f"{value} {suffix}"
        return value
    return None


def _reg_data(text: str) -> tuple[str | None, tuple[date, DatePrecision] | None]:
    number = find_number(text)
    dates = find_dates(text)
    return number, ((dates[0][1], dates[0][2]) if dates else None)


def _is_service_line(line: str) -> bool:
    """Строки между видом документа и заголовком: дата/номер, место издания, мусор OCR."""
    if not line or len(line) < 4 or "__" in line or _CITY.match(line):
        return True
    if len(line) < 60 and (find_dates(line) or re.search(_NUM_SIGN, line)):
        return True
    words = re.findall(r"[А-ЯЁа-яёA-Za-z]{3,}", line)
    return sum(map(len, words)) < len(line) * 0.5


def _block_reg_data(lines: list[str]) -> tuple[str | None, tuple[date, DatePrecision] | None]:
    """В грифе («УТВЕРЖДЕНО … Приказ от … № …») берём данные со строки с видом акта."""
    for i, line in enumerate(lines):
        if m := _ACT_WORD.search(line):
            # «приказом директора … от» / «01.09.2023г.» / «№ 466а» — дата и номер на следующих строках
            number, dated = _reg_data(line[m.start():] + "\n" + "\n".join(lines[i + 1 : i + 3]))
            if number or dated:
                return number, dated
    block = "\n".join(lines)
    if re.search(r"протокол", block, re.IGNORECASE):
        # «УТВЕРЖДЕНО учёным советом (протокол от … № 8)» без акта: номер протокола — не реквизит
        # документа; его ищем дальше — в ссылке приложения «к приказу от … № …»
        return None, None
    return _reg_data(block)


def _title_after(lines: list[str], start: int, inline: str) -> str | None:
    collected: list[str] = [inline] if inline else []
    i = start
    if not collected:
        while i < len(lines) and _is_service_line(lines[i]):
            i += 1
    for line in lines[i : i + 8]:
        if not line or _TITLE_STOP.match(line):
            break
        collected.append(line)
    def uncaps(line: str) -> str:  # строки заголовка, набранные капсом
        letters = [c for c in line if c.isalpha()]
        return line.lower() if letters and sum(map(str.isupper, letters)) > 0.8 * len(letters) else line

    title = " ".join(uncaps(line) for line in collected).strip()
    if len(title) < 8:
        return None
    return title[0].upper() + title[1:]


def extract(header: str) -> RegexResult:
    header = despace(header[:HEADER_CHARS])
    lines = [ln.strip() for ln in header.split("\n")]
    res = RegexResult()

    type_idx = next((i for i, ln in enumerate(lines) if _type_line(ln)), None)
    inline_title = ""
    if type_idx is not None:
        key, inline_title = _type_line(lines[type_idx])
        res.doc_type = DOC_TYPES[key]
        res.found.add("doc_type")

    number, dated = None, None
    # 1) свои регистрационные данные: строки сразу после вида документа
    if type_idx is not None and not inline_title:
        service = []
        for line in lines[type_idx + 1 : type_idx + 8]:
            if not _is_service_line(line):
                break  # начался заголовок — дальше номера уже не регистрационные
            service.append(line)
        number, dated = _reg_data("\n".join(service))
        if number or dated:
            res.number_source = "own"

    # 2) гриф утверждения
    if not number and not dated:
        for i, line in enumerate(lines[: type_idx if type_idx is not None else len(lines)]):
            if _APPROVAL.search(line):
                block = [ln for ln in lines[i : i + 12] if ln][:6]  # в ячейке грифа строки через пустые
                block[0] = block[0][_APPROVAL.search(block[0]).start():]
                number, dated = _block_reg_data(block)
                if number or dated:
                    res.number_source = "approval"
                    break

    # 3) приложение к распорядительному документу
    if not number and not dated:
        for i, line in enumerate(lines[:15]):
            if m := _PARENT_REF.search(line):
                block = "\n".join(lines[i : i + 4])[m.start():]
                number, dated = _reg_data(block)
                if number or dated:
                    res.number_source = "parent"
                    if res.doc_type is None:
                        res.doc_type = _PARENT_TYPES[m.group(1).lower()]
                        res.found.add("doc_type")
                    break

    if number:
        res.doc_number = number
        res.found.add("doc_number")
    if dated:
        res.doc_date, res.doc_date_precision = dated
        res.found.add("doc_date")

    if type_idx is not None and (t := _title_after(lines, type_idx + 1, inline_title)):
        res.title = t
        res.found.add("title")
    return res
