"""Телефонный справочник: распознанная таблица → одна запись на человека или общий контакт.

Применяется только при узнаваемой шапке: ФИО и телефон/номер; должность необязательна.
Восстанавливает явные границы частей ФИО. Телефоны берутся из той же строки.
"""

import logging
import re
from dataclasses import dataclass

from app.b1_core.models import DirectoryEntry
from app.b5_chunking.table_parser import Table

log = logging.getLogger(__name__)


def name_tokens(text: str) -> list[str]:
    """Точное сопоставление слов: регистр и ё/е нормализованы, окончания не угадываются."""
    return re.findall(r"[а-яa-z]+(?:[-‐‑–—][а-яa-z]+)*", text.casefold().replace("ё", "е"))


def surname_key(full_name: str) -> str:
    tokens = name_tokens(full_name)
    return tokens[0] if tokens else ""


def contact_tokens(label: str) -> list[str]:
    """Слова названия без предлогов: «При пожаре» ищется по «пожаре», но не по «при»."""
    prepositions = {"при", "в", "во", "на", "по", "и", "для", "с", "со", "к", "ко", "о", "об"}
    return list(dict.fromkeys(word for word in name_tokens(label) if word not in prepositions))


def _field(label: str) -> str | None:
    label = re.sub(r"[^а-яa-z]", "", label.casefold().replace("ё", "е"))
    if label.startswith("фио") or label in {"фамилияимяотчество", "fullname"}:
        return "full_name"
    if label.startswith(("должност", "професси")) or label == "profession":
        return "profession"
    if label in {"отдел", "подразделение", "department"}:
        return "department"
    generic = {"номер", "номертелефона", "основнойномер", "контактныйномер", "number"}
    if "тел" in label or "phone" in label or "номер" in label or label in generic:
        if any(word in label for word in ("запас", "резерв", "дополнитель", "backup")):
            return "backup_phone_number"
        if "ip" in label or "айпи" in label:
            return "IP_phone_number"
        if "аналог" in label or "analog" in label:
            return "analog_phone_number"
        if "город" in label or "city" in label:
            return "city_phone_number"
        # OCR may insert a stray symbol into «Номер телефона» (e.g. «Номер |Р телефона»).
        # After punctuation removal that becomes «номерртелефона»; keep it as the main number.
        if (label in generic or label.startswith("номер") and "тел" in label
                or label in {"телефон", "основнойтелефон", "контактныйтелефон", "phone", "phonenumber"}):
            return "phone_number"
    return None


def directory_columns(header: list[str]) -> dict[str, int] | None:
    columns: dict[str, int] = {}
    for i, label in enumerate(header):
        field = _field(label)
        if field:
            if field in columns:
                return None
            columns[field] = i
    if "full_name" not in columns or not any("phone" in k for k in columns):
        return None
    return columns


_DEPARTMENT = re.compile(r"\b(?:отдел\w*|управлени\w*|служб\w*|департамент\w*|сектор\w*|"
                         r"групп\w*|бюро|лаборатори\w*|цех\w*|центр\w*|дирекци\w*|"
                         r"участ\w*|канцеляр\w*|при[её]мн\w*)\b", re.IGNORECASE)
_CAPITALIZED_NAME = r"[А-ЯЁ][а-яё]+(?:[-‐‑–—][А-ЯЁа-яё][а-яё]+)*"
_FULL_NAME = re.compile(rf"({_CAPITALIZED_NAME})\s*({_CAPITALIZED_NAME})\s*({_CAPITALIZED_NAME})")
_NAME_WITH_INITIALS = re.compile(rf"({_CAPITALIZED_NAME})\s*([А-ЯЁ]\.)\s*([А-ЯЁ]\.)")


def _restore_name_spacing(value: str) -> str:
    """Используем заглавные буквы вместе с формой отчества или точками инициалов."""
    value = " ".join(value.split())
    if match := _NAME_WITH_INITIALS.fullmatch(value):
        return " ".join(match.groups())
    if len(value.split()) < 3 and (match := _FULL_NAME.fullmatch(value)):
        if match[3].casefold().endswith(("ич", "овна", "евна", "ична")):
            return " ".join(match.groups())
    return value


def _person_name(name: str) -> bool:
    """Консервативное распознавание ФИО; остальные подписи с телефонами — общие контакты."""
    words = re.findall(r"[А-ЯЁа-яёA-Za-z]+(?:[-‐‑–—][А-ЯЁа-яёA-Za-z]+)*", name)
    if (not 2 <= len(words) <= 4 or re.search(r"[\d;/]", name) or _DEPARTMENT.search(name)
            or re.match(r"^(?:при\s|в\s+случае\s)", name, re.IGNORECASE)):
        return False
    return (all(word[0].isupper() for word in words)
            or len(words) >= 3 and words[-1].casefold().endswith(("ич", "на", "оглы", "кызы")))


