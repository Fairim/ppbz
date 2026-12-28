"""Read-only latency probe; does not change the index or serving configuration.

Run in the server's backend environment (requires spare RAM/VRAM for a second
copy of embedding/reranking models). For example:

    python -m app.profile_latency --questions /tmp/latency_questions.jsonl \
        --repeat 3 --out /tmp/latency.json

Questions: {"id":"phone", "kind":"directory", "q":"Телефон Иванова"}
and {"id":"rule", "kind":"document", "q":"Какая надбавка за вредность?"}.
Use actual questions from the deployed corpus. Optional source/expect/answer
fields use the same format as app.eval. Timings include network/queue waits.
"""

import argparse
import asyncio
from collections import defaultdict
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from functools import wraps
import importlib.metadata
import json
import math
from pathlib import Path
import platform
import statistics
import time
from unittest.mock import patch


_trace = ContextVar("latency_trace", default=None)
_parent = ContextVar("latency_parent", default=None)


def union_ms(intervals):
    end = total = 0.0
    for start, stop in sorted(intervals):
        total += max(0.0, stop - max(start, end))
        end = max(end, stop)
    return total


class Trace:
    def __init__(self, clock=time.perf_counter):
        self.clock = clock
        self.started = clock()
        self.events = []

    def now(self):
        return (self.clock() - self.started) * 1000

    @contextmanager
    def span(self, name, **details):
        event = {"id": len(self.events), "parent": _parent.get(), "stage": name,
                 "start_ms": self.now(), **details}
        self.events.append(event)
        token = _parent.set(event["id"])
        try:
            yield event
        except BaseException as exc:
            event["error_type"] = type(exc).__name__
            raise
        finally:
            event["end_ms"] = self.now()
            event["ms"] = event["end_ms"] - event["start_ms"]
            _parent.reset(token)

    @contextmanager
    def active(self):
        token, parent = _trace.set(self), _parent.set(None)
        try:
            yield self
        finally:
            _parent.reset(parent)
            _trace.reset(token)

    def export(self):
        stages = defaultdict(lambda: {"calls": 0, "inclusive_ms": 0.0, "self_ms": 0.0})
        for event in self.events:
            children = [(c["start_ms"], c["end_ms"]) for c in self.events
                        if c["parent"] == event["id"] and "end_ms" in c]
            event["self_ms"] = max(0.0, event["ms"] - union_ms(children))
            row = stages[event["stage"]]
            row["calls"] += 1
            row["inclusive_ms"] += event["ms"]
            row["self_ms"] += event["self_ms"]
        # Nested inclusive times must never be added to estimate total latency.
        return {"stages": dict(stages), "events": self.events}


def timed(fn, stage, describe=None):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        trace = _trace.get()
        if trace is None:
            return fn(*args, **kwargs)
        details = describe(*args, **kwargs) if describe else {}
        with trace.span(stage, **details) as event:
            result = fn(*args, **kwargs)
            if isinstance(result, list):
                event["results"] = len(result)
            return result
    return wrapper


def llm_phase(messages):
    from app.rag import prompt_no_borders, prompts

    system = messages[0].get("content", "") if messages else ""
    if system == prompts.GROUNDING_PROMPT:
        return "llm.grounding"
    if system == prompts.REPAIR_PROMPT:
        return "llm.repair"
    if system == prompt_no_borders.GENERAL_EXPLANATION_PROMPT:
        return "llm.general_explanation"
    return "llm.agent_step"


