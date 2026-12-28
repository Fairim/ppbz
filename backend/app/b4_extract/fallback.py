"""Реквизиты документа без титульной страницы (выход OCR — часто фрагмент из середины документа).

Чем заменяются шапка и заголовок, когда regex по первым страницам ничего не нашёл:
1. обозначение (шифр) документа — «СТО 4.2-07-2012», «ГОСТ Р 7.0.97-2016», «ТУ 6365-001-…»:
   из колонтитула (page.header) или из строки, с которой начинаются несколько страниц
   (колонтитул, который OCR не отделил от текста); ссылки в тексте («методом … ГОСТ 20465») не берутся;
2. заголовок и организация — из строк колонтитула («Система менеджмента качества …», «АО «Ромашка»»);
3. вид документа — по шифру, по ссылке приложения («Приложение 9 к Инструкции по делопроизводству»),
   по самоссылке в тексте («настоящих ТУ», «настоящего Положения»);
4. запасной заголовок — заголовок исходника от OCR (source_title) или имя исходного файла,
   если это имя, а не хеш («a148d5f672c3….pdf»).
"""

import re
from collections import Counter
from pathlib import PurePath

from app.b1_core.normalizer import collapse_spaces, normalize_doc_number, normalize_text

# Вид документа по виду обозначения
CODE_TYPES = {
    "СТО": "Стандарт организации",
    "ГОСТ": "Стандарт",
    "ОСТ": "Отраслевой стандарт",
    "ТУ": "Технические условия",
    "РД": "Руководящий документ",
    "СП": "Свод правил",
    "СНиП": "Строительные нормы и правила",
    "СанПиН": "Санитарные правила и нормы",
    "МУК": "Методические указания",
    "МУ": "Методические указания",
    "МР": "Методические рекомендации",
    "ПБ": "Правила безопасности",
    "ТИ": "Технологическая инструкция",
}
STANDARD_TYPES = {*CODE_TYPES.values(), "Стандарт"}

# Префикс: вид (+ Р/РВ/В, ИСО/МЭК у ГОСТ, + до трёх аббревиатур организации: «СТО СГАУ», «СТО СМК ПСН»)
_PREFIX = (r"(?<![А-ЯЁA-Za-zа-яё])(?P<kind>" + "|".join(CODE_TYPES) + r")"
           r"(?P<rest>(?:\s?(?:Р\s?В|РВ|Р|В)(?![А-ЯЁа-яё]))?(?:\s(?:ИСО|МЭК|ISO|IEC|EN)(?:/(?:МЭК|IEC))?)?"
           r"(?:\s[А-ЯЁ][А-ЯЁа-яё]{1,9}){0,3})")
# Номер: «4.2-07-2012», «02068410-004-2007», «14-3Р-55-2001»; OCR ставит пробел у дефиса: «4.2-07- 2012»
_NUMBER = r"\s?(?P<num>\d[\dА-ЯЁ.]*(?:\s?[-–—/]\s?\d[\dА-ЯЁ.]*)*)(?<![.])"
_CODE = re.compile(_PREFIX + _NUMBER)
# Явная подпись шифра в колонтитуле: «Шифр документа: СМК.СТО.ОП8-010-2017»
_CODE_LABEL = re.compile(r"(?:Шифр|Обозначение)(?:\s+документа)?\s*:\s*(\S*\d\S*?(?:-\s\d\S*)?)(?=\s|$)", re.IGNORECASE)
# Латиница, похожая на кириллицу (OCR: «CTO1.701-2010», «CMK.CTO»)
_LOOKALIKE = str.maketrans("ABCEHKMOPTXY", "АВСЕНКМОРТХУ")


def _fix_latin(line: str) -> str:
    """Аббревиатуры из латинских двойников кириллицы («CTO», «CMK») → кириллица; длина строки та же."""
    return re.sub(r"(?<![A-Za-z])[A-Z]{2,}(?![a-z])",
                  lambda m: m.group().translate(_LOOKALIKE) if set(m.group()) <= set("ABCEHKMOPTXY")
                  else m.group(), line)


def find_codes(line: str) -> list[tuple[int, int, str | None, str]]:
    """Обозначения в строке: (начало, конец, вид документа или None, обозначение «СТО 4.2-07-2012»)."""
    line = _fix_latin(line)
    found = []
    for m in _CODE_LABEL.finditer(line):
        code = normalize_doc_number(m.group(1))
        kind = next((CODE_TYPES[k] for k in CODE_TYPES if re.search(rf"(?<![А-ЯЁ]){k}(?![а-яё])", code)), None)
        found.append((m.start(), m.end(), kind, code))
    if found:
        return found
    for m in _CODE.finditer(line):
        num = m.group("num")
        if len(re.sub(r"\D", "", num)) < 2:
            continue  # «СП 5», «ТУ 1» — не шифр
        code = collapse_spaces(f"{m.group('kind')}{m.group('rest')} {normalize_doc_number(num)}")
        found.append((m.start(), m.end(), CODE_TYPES[m.group("kind")], code))
    return found


