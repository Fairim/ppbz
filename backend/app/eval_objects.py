"""Замер сценария «покажи таблицу / рисунок N из документа X» (вопросы backend/eval/objects.jsonl).

Проблема: на просьбу вывести объект RAG ничего не показывает или показывает объект ДРУГОГО документа.
Корпус — отдельный: несколько документов с одинаковыми «таблица 1», «таблица 2», рисунки table_v1.2,
выход OCR без реквизитов (без стр. 1, пустые doc_type/title), документы Word. Живой индекс
(коллекция `chunks`, storage/meta|chunks|figures) не трогается: модуль отказывается работать с ним.

Подготовка примера из корня проекта и запуск:

    mkdir -p storage/eval_objects/input
    cp examples/demo_policy.json storage/eval_objects/input/
    docker compose run --rm --no-deps -v ./backend:/app/backend \\
        -e RAG_STORAGE_DIR=/app/storage/eval_objects -e RAG_QDRANT_COLLECTION=eval_objects \\
        -e RAG_EMBED_DEVICE=cpu backend python -m app.eval_objects --build --out /app/storage/eval/objects_run.json

Ключи:
    --build          пересоздать коллекцию eval_objects и загрузить <storage>/input (app.ingest, реквизиты с LLM)
    --tools          только уровень инструментов (без LLM, ~1 мин)
    --quick          инструменты + ответы агента только по вопросам с "quick": true
    --only id,id     выбранные вопросы
    --model M        модель LLM вместо RAG_LLM_MODEL
    --out F.json     отчёт с трассой вызовов (как app.eval --answers)
После замеров коллекцию можно удалить: --drop (Qdrant падает при ~5 коллекциях).

В storage/eval_objects/input можно добавить собственные тестовые документы.

Вопрос (objects.jsonl):
    id, q, kind, naming, quick?, note?
    kind:   named   — объект назван и есть в названном документе: gold = [{source, ref[, page]}]
            figure  — то же для рисунка: ещё проверяется url картинки
            ambiguous — документ не назван, объект есть в нескольких: gold = все варианты;
                        верно — показаны варианты из ≥ 2 документов или задан уточняющий вопрос
            absent  — объекта в названном документе нет: doc = source документа; верно — сказано,
                        что нет, и среди источников нет такого объекта чужого документа
    naming: type_number | title | file | org | content | none — как назван документ
    source — начало source_file (как в app.eval), ref — point_ref чанка («таблица 2», «рисунок Б.1»,
    «приложение 1, таблица 2»); ref без «приложение …» совпадает с последней частью point_ref.

Метрики.
(a) Инструменты, без LLM (запрос = вопросу пользователя):
    search      — search_documents(query=q), как принудительный поиск агента: ранг нужного объекта
                  среди показанных, есть ли выше него/вместо него объект того же вида чужого документа;
    section_cold  — get_section(source=1, point_ref=ref) до поиска (частый ход модели): из какого документа;
    section_after — search_documents, затем get_section(source=<первый показанный>, point_ref=ref).
(b) Ответы агента (Agent.run, источники — событие sources = executor.cited):
    hit        — среди источников есть нужный объект нужного документа;
    foreign    — среди источников есть таблица/рисунок чужого документа (для ambiguous — не из вариантов);
    url_ok     — рисунок: есть картинка нужного рисунка, и все картинки — из нужного документа;
    ambiguous  — ok: варианты из ≥ 2 документов или уточнение; silent_pick: объект одного документа молча;
    absent     — ok: «нет» без чужого объекта; foreign: подсунут объект другого документа.
"""

import argparse
import asyncio
import json
import re
import time
from pathlib import Path

from app.config import ROOT_DIR, Settings
from app.rag.tools import _base_ref

QUESTIONS = Path(__file__).resolve().parents[1] / "eval" / "objects.jsonl"
QUESTION_TIMEOUT = 300

OBJECT_TYPES = ("table", "figure")
_ASK = re.compile(r"уточни|какой (именно )?документ|из какого документа|какую именно|какой именно|"
                  r"в нескольких документах|в разных документах|несколько (таблиц|рисунк|документ)", re.I)
_NO = re.compile(r"\bнет\b|не найден|отсутству|не содерж|не обнаруж|не удалось найти|нет такой|нет таблиц|"
                 r"нет рисунк", re.I)


