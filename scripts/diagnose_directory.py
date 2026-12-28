#!/usr/bin/env python3
"""Read-only directory diagnostics: source rows → parsed entries → chunks.

Run in backend: python /tmp/diagnose_directory.py /app/storage/verified/ocr/FILE.json
No metadata LLM, embedding models, Qdrant calls, or document writes.
"""

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

project_backend = Path(__file__).resolve().parent.parent / "backend"
if project_backend.is_dir():
    sys.path.insert(0, str(project_backend))

from app.b1_core.models import DocMeta
from app.b5_chunking import directory_parser
from app.b5_chunking.chunker import chunk_document
from app.b5_chunking.linearizer import TableBlock, linearize
from app.config import get_settings
from app.loader import load_document


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", type=Path)
    args = parser.parse_args()
    doc = load_document(args.path)
    settings = get_settings()
    print("Файл:", doc.source_file)
    print("Код разбора:", directory_parser.__file__)
    print("Контроль шапки ФИО сотрудника/Номер:",
          directory_parser.directory_columns(["ФИО сотрудника", "Номер"]))
    print("Страниц:", len(doc.pages))
    print("Таблиц после loader:", sum(len(p.tables) for p in doc.pages))
    print("Строк после loader (включая шапки):", sum(len(t.rows) for p in doc.pages for t in p.tables))
    totals = Counter()
    for n, block in enumerate((b for b in linearize(doc) if isinstance(b, TableBlock)), 1):
        table = block.table
        rows = directory_parser.directory_rows(table)
        mapping = directory_parser.directory_columns(table.header)
        count = Counter("контакты" if r.entry is not None else "неоднозначные" for r in (rows or []))
        totals["строк тела"] += len(table.body)
        totals.update(count)
        if rows is None:
            totals["строк в нераспознанных таблицах"] += len(table.body)
        else:
            totals["пропущено шапок/групп/пустых строк"] += len(table.body) - len(rows)
        print(f"\nТаблица {n}, страницы {block.page}–{block.page_end}, id={block.tid!r}")
        print("  Шапка:", table.header)
        print("  Сопоставление:", mapping)
        print("  Строк тела:", len(table.body), "разобрано:", dict(count))
        if rows is None:
            print("  РЕЗУЛЬТАТ: обычные табличные чанки; отдельные сотрудники не выделены.")
    print("\nИтого после нормализации:", dict(totals))
    meta = DocMeta(doc_id="diagnostic-only", source_file=doc.source_file, source_sha256=doc.source_sha256,
                   source_key=doc.source_key, pages=len(doc.pages))
    result = chunk_document(doc, meta, settings.chunk_target, settings.chunk_hard_limit,
                            settings.title_limit, settings.chunk_table_limit,
                            directory_mode=settings.directory_mode)
    print("Чанки текущим кодом (не сохраняются):", len(result), dict(Counter(c.chunk_type for c in result)))
    print("\nСохранённые чанки этого исходника:")
    matched = False
    for path in sorted(settings.chunks_dir.glob("*/chunks.jsonl")):
        counts = Counter()
        with path.open(encoding="utf-8") as stream:
            for line in stream:
                if not line.strip():
                    continue
                c = json.loads(line)
                same = c.get("source_key") == doc.source_key if c.get("source_key") and doc.source_key \
                    else c.get("source_file") == doc.source_file
                if same:
                    counts[c.get("chunk_type", "unknown")] += 1
        if counts:
            matched = True
            print(path, "всего:", sum(counts.values()), dict(counts))
    if not matched:
        print("Не найдены в", settings.chunks_dir)


if __name__ == "__main__":
    main()
