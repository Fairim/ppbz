"""Оценка качества на наборе вопросов backend/eval/questions.jsonl.

    python -m app.eval                     # поиск: hit@1, hit@5, MRR
    python -m app.eval --answers           # + ответы агента (нужна LLM)
    python -m app.eval --answers --model qwen2.5:3b-instruct
    python -m app.eval --check             # сверить вопросы с чанками (без поиска и LLM)

Поиск засчитывается, если в выдаче есть чанк нужного документа, содержащий фразу `expect`.
Ответ засчитывается, если в нём есть все `answer` (регулярные выражения, пробелы игнорируются).

Для ответов сохраняются вызовы инструментов (аргументы и показанные модели фрагменты) и диагноз ошибки:
`not_shown` — нужный фрагмент модели не показан (виноваты запрос/фильтры агента или лимит контекста),
`not_used` — показан, но ответ неверный (виновата модель).

У верных ответов проверяются ссылки (`cite`): значение из `answer` должно ссылаться [N] на документ `source`.
Берутся ссылки абзаца, где стоит значение, а если их там нет — все ссылки ответа (блок «Источник: [1]»).
`ok` — есть ссылка на нужный документ; `wrong` — ссылки только на другие документы или на несуществующие
номера; `missing` — ссылок нет. Строгая точность (`strict_accuracy`) засчитывает ответ, только если `cite` = ok.
"""

import argparse
import asyncio
import json
import re
import time
from pathlib import Path

from app.config import Settings
from app.rag.tools import ref_numbers, resolve_ref

QUESTIONS = Path(__file__).resolve().parents[1] / "eval" / "questions.jsonl"


def _squash(s: str) -> str:
    return re.sub(r"\s+", "", s).lower().replace("ё", "е")


def load(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text("utf-8").splitlines() if line.strip()]


def _matches(chunk, it: dict) -> bool:
    return chunk.source_file.startswith(it["source"]) and _squash(it["expect"]) in _squash(chunk.text)


def _label(chunk) -> str:
    return f"{chunk.source_file[:20]} {chunk.point_ref}"


def check_questions(items: list[dict], chunks: list) -> list[str]:
    """Проблемы набора вопросов по готовым чанкам: фраза `expect` не найдена в документе `source`
    (опечатка, разрыв фразы границей чанка) или найдена в нескольких чанках (неоднозначный вопрос)."""
    problems = []
    for it in items:
        if not it.get("expect"):
            continue
        if not any(c.source_file.startswith(it["source"]) for c in chunks):
            problems.append(f"{it['id']}: нет чанков документа {it['source']}")
            continue
        found = [c for c in chunks if _matches(c, it)]
        if not found:
            problems.append(f"{it['id']}: фраза не найдена: {it['expect']!r}")
        elif len(found) > 1:
            problems.append(f"{it['id']}: фраза в {len(found)} чанках: {[_label(c) for c in found[:4]]}")
    return problems


def eval_retrieval(items: list[dict], retriever, k: int) -> list[dict]:
    rows = []
    for it in items:
        if not it.get("expect"):
            continue
        t = time.perf_counter()
        hits = retriever.search(it["q"], top_k=k)
        rank = next((i + 1 for i, h in enumerate(hits) if _matches(h.chunk, it)), None)
        rows.append({"id": it["id"], "rank": rank, "sec": round(time.perf_counter() - t, 2),
                     "top": [_label(h.chunk) for h in hits[:3]]})
    return rows


QUESTION_TIMEOUT = 300  # с; страховка от зависшего ответа, чтобы прогон не вставал целиком


_SOURCE_LINE = re.compile(r"^\s*\[\d+\]")  # строка списка источников, который модель дописала сама


def _check_citations(answer: str, it: dict, by_n: dict) -> str:
    body = "\n".join(line for line in answer.splitlines() if not _SOURCE_LINE.match(line))
    paragraphs = [p for p in re.split(r"\n\s*\n", body) if p.strip()]
    verdicts = []
    for pattern in it["answer"]:
        # Номера сводятся к существующим источникам так же, как их показывает интерфейс ([11] → [1])
        refs = [n for p in paragraphs if re.search(_squash(pattern), _squash(p)) for n in ref_numbers(p)]
        refs = refs or ref_numbers(answer)
        if not refs:
            verdicts.append("missing")
        elif any((r := resolve_ref(n, by_n)) is not None and by_n[r].source_file.startswith(it["source"])
                 for n in refs):
            verdicts.append("ok")
        else:
            verdicts.append("wrong")
    return "wrong" if "wrong" in verdicts else "missing" if "missing" in verdicts else "ok"


def _trace(executor, it: dict, answer: str, ok: bool) -> dict:
    """Что агент искал и что увидела модель; показан ли ей нужный фрагмент; верны ли ссылки."""
    by_n = {s.n: s.chunk for s in executor.sources.values()}
    calls = [{"name": c["name"], "args": c["args"], "hidden": c["hidden"],
              "shown": [f"[{n}] {_label(by_n[n])}" for n in c["shown"]]} for c in executor.trace]
    shown = {n for c in executor.trace for n in c["shown"]}
    expected = [n for n in sorted(shown) if it.get("expect") and _matches(by_n[n], it)]
    cite = _check_citations(answer, it, by_n) if ok and it.get("source") and it.get("answer") else None
    return {"calls": calls, "expected_shown": expected if it.get("expect") else None, "cite": cite}