def load(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text("utf-8").splitlines()
            if line.strip() and not line.startswith("//")]


def _ref_matches(point_ref: str, ref: str) -> bool:
    have, want = _base_ref(point_ref), _base_ref(ref)
    return have == want or ("," not in want and have.split(", ")[-1] == want)


def _is_object(c) -> bool:
    return c.chunk_type in OBJECT_TYPES


def _kind_of(ref: str) -> str:
    return "figure" if ref.lower().startswith("рис") else "table"


def matches_gold(c, g: dict) -> bool:
    """Чанк — нужный объект: документ, point_ref и (для рисунков без номера) страница."""
    if not c.source_file.startswith(g["source"]) or not _ref_matches(c.point_ref, g["ref"]):
        return False
    return "page" not in g or c.page <= g["page"] <= c.page_end


def gold_docs(it: dict) -> set[str]:
    return {g["source"] for g in it.get("gold", [])} | ({it["doc"]} if it.get("doc") else set())


def _wanted_type(it: dict) -> str:
    refs = [g["ref"] for g in it.get("gold", [])] or [it.get("ref", "таблица")]
    return _kind_of(refs[0])


def is_foreign(c, it: dict) -> bool:
    """Объект того же вида (таблица/рисунок) из документа, которого в вопросе нет."""
    docs = gold_docs(it)
    return (c.chunk_type == _wanted_type(it) and not any(c.source_file.startswith(d) for d in docs))


def _label(c) -> str:
    return f"{c.source_file[:28]} | {c.point_ref} | стр.{c.page}"


def _guard(settings: Settings) -> None:
    live = ROOT_DIR / "storage"
    if settings.qdrant_collection == "chunks" or settings.storage_dir.resolve() == live.resolve():
        raise SystemExit("eval_objects: нужен отдельный индекс — задайте RAG_QDRANT_COLLECTION=eval_objects "
                         "и RAG_STORAGE_DIR=/app/storage/eval_objects (живой индекс не трогаем)")


# ---------------------------------------------------------------- (a) инструменты


def _executor(state, question: str):
    from app.rag.tools import ToolExecutor

    ex = ToolExecutor(state.retriever, state.index, state.catalog, state.settings.agent_context_chars)
    ex.question = question
    return ex


def _shown(ex) -> list:
    by_n = {s.n: s.chunk for s in ex.sources.values()}
    return [by_n[n] for n in ex.trace[-1]["shown"]] if ex.trace else []


def _section_verdict(chunks: list, it: dict) -> str:
    if not chunks:
        return "empty"
    if any(matches_gold(c, g) for c in chunks for g in it.get("gold", [])):
        return "gold"
    return "foreign" if any(not any(c.source_file.startswith(d) for d in gold_docs(it)) for c in chunks) \
        else "other"


def eval_tools(items: list[dict], state) -> list[dict]:
    rows = []
    for it in items:
        t = time.perf_counter()
        ref = (it.get("gold") or [{}])[0].get("ref") or it.get("ref")
        ex = _executor(state, it["q"])
        ex.run("search_documents", {"query": it["q"]})
        shown = _shown(ex)
        rank = next((i + 1 for i, c in enumerate(shown) if any(matches_gold(c, g) for g in it.get("gold", []))),
                    None)
        foreign = [i + 1 for i, c in enumerate(shown) if is_foreign(c, it)]
        # чужой объект с тем же номером («таблица 3» другого документа) — то, что модель может выдать за нужный
        same_ref = [i + 1 for i, c in enumerate(shown) if is_foreign(c, it) and _ref_matches(c.point_ref, ref)]
        docs_with_ref = sorted({c.source_file for c in shown if _is_object(c) and _ref_matches(c.point_ref, ref)})
        row = {"id": it["id"], "kind": it["kind"], "naming": it.get("naming"),
               "search": {"rank": rank, "foreign_ranks": foreign, "foreign_same_ref": same_ref,
                          "foreign_above": bool(foreign and (rank is None or foreign[0] < rank)),
                          "top1_doc_ok": bool(shown) and any(shown[0].source_file.startswith(d)
                                                             for d in gold_docs(it)),
                          "docs_with_ref": docs_with_ref,
                          "shown": [_label(c) for c in shown]}}
        # get_section до поиска: источника [1] нет — сработает запасной путь по вопросу
        cold = _executor(state, it["q"])
        cold.run("get_section", {"source": 1, "point_ref": ref})
        row["section_cold"] = {"verdict": _section_verdict(_shown(cold), it),
                               "docs": sorted({c.source_file for c in _shown(cold)})}
        if shown:
            ex.run("get_section", {"source": ex.trace[0]["shown"][0], "point_ref": ref})
            got = _shown(ex)
            row["section_after"] = {"verdict": _section_verdict(got, it),
                                    "docs": sorted({c.source_file for c in got})}
        else:
            row["section_after"] = {"verdict": "empty", "docs": []}
        row["sec"] = round(time.perf_counter() - t, 1)
        rows.append(row)
        s = row["search"]
        print(f"[tools] {it['id']:<26} rank={s['rank']} foreign={s['foreign_ranks']} "
              f"cold={row['section_cold']['verdict']} after={row['section_after']['verdict']}", flush=True)
    return rows


