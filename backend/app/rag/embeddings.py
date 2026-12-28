"""bge-m3: dense + sparse (лексические веса) в одном проходе; bge-reranker-v2-m3 для переранжирования."""

from dataclasses import dataclass
from functools import lru_cache

from app.config import Settings, get_settings


@dataclass
class SparseVec:
    indices: list[int]
    values: list[float]


@dataclass
class Embedding:
    dense: list[float]
    sparse: SparseVec


def _device(settings: Settings) -> str:
    if settings.embed_device:
        return settings.embed_device
    import torch

    return "cuda:0" if torch.cuda.is_available() else "cpu"


class Embedder:
    def __init__(self, settings: Settings):
        from FlagEmbedding import BGEM3FlagModel

        device = _device(settings)
        self.model = BGEM3FlagModel(settings.embed_model, use_fp16=device.startswith("cuda"),
                                    devices=device)
        self.batch_size = settings.embed_batch_size

    def embed(self, texts: list[str]) -> list[Embedding]:
        if not texts:
            return []
        out = self.model.encode(texts, batch_size=self.batch_size, max_length=8192,
                                return_dense=True, return_sparse=True)
        result = []
        for dense, weights in zip(out["dense_vecs"], out["lexical_weights"]):
            items = sorted((int(k), float(v)) for k, v in weights.items())
            result.append(Embedding(
                dense=[float(x) for x in dense],
                sparse=SparseVec([i for i, _ in items], [v for _, v in items]),
            ))
        return result


class Reranker:
    def __init__(self, settings: Settings):
        from FlagEmbedding import FlagReranker

        device = _device(settings)
        self.model = FlagReranker(settings.rerank_model, use_fp16=device.startswith("cuda"),
                                  devices=device)
        self.max_length = settings.rerank_max_length

    def score(self, query: str, passages: list[str]) -> list[float]:
        if not passages:
            return []
        scores = self.model.compute_score([[query, p] for p in passages], normalize=True,
                                          max_length=self.max_length)
        return [float(s) for s in (scores if isinstance(scores, list) else [scores])]


@lru_cache
def get_embedder() -> Embedder:
    return Embedder(get_settings())


@lru_cache
def get_reranker() -> Reranker:
    return Reranker(get_settings())
