#!/usr/bin/env python3
"""Нагрузочный тест чата RAG: N пользователей одновременно задают вопросы через HTTP (/api/v1/chat).

Нужен только python3 (без пакетов). Backend должен быть запущен (./rag.sh up), в индексе — документы,
по которым заданы вопросы (иначе ответы будут быстрыми «не найдено» и замер ничего не покажет).

    python3 scripts/load_test.py --users 1,5,10,20
    python3 scripts/load_test.py --users 1,10,20 --model gpt-oss:120b --out storage/eval/load_120b.json

Как идёт замер: для каждого N из --users запускаются N «пользователей» одновременно; каждый задаёт
--per-user вопросов подряд (между ними пауза --think с). Вопросы берутся по кругу из --questions
(jsonl с полем "q" или текстовый файл: вопрос в строке), у пользователей разные вопросы.
Между уровнями — пауза --cooldown с, чтобы очередь Ollama опустела.

Метрики на вопрос: первое слово ответа (с), полный ответ (с), вызовы инструментов, длина ответа,
ошибка (HTTP / событие error / таймаут клиента --timeout), ответ «не найдено».
Итог на уровень: медиана / p90 / максимум, ошибки, вопросов в минуту.

Что влияет на результат (backend): OLLAMA_NUM_PARALLEL (сколько запросов Ollama обрабатывает сразу,
остальные ждут в очереди), RAG_LLM_TIMEOUT / llm_timeout (120 с по умолчанию: ожидание в очереди
тоже считается — при большой нагрузке появятся ошибки Timeout), RAG_LLM_REASONING_EFFORT.
"""

import argparse
import json
import statistics
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_QUESTIONS = ROOT / "backend" / "eval" / "questions.jsonl"
NOT_FOUND = ("не найден", "не нашл", "нет информации")


def load_questions(path: Path) -> list[str]:
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("{"):
            q = json.loads(line).get("q")
            if q:
                out.append(q)
        else:
            out.append(line)
    if not out:
        sys.exit(f"нет вопросов в {path}")
    return out