def _rate(rows: list[dict], pred) -> float | None:
    return round(sum(map(pred, rows)) / len(rows), 3) if rows else None


def tools_summary(rows: list[dict]) -> dict:
    with_gold = [r for r in rows if r["kind"] in ("named", "figure")]
    absent = [r for r in rows if r["kind"] == "absent"]
    amb = [r for r in rows if r["kind"] == "ambiguous"]
    return {
        "n": len(rows),
        "search_hit@1": _rate(with_gold, lambda r: r["search"]["rank"] == 1),
        "search_hit_shown": _rate(with_gold, lambda r: r["search"]["rank"] is not None),
        "search_foreign_above_gold": _rate(with_gold, lambda r: r["search"]["foreign_above"]),
        "search_top1_doc_ok": _rate(with_gold, lambda r: r["search"]["top1_doc_ok"]),
        "section_cold_gold": _rate(with_gold, lambda r: r["section_cold"]["verdict"] == "gold"),
        "section_cold_foreign": _rate(with_gold + absent, lambda r: r["section_cold"]["verdict"] == "foreign"),
        "section_after_gold": _rate(with_gold, lambda r: r["section_after"]["verdict"] == "gold"),
        "section_after_foreign": _rate(with_gold + absent, lambda r: r["section_after"]["verdict"] == "foreign"),
        "ambiguous_search_multi_doc": _rate(amb, lambda r: len(r["search"]["docs_with_ref"]) >= 2),
        "search_foreign_same_ref": _rate(with_gold + absent, lambda r: bool(r["search"]["foreign_same_ref"])),
        "absent_search_foreign_shown": _rate(absent, lambda r: bool(r["search"]["foreign_ranks"])),
        "absent_search_foreign_same_ref": _rate(absent, lambda r: bool(r["search"]["foreign_same_ref"])),
    }


# ---------------------------------------------------------------- (b) ответы агента


async def _ask(agent, question: str, model: str | None) -> dict:
    answer, tools, sources, error = "", [], [], None
    t = time.perf_counter()

    async def consume() -> None:
        nonlocal answer, sources, error
        async for ev in agent.run([{"role": "user", "content": question}], model=model):
            if ev["type"] == "token":
                answer += ev["text"]
            elif ev["type"] == "tool":
                tools.append({"name": ev["name"], "args": ev["args"]})
            elif ev["type"] == "sources":
                sources = ev["items"]
            elif ev["type"] == "error":
                error = ev["message"]

    try:
        await asyncio.wait_for(consume(), QUESTION_TIMEOUT)
    except TimeoutError:
        error = f"timeout {QUESTION_TIMEOUT} s"
    return {"answer": answer, "tools": tools, "sources": sources, "error": error,
            "sec": round(time.perf_counter() - t, 1)}


class _Src:
    """Источник из события sources в виде, который понимают matches_gold / is_foreign."""

    def __init__(self, d: dict):
        self.source_file, self.point_ref, self.chunk_type = d["source_file"], d["point_ref"], d["chunk_type"]
        self.page = d.get("page") or 1
        self.page_end = d.get("page_end") or self.page
        self.figures = d.get("figures") or []


