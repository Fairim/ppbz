"""Обработка фильтров в Retriever без Qdrant и модели эмбеддингов."""

from types import SimpleNamespace as NS

import pytest

from app.config import Settings
from app.rag import retriever as retriever_mod
from app.rag.index import SearchFilters
from app.rag.retriever import Retriever


class FakeIndex:
    """Выдача зависит от фильтра: по doc_type — свои чанки, без фильтров — другие."""

    def __init__(self, by_filter):
        self.by_filter = by_filter
        self.calls: list[SearchFilters] = []

    def hybrid_search(self, emb, filters, limit):
        self.calls.append(filters)
        key = (filters.doc_type, filters.doc_number)
        return [NS(chunk_id=cid) for cid in self.by_filter.get(key, [])]


@pytest.fixture(autouse=True)
def fake_embedder(monkeypatch):
    monkeypatch.setattr(retriever_mod, "get_embedder", lambda: NS(embed=lambda texts: [None]))


def _search(index, **filters):
    r = Retriever(Settings(use_reranker=False, retrieve_top_k=4), index)
    return [h.chunk.chunk_id for h in r.search("вопрос", SearchFilters(**filters))]


def test_wrong_doc_type_does_not_hide_unfiltered_results():
    index = FakeIndex({("Приказ", None): ["p1", "p2"], (None, None): ["l1", "l2", "p1"]})
    found = _search(index, doc_type="приказ")
    assert found[0] == "p1"  # есть в обеих выдачах — первым
    assert {"l1", "l2"} <= set(found)


def test_doc_ids_filter_is_hard():
    index = FakeIndex({(None, None): ["x1"]})
    assert _search(index, doc_ids=["A", "B"]) == ["x1"]
    assert [f.doc_ids for f in index.calls] == [["A", "B"]]  # без слияния с выдачей по всей базе
    must = SearchFilters(doc_ids=["A", "B"]).to_qdrant().must
    assert must[0].key == "doc_id" and must[0].match.any == ["A", "B"]


def test_doc_number_is_hard_filter_with_fallback():
    index = FakeIndex({(None, "433"): ["n1"], (None, None): ["x1"]})
    assert _search(index, doc_type="Приказ", doc_number="433") == ["n1"]  # вид неверный, номер верный
    index = FakeIndex({("Постановление", "433"): ["n1", "n2"], (None, None): ["x1"]})
    assert _search(index, doc_type="Постановление", doc_number="433") == ["n1", "n2"]
