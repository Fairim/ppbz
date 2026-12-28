"""Загрузка проверенных документов OCR исключительно из storage/verified.

    python -m app.ocr_import ПАПКА... [--no-llm] [--no-index]

Путь — проект OCR, его storage, storage/verified, подпапка или JSON внутри verified.
storage/rag, ocr_raw, editor.json и submitted.json как содержимое не импортируются.
NNN.tables.json содержит исправленный текст, таблицы и рисунки; время проверки берётся
из NNN.submitted.json рядом. Имена исходников — из storage/meta, если он доступен.

Картинки рисунков внутри verified включаются в копию JSON как data URI; внешних путей
в импортированной копии не остаётся. Исходные файлы OCR не изменяются.

Один документ (source_sha256) в нескольких местах — берётся проверенный позже (verified_at).
Выход OCR без проверки пропускается. Файлы копируются в storage/verified/ocr (контейнер видит только
storage/) и загружаются, как app.ingest. Файл, уже лежащий там с более поздней проверкой, не
заменяется: невыверенный выход OCR не затирает проверенный документ со склейки.
"""

import argparse
import base64
import hashlib
import json
import logging
import time
from datetime import datetime
from pathlib import Path

from app.config import get_settings
from app.ingest import ingest_files
from app.ocr_verified import NEVER, rag_files, read_document, verified_at
from app.rag.index import ChunkIndex

log = logging.getLogger("ocr_import")


def _head(path: Path) -> tuple[str, datetime]:
    """(source_sha256 или имя файла, verified_at) — без разбора страниц."""
    try:
        data = read_document(path)
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        log.warning("%s: не подходит для импорта: %s", path, exc)
        return path.name, NEVER
    if not isinstance(data, dict):
        return path.name, NEVER
    return str(data.get("source_sha256") or path.name), verified_at(data.get("verified_at"))


def select(paths: list[Path]) -> list[Path]:
    """Только проверенные: по документу — самая поздняя проверка (при равенстве — первый)."""
    best: dict[str, tuple[datetime, Path]] = {}
    for p in paths:
        key, when = _head(p)
        if when == NEVER:
            log.info("%s: пропущен — нет корректного проверенного документа", p)
            continue
        if key not in best or when > best[key][0]:
            best[key] = (when, p)
    return [p for _, p in best.values()]


def copy_in(files: list[Path], dst_dir: Path) -> list[Path]:
    """Materialize corrected JSON with stable names; preserve a newer verified version."""
    dst_dir.mkdir(parents=True, exist_ok=True)
    out = []
    for f in files:
        data = read_document(f)
        # Internal OCR runs are all named 001.tables.json. Key by source identity,
        # retaining the original source_file inside JSON for citations and UI.
        key = hashlib.sha256(str(data["source_sha256"]).encode()).hexdigest()
        dst = dst_dir / ("ocr_" + key + ".json")
        if dst.is_file() and dst.resolve() != f.resolve():
            (_, have), (_, new) = _head(dst), _head(f)
            if have > new:
                log.info("%s: оставлен проверенный %s (новый файл — %s)", data['source_file'], have.isoformat(),
                         new.isoformat() if new != NEVER else "без проверки")
                out.append(dst)
                continue
        if dst.resolve() != f.resolve():
            embed_figures(data, f.parent)
            tmp = dst.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            tmp.replace(dst)
        out.append(dst)
    return out


def embed_figures(data: dict, base: Path) -> None:
    """Make the copied JSON self-contained; external files must stay under verified."""
    from app.ocr_verified import verified_root

    root = verified_root(base)
    for page in data["pages"]:
        for figure in page.get("figures") or []:
            rel = figure.pop("image_path", None)
            if not rel:
                continue
            image = (base / rel).resolve()
            if root and image.is_relative_to(root) and image.is_file():
                figure["image"] = "data:image/png;base64," + base64.b64encode(image.read_bytes()).decode()
            else:
                raise ValueError(f"Рисунок отсутствует или находится вне storage/verified: {rel}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("paths", nargs="+", type=Path)
    parser.add_argument("--no-llm", action="store_true", help="не использовать LLM для реквизитов")
    parser.add_argument("--no-index", action="store_true", help="только meta и chunks, без Qdrant")
    parser.add_argument("--directory", action="store_true", help="справочник: нераспознанные таблицы делить по строкам")
    parser.add_argument("--workers", type=int, default=None,
                        help="документов одновременно; по умолчанию RAG_INGEST_WORKERS или OLLAMA_NUM_PARALLEL")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    found = [f for p in args.paths for f in rag_files(p)]
    if not found:
        raise SystemExit("нет документов в storage/verified: " + ", ".join(map(str, args.paths)))
    selected = select(found)
    if not selected:
        raise SystemExit("нет верифицированных JSON для RAG (нужен корректный verified_at): "
                         + ", ".join(map(str, args.paths)))
    settings = get_settings()
    if args.directory:
        settings = settings.model_copy(update={"directory_mode": True})
    files = copy_in(selected, settings.verified_dir / "ocr")
    log.info("документов: %d (файлов найдено %d)", len(files), len(found))

    index = None
    if not args.no_index:
        index = ChunkIndex(settings)
        index.ensure_collection()
    started = time.monotonic()
    failed = ingest_files(files, settings, index, use_llm=not args.no_llm,
                          workers=args.workers or settings.ingest_threads)
    log.info("Готово: %d файлов, ошибок %d, %.1f с", len(files), failed, time.monotonic() - started)
    if failed:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
