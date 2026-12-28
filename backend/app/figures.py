"""Картинки рисунков (table_v1.2, page.figures): storage/figures/<key>/<id>.png.

key — документ (figure_key от source_key), id — id рисунка от OCR. Повторная загрузка документа
и его новая версия (тот же source_key) заменяют папку целиком: картинки не копятся.
Отдаёт их сервер: GET /api/v1/figures/<key>/<id>.png (app/api/documents.py).
"""

import hashlib
import re
import shutil
from pathlib import Path

from app.b1_core.models import InputDocument

_KEY = re.compile(r"[0-9a-f]{16,64}")
_ID = re.compile(r"[\w-]{1,64}")


def figure_key(source_key: str | None) -> str:
    """Скан от OCR («sha256:<hex>») — sha256 исходника; иначе — хеш ключа (имени файла)."""
    key = source_key or ""
    if key.startswith("sha256:") and _KEY.fullmatch(key[7:]):
        return key[7:]
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:40]


def save_figures(doc: InputDocument, root: Path) -> int:
    """Записать PNG рисунков документа вместо прежних; сколько записано."""
    folder = root / figure_key(doc.source_key)
    if folder.exists():
        shutil.rmtree(folder)
    saved = 0
    for page in doc.pages:
        for f in page.figures:
            if f.image and _ID.fullmatch(f.id):
                folder.mkdir(parents=True, exist_ok=True)
                (folder / f"{f.id}.png").write_bytes(f.image)
                saved += 1
    return saved


def figure_path(root: Path, key: str, figure_id: str) -> Path | None:
    """Файл картинки или None (нет такого, или ключ/id не похожи на наши — без выхода из папки)."""
    if not (_KEY.fullmatch(key) and _ID.fullmatch(figure_id)):
        return None
    path = root / key / f"{figure_id}.png"
    return path if path.is_file() else None


_NUMBER = re.compile(r"^\s*рис(?:унок|\.)\s*([А-ЯЁA-Z]?\.?\s?\d+(?:[.\-]\d+)*)", re.IGNORECASE)


def figure_number(caption: str | None) -> str | None:
    """«Рисунок В.1 – Форма карты заказа» → «В.1»; без номера или без подписи — None."""
    m = _NUMBER.match(caption or "")
    return m.group(1).replace(" ", "") if m else None