def _lines(text: str) -> list[str]:
    return [ln.strip() for ln in re.split(r"\n| \| ", text or "") if ln.strip()]


def own_code(headers: list[str], pages_text: list[str]) -> tuple[str | None, str] | None:
    """(вид, обозначение) самого документа: самое частое обозначение в колонтитулах; иначе — обозначение,
    с которого начинаются строки на двух и более страницах (колонтитул в тексте страницы), или
    отдельная строка в начале документа (титульный лист: «ТУ 6365-001-12345678-2020»)."""
    votes: Counter[tuple[str | None, str]] = Counter()
    for h in headers:
        for line in _lines(h):
            if codes := find_codes(line):
                votes[codes[0][2:]] += 1
                break
    if votes:
        return votes.most_common(1)[0][0]
    pages_with: Counter[tuple[str | None, str]] = Counter()
    alone = None
    for n, text in enumerate(pages_text):
        seen = set()
        for i, line in enumerate(_lines(text)):
            codes = find_codes(line)
            if not codes or codes[0][0] > 2:
                continue  # обозначение не в начале строки — ссылка в тексте
            start, end, *key = codes[0]
            seen.add(tuple(key))
            if alone is None and n == 0 and i < 15 and len(line) - (end - start) <= 3:
                alone = tuple(key)  # строка — одно обозначение, в начале первой страницы
        pages_with.update(seen)
    best = pages_with.most_common(1)
    if best and best[0][1] >= 2:
        return best[0][0]
    return alone


# ---------- колонтитул: заголовок и организация ----------

_ORG = re.compile(
    r"^(?:(?:ООО|ОАО|ЗАО|ПАО|АО|НАО|ФГУП|ГУП|МУП|ФГБОУ|ФГАОУ|ФГБУ|ФГАУ|ГБОУ|ГАОУ|ГБУ|ГАУ|ГКУ|МБОУ|МАОУ|"
    r"МБДОУ|МАДОУ|МКОУ|МБУ|МАУ|КГБПОУ|ГБПОУ|ГАПОУ|АНО|НИУ)(?![А-ЯЁа-яё])|"
    r"(?:Министерство|Администрация|Федеральн\w+|Акционерное|Общество)\s)"
)
# Служебные строки колонтитула и штампа: страница, лист, подписи, подразделение
_SERVICE = re.compile(
    r"^(?:Стр(?:аница)?\.?|Лист(?:ов)?|Изм\.?|Подп\.?|Дата|Разраб|Пров|Утв|Н\.\s?контр|Подразделение|Шифр|"
    r"Обозначение|Редакция|Версия|Экз)(?![а-яё])|^\d+(?:\s+из\s+\d+)?$",
    re.IGNORECASE,
)
_TYPE_WORDS = re.compile(r"^(?:стандарт\s+организации|(?:национальный|межгосударственный)\s+стандарт)",
                         re.IGNORECASE)
_PAGE_NO = re.compile(r"\s*(?:Стр(?:аница)?\.?|Лист)\s*\d+(?:\s*из\s*\d+)?\s*$", re.IGNORECASE)


def _plain(line: str) -> bool:
    """Строка — текст, а не мусор OCR: не меньше трёх слов из 3+ букв, и они — большая часть строки."""
    words = re.findall(r"[А-ЯЁа-яё]{3,}", line)
    return len(words) >= 3 and sum(map(len, words)) >= 0.6 * len(line)


def _first_words(line: str) -> str:
    return " ".join(re.findall(r"[а-яё]{3,}", line.lower())[:3])


def header_title_org(headers: list[str]) -> tuple[str | None, str | None]:
    """(заголовок, организация) из колонтитулов: самая частая содержательная строка без шифра и номера
    страницы; строка, начинающаяся с ОПФ («АО «Ромашка»», «ФГБОУ ВО …»), — организация."""
    titles: Counter[str] = Counter()
    orgs: Counter[str] = Counter()
    for h in headers:
        for line in _lines(normalize_text(h)):
            if codes := find_codes(line):  # «СТО 02-2024 Положение об оплате труда» — заголовок рядом с шифром
                start, end = codes[0][:2]
                line = f"{line[:start]} {line[end:]}".strip(" |-–—:.")
            line = _PAGE_NO.sub("", line).strip()
            if not line or _SERVICE.match(line) or _TYPE_WORDS.match(line):
                continue
            if _ORG.match(line):
                orgs[line] += 1
            elif _plain(line):
                titles[line] += 1
    title = None
    if titles:
        # Варианты одной строки с ошибками OCR на разных страницах — голосуем по первым словам
        groups = Counter()
        for line, n in titles.items():
            groups[_first_words(line)] += n
        top = groups.most_common(1)[0][0]
        title = max((ln for ln in titles if _first_words(ln) == top), key=titles.__getitem__)
    return title, (orgs.most_common(1)[0][0] if orgs else None)


