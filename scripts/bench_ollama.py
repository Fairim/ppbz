#!/usr/bin/env python3
"""Замер генерации Ollama после прогрева, по одному запросу за раз."""

import argparse
import json
import statistics
import time
import urllib.error
import urllib.request
from pathlib import Path

PROMPT = (
    "Напиши на русском языке памятку для нового сотрудника о том, как искать сведения "
    "в архиве внутренних документов. Приведи десять подробных шагов, поясни каждый "
    "и добавь пример поискового запроса для каждого шага."
)


def measure(url: str, model: str, prompt: str, max_tokens: int) -> dict:
    request = urllib.request.Request(
        f"{url}/api/chat",
        data=json.dumps({
            "model": model,
            "messages": [{"role": "user", "content": prompt}],
            "think": False,
            "stream": True,
            "options": {"num_predict": max_tokens, "temperature": 0.1, "seed": 42},
        }).encode(),
        headers={"Content-Type": "application/json"},
    )
    start = time.monotonic()
    first_text = None
    with urllib.request.urlopen(request, timeout=300) as response:
        for line in response:
            event = json.loads(line)
            if "error" in event:
                raise ValueError(event["error"])
            if first_text is None and event.get("message", {}).get("content", "").strip():
                first_text = time.monotonic() - start
            if event.get("done"):
                if first_text is None:
                    raise ValueError("модель не вернула текст ответа")
                count = event.get("eval_count", 0)
                duration = event.get("eval_duration", 0)
                if not count or not duration:
                    raise ValueError("Ollama не вернула счётчики генерации")
                return {
                    "output_tokens": count,
                    "decode_tps": count * 1e9 / duration,
                    "first_text_s": first_text,
                    "total_s": time.monotonic() - start,
                }
    raise ValueError("поток Ollama завершился без итогового события")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("models", nargs="+", help="теги скачанных моделей Ollama")
    parser.add_argument("--url", default="http://127.0.0.1:11434")
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--max-tokens", type=int, default=512)
    parser.add_argument("--prompt-file", type=Path, help="один общий промпт в UTF-8")
    args = parser.parse_args()
    if args.runs < 1 or args.max_tokens < 1:
        parser.error("--runs и --max-tokens должны быть положительными")
    prompt = args.prompt_file.read_text(encoding="utf-8").strip() if args.prompt_file else PROMPT
    if not prompt:
        parser.error("промпт пуст")

    url = args.url.rstrip("/")
    print("модель | decode, ток/с | до первого текста, с | всего, с | выходные токены (медианы)")
    failed = False
    for model in args.models:
        try:
            measure(url, model, "Напиши по-русски одно предложение про документы.", 512)
            runs = [measure(url, model, prompt, args.max_tokens) for _ in range(args.runs)]
        except urllib.error.HTTPError as exc:
            print(f"{model} | HTTP {exc.code}: {exc.read(300).decode(errors='replace')}")
            failed = True
            continue
        except (OSError, ValueError) as exc:
            print(f"{model} | ошибка: {exc}")
            failed = True
            continue
        columns = ("decode_tps", "first_text_s", "total_s", "output_tokens")
        medians = [statistics.median(row[key] for row in runs) for key in columns]
        print(f"{model} | " + " | ".join(f"{value:.1f}" for value in medians))
    raise SystemExit(int(failed))


if __name__ == "__main__":
    main()
