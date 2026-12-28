"""Гибридный поиск (dense + sparse, RRF) → реранкер → top-k."""

from dataclasses import dataclass, replace

from app.b1_core.models import Chunk
from app.b1_core.normalizer import normalize_doc_number
from app.config import Settings
from app.rag.embeddings import get_embedder, get_reranker
from app.rag.index import ChunkIndex, SearchFilters


@dataclass
class Hit:
    chunk: Chunk
    score: float


class Retriever:
    def __init__(self, settings: Settings, index: ChunkIndex):
        self.settings = settings
        self.index = index

    def search(self, query: str, filters: SearchFilters | None = None, top_k: int | None = None) -> list[Hit]:
        filters = self._normalize(filters or SearchFilters())
        top_k = top_k or self.settings.retrieve_top_k
        emb = get_embedder().embed([query])[0]
        candidates = self._candidates(emb, filters)

        if self.settings.use_reranker and candidates:
            candidates = candidates[: max(self.settings.rerank_candidates, top_k)]
            scores = get_reranker().score(query, [c.embed_text() for c in candidates])
        else:  # порядок RRF
            scores = [1.0 / (i + 1) for i in range(len(candidates))]
        hits = sorted((Hit(c, s) for c, s in zip(candidates, scores)), key=lambda h: -h.score)
        return hits[:top_k]

    def _candidates(self, emb, filters: SearchFilters) -> list[Chunk]:
        def search(f: SearchFilters) -> list[Chunk]:
            return self.index.hybrid_search(emb, f, self.settings.retrieve_candidates)

        if filters.to_qdrant() is None or filters.doc_id or filters.doc_ids or filters.source_keys:
            return search(filters)
        if filters.doc_number:
            # Номер — точная ссылка на документ; если с остальными фильтрами пусто, ошибся вид или дата
            return (search(filters) or search(SearchFilters(doc_number=filters.doc_number))
                    or search(SearchFilters()))
        # Вид и даты модель часто угадывает неверно (положение вместо приказа, дата «с 01.10.2013»
        # как дата документа), а неверный фильтр даёт непустую, но чужую выдачу. Поэтому фильтр
        # не ограничивает, а поднимает: сливаем выдачи с фильтром и без него.
        return fuse(search(filters), search(SearchFilters()))[: self.settings.retrieve_candidates]

    @staticmethod
    def _normalize(f: SearchFilters) -> SearchFilters:
        return replace(
            f,
            doc_number=normalize_doc_number(f.doc_number) if f.doc_number else None,
            doc_type=f.doc_type.strip().capitalize() if f.doc_type else None,
        )


def fuse(*rankings: list[Chunk], k: int = 60) -> list[Chunk]:
    """Reciprocal Rank Fusion по chunk_id; при равенстве — порядок аргументов."""
    scores: dict[str, float] = {}
    chunks: dict[str, Chunk] = {}
    for ranking in rankings:
        for rank, c in enumerate(ranking):
            scores[c.chunk_id] = scores.get(c.chunk_id, 0.0) + 1 / (k + rank + 1)
            chunks.setdefault(c.chunk_id, c)
    order = {cid: i for i, cid in enumerate(chunks)}
    return [chunks[cid] for cid in sorted(chunks, key=lambda cid: (-scores[cid], order[cid]))]