def ask(api: str, question: str, model: str | None, timeout: float) -> dict:
    body = {"messages": [{"role": "user", "content": question}]}
    if model:
        body["model"] = model
    req = urllib.request.Request(f"{api}/chat", data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    res = {"q": question, "first_token": None, "total": None, "tools": 0, "chars": 0,
           "error": None, "not_found": False}
    answer = []
    t0 = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            for raw in resp:
                if time.monotonic() - t0 > timeout:
                    res["error"] = f"client timeout {timeout:.0f} s"
                    break
                line = raw.decode("utf-8", "replace").strip()
                if not line.startswith("data:"):
                    continue
                ev = json.loads(line[5:])
                kind = ev.get("type")
                if kind == "token":
                    if res["first_token"] is None:
                        res["first_token"] = time.monotonic() - t0
                    answer.append(ev.get("text", ""))
                elif kind == "tool":
                    res["tools"] += 1
                elif kind == "error":
                    res["error"] = ev.get("message", "error")[:200]
                elif kind == "done":
                    break
    except urllib.error.HTTPError as e:
        res["error"] = f"HTTP {e.code}: {e.read()[:200].decode('utf-8', 'replace')}"
    except Exception as e:  # таймаут сокета, обрыв соединения
        res["error"] = f"{type(e).__name__}: {e}"[:200]
    res["total"] = time.monotonic() - t0
    text = "".join(answer)
    res["chars"] = len(text)
    res["not_found"] = not res["error"] and any(s in text.lower() for s in NOT_FOUND)
    res["answer_head"] = text[:150]
    return res


def run_level(args, questions: list[str], users: int) -> list[dict]:
    rows: list[dict] = []
    lock = threading.Lock()
    start = threading.Barrier(users)

    def user(uid: int) -> None:
        start.wait()  # все стартуют одновременно — худший случай
        for k in range(args.per_user):
            q = questions[(uid * args.per_user + k) % len(questions)]
            r = ask(args.api, q, args.model, args.timeout)
            r.update(user=uid, n=k)
            with lock:
                rows.append(r)
                done = len(rows)
            mark = "ОШИБКА " + r["error"] if r["error"] else f"{r['total']:.1f} с"
            print(f"  [{done}/{users * args.per_user}] польз. {uid}: {mark}", flush=True)
            if args.think and k + 1 < args.per_user:
                time.sleep(args.think)

    threads = [threading.Thread(target=user, args=(i,)) for i in range(users)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return rows


def pct(vals: list[float], p: float) -> float | None:
    if not vals:
        return None
    vals = sorted(vals)
    return vals[min(len(vals) - 1, round(p * (len(vals) - 1)))]


def summary(users: int, rows: list[dict], wall: float) -> dict:
    ok = [r for r in rows if not r["error"]]
    total = [r["total"] for r in ok]
    first = [r["first_token"] for r in ok if r["first_token"] is not None]
    return {
        "users": users, "questions": len(rows), "errors": len(rows) - len(ok),
        "not_found": sum(r["not_found"] for r in ok),
        "total_p50": pct(total, 0.5), "total_p90": pct(total, 0.9), "total_max": max(total, default=None),
        "first_p50": pct(first, 0.5), "first_p90": pct(first, 0.9),
        "tools_avg": statistics.mean(r["tools"] for r in ok) if ok else None,
        "wall_s": wall, "per_min": len(ok) / wall * 60 if wall else None,
    }


def fmt(v) -> str:
    return "—" if v is None else f"{v:.1f}"


def print_table(sums: list[dict]) -> None:
    print("\nпольз. | вопр. | ошиб. | «нет» | ответ p50 / p90 / max, с | 1-е слово p50 / p90, с | инстр. | вопр./мин")
    for s in sums:
        print(f"{s['users']:>6} | {s['questions']:>5} | {s['errors']:>5} | {s['not_found']:>5} | "
              f"{fmt(s['total_p50']):>6} / {fmt(s['total_p90']):>6} / {fmt(s['total_max']):>6} | "
              f"{fmt(s['first_p50']):>6} / {fmt(s['first_p90']):>6}          | "
              f"{fmt(s['tools_avg']):>6} | {fmt(s['per_min']):>8}")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--api", default="http://localhost:8000/api/v1")
    p.add_argument("--users", default="1,5,10,20", help="уровни нагрузки через запятую")
    p.add_argument("--per-user", type=int, default=2, help="вопросов на пользователя (по умолчанию 2)")
    p.add_argument("--think", type=float, default=0, help="пауза между вопросами пользователя, с")
    p.add_argument("--cooldown", type=float, default=10, help="пауза между уровнями, с")
    p.add_argument("--timeout", type=float, default=600, help="сколько клиент ждёт ответ, с")
    p.add_argument("--questions", type=Path, default=DEFAULT_QUESTIONS)
    p.add_argument("--model", help="модель Ollama (по умолчанию — RAG_LLM_MODEL backend)")
    p.add_argument("--out", type=Path, help="отчёт JSON")
    args = p.parse_args()

    questions = load_questions(args.questions)
    levels = [int(x) for x in args.users.split(",") if x.strip()]
    try:
        with urllib.request.urlopen(f"{args.api}/models", timeout=10) as r:
            info = json.load(r)
    except Exception as e:
        sys.exit(f"backend не отвечает ({args.api}): {e}")
    model = args.model or info.get("default")
    if args.model and args.model not in info.get("models", []):
        sys.exit(f"модель {args.model} не скачана в Ollama; есть: {', '.join(info.get('models', []))}")
    print(f"модель: {model}; вопросов в наборе: {len(questions)}; уровни: {levels}; "
          f"по {args.per_user} вопр. на пользователя")

    # прогрев: модель загружается в память, первый ответ не должен попасть в замер
    print("прогрев…", flush=True)
    w = ask(args.api, questions[0], args.model, args.timeout)
    print(f"  прогрев: {fmt(w['total'])} с{' ОШИБКА ' + w['error'] if w['error'] else ''}")

    sums, all_rows = [], []
    for i, users in enumerate(levels):
        if i:
            time.sleep(args.cooldown)
        print(f"\n=== {users} одновременно ===", flush=True)
        t0 = time.monotonic()
        rows = run_level(args, questions, users)
        s = summary(users, rows, time.monotonic() - t0)
        sums.append(s)
        all_rows += [dict(r, level=users) for r in rows]
        print_table([s])
        errs = sorted({r["error"] for r in rows if r["error"]})
        for e in errs[:5]:
            print(f"  ошибка: {e}")

    print_table(sums)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps({"model": model, "args": {k: str(v) for k, v in vars(args).items()},
                                        "summary": sums, "rows": all_rows}, ensure_ascii=False, indent=1),
                            encoding="utf-8")
        print(f"\nотчёт: {args.out}")


if __name__ == "__main__":
    main()
