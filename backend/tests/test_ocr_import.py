"""Strict storage/verified import → loader → metadata, chunks and figures.

example_resolution.json — синтетический пример постраничного вывода OCR до проверки.
Поля проверенного документа table_v1.2 (verified_at, page.header, page.figures) дописываются
в тестах так, как их пишут верификатор и rag_out.
"""

import json
from pathlib import Path

import pytest

from app import ocr_import
from app.b1_core.models import DocMeta
from app.b4_extract.extractor import extract_meta
from app.b5_chunking.chunker import chunk_document
from app.config import Settings
from app.loader import load_document
from app.ocr_import import NEVER, copy_in, rag_files, select, verified_at

REAL = Path(__file__).parent / "fixtures" / "ocr_rag" / "example_resolution.json"
IMAGE = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAA" + "QUJD" * 200
HEAD = "Администрация города Примерного\nПостановление № 107"


def _real() -> dict:
    return json.loads(REAL.read_text("utf-8"))


def _verified(when: str = "2026-10-27T09:30:00.000000Z") -> dict:
    """Как после «Отправить»: колонтитул исправлен, рисунок с подписью и без, verified_at от rag_out."""
    data = _real()
    data["verified_at"] = when
    for p in data["pages"][1:]:
        p["header"] = HEAD
    p2 = data["pages"][1]  # таблица на месте 3 — рисунок после неё и ещё один в конце страницы
    p2["figures"] = [
        {"id": "p002_f01", "bbox": [100, 1500, 900, 2000], "caption": "Рисунок 1 – Схема окладов по группам",
         "image": IMAGE, "position": 3},
        {"id": "p002_f02", "bbox": [100, 2000, 900, 2200], "caption": None, "image": IMAGE, "position": None},
        {"id": "p002_f03", "bbox": [100, 2200, 900, 2300], "caption": "Рисунок 2 – Форма заявки",
         "image": IMAGE, "position": None},
    ]
    return data


def _write(path: Path, data: dict) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), "utf-8")
    return path


def _meta(doc) -> DocMeta:
    return DocMeta(doc_id="d", source_file=doc.source_file, source_sha256=doc.source_sha256, pages=len(doc.pages))


def test_legacy_rag_out_file_loads_and_glues_table():
    doc = load_document(REAL)
    assert doc.source_file == "example_resolution.pdf"
    assert doc.source_sha256 == _real()["source_sha256"]
    assert [p.page for p in doc.pages] == [1, 2, 3, 4, 5]
    chunks = chunk_document(doc, _meta(doc))
    tables = [c for c in chunks if c.chunk_type == "table"]
    # p002_t01 продолжает p001_t01 — одна таблица на страницах 1–2, и таблица приложения 2
    assert len(tables) == 2 and (tables[0].page, tables[0].page_end) == (1, 2)


def test_figures_caption_indexed_image_not(tmp_path):
    doc = load_document(_write(tmp_path / "m.json", _verified()))
    page = doc.pages[1]
    assert page.text.count("Рисунок 1 – Схема окладов по группам") == 1
    assert page.text.rstrip().endswith("Рисунок 2 – Форма заявки")
    # таблица по-прежнему на своём месте (перед рисунком на той же позиции), текст после неё не сдвинут
    t = page.tables[0]
    assert page.text[t.position:].lstrip().startswith("Рисунок 1")
    chunks = chunk_document(doc, extract_meta(doc, Settings(), use_llm=False))
    joined = "\n".join(c.text for c in chunks)
    assert "Схема окладов по группам" in joined and "Форма заявки" in joined
    assert "base64" not in joined and "QUJD" not in joined
    assert len([c for c in chunks if c.chunk_type == "table"]) == 2


def test_figures_shift_tables_after_them(tmp_path):
    data = _real()
    data["pages"][1]["figures"] = [{"id": "p002_f01", "caption": "Рисунок 1 – До таблицы", "image": IMAGE,
                                    "position": 0}]
    doc = load_document(_write(tmp_path / "m.json", data))
    page = doc.pages[1]
    assert page.text.lstrip().startswith("Рисунок 1 – До таблицы")
    assert page.text[page.tables[0].position:].startswith(_real()["pages"][1]["text"][3:])