async def _ask(agent, question: str) -> dict:
    answer, tools, error = "", [], None
    t = time.perf_counter()
    first = None

    async def consume() -> None:
        nonlocal answer, error, first
        async for ev in agent.run([{"role": "user", "content": question}]):
            if ev["type"] == "token":
                first = first or time.perf_counter() - t
                answer += ev["text"]
            elif ev["type"] == "tool":
                tools.append(ev["name"])
            elif ev["type"] == "error":
                error = ev["message"]

    try:
        await asyncio.wait_for(consume(), QUESTION_TIMEOUT)
    except TimeoutError:
        error = f"timeout {QUESTION_TIMEOUT} s"
    return {"answer": answer, "tools": tools, "error": error,
            "ttft": round(first or 0, 1), "sec": round(time.perf_counter() - t, 1)}


async def _eval_answers(items: list[dict], agent) -> list[dict]:
    # Перехватываем исполнитель инструментов, чтобы после ответа прочитать его журнал
    executors = []
    make = agent.executor_factory
    agent.executor_factory = lambda: executors.append(make()) or executors[-1]
    rows = []
    for it in items:
        res = await _ask(agent, it["q"])
        text = _squash(res["answer"])
        if it.get("kind") == "smalltalk":
            ok = not res["tools"] and bool(res["answer"].strip())
        else:
            ok = bool(res["answer"]) and all(re.search(_squash(p), text) for p in it["answer"])
        res |= _trace(executors[-1], it, res["answer"], ok)
        res["diagnosis"] = None if ok or res["expected_shown"] is None else \
            "not_used" if res["expected_shown"] else "not_shown"
        rows.append({"id": it["id"], "ok": ok, **res})
        print(f"{'✓' if ok else '✗'} {it['id']:<18} {res['sec']:>5}s tools={res['tools']} "
              f"{(res['error'] or '')}{res['answer'][:120].replace(chr(10), ' ')}", flush=True)
        if res["cite"] not in (None, "ok"):
            print(f"    ⚠ ссылки: {res['cite']}")
        if not ok:
            print(f"    диагноз: {res['diagnosis']}, нужный фрагмент: {res['expected_shown']}")
            for c in res["calls"]:
                hidden = f" (+{c['hidden']} отрезано лимитом)" if c["hidden"] else ""
                print(f"    {c['name']} {json.dumps(c['args'], ensure_ascii=False)} → {c['shown']}{hidden}")
    return rows


def eval_answers(items: list[dict], agent) -> list[dict]:
    # Один event loop на весь прогон: HTTP-клиент агента (AsyncOpenAI) держит соединения,
    # привязанные к циклу, — новый asyncio.run() на каждый вопрос приводил к зависаниям.
    return asyncio.run(_eval_answers(items, agent))


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--questions", type=Path, default=QUESTIONS)
    p.add_argument("--k", type=int, default=5)
    p.add_argument("--answers", action="store_true", help="оценить ответы агента")
    p.add_argument("--model", help="модель LLM вместо RAG_LLM_MODEL")
    p.add_argument("--only", help="id вопросов через запятую")
    p.add_argument("--out", type=Path, help="сохранить подробности в JSON")
    p.add_argument("--check", action="store_true", help="только сверить вопросы с чанками")
    args = p.parse_args()

    settings = Settings()
    if args.model:
        settings.llm_model = args.model
    items = load(args.questions)
    if args.only:
        items = [it for it in items if it["id"] in args.only.split(",")]
    if args.check:
        from app.b1_core.models import Chunk

        chunks = [Chunk.model_validate_json(line) for f in settings.chunks_dir.glob("*/chunks.jsonl")
                  for line in f.read_text("utf-8").splitlines() if line.strip()]
        problems = check_questions(items, chunks)
        print("\n".join(problems) or "ок")
        print(f"Проверено вопросов: {len(items)}, проблем: {len(problems)}")
        return

    from app.api.deps import AppState

    state = AppState.create(settings)
    report: dict = {"model": settings.llm_model}

    rows = eval_retrieval(items, state.retriever, args.k)
    for r in rows:
        if r["rank"] != 1:
            print(f"поиск: {r['id']:<18} rank={r['rank']} top={r['top']}")
    n = len(rows) or 1
    report["retrieval"] = {
        "n": len(rows),
        "hit@1": round(sum(r["rank"] == 1 for r in rows) / n, 3),
        f"hit@{args.k}": round(sum(r["rank"] is not None for r in rows) / n, 3),
        "mrr": round(sum(1 / r["rank"] for r in rows if r["rank"]) / n, 3),
        "sec_avg": round(sum(r["sec"] for r in rows) / n, 2),
    }
    print("Поиск:", json.dumps(report["retrieval"], ensure_ascii=False))

    if args.answers:
        ans = eval_answers(items, state.agent)
        m = len(ans) or 1
        report["answers"] = {
            "n": len(ans),
            "accuracy": round(sum(a["ok"] for a in ans) / m, 3),
            "strict_accuracy": round(sum(a["ok"] and a["cite"] in (None, "ok") for a in ans) / m, 3),
            "cite_wrong": sum(a["cite"] == "wrong" for a in ans),
            "cite_missing": sum(a["cite"] == "missing" for a in ans),
            "errors": sum(bool(a["error"]) for a in ans),
            "sec_avg": round(sum(a["sec"] for a in ans) / m, 1),
            "ttft_avg": round(sum(a["ttft"] for a in ans) / m, 1),
            "not_shown": sum(a["diagnosis"] == "not_shown" for a in ans),
            "not_used": sum(a["diagnosis"] == "not_used" for a in ans),
        }
        print(f"Ответы ({settings.llm_model}):", json.dumps(report["answers"], ensure_ascii=False))
        report["details"] = ans
    report["retrieval_details"] = rows

    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2), "utf-8")


if __name__ == "__main__":
    main()
