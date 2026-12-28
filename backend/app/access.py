"""Выбор режима по проверенному ФИО после расшифровки серверного токена 1С."""

import unicodedata

WEB_GUEST_FIO = "Гость веб-интерфейса"


def normalize_fio(fio: str | None) -> str:
    return " ".join(unicodedata.normalize("NFC", fio or "").casefold().replace("ё", "е").split())


def has_no_borders_access(fio: str | None, allowed_fios: list[str]) -> bool:
    name = normalize_fio(fio)
    # Гостевой фронтенд всегда остаётся в режиме документов, даже при ошибке в списке.
    if not name or name == normalize_fio(WEB_GUEST_FIO):
        return False
    return any(name == normalize_fio(allowed) for allowed in allowed_fios)