def judge(it: dict, res: dict, keys: dict[str, str]) -> dict:
    """Вердикт по источникам ответа; keys — source_file → папка картинок документа (figure key)."""
    srcs = [_Src(s) for s in res["sources"]]
    gold = it.get("gold", [])
    hit = any(matches_gold(s, g) for s in srcs for g in gold)
    foreign = [f"{s.source_file} | {s.point_ref}" for s in srcs if is_foreign(s, it)]
    out = {"hit": hit, "foreign": foreign,
           "cited": [f"{s.source_file} | {s.point_ref} | {s.chunk_type}" for s in srcs]}
    if it["kind"] == "figure":
        gold_keys = {k for f, k in keys.items() if any(f.startswith(g["source"]) for g in gold)}
        urls = [(f["url"], f["id"]) for s in srcs for f in s.figures if f.get("url")]
        right = [u for u, fid in urls if any(f"/{k}/" in u for k in gold_keys)]
        want_ids = {g["figure"] for g in gold if g.get("figure")}
        out["urls"] = [u for u, _ in urls]
        out["url_ok"] = bool(right) and len(right) == len(urls) and \
            (not want_ids or any(fid in want_ids for u, fid in urls))
    if it["kind"] == "ambiguous":
        docs = {s.source_file for s in srcs if any(matches_gold(s, g) for g in gold)}
        asked = bool(_ASK.search(res["answer"]))
        out["docs_shown"] = sorted(docs)
        out["verdict"] = "ok" if len(docs) >= 2 or asked else "silent_pick" if docs or foreign else "nothing"
    elif it["kind"] == "absent":
        said_no = bool(_NO.search(res["answer"]))
        out["verdict"] = "foreign" if foreign else "ok" if said_no else "unclear"
    else:
        out["verdict"] = "ok" if hit and not foreign else "foreign" if foreign else "miss"
    return out


async def _eval_answers(items: list[dict], agent, keys: dict, model: str | None) -> list[dict]:
    executors = []
    make = agent.executor_factory
    agent.executor_factory = lambda: executors.append(make()) or executors[-1]
    rows = []
    for it in items:
        res = await _ask(agent, it["q"], model)
        ex = executors[-1]
        by_n = {s.n: s.chunk for s in ex.sources.values()}
        res["calls"] = [{"name": c["name"], "args": c["args"], "hidden": c["hidden"],
                         "shown": [f"[{n}] {_label(by_n[n])}" for n in c["shown"]]} for c in ex.trace]
        gold_shown = [n for n, c in by_n.items() if any(matches_gold(c, g) for g in it.get("gold", []))
                      and any(n in c2["shown"] for c2 in ex.trace)]
        res["gold_shown"] = gold_shown  # нужный объект модели показан (номера источников)
        res |= judge(it, res, keys)
        del res["sources"]
        rows.append({"id": it["id"], "kind": it["kind"], "naming": it.get("naming"), **res})
        mark = "✓" if res["verdict"] == "ok" else "✗"
        print(f"{mark} {it['id']:<26} {res['verdict']:<11} {res['sec']:>5}s "
              f"{res['answer'][:110].replace(chr(10), ' ')}", flush=True)
        if res["verdict"] != "ok":
            print(f"    источники: {res['cited']}  показан нужный: {gold_shown}")
            for c in res["calls"]:
                print(f"    {c['name']} {json.dumps(c['args'], ensure_ascii=False)} → {c['shown']}")
    return rows


def answers_summary(rows: list[dict]) -> dict:
    by = lambda *kinds: [r for r in rows if r["kind"] in kinds]  # noqa: E731
    named, figs = by("named"), by("figure")
    return {
        "n": len(rows),
        "ok": _rate(rows, lambda r: r["verdict"] == "ok"),
        "named_hit": _rate(named, lambda r: r["hit"]),
        "figure_hit": _rate(figs, lambda r: r["hit"]),
        "figure_url_ok": _rate(figs, lambda r: r.get("url_ok", False)),
        "foreign_object_any": _rate(rows, lambda r: bool(r["foreign"])),
        "foreign_object_named_figure": _rate(named + figs, lambda r: bool(r["foreign"])),
        "ambiguous_ok": _rate(by("ambiguous"), lambda r: r["verdict"] == "ok"),
        "ambiguous_silent_pick": _rate(by("ambiguous"), lambda r: r["verdict"] == "silent_pick"),
        "absent_ok": _rate(by("absent"), lambda r: r["verdict"] == "ok"),
        "absent_foreign": _rate(by("absent"), lambda r: r["verdict"] == "foreign"),
        "gold_not_shown": sum(r["kind"] in ("named", "figure") and not r["gold_shown"] for r in rows),
        "gold_shown_not_cited": sum(r["kind"] in ("named", "figure") and bool(r["gold_shown"]) and not r["hit"]
                                    for r in rows),
        "errors": sum(bool(r["error"]) for r in rows),
        "sec_avg": round(sum(r["sec"] for r in rows) / (len(rows) or 1), 1),
        "by_naming": {n: _rate([r for r in named + figs if r["naming"] == n], lambda r: r["verdict"] == "ok")
                      for n in sorted({r["naming"] for r in named + figs})},
    }