# ---------- вид документа по тексту ----------

_SELF_KINDS = [  # (начало слова после «настоящ…», вид)
    (r"ТУ\b", "Технические условия"), (r"техническ\w*\s+услови", "Технические условия"),
    (r"стандарт\w*\s+организации", "Стандарт организации"), (r"стандарт", "Стандарт"),
    (r"положени", "Положение"), (r"инструкци", "Инструкция"), (r"регламент", "Регламент"),
    (r"порядо?к", "Порядок"), (r"правил", "Правила"), (r"методик", "Методика"),
    (r"методическ\w*\s+указани", "Методические указания"),
    (r"методическ\w*\s+рекомендаци", "Методические рекомендации"),
    (r"приказ", "Приказ"), (r"постановлени", "Постановление"), (r"распоряжени", "Распоряжение"),
]
_SELF_REF = re.compile(r"\b[Нн]астоящ(?:ий|его|ему|им|ем|ая|ей|ую|ее|ие|их|ими)\s+"
                       r"(ТУ\b|[А-ЯЁа-яё]+(?:\s+(?:организации|услови\w*|указани\w*|рекомендаци\w*))?)")


def self_reference_type(text: str) -> str | None:
    """Вид документа по самоссылкам: самый частый из «настоящ… <вид>» во всём тексте."""
    votes: Counter[str] = Counter()
    for m in _SELF_REF.finditer(text):
        word = m.group(1)
        kind = next((k for p, k in _SELF_KINDS if re.match(p, word if p.startswith("ТУ") else word.lower())), None)
        if kind:
            votes[kind] += 1
    return votes.most_common(1)[0][0] if votes else None


# «Приложение 9 к Инструкции по делопроизводству», «Приложение 2 к Положению»
_PARENT_DOC = re.compile(
    r"\bк\s+(Инструкции|Положению|Регламенту|Порядку|Правилам|Методике|Стандарту)(?![а-яё])\s*(.*)$",
    re.IGNORECASE)
_PARENT_KINDS = {"инструкции": "Инструкция", "положению": "Положение", "регламенту": "Регламент",
                 "порядку": "Порядок", "правилам": "Правила", "методике": "Методика", "стандарту": "Стандарт"}


def parent_document(header: str) -> tuple[str, str | None] | None:
    """Приложение к документу в начале фрагмента: (вид, заголовок «По делопроизводству» или None)."""
    for line in _lines(header)[:15]:
        m = _PARENT_DOC.search(line)
        if m and re.search(r"приложени", line[: m.start()], re.IGNORECASE):
            rest = m.group(2).strip(" .,;")
            title = rest if re.match(r"(?:о|об|обо|по|на)\s", rest, re.IGNORECASE) and len(rest) >= 8 else None
            return _PARENT_KINDS[m.group(1).lower()], title
    return None


# ---------- запасной заголовок: имя исходника ----------

_GENERIC = {"scan", "скан", "сканирование", "document", "документ", "doc", "file", "файл", "image", "img",
            "page", "untitled", "новый", "copy", "копия", "pdf", "docx", "microsoft", "word", "без", "имени"}


def name_title(name: str | None) -> str | None:
    """Имя файла или заголовок исходника → заголовок, если в нём есть слова: не хеш, не «scan_0001»."""
    if not name or not name.strip():
        return None
    name = re.sub(r"^Microsoft\s+Word\s*-\s*", "", name.strip(), flags=re.IGNORECASE)
    stem = PurePath(name).stem if re.search(r"\.[A-Za-z][A-Za-z0-9]{1,4}$", name) else name
    stem = re.sub(r"_[0-9a-f]{8}$", "", stem)  # «<имя>_<8 знаков source_id>» — имя JSON от OCR
    text = collapse_spaces(stem.replace("_", " "))
    words = [w for w in re.findall(r"[A-Za-zА-ЯЁа-яё]{3,}", text) if w.lower() not in _GENERIC]
    # хеш вида «a148d5f672c3bb88…» тоже даёт «слова» из букв a–f: их не считаем
    words = [w for w in words if not re.fullmatch(r"[a-fA-F]+", w)]
    if len(words) < 2:
        return None
    return text[:1].upper() + text[1:]


def is_cyrillic(text: str) -> bool:
    return bool(re.search(r"[А-ЯЁа-яё]", text))
