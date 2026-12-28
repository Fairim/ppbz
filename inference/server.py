"""Model inference only: BGE-M3 and cross-encoder, with the same weights as the legacy backend."""
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from functools import lru_cache

LOCK = threading.Lock()


def device():
    import torch
    return os.getenv("RAG_EMBED_DEVICE") or ("cuda:0" if torch.cuda.is_available() else "cpu")


@lru_cache(maxsize=1)
def embedder():
    from FlagEmbedding import BGEM3FlagModel
    dev = device()
    return BGEM3FlagModel(os.getenv("RAG_EMBED_MODEL", "BAAI/bge-m3"),
                          devices=dev, use_fp16=dev.startswith("cuda"))


@lru_cache(maxsize=1)
def reranker():
    from FlagEmbedding import FlagReranker
    dev = device()
    return FlagReranker(os.getenv("RAG_RERANK_MODEL", "BAAI/bge-reranker-v2-m3"),
                        devices=dev, use_fp16=dev.startswith("cuda"))


def embed(texts):
    if not texts:
        return []
    encoded = embedder().encode(texts, batch_size=int(os.getenv("RAG_EMBED_BATCH_SIZE", "16")),
                               max_length=8192, return_dense=True, return_sparse=True)
    result = []
    for dense, weights in zip(encoded["dense_vecs"], encoded["lexical_weights"], strict=True):
        items = sorted((int(k), float(v)) for k, v in weights.items())
        result.append({"dense": dense.tolist(), "sparse": {
            "indices": [k for k, _ in items], "values": [v for _, v in items]}})
    return result


def rank(query, passages):
    if not passages:
        return []
    scores = reranker().compute_score([[query, p] for p in passages], normalize=True,
                                      max_length=int(os.getenv("RAG_RERANK_MAX_LENGTH", "512")))
    return [float(s) for s in (scores if isinstance(scores, list) else [scores])]


class Handler(BaseHTTPRequestHandler):
    def reply(self, status, data):
        raw = json.dumps(data, allow_nan=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        self.reply(200 if self.path == "/health" else 404, {"status": "ok"})

    def do_POST(self):
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 16 * 1024 * 1024:
                self.reply(400, {"error": "invalid body size"})
                return
            data = json.loads(self.rfile.read(length))
            with LOCK:
                if self.path == "/embed":
                    result = {"embeddings": embed(data["texts"])}
                elif self.path == "/rerank":
                    result = {"scores": rank(data["query"], data["passages"])}
                else:
                    self.reply(404, {"error": "unknown endpoint"})
                    return
            self.reply(200, result)
        except (ValueError, KeyError, TypeError):
            self.reply(400, {"error": "invalid input"})
        except Exception as exc:
            print(f"Model inference failed: {type(exc).__name__}", flush=True)
            self.reply(503, {"error": "model inference failed"})


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", 8081), Handler).serve_forever()