def test_verified_header_in_meta_not_in_chunks(tmp_path):
    doc = load_document(_write(tmp_path / "m.json", _verified()))
    meta = extract_meta(doc, Settings(), use_llm=False)
    assert meta.page_header == HEAD
    chunks = chunk_document(doc, meta)
    assert sum("Постановление № 107" in c.text for c in chunks) == 1


def _ready(root, name="document.json", when="2026-10-27T09:30:00Z", sha=None):
    data = _verified(when)
    if sha:
        data["source_sha256"] = sha
    return _write(root / "storage" / "verified" / name, data)


def _internal(root, sid="a" * 64, run="001", when="2026-10-27T09:30:00Z", *, tables=True):
    folder = root / "storage" / "verified" / sid[:2] / sid[2:4] / sid
    data = _verified()
    for key in ("verified_at", "source_file", "source_sha256"):
        data.pop(key, None)
    data["source_id"] = sid
    _write(folder / (run + ".submitted.json"), {"source_id": sid, "run_id": run, "verified_at": when})
    _write(root / "storage" / "meta" / (sid + ".manifest.json"),
           {"source_id": sid, "sha256": sid, "original_name": "Положение.pdf"})
    return _write(folder / (run + (".tables.json" if tables else ".json")), data)


@pytest.mark.parametrize("layout", [".", "storage", "storage/verified", "storage/verified/part", "file"])
def test_discovers_only_storage_verified(tmp_path, layout):
    checked = _ready(tmp_path, "part/checked.json")
    for name in ("storage/rag/raw.json", "storage/ocr_raw/raw.json", "rag/raw.json", "raw.json"):
        _write(tmp_path / name, _verified())  # even a timestamp must not allow these paths
    _write(checked.parent / "001.editor.json", {"verified_at": "2026-10-27T09:00:00Z"})
    _write(checked.parent / "001.submitted.json", {"verified_at": "2026-10-27T09:00:00Z"})
    _write(checked.parent / "manifest.json", {})
    source = checked if layout == "file" else tmp_path / layout
    assert rag_files(source) == [checked]
    assert rag_files(tmp_path / "storage" / "rag") == []
    assert rag_files(tmp_path / "rag" / "raw.json") == []


def test_symlink_cannot_import_content_outside_verified(tmp_path):
    raw = _write(tmp_path / "storage/rag/raw.json", _verified())
    link = tmp_path / "storage/verified/link.json"
    link.parent.mkdir()
    link.symlink_to(raw)
    assert rag_files(tmp_path) == []
    assert select([link]) == []


def test_internal_tables_use_matching_submission_and_manifest(tmp_path):
    checked = _internal(tmp_path)
    _write(checked.with_name("001.json"), {"pages": [{"page": 1, "text": "OTHER WORD RUN"}]})
    _write(checked.with_name("002.tables.json"), _verified())  # no matching report
    selected = select(rag_files(tmp_path))
    assert selected == [checked]
    from app.ocr_verified import read_document
    data = read_document(checked)
    assert data["source_file"] == "Положение.pdf"
    assert data["source_sha256"] == "a" * 64
    assert data["verified_at"] == "2026-10-27T09:30:00Z"
    assert len(data["pages"]) == 5
    assert data["pages"][1]["figures"]


def test_latest_verified_version_not_latest_raw_run(tmp_path):
    early = _internal(tmp_path, run="002", when="2026-10-27T09:00:00Z")
    late = _internal(tmp_path, run="001", when="2026-10-28T09:00:00Z")
    _write(tmp_path / "storage/rag/latest.json", _verified("2026-10-30T09:00:00Z"))
    assert select(rag_files(tmp_path)) == [late]
    assert early not in select([late, early])


@pytest.mark.parametrize("field,value", [("source_id", "b" * 64), ("run_id", "999"),
                                         ("verified_at", "invalid")])