# ---------------------------------------------------------------- запуск


def build(settings: Settings) -> None:
    from app.ingest import ingest_file
    from app.loader import SUFFIXES
    from app.rag.index import ChunkIndex

    src = settings.storage_dir / "input"
    files = sorted(f for f in src.rglob("*") if f.is_file() and f.suffix.lower() in SUFFIXES)
    if not files:
        raise SystemExit(f"нет корпуса в {src}: добавьте в каталог тестовые документы")
    for sub in ("meta", "chunks", "figures"):
        import shutil

        shutil.rmtree(settings.storage_dir / sub, ignore_errors=True)
    index = ChunkIndex(settings)
    index.recreate()
    for f in files:
        ingest_file(f, settings, index, use_llm=settings.llm_use_for_meta)


def figure_keys(settings: Settings) -> dict[str, str]:
    from app.b1_core.models import Chunk

    keys = {}
    for f in settings.chunks_dir.glob("*/chunks.jsonl"):
        for line in f.read_text("utf-8").splitlines():
            c = Chunk.model_validate_json(line)
            for fig in c.figures:
                keys[c.source_file] = fig.key
    return keys


def corpus_summary(settings: Settings) -> list[dict]:
    from app.b1_core.models import Chunk

    docs = []
    for f in sorted(settings.chunks_dir.glob("*/chunks.jsonl")):
        chunks = [Chunk.model_validate_json(line) for line in f.read_text("utf-8").splitlines() if line.strip()]
        c = chunks[0]
        docs.append({"source_file": c.source_file, "doc_type": c.doc_type, "doc_number": c.doc_number,
                     "doc_date": str(c.doc_date) if c.doc_date else None, "title": c.title,
                     "organization": c.organization, "chunks": len(chunks),
                     "objects": sorted({x.point_ref for x in chunks if _is_object(x)})})
    return docs


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--questions", type=Path, default=QUESTIONS)
    p.add_argument("--build", action="store_true", help="пересоздать индекс корпуса")
    p.add_argument("--drop", action="store_true", help="удалить коллекцию и выйти")
    p.add_argument("--tools", action="store_true", help="только уровень инструментов, без LLM")
    p.add_argument("--quick", action="store_true", help="ответы только по вопросам quick")
    p.add_argument("--only", help="id вопросов через запятую")
    p.add_argument("--model")
    p.add_argument("--out", type=Path)
    p.add_argument("--corpus", action="store_true", help="напечатать состав корпуса и выйти")
    args = p.parse_args()

    settings = Settings()
    _guard(settings)
    if args.drop:
        from qdrant_client import QdrantClient

        QdrantClient(url=settings.qdrant_url, trust_env=False).delete_collection(settings.qdrant_collection)
        print("удалена коллекция", settings.qdrant_collection)
        return
    if args.build:
        build(settings)
    if args.corpus:
        print(json.dumps(corpus_summary(settings), ensure_ascii=False, indent=1))
        return

    from app.api.deps import AppState

    items = load(args.questions)
    if args.only:
        items = [it for it in items if it["id"] in args.only.split(",")]
    state = AppState.create(settings)
    report: dict = {"model": args.model or settings.llm_model, "collection": settings.qdrant_collection,
                    "reranker": settings.use_reranker, "corpus": corpus_summary(settings)}
    tools = eval_tools(items, state)
    report["tools"] = tools_summary(tools)
    print("Инструменты:", json.dumps(report["tools"], ensure_ascii=False))
    if not args.tools:
        asked = [it for it in items if it.get("quick")] if args.quick else items
        ans = asyncio.run(_eval_answers(asked, state.agent, figure_keys(settings), args.model))
        report["answers"] = answers_summary(ans)
        print("Ответы:", json.dumps(report["answers"], ensure_ascii=False))
        report["details"] = ans
    report["tools_details"] = tools
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2), "utf-8")


if __name__ == "__main__":
    main()
