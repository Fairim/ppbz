"""Загрузка документов: verified JSON → meta → chunks.jsonl → Qdrant.

    python -m app.ingest storage/verified/            # инкрементально
    python -m app.ingest storage/verified/ --reindex  # пересоздать коллекцию
    python -m app.ingest doc.json --no-llm            # реквизиты только regex
    python -m app.ingest storage/verified/ --workers 4  # документов одновременно

Параллельно: чтение файла, реквизиты через LLM (главное время) и нарезка — в потоках;
эмбеддинги, Qdrant и запись на диск — по одному документу в основном потоке (модель на GPU одна).
Документов одновременно — RAG_INGEST_WORKERS, по умолчанию OLLAMA_NUM_PARALLEL (сколько запросов
Ollama обрабатывает сразу). Запросов к LLM одновременно — не больше OLLAMA_NUM_PARALLEL в любом случае.

Форматы входа (JSON постранично, Markdown, текст) — см. app/loader.py.
"""

import argparse
import json
import logging
import shutil
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path

from app.b1_core.identifiers import content_hash
from app.b1_core.models import Chunk, DocMeta, InputDocument
from app.b4_extract.extractor import extract_meta, save_meta
from app.b5_chunking.chunker import chunk_document
from app.config import Settings, get_settings
from app.figures import save_figures
from app.loader import SUFFIXES, load_document
from app.rag.embeddings import Embedder, get_embedder
from app.rag.index import ChunkIndex

log = logging.getLogger("ingest")


@dataclass
class SyncStats:
    embedded: int = 0
    payload_only: int = 0
    deleted: int = 0


def save_chunks(chunks: list[Chunk], chunks_dir: Path, doc_id: str) -> Path:
    path = chunks_dir / doc_id / "chunks.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        for c in chunks:
            f.write(json.dumps(c.model_dump(mode="json"), ensure_ascii=False) + "\n")
    return path


def sync_index(chunks: list[Chunk], source_key: str | None, source_file: str, index: ChunkIndex,
               embedder: Embedder) -> SyncStats:
    """Приводит индекс к новому набору чанков файла: эмбеддинги считаются только для чанков, у которых
    изменился текст эмбеддинга (сам текст или реквизиты в контекстном заголовке)."""
    existing = index.hashes_for_source(source_key, source_file)
    new_ids = {c.chunk_id for c in chunks}
    to_embed = [c for c in chunks if existing.get(c.chunk_id, (None, None))[1] != content_hash(c.embed_text())]
    embed_ids = {c.chunk_id for c in to_embed}
    unchanged = [c for c in chunks if c.chunk_id not in embed_ids]

    index.upsert(to_embed, embedder.embed([c.embed_text() for c in to_embed]))
    index.update_payload(unchanged)
    # Исчезнувшие чанки, а также чанки старого doc_id (если реквизиты файла изменились)
    stale = [cid for cid in existing if cid not in new_ids]
    index.delete(stale)
    return SyncStats(len(to_embed), len(unchanged), len(stale))


def same_source(record: dict, source_key: str | None, source_file: str) -> bool:
    """Чанк или карточка того же документа: по source_key; записанные до него — по имени файла."""
    if source_key is not None and record.get("source_key"):
        return record["source_key"] == source_key
    return record.get("source_file") == source_file


def drop_stale_chunks(source_key: str | None, source_file: str, doc_id: str, chunks_dir: Path) -> None:
    """Реквизиты файла изменились → doc_id новый; чанки под старым doc_id больше не нужны."""
    for path in chunks_dir.glob("*/chunks.jsonl"):
        if path.parent.name == doc_id:
            continue
        first = path.open(encoding="utf-8").readline()
        if first and same_source(json.loads(first), source_key, source_file):
            shutil.rmtree(path.parent)


@dataclass
class Prepared:
    path: Path
    doc: InputDocument
    meta: DocMeta
    chunks: list[Chunk]


def prepare_file(path: Path, settings: Settings, use_llm: bool, *, trace_chunking: bool = False) -> Prepared:
    """Без записи на диск и в индекс — можно в нескольких потоках."""
    doc = load_document(path)
    meta = extract_meta(doc, settings, use_llm=use_llm)
    chunks = chunk_document(doc, meta, settings.chunk_target, settings.chunk_hard_limit,
                            settings.title_limit, settings.chunk_table_limit,
                            directory_mode=settings.directory_mode, trace_directory=trace_chunking)
    return Prepared(path, doc, meta, chunks)


