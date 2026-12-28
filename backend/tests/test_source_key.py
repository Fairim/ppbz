"""Ключ документа — sha256 исходника от OCR, а не имя файла: разные сканы с одним именем не затирают
друг друга; Word и Markdown без sha256 — по имени файла; чанки и карточки, записанные до ключа, —
по имени файла."""

import json
import os

from qdrant_client import QdrantClient

from app.b1_core.models import DocMeta
from app.b4_extract.extractor import extract_meta
from app.b5_chunking.chunker import chunk_document
from app.config import Settings
from app.ingest import ingest_file, sync_index
from app.loader import load_document
from app.rag.catalog import Catalog
from app.rag.embeddings import Embedding, SparseVec
from app.rag.index import DENSE_DIM, ChunkIndex

TEXT = "\n\n".join(f"{i}. Пункт {i}: работы выполняются бригадой из двух человек, не реже раза в смену."
                   for i in range(1, 4))


def _scan(path, sha: str, text: str = TEXT):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"source_file": "Scan_001.pdf", "source_sha256": sha,
                                "pages": [{"page": 1, "text": text, "tables": []}]}, ensure_ascii=False), "utf-8")
    return path


class _Embedder:
    def embed(self, texts):
        return [Embedding([1.0] + [0.0] * (DENSE_DIM - 1), SparseVec([1], [1.0])) for _ in texts]


def _settings(tmp_path) -> Settings:
    return Settings(storage_dir=tmp_path / "storage")


def test_key_from_ocr_sha_or_file_name(tmp_path):
    assert load_document(_scan(tmp_path / "a.json", "aaa")).source_key == "sha256:aaa"
    md = tmp_path / "Положение.md"
    md.write_text(TEXT, "utf-8")
    assert load_document(md).source_key == "file:Положение.pdf"


def test_same_file_name_different_sha_kept_apart(tmp_path):
    s = _settings(tmp_path)
    ingest_file(_scan(tmp_path / "pc1" / "a.json", "aaa"), s, None, use_llm=False)
    ingest_file(_scan(tmp_path / "pc2" / "a.json", "bbb", TEXT.replace("двух", "трёх")), s, None, use_llm=False)
    assert len(list(s.chunks_dir.glob("*/chunks.jsonl"))) == 2
    docs = Catalog(s.meta_dir).docs.values()
    assert sorted(m.source_key for m in docs) == ["sha256:aaa", "sha256:bbb"]
    assert {m.source_file for m in docs} == {"Scan_001.pdf"}


def test_index_same_file_name_different_sha_kept_apart(tmp_path):
    s = _settings(tmp_path)
    index = ChunkIndex(s, client=QdrantClient(":memory:"))
    index.ensure_collection()
    chunks = {}
    for sha, text in (("aaa", TEXT), ("bbb", TEXT.replace("двух", "трёх"))):
        doc = load_document(_scan(tmp_path / sha / "a.json", sha, text))
        chunks[sha] = chunk_document(doc, extract_meta(doc, s, use_llm=False))
        stats = sync_index(chunks[sha], doc.source_key, doc.source_file, index, _Embedder())
        assert stats.deleted == 0
    for sha in ("aaa", "bbb"):
        assert set(index.hashes_for_source(f"sha256:{sha}", "Scan_001.pdf")) == {c.chunk_id for c in chunks[sha]}


def test_old_points_without_key_matched_by_file_name(tmp_path):
    s = _settings(tmp_path)
    index = ChunkIndex(s, client=QdrantClient(":memory:"))
    index.ensure_collection()
    doc = load_document(_scan(tmp_path / "a.json", "aaa"))
    old = [c.model_copy(update={"source_key": None, "chunk_id": c.chunk_id[:-4] + "0000"})
           for c in chunk_document(doc, extract_meta(doc, s, use_llm=False))]
    index.upsert(old, _Embedder().embed(old))
    new = chunk_document(doc, extract_meta(doc, s, use_llm=False))
    stats = sync_index(new, doc.source_key, doc.source_file, index, _Embedder())
    assert stats.deleted == len(old)  # старые точки того же файла заменены
    assert set(index.hashes_for_source("sha256:aaa", "Scan_001.pdf")) == {c.chunk_id for c in new}


def test_catalog_old_card_without_key_replaced_by_keyed(tmp_path):
    s = _settings(tmp_path)

    def card(doc_id, key, n):
        d = s.meta_dir / doc_id
        d.mkdir(parents=True)
        m = DocMeta(doc_id=doc_id, source_file="Scan_001.pdf", source_sha256="aaa", source_key=key, pages=1)
        p = d / "v1.json"
        p.write_text(m.model_dump_json(), "utf-8")
        os.utime(p, (n, n))

    card("old", None, 1)
    card("new", "sha256:aaa", 2)
    assert list(Catalog(s.meta_dir).docs) == ["new"]
