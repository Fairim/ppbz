"""Qdrant: коллекция чанков с named vectors dense + sparse и payload-фильтрами."""

from dataclasses import dataclass, replace
from datetime import date

from qdrant_client import QdrantClient, models

from app.b1_core.identifiers import content_hash
from app.b1_core.models import Chunk
from app.config import Settings
from app.rag.embeddings import Embedding
from app.b5_chunking.directory_parser import contact_tokens, name_tokens, surname_key

DENSE = "dense"
SPARSE = "sparse"
DENSE_DIM = 1024  # bge-m3

_KEYWORD_FIELDS = ("doc_id", "doc_type", "doc_number", "chunk_type", "status", "source_file", "source_key",
                   "surname_normalized", "full_name_normalized", "contact_name_tokens")


@dataclass
class SearchFilters:
    doc_id: str | None = None
    doc_type: str | None = None
    doc_number: str | None = None
    date_from: date | None = None
    date_to: date | None = None
    chunk_type: str | None = None
    doc_ids: list[str] | None = None  # документы, названные в вопросе: поиск только в них
    source_keys: list[str] | None = None  # строгое ограничение исходным файлом

    def to_qdrant(self) -> models.Filter | None:
        must: list[models.Condition] = []
        for name in ("doc_id", "doc_type", "doc_number", "chunk_type"):
            if value := getattr(self, name):
                must.append(models.FieldCondition(key=name, match=models.MatchValue(value=value)))
        if self.doc_ids:
            must.append(models.FieldCondition(key="doc_id", match=models.MatchAny(any=list(self.doc_ids))))
        if self.source_keys:
            must.append(models.FieldCondition(key="source_key", match=models.MatchAny(any=self.source_keys)))
        if self.date_from or self.date_to:
            must.append(models.FieldCondition(key="doc_date", range=models.DatetimeRange(
                gte=self.date_from.isoformat() if self.date_from else None,
                lte=self.date_to.isoformat() if self.date_to else None,
            )))
        return models.Filter(must=must) if must else None


def source_filter(source_key: str | None, source_file: str) -> models.Filter:
    by_name = models.FieldCondition(key="source_file", match=models.MatchValue(value=source_file))
    if source_key is None:
        return models.Filter(must=[by_name])
    # точки, записанные до source_key: по имени файла
    old = models.Filter(must=[by_name, models.IsEmptyCondition(is_empty=models.PayloadField(key="source_key"))])
    return models.Filter(should=[
        models.FieldCondition(key="source_key", match=models.MatchValue(value=source_key)), old])


def _payload(c: Chunk) -> dict:
    # embed_hash — по тексту эмбеддинга (с реквизитами в заголовке): сменились реквизиты → пересчёт
    return {**c.model_dump(mode="json"), "embed_hash": content_hash(c.embed_text()),
            "surname_normalized": surname_key(c.full_name or ""),
            "full_name_normalized": " ".join(name_tokens(c.full_name or "")),
            "contact_name_tokens": contact_tokens(c.contact_name or "")}


