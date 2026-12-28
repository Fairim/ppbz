"""Profiler attribution and hooks; synthetic streams are not performance measurements."""

import asyncio
from types import SimpleNamespace as NS

import pytest

from app.profile_latency import Trace, _trace, instrument, measure, summarize, timed, union_ms
from app.config import Settings
from app.rag.agent import Agent
from app.rag.tools import ToolExecutor
from .test_agent import FakeLLM, FakeRetriever, _delta, _tool_delta


def test_nested_time_is_not_double_counted():
    clock = iter([0, 0, 1, 3, 5])
    trace = Trace(clock=lambda: next(clock))
    with trace.active(), trace.span("request"):
        with trace.span("embedding"):
            pass
    stages = trace.export()["stages"]
    assert stages["request"]["inclusive_ms"] == 5000
    assert stages["request"]["self_ms"] == 3000
    assert stages["embedding"]["self_ms"] == 2000
    assert union_ms([(0, 3), (2, 5), (7, 8)]) == 6


def test_thread_context_and_error_are_recorded_without_leaking():
    @timed_decorator
    def failing():
        raise ValueError("synthetic error")

    async def run():
        trace = Trace()
        with trace.active(), trace.span("request"):
            with pytest.raises(ValueError):
                await asyncio.to_thread(failing)
        assert _trace.get() is None
        events = trace.export()["events"]
        assert events[1]["parent"] == 0
        assert events[1]["error_type"] == "ValueError"
    asyncio.run(run())


def timed_decorator(fn):
    return timed(fn, "thread_work")


def test_summary_excludes_warmup_and_errors_and_counts_skipped_stages_as_zero():
    def row(total, *, warmup=False, error=None, stages=None):
        return dict(variant="current", kind="document", mode="agent", warmup=warmup,
                    error=error, total_ms=total, stages=stages or {})
    result, = summarize([row(10000, warmup=True), row(100), row(300, stages={
        "llm.repair": {"self_ms": 200, "calls": 1}}), row(5000, error="timeout")])
    assert result["median_ms"] == 200
    assert result["p95_ms"] == 300
    assert result["errors"] == 1
    assert result["llm_calls_mean"] == 0.5
    assert result["stage_self_mean_ms"]["llm.repair"] == 100


def test_full_agent_trace_separates_generation_grounding_and_repair():
    async def run():
        retriever = FakeRetriever()
        factory = lambda: ToolExecutor(retriever, None, None, 10000)
        agent = Agent(Settings(), factory)
        await agent.client.close()
        agent.client = FakeLLM([
            [_tool_delta("search_documents", {"query": "надбавка"})],
            [_delta("Надбавка 8 % [1].")],
        ], verdict=['{"supported": false}', '{"supported": true}'], repairs=["Надбавка 4 % [1]."])
        original = Agent._step
        with instrument(agent):
            row = await measure(agent, factory, dict(id="doc", kind="document", q="Какая надбавка?"), "agent")
        assert Agent._step is original
        assert row["error"] is None
        stages = row["stages"]
        assert stages["llm.agent_step"]["calls"] == 2
        assert stages["llm.grounding"]["calls"] == 2
        assert stages["llm.repair"]["calls"] == 1
        assert stages["context_assembly"]["calls"] == 1
        assert row["visible_first_token_ms"] >= max(
            e["end_ms"] for e in row["events"] if e["stage"] == "llm.grounding")
        assert all("first_content_ms" in e for e in row["events"] if e["stage"].startswith("llm.")
                   and not e.get("tool_calls"))
    asyncio.run(run())


def test_directory_hit_bypasses_embedding_and_reranking(monkeypatch, tmp_path):
    from app.rag import retriever as module
    from app.rag.catalog import Catalog
    from app.rag.retriever import Retriever
    from .test_agent import _chunk

    def unexpected():
        raise AssertionError("Exact directory hit should not load embedding model")

    monkeypatch.setattr(module, "get_embedder", unexpected)
    index = NS(directory_search=lambda query, filters: [_chunk(1)])
    retriever = Retriever(Settings(), index)
    factory = lambda: ToolExecutor(retriever, index, Catalog(tmp_path), 10000)

    async def run():
        agent = Agent(Settings(), factory)
        try:
            with instrument(agent):
                row = await measure(agent, factory,
                                    dict(id="dir", kind="directory", q="Телефон Иванова"), "tools")
            assert row["error"] is None
            assert "query_embedding" not in row["stages"]
            assert "rerank" not in row["stages"]
            assert row["stages"]["context_assembly"]["calls"] == 1
        finally:
            await agent.client.close()
    asyncio.run(run())


def test_document_trace_includes_embedding_qdrant_and_candidate_count(monkeypatch):
    from app.rag import embeddings, retriever as module
    from app.rag.index import ChunkIndex
    from .test_agent import _chunk

    embedder = embeddings.Embedder.__new__(embeddings.Embedder)
    embedder.batch_size = 1
    embedder.model = NS(encode=lambda texts, **kwargs: dict(
        dense_vecs=[[0.1]], lexical_weights=[{"12": 0.9}]))
    reranker = embeddings.Reranker.__new__(embeddings.Reranker)
    reranker.max_length = 512
    reranker.model = NS(compute_score=lambda pairs, **kwargs: [0.9] * len(pairs))
    monkeypatch.setattr(module, "get_embedder", lambda: embedder)
    monkeypatch.setattr(module, "get_reranker", lambda: reranker)
    index = ChunkIndex.__new__(ChunkIndex)
    index.collection = "test"
    index.client = NS(query_points=lambda *args, **kwargs: NS(points=[NS(payload=_chunk(1).model_dump())]))
    retriever = module.Retriever(Settings(), index)

    async def run():
        agent = Agent(Settings(), lambda: None)
        try:
            trace = Trace()
            with instrument(agent), trace.active(), trace.span("request"):
                hits = retriever.search("Какая надбавка?")
            assert len(hits) == 1
            stages = trace.export()["stages"]
            assert all(stages[s]["calls"] == 1 for s in ["query_embedding", "qdrant.hybrid", "rerank"])
            rerank, = [e for e in trace.events if e["stage"] == "rerank"]
            assert rerank["pairs"] == 1
            assert rerank["max_length"] == 512
        finally:
            await agent.client.close()
    asyncio.run(run())
