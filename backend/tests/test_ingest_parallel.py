"""Параллельная загрузка: тот же результат, что по одному; ошибка одного файла не роняет остальные."""

import threading
from pathlib import Path

from app import ingest
from app.config import Settings
from app.ingest import ingest_files


def _docs(folder: Path, n: int) -> list[Path]:
    folder.mkdir(parents=True)
    paths = []
    for i in range(n):
        p = folder / f"Приказ_{i}.md"
        p.write_text(f"ПРИКАЗ № {100 + i}\nОб утверждении правил {i}\n\n1. Общие положения пункта {i}.\n"
                     f"2. Срок хранения документов — {i + 1} лет.\n", "utf-8")
        paths.append(p)
    return paths


def _result(storage: Path) -> dict[str, str]:
    return {str(p.relative_to(storage)): p.read_text("utf-8")
            for p in sorted(storage.rglob("*")) if p.is_file() and p.suffix in (".json", ".jsonl")}


def test_parallel_same_as_sequential(tmp_path):
    files = _docs(tmp_path / "in", 6)
    one, many = Settings(storage_dir=tmp_path / "s1"), Settings(storage_dir=tmp_path / "s2")
    assert ingest_files(files, one, None, use_llm=False, workers=1) == 0
    assert ingest_files(files, many, None, use_llm=False, workers=4) == 0
    assert _result(tmp_path / "s1") == _result(tmp_path / "s2") and len(_result(tmp_path / "s1")) == 12


def test_prepare_in_threads_store_in_caller(tmp_path, monkeypatch):
    prepared, stored, main = set(), set(), threading.get_ident()
    real_prepare, real_store = ingest.prepare_file, ingest.store_file
    monkeypatch.setattr(ingest, "prepare_file",
                        lambda *a: prepared.add(threading.get_ident()) or real_prepare(*a))
    monkeypatch.setattr(ingest, "store_file",
                        lambda *a: stored.add(threading.get_ident()) or real_store(*a))
    ingest_files(_docs(tmp_path / "in", 4), Settings(storage_dir=tmp_path / "s"), None, use_llm=False, workers=4)
    assert main not in prepared and stored == {main}  # индекс и диск — только из основного потока


def test_one_bad_file_counted_others_loaded(tmp_path):
    files = _docs(tmp_path / "in", 3)
    bad = tmp_path / "in" / "broken.json"
    bad.write_text("{не json", "utf-8")
    s = Settings(storage_dir=tmp_path / "s")
    assert ingest_files([*files, bad], s, None, use_llm=False, workers=3) == 1
    assert len(list(s.meta_dir.glob("*/v*.json"))) == 3


def test_llm_requests_limited_to_ollama_parallel(monkeypatch):
    # 4 потока загрузки, Ollama отвечает на 2 запроса сразу: одновременно к ней идут не больше 2
    import time
    from concurrent.futures import ThreadPoolExecutor
    from types import SimpleNamespace as NS

    from app.b4_extract import llm_client

    active, peak, lock = 0, 0, threading.Lock()

    def create(**_):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        time.sleep(0.05)
        with lock:
            active -= 1
        return NS(choices=[NS(message=NS(content='{"doc_type": null}'))])

    monkeypatch.setattr(llm_client, "OpenAI", lambda **_: NS(chat=NS(completions=NS(create=create))))
    monkeypatch.setattr(llm_client, "_slots", None)
    s = Settings(llm_parallel=2)
    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(lambda _: llm_client.extract_meta_llm("ПРИКАЗ", s), range(8)))
    assert peak == 2 and all(r == {"doc_type": None} for r in results)