def test_mismatched_or_invalid_report_is_not_imported(tmp_path, field, value):
    checked = _internal(tmp_path)
    report = checked.with_name("001.submitted.json")
    data = json.loads(report.read_text())
    data[field] = value
    _write(report, data)
    assert select(rag_files(tmp_path)) == []


def test_legacy_corrected_word_run_keeps_page_numbers(tmp_path):
    checked = _internal(tmp_path, tables=False)
    data = {"pages": [{"page": n, "lines": [{"words": [{"text": word} for word in words]}]}
                      for n, words in [(2, ["Исправленный", "текст"]), (7, ["Другая", "страница"])]]}
    _write(checked, data)
    copied = copy_in(select(rag_files(tmp_path)), tmp_path / "target/storage/verified/ocr")
    doc = load_document(copied[0])
    assert [(p.page, p.text) for p in doc.pages] == [(2, "Исправленный текст"), (7, "Другая страница")]


def test_broken_tables_do_not_fall_back_to_word_run(tmp_path):
    checked = _internal(tmp_path)
    _write(checked.with_name("001.json"), {"pages": [{"page": 1, "text": "WORD RUN"}]})
    checked.write_text("{")
    assert rag_files(tmp_path) == [checked]
    assert select(rag_files(tmp_path)) == []


def test_copy_avoids_identical_internal_filenames_and_is_idempotent(tmp_path):
    a = _internal(tmp_path / "source", sid="a" * 64)
    b = _internal(tmp_path / "source", sid="b" * 64)
    dst = tmp_path / "target/storage/verified/ocr"
    result = copy_in([a, b], dst)
    assert len(set(result)) == 2
    assert copy_in([a, b], dst) == result
    assert len(list(dst.glob("*.json"))) == 2
    assert {load_document(p).source_sha256 for p in result} == {"a" * 64, "b" * 64}
    assert all(load_document(p).pages[1].figures[0].image for p in result)


def test_later_destination_survives_older_import(tmp_path):
    whole = _ready(tmp_path / "pc1", when="2026-10-28T06:18:05Z")
    later = _ready(tmp_path / "pc2", when="2026-10-28T06:18:05.500000Z")
    assert verified_at("2026-10-28T06:18:05Z") < verified_at("2026-10-28T06:18:05.500000Z")
    assert select([whole, later]) == [later]
    dst = tmp_path / "target/storage/verified/ocr"
    copied = copy_in([later], dst)
    assert copy_in([whole], dst) == copied
    assert json.loads(copied[0].read_text())["verified_at"] == "2026-10-28T06:18:05.500000Z"


def test_external_figures_are_copied_into_self_contained_json(tmp_path):
    checked = _ready(tmp_path / "source")
    data = json.loads(checked.read_text())
    data["pages"][0]["figures"] = [{"id": "p001_f01", "image_path": "figures/p001_f01.png"}]
    image = checked.parent / "figures/p001_f01.png"
    image.parent.mkdir()
    image.write_bytes(b"test PNG bytes")
    _write(checked, data)
    copied = copy_in([checked], tmp_path / "target/storage/verified/ocr")[0]
    assert load_document(copied).pages[0].figures[0].image == image.read_bytes()
    data["pages"][0]["figures"][0]["image_path"] = "../rag/private.png"
    _write(checked, data)
    with pytest.raises(ValueError, match="Рисунок"):
        copy_in([checked], tmp_path / "target/storage/verified/ocr")


@pytest.mark.parametrize("stamp", [None, "", "мусор", True, 123, [], {}])
def test_select_skips_invalid_verification(tmp_path, stamp):
    raw = _ready(tmp_path, "raw.json", when=stamp)
    checked = _ready(tmp_path, "checked.json")
    assert select([raw, checked]) == [checked]
    assert select([raw]) == []
    assert verified_at(stamp) == NEVER