@contextmanager
def instrument(agent):
    """Temporary hooks, only in this sequential probe process; always restored."""
    from app.rag import embeddings, retriever
    from app.rag.agent import Agent
    from app.rag.catalog import Catalog
    from app.rag.index import ChunkIndex
    from app.rag.tools import ToolExecutor

    def rerank_details(self, query, passages):
        return {"pairs": len(passages), "passage_chars": sum(map(len, passages)),
                "max_length": self.max_length}

    hooks = [
        (retriever, "get_embedder", "embedding_model_access", None),
        (retriever, "get_reranker", "reranker_model_access", None),
        (embeddings.Embedder, "embed", "query_embedding", None),
        (embeddings.Reranker, "score", "rerank", rerank_details),
        (retriever.Retriever, "search", "retrieval", None),
        (ChunkIndex, "hybrid_search", "qdrant.hybrid", None),
        (ChunkIndex, "directory_search", "qdrant.directory_exact", None),
        (ChunkIndex, "document_chunks", "qdrant.document_chunks", None),
        (ChunkIndex, "get", "qdrant.get", None),
        (ChunkIndex, "refs_of_type", "qdrant.refs_of_type", None),
        (Catalog, "match", "catalog.match", None),
        (ToolExecutor, "run", "tool", lambda self, name, raw_args: {"tool": name}),
        (ToolExecutor, "_render", "context_assembly", None),
    ]
    original_step = Agent._step

    @wraps(original_step)
    async def step(self, messages, result, model, tools, hold, **options):
        trace = _trace.get()
        if trace is None or self is not agent:
            async for event in original_step(self, messages, result, model, tools, hold, **options):
                yield event
            return
        client = options.get("client") or self.client
        completions = client.chat.completions
        with trace.span(llm_phase(messages), model=model, tools=tools, hold=hold,
                        input_chars=len(json.dumps(messages, ensure_ascii=False))) as span:
            with patch.object(completions, "create", track_create(completions.create)):
                async for event in original_step(self, messages, result, model, tools, hold, **options):
                    yield event
            span.update(output_chars=len(result.content), tool_calls=len(result.tool_calls))

    def track_create(original_create):
        async def create(**kwargs):
            trace = _trace.get()
            span = trace.events[_parent.get()]
            stream = await original_create(**kwargs)
            span["stream_open_ms"] = trace.now() - span["start_ms"]

            async def consume():
                async for chunk in stream:
                    for choice in chunk.choices:
                        delta = choice.delta
                        if delta.content and "first_content_ms" not in span:
                            span["first_content_ms"] = trace.now() - span["start_ms"]
                        if delta.tool_calls and "first_tool_ms" not in span:
                            span["first_tool_ms"] = trace.now() - span["start_ms"]
                        reasoning = getattr(delta, "reasoning_content", None) or getattr(delta, "reasoning", None)
                        if isinstance(reasoning, str):
                            span["reasoning_chars"] = span.get("reasoning_chars", 0) + len(reasoning)
                    yield chunk
            return consume()
        return create

    with ExitStack() as stack:
        for target, name, stage, describe in hooks:
            stack.enter_context(patch.object(target, name, timed(getattr(target, name), stage, describe)))
        stack.enter_context(patch.object(Agent, "_step", step))
        yield


async def measure(agent, executor_factory, item, mode):
    trace = Trace()
    answer, sources, error, first = "", [], None, None
    with trace.active():
        try:
            with trace.span("request"):
                if mode == "tools":
                    executor = executor_factory()
                    executor.question = executor.scope_question = item["q"]
                    output = await asyncio.to_thread(executor.run, "search_documents", {"query": item["q"]})
                    shown_chars = len(output)
                else:
                    shown_chars = 0
                    async for event in agent.run([{"role": "user", "content": item["q"]}]):
                        if event["type"] == "token" and event["text"]:
                            if first is None:
                                first = trace.now()
                            answer += event["text"]
                        elif event["type"] == "sources":
                            sources = event["items"]
                        elif event["type"] == "error":
                            error = event["message"]
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
            shown_chars = 0
    quality = {}
    if mode == "tools" and not error and item.get("source") and item.get("expect"):
        from app.eval import _matches
        quality["expected_evidence_shown"] = any(
            src.n in executor.evidence and _matches(src.chunk, item) for src in executor.sources.values())
    if mode == "agent" and item.get("answer"):
        import re
        from app.eval import _squash
        quality["answer_regex_ok"] = bool(answer) and all(
            re.search(_squash(pattern), _squash(answer)) for pattern in item["answer"])
        if quality["answer_regex_ok"] and item.get("source"):
            from types import SimpleNamespace
            from app.eval import _check_citations
            quality["citations"] = _check_citations(answer, item, {
                s["n"]: SimpleNamespace(source_file=s["source_file"]) for s in sources})
    return {"id": item["id"], "kind": item["kind"], "mode": mode,
            "total_ms": trace.events[0]["ms"], "visible_first_token_ms": first,
            "answer_chars": len(answer), "sources": len(sources), "shown_chars": shown_chars,
            "error": error, **quality, **trace.export()}


def percentile(values, fraction):
    values = sorted(values)
    return values[max(0, math.ceil(len(values) * fraction) - 1)]


def summarize(rows):
    groups = defaultdict(list)
    for row in rows:
        if not row["warmup"]:
            groups[(row["variant"], row["kind"], row["mode"])].append(row)
    result = []
    for (variant, kind, mode), samples in sorted(groups.items()):
        good = [r for r in samples if not r["error"]]
        totals = [r["total_ms"] for r in good]
        first_tokens = [r["visible_first_token_ms"] for r in good
                        if r.get("visible_first_token_ms") is not None]
        stages = defaultdict(list)
        for row in good:
            for name, stage in row["stages"].items():
                if name != "request":
                    stages[name].append(stage["self_ms"])
        result.append({"variant": variant, "kind": kind, "mode": mode,
                       "n": len(samples), "errors": len(samples) - len(good),
                       "median_ms": statistics.median(totals) if totals else None,
                       "p95_ms": percentile(totals, .95) if totals else None,
                       "visible_first_token_median_ms": statistics.median(first_tokens) if first_tokens else None,
                       "llm_calls_mean": sum(sum(s["calls"] for name, s in r["stages"].items()
                                                  if name.startswith("llm.")) for r in good) / len(good) if good else None,
                       "answer_regex_labeled": sum("answer_regex_ok" in r for r in good),
                       "answer_regex_passed": sum(r.get("answer_regex_ok", False) for r in good),
                       # Zero for requests that skipped a stage; avoids conditional averages.
                       "stage_self_mean_ms": {k: sum(v) / len(good) for k, v in stages.items()}})
    return result


