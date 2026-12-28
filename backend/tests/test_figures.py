"""Рисунки table_v1.2: картинки из папки RAG (image_path) и data URI → storage/figures, фрагменты
рисунков со ссылкой на картинку, отдача PNG сервером, рисунки под ответом."""

import base64
import json
from pathlib import Path
from types import SimpleNamespace as NS

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import documents
from app.b1_core.models import DocMeta
from app.b5_chunking.chunker import chunk_document
from app.config import Settings
from app.figures import figure_key, figure_number, figure_path, save_figures
from app.loader import load_document
from app.ocr_import import copy_in
from app.rag.tools import ToolExecutor

PNG = b"\x89PNG\r\n\x1a\n" + b"rag-figure" * 20
SHA = "ab" * 32
PAGE2 = ("1. Общие положения\n\n1.1. Заказ оформляется по форме карты заказа, приведённой ниже.\n\n"
         "1.2. Карта заказа подписывается заказчиком и передаётся изготовителю.\n\n"
         "2. Условные обозначения\n\n2.1. Обозначения на схеме расшифрованы в таблице 1.")


def _rag_folder(root: Path, png: bytes = PNG) -> Path:
    """Как пишет OCR (app/rag_out.py): <имя>_<sid8>.json и картинки в <имя>_<sid8>/."""
    stem = "tu_ab12cd34"
    (root / stem).mkdir(parents=True, exist_ok=True)
    (root / stem / "p002_f01.png").write_bytes(png)
    (root / stem / "p002_f02.png").write_bytes(png + b"2")
    data = {"source_file": "tu.pdf", "source_sha256": SHA, "pages": [
        {"page": 1, "text": "ТЕХНИЧЕСКИЕ УСЛОВИЯ\n\nТУ 1234-001-2026"},
        {"page": 2, "text": PAGE2, "tables": [], "figures": [
            {"id": "p002_f01", "bbox": [1, 2, 3, 4], "caption": "Рисунок В.1 – Форма карты заказа",
             "image_path": f"{stem}/p002_f01.png", "position": PAGE2.index("\n\n1.2.")},
            {"id": "p002_f02", "bbox": [1, 2, 3, 4], "caption": None,
             "image_path": f"{stem}/p002_f02.png", "position": None},
            {"id": "p002_f03", "bbox": [1, 2, 3, 4], "caption": "Рисунок В.2 – Без картинки",
             "image_path": None, "position": 0},
        ]},
    ]}
    path = root / f"{stem}.json"
    path.write_text(json.dumps(data, ensure_ascii=False), "utf-8")
    return path


def _meta(doc) -> DocMeta:
    return DocMeta(doc_id="d", source_file=doc.source_file, source_sha256=doc.source_sha256,
                   source_key=doc.source_key, pages=len(doc.pages))


def test_figure_number():
    assert figure_number("Рисунок В.1 – Форма карты заказа") == "В.1"
    assert figure_number("Рисунок Б.1.1 – Схема") == "Б.1.1"
    assert figure_number("Рис. 3 Схема") == "3"
    assert figure_number("Схема подключения") is None and figure_number(None) is None


def test_image_path_and_data_uri_load(tmp_path):
    doc = load_document(_rag_folder(tmp_path))
    figs = {f.id: f for f in doc.pages[1].figures}
    assert figs["p002_f01"].image == PNG and figs["p002_f02"].image == PNG + b"2"
    assert figs["p002_f03"].image is None
    text = doc.pages[1].text
    # позиция рисунка — в тексте после вставки подписей: подпись начинается там
    assert text[figs["p002_f01"].position:].lstrip().startswith("Рисунок В.1 – Форма карты заказа")
    assert text[figs["p002_f03"].position:].lstrip().startswith("Рисунок В.2")
    assert figs["p002_f02"].position == len(text)
    assert "image" not in doc.model_dump()["pages"][1]["figures"][0]  # байты в дампы не идут

    old = json.loads((tmp_path / "tu_ab12cd34.json").read_text("utf-8"))  # JSON, выгруженный раньше
    for f in old["pages"][1]["figures"]:
        f.pop("image_path")
        f["image"] = "data:image/png;base64," + base64.b64encode(PNG).decode()
    (tmp_path / "old.json").write_text(json.dumps(old, ensure_ascii=False), "utf-8")
    assert all(f.image == PNG for f in load_document(tmp_path / "old.json").pages[1].figures)


def test_image_path_outside_json_folder_ignored(tmp_path):
    path = _rag_folder(tmp_path / "rag")
    (tmp_path / "secret.png").write_bytes(b"secret")
    data = json.loads(path.read_text("utf-8"))
    data["pages"][1]["figures"][0]["image_path"] = "../secret.png"
    path.write_text(json.dumps(data, ensure_ascii=False), "utf-8")
    assert {f.id: f.image for f in load_document(path).pages[1].figures}["p002_f01"] is None


