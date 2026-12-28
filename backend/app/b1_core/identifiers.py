"""Стабильные идентификаторы UUIDv5 (доработки №2, №10 ТЗ).

Точные формулы ключей в ТЗ не приведены — при уточнении менять только здесь.
"""

import hashlib
import uuid
from datetime import date

NS_DOC = uuid.UUID("2a1b3c4d-5e6f-47a8-99aa-bbccddeeff00")
NS_CHUNK = uuid.UUID("3b2c4d5e-6f70-48b9-aabb-ccddeeff0011")


def content_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def make_doc_id(
    doc_type: str | None, doc_number: str | None, doc_date: date | None, source_sha256: str
) -> str:
    # Без номера или даты реквизиты не уникальны — привязываемся к исходному файлу.
    if doc_type and doc_number and doc_date:
        key = f"{doc_type.upper()}|{doc_number}|{doc_date.isoformat()}"
    else:
        key = f"sha256:{source_sha256}"
    return str(uuid.uuid5(NS_DOC, key))


def make_chunk_id(doc_id: str, point_ref: str, occurrence: int = 0) -> str:
    """occurrence — номер повтора point_ref в документе (нумерация в приложениях может повторяться).

    Не зависит от текста: исправление опечатки в пункте даёт upsert того же chunk_id,
    а вставка нового пункта не сдвигает идентификаторы остальных.
    """
    return str(uuid.uuid5(NS_CHUNK, f"{doc_id}|{point_ref}|{occurrence}"))