class ChunkIndex:
    def __init__(self, settings: Settings, client: QdrantClient | None = None):
        # trust_env=False: локальный Qdrant не должен ходить через прокси из окружения
        self.client = client or QdrantClient(url=settings.qdrant_url, timeout=60, trust_env=False)
        self.collection = settings.qdrant_collection

    def ensure_collection(self) -> None:
        if self.client.collection_exists(self.collection):
            # коллекция, созданная до source_key, — индекс поля добавляется на месте
            schema = self.client.get_collection(self.collection).payload_schema or {}
            for name in _KEYWORD_FIELDS:
                if name not in schema:
                    self.client.create_payload_index(self.collection, name, models.PayloadSchemaType.KEYWORD)
            return
        self.client.create_collection(
            self.collection,
            vectors_config={DENSE: models.VectorParams(size=DENSE_DIM, distance=models.Distance.COSINE)},
            sparse_vectors_config={SPARSE: models.SparseVectorParams()},
        )
        for name in _KEYWORD_FIELDS:
            self.client.create_payload_index(self.collection, name, models.PayloadSchemaType.KEYWORD)
        self.client.create_payload_index(self.collection, "doc_date", models.PayloadSchemaType.DATETIME)
        self.client.create_payload_index(self.collection, "seq", models.PayloadSchemaType.INTEGER)

    def recreate(self) -> None:
        if self.client.collection_exists(self.collection):
            self.client.delete_collection(self.collection)
        self.ensure_collection()

    # ---------- запись ----------

    def scroll(self, flt: models.Filter, with_payload: bool | list[str] = True) -> list[models.Record]:
        records, offset = [], None
        while True:
            batch, offset = self.client.scroll(self.collection, scroll_filter=flt, limit=512,
                                               offset=offset, with_payload=with_payload)
            records += batch
            if offset is None:
                return records

    def hashes_for_source(self, source_key: str | None, source_file: str) -> dict[str, tuple[str, str | None]]:
        """chunk_id → (doc_id, embed_hash) для всех точек документа: по source_key, а у точек,
        записанных до source_key, — по имени файла."""
        flt = source_filter(source_key, source_file)
        return {
            str(r.id): (r.payload["doc_id"], r.payload.get("embed_hash"))
            for r in self.scroll(flt, with_payload=["doc_id", "embed_hash"])
        }

    def upsert(self, chunks: list[Chunk], embeddings: list[Embedding]) -> None:
        points = [
            models.PointStruct(
                id=c.chunk_id,
                vector={
                    DENSE: e.dense,
                    SPARSE: models.SparseVector(indices=e.sparse.indices, values=e.sparse.values),
                },
                payload=_payload(c),
            )
            for c, e in zip(chunks, embeddings, strict=True)
        ]
        for i in range(0, len(points), 128):
            self.client.upsert(self.collection, points[i : i + 128])

    def update_payload(self, chunks: list[Chunk]) -> None:
        """Текст не изменился — меняем только метаданные, без пересчёта эмбеддингов."""
        for c in chunks:
            self.client.overwrite_payload(self.collection, payload=_payload(c),
                                          points=[c.chunk_id])

    def delete(self, chunk_ids: list[str]) -> None:
        if chunk_ids:
            self.client.delete(self.collection, models.PointIdsList(points=chunk_ids))

    # ---------- чтение ----------

    def hybrid_search(self, query: Embedding, filters: SearchFilters, limit: int) -> list[Chunk]:
        flt = filters.to_qdrant()
        res = self.client.query_points(
            self.collection,
            prefetch=[
                models.Prefetch(query=query.dense, using=DENSE, limit=limit, filter=flt),
                models.Prefetch(
                    query=models.SparseVector(indices=query.sparse.indices,
                                              values=query.sparse.values),
                    using=SPARSE, limit=limit, filter=flt,
                ),
            ],
            query=models.FusionQuery(fusion=models.Fusion.RRF),
            limit=limit,
            with_payload=True,
        )
        return [Chunk.model_validate(p.payload) for p in res.points]

    def document_chunks(self, doc_id: str) -> list[Chunk]:
        flt = models.Filter(must=[models.FieldCondition(key="doc_id",
                                                        match=models.MatchValue(value=doc_id))])
        return sorted((Chunk.model_validate(r.payload) for r in self.scroll(flt)),
                      key=lambda c: c.seq)

    def directory_search(self, query: str, filters: SearchFilters) -> list[Chunk]:
        """Точные фамилии и названия общих контактов; без top-k и реранкера."""
        words = list(dict.fromkeys(name_tokens(query)))
        if not words:
            return []
        scope = replace(filters, chunk_type="directory_entry").to_qdrant()
        scope.must.append(models.Filter(should=[
            models.FieldCondition(key="surname_normalized", match=models.MatchAny(any=words)),
            models.FieldCondition(key="contact_name_tokens", match=models.MatchAny(any=words)),
        ]))
        chunks = [Chunk.model_validate(r.payload) for r in self.scroll(scope)]
        # Общий предлог или одно слово из другого названия не должны отключить гибридный поиск.
        query_words = set(words)
        chunks = [c for c in chunks if not c.contact_name
                  or set(contact_tokens(c.contact_name)) <= query_words]
        return sorted(chunks, key=lambda c: (c.source_file, c.seq))

    def refs_of_type(self, chunk_type: str) -> list[tuple[str, str, str]]:
        """(chunk_id, doc_id, point_ref) всех фрагментов вида (таблицы, рисунки) — без текста:
        в каких документах есть «таблица 2»."""
        flt = models.Filter(must=[models.FieldCondition(key="chunk_type",
                                                        match=models.MatchValue(value=chunk_type))])
        return [(str(r.id), r.payload["doc_id"], r.payload.get("point_ref") or "")
                for r in self.scroll(flt, with_payload=["doc_id", "point_ref"])]

    def get(self, chunk_ids: list[str]) -> list[Chunk]:
        return [Chunk.model_validate(r.payload)
                for r in self.client.retrieve(self.collection, chunk_ids, with_payload=True)]

