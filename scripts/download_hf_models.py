#!/usr/bin/env python3
"""Скачать веса Hugging Face в кэш проекта или проверить уже скачанные шарды."""

import argparse
import json
from pathlib import Path

GPT_OSS_MODELS = {"openai/gpt-oss-20b", "openai/gpt-oss-120b"}


def check_weights(snapshot: Path) -> None:
    if not (snapshot / "config.json").is_file():
        raise ValueError(f"в {snapshot} отсутствует config.json")

    indexes = [*snapshot.glob("*.safetensors.index.json"), *snapshot.glob("*.bin.index.json")]
    if not indexes:
        weights = [*snapshot.glob("*.safetensors"), *snapshot.glob("*.bin")]
        if not any(weight.is_file() for weight in weights):
            raise ValueError(f"в {snapshot} не найдены веса Safetensors или PyTorch")
        return

    for index in indexes:
        weight_map = json.loads(index.read_text(encoding="utf-8")).get("weight_map", {})
        if not weight_map:
            raise ValueError(f"пустой список шардов в {index}")
        missing = sorted({shard for shard in weight_map.values() if not (snapshot / shard).is_file()})
        if missing:
            raise ValueError(f"не хватает шардов в {snapshot}: {', '.join(missing)}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("models", nargs="+", metavar="OWNER/MODEL", help="имена репозиториев Hugging Face")
    parser.add_argument("--cache-dir", type=Path, default=Path("models/hf/hub"), help="путь к кэшу Hub")
    parser.add_argument("--check", action="store_true", help="проверить конфиг и шарды без обращения к сети")
    args = parser.parse_args()

    try:
        from huggingface_hub import snapshot_download
        from huggingface_hub.errors import HfHubHTTPError, LocalEntryNotFoundError
    except ImportError:
        parser.exit(1, "Установите huggingface_hub командой python3 -m pip install -U huggingface_hub\n")

    cache = args.cache_dir.expanduser().resolve()
    for model in args.models:
        try:
            snapshot = Path(snapshot_download(
                repo_id=model,
                cache_dir=cache,
                local_files_only=args.check,
                ignore_patterns=["original/*", "metal/*"] if model in GPT_OSS_MODELS else None,
            ))
            check_weights(snapshot)
        except (HfHubHTTPError, LocalEntryNotFoundError, ValueError, OSError) as exc:
            parser.exit(1, f"{model}: {exc}\n")
        print(f"{model} — готовы config.json и веса: {snapshot}", flush=True)


if __name__ == "__main__":
    main()