def _department(row: list[str], name_col: int) -> str | None:
    """A sole text cell (possibly expanded colspan) scopes subsequent employees.

    A name-only or phone-only row remains an employee/ambiguous row, never a new
    department. Other values are not carried between people.
    """
    values = list(dict.fromkeys(value.strip() for value in row if value.strip()))
    if len(values) != 1 or not any(ch.isalpha() for ch in values[0]):
        return None
    text = values[0]
    if row[name_col].strip() != text and not _DEPARTMENT.search(text):
        return None
    # Distinguish a sparse employee name from a department heading.
    name = _restore_name_spacing(text) if row[name_col].strip() == text else text
    words = re.findall(r"[А-ЯЁа-яёA-Za-z]+(?:[-‐‑–—][А-ЯЁа-яёA-Za-z]+)*", name)
    person = (2 <= len(words) <= 4 and (all(word[0].isupper() for word in words)
              or (len(words) >= 3 and words[-1].casefold().endswith(('ич', 'на', 'оглы', 'кызы'))))
              and not _DEPARTMENT.search(text))
    if person and row[name_col].strip() == text:
        return None
    return text


@dataclass
class DirectoryRow:
    row: int  # строка тела таблицы, 1-based
    page: int
    entry: DirectoryEntry | None
    department: str | None = None  # also retained on an unparsed row
    page_end: int = 0


def directory_rows(table: Table, *, trace: bool = False) -> list[DirectoryRow] | None:
    """None — не справочник. Each person/contact gets its own department + phones.

    Ambiguous rows are returned with entry=None for a raw table fallback; they do
    not discard the valid people before or after them.
    """
    columns = directory_columns(table.header)
    if columns is None:
        if trace:
            log.info("Справочник: шапка таблицы не распознана: %r", table.header)
        return None
    if trace:
        log.info("Справочник: распознана шапка %r → колонки %s; строк тела: %d",
                 table.header, columns, len(table.body))
    rows: list[DirectoryRow] = []
    department = None
    for i, row in enumerate(table.body):
        if not any(row):
            if trace:
                log.info("Справочник: строка %d пропущена (пустая)", i + 1)
            continue
        # Повтор шапки внутри таблицы (например, HTML после конвертации).
        if all(_field(row[col]) == field for field, col in columns.items()):
            if trace:
                log.info("Справочник: строка %d пропущена (повтор шапки): %r", i + 1, row)
            continue
        heading = _department(row, columns['full_name'])
        if heading or (i in table.groups and len({v for v in row if v}) > 1):
            department = table.groups.get(i, heading)
            if trace:
                log.info("Справочник: строка %d — заголовок подразделения %r", i + 1, department)
            continue
        values = {field: row[col].strip() or None for field, col in columns.items()}
        name = _restore_name_spacing(values["full_name"] or "") or None
        values["full_name"] = name
        # Одна ячейка может содержать несколько людей: автоматически не разделяем.
        page = table.row_pages[i] if i < len(table.row_pages) else 0
        page_end = table.row_page_ends[i] if i < len(table.row_page_ends) else page
        has_phone = any(value and re.search(r"\d", value) for field, value in values.items() if "phone" in field)
        shared = bool(name and name_tokens(name) and not re.search(r"[;/]", name)
                      and has_phone and not _person_name(name))
        if not name or (not shared and (not 2 <= len(name_tokens(name)) <= 4 or re.search(r"[\d;/]", name))):
            log.warning("Справочник: неоднозначная строка %s; сохраняю её отдельным табличным фрагментом", i + 1)
            if trace:
                log.info("Справочник: строка %d → отдельный табличный чанк; исходные ячейки %r", i + 1, row)
            rows.append(DirectoryRow(i + 1, page, None, department, page_end))
            continue
        own_department = values.pop('department', None)
        if shared:
            values["contact_name"] = values.pop("full_name")
            if values.get("profession") in {"-", "–", "—"}:
                values["profession"] = None
        entry = DirectoryEntry(**values, department=own_department or department)
        if trace:
            log.info("Справочник: строка %d → запись (%s), страницы %s–%s\n%s",
                     i + 1, "общий контакт" if shared else "сотрудник", page, page_end,
                     entry_text(entry))
        rows.append(DirectoryRow(i + 1, page, entry, entry.department, page_end))
    return rows or None


def entry_text(entry: DirectoryEntry) -> str:
    labels = {"department": "Подразделение", "full_name": "ФИО", "contact_name": "Контакт", "profession": "Должность",
              "phone_number": "Номер", "backup_phone_number": "Запасной номер",
              "IP_phone_number": "IP-телефон", "analog_phone_number": "Аналоговый телефон",
              "city_phone_number": "Городской телефон"}
    return "\n".join(f"{label}: {getattr(entry, key)}" for key, label in labels.items()
                     if getattr(entry, key))