def store_file(p: Prepared, settings: Settings, index: ChunkIndex | None) -> None:
    """Запись на диск и в индекс — по одному документу."""
    doc, meta, chunks = p.doc, p.meta, p.chunks
    figures = save_figures(doc, settings.figures_dir)  # картинки рисунков — вместо прежних этого документа
    path_meta = save_meta(meta, settings.meta_dir)
    path_meta.touch()  # самая свежая карточка файла — для реестра (Catalog)
    drop_stale_chunks(doc.source_key, doc.source_file, meta.doc_id, settings.chunks_dir)
    save_chunks(chunks, settings.chunks_dir, meta.doc_id)
    msg = f"{p.path.name}: {meta.doc_type} № {meta.doc_number} от {meta.doc_date} → {len(chunks)} чанков"
    if figures:
        msg += f", рисунков с картинкой {figures}"
    if index is not None:
        stats = sync_index(chunks, doc.source_key, doc.source_file, index, get_embedder())
        msg += f" (эмбеддинг {stats.embedded}, без изменений {stats.payload_only}, удалено {stats.deleted})"
    log.info(msg)


def ingest_file(path: Path, settings: Settings, index: ChunkIndex | None, use_llm: bool) -> None:
    store_file(prepare_file(path, settings, use_llm), settings, index)


def ingest_files(files: list[Path], settings: Settings, index: ChunkIndex | None, use_llm: bool,
                 workers: int = 1) -> int:
    """Загрузить файлы; workers документов готовятся одновременно. Возвращает число ошибок."""
    failed = 0
    if workers <= 1 or len(files) <= 1:
        for f in files:
            try:
                ingest_file(f, settings, index, use_llm)
            except Exception:
                failed += 1
                log.exception("Ошибка при обработке %s", f)
        return failed
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="ingest") as pool:
        futures = {pool.submit(prepare_file, f, settings, use_llm): f for f in files}
        for fut in as_completed(futures):  # готовые — сразу в индекс, пока остальные у LLM
            try:
                store_file(fut.result(), settings, index)
            except Exception:
                failed += 1
                log.exception("Ошибка при обработке %s", futures[fut])
    return failed


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("paths", nargs="+", type=Path)
    parser.add_argument("--reindex", action="store_true", help="пересоздать коллекцию Qdrant")
    parser.add_argument("--no-llm", action="store_true", help="не использовать LLM для реквизитов")
    parser.add_argument("--no-index", action="store_true", help="только meta и chunks, без Qdrant")
    parser.add_argument("--directory", action="store_true", help="справочник: нераспознанные таблицы делить по строкам")
    parser.add_argument("--trace-chunking", action="store_true",
                        help="подробно показать разбор одного файла; ничего не сохранять и не индексировать")
    parser.add_argument("--workers", type=int, default=None,
                        help="документов одновременно; по умолчанию RAG_INGEST_WORKERS или OLLAMA_NUM_PARALLEL")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    settings = get_settings()
    if args.directory:
        settings = settings.model_copy(update={"directory_mode": True})
    index = None
    if not args.no_index:
        index = ChunkIndex(settings)
        index.recreate() if args.reindex else index.ensure_collection()

    files = sorted(f for p in args.paths
                   for f in ([p] if p.is_file() else p.rglob("*"))
                   if f.is_file() and f.suffix.lower() in SUFFIXES)
    if args.trace_chunking:
        if len(files) != 1:
            parser.error("--trace-chunking требует ровно один файл (укажите путь к файлу, не папку с несколькими документами)")
        p = prepare_file(files[0], settings, use_llm=False, trace_chunking=True)
        log.info("Разбиение %s: %d чанков", p.path, len(p.chunks))
        for chunk in p.chunks:
            log.info("ЧАНК %03d | %s | %s | стр. %s–%s | %d символов\n%s",
                     chunk.seq + 1, chunk.chunk_type, chunk.point_ref, chunk.page,
                     chunk.page_end, len(chunk.text), chunk.text)
        return
    workers = args.workers or settings.ingest_threads
    log.info("Файлов: %d, одновременно: %d", len(files), min(workers, len(files)))
    started = time.monotonic()
    failed = ingest_files(files, settings, index, use_llm=not args.no_llm, workers=workers)
    log.info("Готово: %d файлов, ошибок %d, %.1f с", len(files), failed, time.monotonic() - started)


if __name__ == "__main__":
    main()