def test_select_skips_unreadable_or_invalid_json(tmp_path):
    root = tmp_path / "storage/verified"
    root.mkdir(parents=True)
    broken = root / "broken.json"
    broken.write_text("{")
    non_object = _write(root / "list.json", [])
    assert select([broken, non_object, root / "missing.json"]) == []


@pytest.mark.parametrize("layout", [".", "storage", "storage/verified", "file"])
def test_import_materializes_and_ingests_only_verified(tmp_path, monkeypatch, layout):
    source = tmp_path / "source"
    checked = _ready(source)
    _write(source / "storage/rag/newer.json", _verified("2030-01-01T00:00:00Z"))
    settings = Settings(storage_dir=tmp_path / "target/storage")
    monkeypatch.setattr(ocr_import, "get_settings", lambda: settings)
    path = checked if layout == "file" else source / layout
    monkeypatch.setattr("sys.argv", ["ocr_import", str(path), "--no-llm", "--no-index"])
    calls = []
    monkeypatch.setattr(ocr_import, "ingest_files", lambda files, *a, **kw: calls.append(files) or 0)
    ocr_import.main()
    copied = list((settings.verified_dir / "ocr").glob("*.json"))
    assert len(copied) == 1
    assert calls == [copied]
    assert json.loads(copied[0].read_text())["verified_at"] == "2026-10-27T09:30:00Z"


@pytest.mark.parametrize("single_file", [False, True])
def test_no_fallback_to_rag_before_ingestion(tmp_path, monkeypatch, single_file):
    raw = _write(tmp_path / "storage/rag/raw.json", _verified())
    monkeypatch.setattr("sys.argv", ["ocr_import", str(raw if single_file else tmp_path)])
    monkeypatch.setattr(ocr_import, "get_settings", lambda: pytest.fail("Не должен читать настройки"))
    with pytest.raises(SystemExit, match="нет документов в storage/verified"):
        ocr_import.main()


def test_failed_ingestion_returns_nonzero_exit(tmp_path, monkeypatch):
    _ready(tmp_path / "source")
    settings = Settings(storage_dir=tmp_path / "target/storage")
    monkeypatch.setattr(ocr_import, "get_settings", lambda: settings)
    monkeypatch.setattr("sys.argv", ["ocr_import", str(tmp_path / "source"), "--no-index"])
    monkeypatch.setattr(ocr_import, "ingest_files", lambda *a, **kw: 1)
    with pytest.raises(SystemExit) as error:
        ocr_import.main()
    assert error.value.code == 1


def test_verified_import_reaches_metadata_chunks_and_figures(tmp_path, monkeypatch):
    source = tmp_path / "source"
    _internal(source)
    raw = _verified("2030-01-01T00:00:00Z")
    raw["pages"] = [{"page": 1, "text": "MUST NOT IMPORT RAW OCR"}]
    _write(source / "storage/rag/latest.json", raw)
    settings = Settings(storage_dir=tmp_path / "target/storage")
    monkeypatch.setattr(ocr_import, "get_settings", lambda: settings)
    monkeypatch.setattr("sys.argv", ["ocr_import", str(source), "--no-llm", "--no-index"])
    ocr_import.main()
    meta, = settings.meta_dir.glob("*/v1.json")
    assert json.loads(meta.read_text())["source_file"] == "Положение.pdf"
    chunks_path, = settings.chunks_dir.glob("*/chunks.jsonl")
    saved = chunks_path.read_bytes()
    chunks = [json.loads(line) for line in saved.splitlines()]
    assert sum(c["chunk_type"] == "table" for c in chunks) == 2
    assert any(c["chunk_type"] == "figure" for c in chunks)
    assert all(c["source_file"] == "Положение.pdf" for c in chunks)
    assert "MUST NOT IMPORT RAW OCR" not in saved.decode()
    assert list(settings.figures_dir.rglob("*.png"))
    # Repeating the import preserves chunk IDs/content and creates no extra source copy.
    ocr_import.main()
    assert chunks_path.read_bytes() == saved
    assert len(list((settings.verified_dir / "ocr").glob("*.json"))) == 1