def test_figure_chunks(tmp_path):
    doc = load_document(_rag_folder(tmp_path))
    chunks = chunk_document(doc, _meta(doc))
    figs = [c for c in chunks if c.chunk_type == "figure"]
    assert [c.point_ref for c in figs] == ["рисунок В.2", "рисунок В.1", "рисунок без подписи"]
    b1 = figs[1]
    assert b1.text.startswith("Рисунок В.1 – Форма карты заказа\nРисунок на странице 2.")
    assert "форме карты заказа" in b1.text and "Карта заказа подписывается" in b1.text
    assert b1.section == chunks[chunks.index(b1) - 1].section  # раздел — как у соседнего фрагмента
    ref = b1.figures[0]
    assert (ref.id, ref.page, ref.key, ref.image) == ("p002_f01", 2, SHA, True)
    assert not figs[0].figures[0].image  # image_path: null — фрагмент есть, картинки нет
    bare = figs[2]
    assert bare.text.startswith("Рисунок на странице 2 (без подписи).") and "таблице 1" in bare.text
    # текстовый фрагмент с подписью тоже ссылается на рисунок
    host = [c for c in chunks if c.chunk_type == "text" and "Рисунок В.1" in c.text]
    assert host and host[0].figures[0].id == "p002_f01"
    # фрагмент рисунка стоит сразу после фрагмента, где рисунок в тексте; chunk_id — по id рисунка
    assert chunks[chunks.index(b1) - 1] is host[0]
    again = chunk_document(load_document(_rag_folder(tmp_path / "2")), _meta(doc))
    assert [c.chunk_id for c in again if c.chunk_type == "figure"] == [c.chunk_id for c in figs]


def test_save_figures_replaces_previous(tmp_path):
    root = tmp_path / "figures"
    doc = load_document(_rag_folder(tmp_path / "a"))
    assert save_figures(doc, root) == 2
    assert figure_key(doc.source_key) == SHA
    assert sorted(p.name for p in (root / SHA).iterdir()) == ["p002_f01.png", "p002_f02.png"]
    doc.pages[1].figures = [f for f in doc.pages[1].figures if f.id == "p002_f01"]  # новая версия: один рисунок
    assert save_figures(doc, root) == 1
    assert sorted(p.name for p in (root / SHA).iterdir()) == ["p002_f01.png"]
    assert figure_path(root, SHA, "p002_f01") == root / SHA / "p002_f01.png"
    assert figure_path(root, SHA, "p002_f02") is None
    assert figure_path(root, "..", "p002_f01") is None and figure_path(root, SHA, "../x") is None
    assert figure_key("file:Приказ.docx") != figure_key("file:Другой.docx")


def test_copy_in_brings_figure_folder(tmp_path):
    src = _rag_folder(tmp_path / "rag")
    dst_dir = tmp_path / "verified" / "ocr"
    (dst_dir / "tu_ab12cd34").mkdir(parents=True)
    (dst_dir / "tu_ab12cd34" / "stale.png").write_bytes(b"old")
    [dst] = copy_in([src], dst_dir)
    assert sorted(p.name for p in (dst_dir / "tu_ab12cd34").iterdir()) == ["p002_f01.png", "p002_f02.png"]
    assert {f.id: f.image for f in load_document(dst).pages[1].figures}["p002_f01"] == PNG


def test_api_serves_png(tmp_path):
    settings = Settings(storage_dir=tmp_path)
    save_figures(load_document(_rag_folder(tmp_path / "rag")), settings.figures_dir)
    app = FastAPI()
    app.include_router(documents.router)
    app.state.app = NS(settings=settings)
    client = TestClient(app)
    resp = client.get(f"/api/v1/figures/{SHA}/p002_f01.png")
    assert resp.status_code == 200 and resp.headers["content-type"] == "image/png" and resp.content == PNG
    assert client.get(f"/api/v1/figures/{SHA}/p002_f09.png").status_code == 404
    assert client.get("/api/v1/figures/zz/p002_f01.png").status_code == 404


class _Retriever:
    def __init__(self, chunks):
        self.chunks = chunks

    def search(self, query, filters=None, top_k=None):
        return [NS(chunk=c) for c in self.chunks]


def test_figure_shown_under_answer(tmp_path):
    doc = load_document(_rag_folder(tmp_path))
    figs = [c for c in chunk_document(doc, _meta(doc)) if c.chunk_type == "figure"]
    ex = ToolExecutor(_Retriever(figs), None, None, 10_000)
    ex.question = "покажи рисунок В.1"
    shown = ex.search_documents("рисунок В.1")
    assert "Рисунок В.1 – Форма карты заказа" in shown and "картинку рисунка пользователь видит" in shown
    # модель не сослалась на источник, но рисунок назван в вопросе — он среди источников ответа
    [src] = ex.cited("В документе есть форма карты заказа.")
    assert src["chunk_type"] == "figure"
    assert src["figures"] == [{"id": "p002_f01", "page": 2, "caption": "Рисунок В.1 – Форма карты заказа",
                               "url": f"/api/v1/figures/{SHA}/p002_f01.png"}]
    ex.question = "что на рисунке на странице 2?"  # схема без подписи — по странице
    assert [s["point_ref"] for s in ex.cited("Схема.")] == ["рисунок без подписи"]
    ex.question = "покажи рисунок В.10"
    assert ex.cited("Не найдено.") == []