async def run_probe(args):
    from app.config import Settings
    from app.rag.agent import Agent
    from app.rag.catalog import Catalog
    from app.rag.index import ChunkIndex
    from app.rag.retriever import Retriever
    from app.rag.tools import ToolExecutor

    items = [json.loads(line) for line in args.questions.read_text("utf-8").splitlines() if line.strip()]
    if not items or any(not i.get("id") or not i.get("q") or i.get("kind") not in
                        ("directory", "document") for i in items):
        raise ValueError("Each question needs id, q and kind=directory|document")
    settings = Settings()
    index, catalog = ChunkIndex(settings), Catalog(settings.meta_dir)
    # Read-only connectivity/index check before loading any model.
    info = index.client.get_collection(index.collection)
    from app.rag.embeddings import _device
    effective_device = _device(settings)
    selected = ("llm_model", "embed_model", "rerank_model", "use_reranker", "embed_device",
                "rerank_candidates", "rerank_max_length", "retrieve_candidates", "retrieve_top_k",
                "agent_max_steps", "agent_direct_search", "agent_direct_max_completion_tokens",
                "agent_context_chars", "llm_grounding_model", "llm_reasoning_effort", "qdrant_collection")
    versions = {}
    for package in ("torch", "FlagEmbedding", "transformers", "openai", "qdrant-client"):
        try:
            versions[package] = importlib.metadata.version(package)
        except importlib.metadata.PackageNotFoundError:
            versions[package] = None
    report = {"created_at": datetime.now(timezone.utc).isoformat(),
              "environment": {"platform": platform.platform(), "python": platform.python_version(),
                              "versions": versions, "effective_embedding_device": effective_device},
              "settings": {key: getattr(settings, key) for key in selected},
              "points_count": info.points_count,
              "notes": ["Separate process: model loads do not measure cold start of serving backend.",
                        "Tools probe precedes agent probe; warmup rows excluded from aggregates.",
                        "Wall latency includes network/queue waits; no GPU-kernel or money-cost estimate.",
                        "Inclusive nested times overlap; use self_ms for attribution.",
                        "Small-sample p95 is descriptive, not a production SLA."],
              "runs": []}

    def save():
        report["summary"] = summarize(report["runs"])
        args.out.parent.mkdir(parents=True, exist_ok=True)
        temporary = args.out.with_suffix(args.out.suffix + ".tmp")
        temporary.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", "utf-8")
        temporary.replace(args.out)

    variants = [("current", settings)]
    if args.compare_no_rerank and settings.use_reranker:
        variants.append(("no_rerank", settings.model_copy(update={"use_reranker": False})))
    save()
    try:
        for variant, config in variants:
            retriever = Retriever(config, index)

            def executor_factory():
                return ToolExecutor(retriever, index, catalog, config.agent_context_chars)

            agent = Agent(config, executor_factory)
            try:
                with instrument(agent):
                    for repeat in range(args.warmup + args.repeat):
                        for item in items:
                            for mode in (["tools"] if args.tools_only else ["tools", "agent"]):
                                row = await measure(agent, executor_factory, item, mode)
                                row.update(variant=variant, repeat=repeat, warmup=repeat < args.warmup)
                                report["runs"].append(row)
                                save()
                                print(f"{variant} {item['kind']} {item['id']} {mode}: "
                                      f"{row['total_ms']/1000:.3f}s error={bool(row['error'])}", flush=True)
            finally:
                await agent.client.close()
    finally:
        save()
        index.client.close()
    print(json.dumps(report["summary"], ensure_ascii=False, indent=2))


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--questions", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--repeat", type=int, default=3)
    parser.add_argument("--warmup", type=int, default=1)
    parser.add_argument("--tools-only", action="store_true")
    parser.add_argument("--compare-no-rerank", action="store_true",
                        help="Diagnostic comparison only; does not change serving settings")
    args = parser.parse_args()
    if args.repeat < 1 or args.warmup < 0:
        parser.error("repeat must be >= 1 and warmup >= 0")
    if args.out.resolve() == args.questions.resolve():
        parser.error("Output must not overwrite the questions file")
    asyncio.run(run_probe(args))


if __name__ == "__main__":
    main()
