"""Конвертер PDF с текстовым слоем → входной JSON (InputDocument) для отладки чанкинга.

Заменяет OCR на время разработки: текст страниц и таблицы через pdfplumber.
Текст внутри таблиц из текста страницы вырезается, на его место ставится position таблицы.

    python backend/scripts/pdf_to_input.py /path/to/documents/*.pdf -o storage/verified/
"""

import argparse
import hashlib
import json
from pathlib import Path

import pdfplumber


def _inside(word: dict, bbox: tuple[float, float, float, float]) -> bool:
    x0, top, x1, bottom = bbox
    cx, cy = (word["x0"] + word["x1"]) / 2, (word["top"] + word["bottom"]) / 2
    return x0 <= cx <= x1 and top <= cy <= bottom


def _rows(table) -> list[list[str]]:
    rows = [[(c or "").strip() for c in row] for row in table.extract()]
    return [r for r in rows if any(r)]


def _page(page) -> dict:
    # Рамка вокруг абзаца распознаётся как таблица 1×1 — такие не считаем таблицами,
    # иначе их текст вырежется из страницы и потеряется.
    tables = [t for t in page.find_tables() if t.bbox]
    tables = [t for t in tables if len(r := _rows(t)) >= 2 and len(r[0]) >= 2]
    words = page.extract_words(keep_blank_chars=False, use_text_flow=True)
    lines: list[list[dict]] = []
    for w in sorted(words, key=lambda w: (round(w["top"]), w["x0"])):
        if lines and abs(lines[-1][0]["top"] - w["top"]) < 3:
            lines[-1].append(w)
        else:
            lines.append([w])

    text = ""
    out_tables = []
    placed: set[int] = set()
    prev_bottom = None
    for line in lines:
        top = line[0]["top"]
        for i, t in enumerate(tables):
            if i not in placed and t.bbox[1] <= top:
                placed.add(i)
                out_tables.append((i, len(text)))
        line = [w for w in line if not any(_inside(w, t.bbox) for t in tables)]
        if not line:
            continue
        # Большой вертикальный зазор — граница абзаца
        if prev_bottom is not None and top - prev_bottom > line[0]["bottom"] - top:
            text += "\n"
        text += " ".join(w["text"] for w in sorted(line, key=lambda w: w["x0"])) + "\n"
        prev_bottom = line[0]["bottom"]
    for i in range(len(tables)):
        if i not in placed:
            out_tables.append((i, len(text)))

    result_tables = []
    for i, pos in out_tables:
        result_tables.append({"rows": _rows(tables[i]), "caption": None, "position": pos})
    return {"page": page.page_number, "text": text, "tables": result_tables}


def convert(pdf_path: Path) -> dict:
    sha = hashlib.sha256(pdf_path.read_bytes()).hexdigest()
    with pdfplumber.open(pdf_path) as pdf:
        pages = [_page(p) for p in pdf.pages]
    return {"source_file": pdf_path.name, "source_sha256": sha, "pages": pages}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("pdfs", nargs="+", type=Path)
    ap.add_argument("-o", "--out", type=Path, required=True)
    args = ap.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    for pdf in args.pdfs:
        doc = convert(pdf)
        chars = sum(len(p["text"]) for p in doc["pages"])
        ntab = sum(len(p["tables"]) for p in doc["pages"])
        empty = sum(len(p["text"]) < 50 for p in doc["pages"])
        status = "OK" if empty <= len(doc["pages"]) * 0.2 else f"SCAN? пустых страниц {empty}"
        (args.out / f"{pdf.stem}.json").write_text(
            json.dumps(doc, ensure_ascii=False, indent=1), "utf-8"
        )
        print(f"{pdf.name}: pages={len(doc['pages'])} chars={chars} tables={ntab} {status}")


if __name__ == "__main__":
    main()
