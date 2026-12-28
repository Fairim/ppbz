#!/usr/bin/env bash
# Частые команды RAG одной строкой. Запуск из любой папки: ./rag.sh <команда>
#
#   ./rag.sh up                       запустить всё → http://localhost:8000
#   ./rag.sh rebuild                  пересобрать backend после git pull и перезапустить
#   ./rag.sh stop                     остановить всё (данные сохраняются)
#   ./rag.sh status                   документы и чанки в индексе
#   ./rag.sh add ФАЙЛ|ПАПКА...        загрузить документы (JSON OCR, .doc/.docx, .md, .txt);
#                                     --workers N — документов одновременно (по умолчанию OLLAMA_NUM_PARALLEL)
#   ./rag.sh from-ocr ПАПКА...        загрузить только storage/verified проекта OCR;
#                                     также принимает storage, verified и файл внутри verified;
#                                     из копий — более поздняя проверка
#   ./rag.sh test                     go test в контейнере с текущим кодом
#   ./rag.sh logs                     логи backend (Ctrl+C — выйти)
#   ./rag.sh bundle ПАПКА [--no-models]
#                                     офлайн-комплект: образы + код + модели + install_rag.sh (OFFLINE.md)
set -euo pipefail
ORIG=$PWD
cd "$(dirname "$(readlink -f "$0")")"

API=http://localhost:8000/api/v1
VERIFIED=storage/verified

usage() { sed -n '2,15p' "$0" | sed 's/^# \{0,1\}//'; exit "${1:-0}"; }
# путь из аргумента — относительно папки, откуда вызван скрипт
abs() { [[ $1 == /* ]] && echo "$1" || echo "$ORIG/$1"; }

# .offline кладёт в комплект ./rag.sh bundle: на компьютере без интернета ничего не собираем и не скачиваем
OFFLINE=0
[[ -f .offline ]] && OFFLINE=1
BACKEND_IMAGE=rag_model-go-backend:latest

cmd_up() {
  if ((OFFLINE)); then
    docker compose up -d --no-build --pull never
  else
    docker compose up -d
  fi
  echo "чат: http://localhost:8000 (первый ответ — через 10–30 с)"
}

cmd_rebuild() {
  ((OFFLINE)) && { echo "это офлайн-копия: образ собирают на компьютере с интернетом (./rag.sh bundle)" >&2; exit 1; }
  docker compose build backend inference && docker compose up -d backend inference
}

# Модели: bge-m3 и реранкер (models/hf), LLM чата (models/ollama). Докачиваются только недостающие.
ensure_models() {
  local llm=${RAG_LLM_MODEL:-}
  [[ -z $llm && -f .env ]] && llm=$(sed -n 's/^RAG_LLM_MODEL=//p' .env | tail -1)
  llm=${llm:-qwen2.5:7b-instruct}
  echo "   bge-m3 и bge-reranker-v2-m3 → models/hf"
  docker compose run --rm --no-deps -e HF_HUB_OFFLINE=0 inference python -c "
from huggingface_hub import snapshot_download
import os
for m in (os.getenv('RAG_EMBED_MODEL', 'BAAI/bge-m3'), os.getenv('RAG_RERANK_MODEL', 'BAAI/bge-reranker-v2-m3')):
    snapshot_download(m)
    print('     ', m, 'есть')"
  echo "   $llm → models/ollama"
  docker compose up -d ollama >/dev/null
  docker compose exec -T ollama ollama pull "$llm" | tail -1
  docker compose exec -T ollama ollama list | sed 's/^/     /'
}

cmd_bundle() {
  ((OFFLINE)) && { echo "это офлайн-копия: комплект собирают на компьютере с интернетом" >&2; exit 1; }
  local out=${1:-} models=1
  [[ -n $out ]] || { echo "укажите папку для комплекта, например ~/rag_bundle" >&2; usage 1; }
  [[ ${2:-} == --no-models ]] && models=0
  out=$(abs "$out")
  mkdir -p "$out"
  if [[ -n $(git status --porcelain --untracked-files=no) ]]; then
    echo "внимание: есть незакоммиченные изменения — в комплект попадёт только последний коммит" >&2
  fi

  # образы — по составу docker compose с учётом .env (OLLAMA_IMAGE, SGLANG_IMAGE, COMPOSE_FILE):
  # на MSI в комплект попадут свежая Ollama и SGLang, а не значения по умолчанию
  local images=("$BACKEND_IMAGE") img
  for img in $(docker compose config --images); do
    [[ $img == "$BACKEND_IMAGE" ]] || images+=("$img")
  done
  echo "1/4 образы: сборка backend и сохранение (10–30 минут): ${images[*]}"
  # сборка каждый раз спрашивает у Docker Hub python:3.12-slim; без сети берём уже собранный образ
  if ! docker compose build backend inference; then
    docker image inspect "$BACKEND_IMAGE" >/dev/null 2>&1 \
      || { echo "сборка не удалась, готового $BACKEND_IMAGE нет — нужен доступ к Docker Hub" >&2; exit 1; }
    echo "внимание: Docker Hub недоступен, беру уже собранный $BACKEND_IMAGE от $(docker image inspect -f '{{.Created}}' "$BACKEND_IMAGE" | cut -c1-16) — если backend/ или frontend/ менялись позже, код в образе старый" >&2
  fi
  # уже скачанные образы не тянем заново: Docker Hub часто недоступен или рвёт TLS
  for img in "${images[@]:1}"; do
    docker image inspect "$img" >/dev/null 2>&1 && continue
    docker pull -q "$img" >/dev/null || { echo "не удалось скачать $img — проверьте интернет/прокси и повторите" >&2; exit 1; }
  done
  docker save "${images[@]}" | gzip > "$out/rag_images.tar.gz"

  echo "2/4 код: последний коммит $(git log -1 --format='%h %s')"
  local tmp; tmp=$(mktemp -d)
  git archive --format=tar --prefix=rag/ -o "$tmp/code.tar" HEAD -- . ':(exclude)bench'
  mkdir -p "$tmp/rag" && date -Iseconds > "$tmp/rag/.offline"
  tar -rf "$tmp/code.tar" -C "$tmp" rag/.offline
  # .env (профиль видеокарты) в git нет — берём текущий, если он есть
  if [[ -f .env ]]; then cp .env "$tmp/rag/.env" && tar -rf "$tmp/code.tar" -C "$tmp" rag/.env; fi
  gzip -c "$tmp/code.tar" > "$out/rag_code.tar.gz"
  rm -rf "$tmp"

  local files=(rag_images.tar.gz rag_code.tar.gz install_rag.sh)
  if ((models)); then
    echo "3/4 модели: проверка, докачка недостающих и упаковка (~13 ГБ; с весами gpt-oss для SGLang — больше)…"
    ensure_models
    # веса не сжимаются — обычный tar; ключ Ollama — не переносим
    # часть файлов контейнеры пишут от root с правами 600 — упаковываем тоже из контейнера
    docker run --rm --network none -v "$PWD/models":/m:ro --entrypoint tar "$BACKEND_IMAGE" \
      -cf - --exclude='ollama/id_ed25519*' --exclude='hf/xet' -C /m hf ollama > "$out/rag_models.tar"
    files+=(rag_models.tar)
  else
    echo "3/4 модели: пропущены (--no-models) — на офлайн-компьютере остаются прежние"
    rm -f "$out/rag_models.tar"
  fi

  echo "4/4 установщик и контрольные суммы"
  install -m 755 scripts/install_rag.sh "$out/install_rag.sh"
  (cd "$out" && sha256sum "${files[@]}" > SHA256SUMS_rag)
  du -sh "$out"/rag_* | sed 's/^/   /'
  echo "готово: $out — на компьютере без интернета: bash install_rag.sh (см. OFFLINE.md)"
  echo "флешка — exFAT или NTFS: на FAT32 файлы больше 4 ГБ не помещаются"
}

cmd_stop() { docker compose down; }

cmd_status() {
  curl -fsS "$API/health" 2>/dev/null && echo || echo "backend не отвечает — ./rag.sh up" >&2
}

# Загрузить файлы, уже лежащие в storage/verified (пути относительно корня проекта)
ingest() {
  docker compose run --rm backend ingest "$@"
  reload_catalog
}

# чат подхватит новые карточки документов без перезапуска
reload_catalog() {
  curl -fsS -X POST "$API/catalog/reload" >/dev/null 2>&1 \
    && echo "каталог чата обновлён" \
    || echo "backend не запущен — документы появятся в чате после ./rag.sh up"
}

cmd_add() {
  (($#)) || { echo "укажите файлы или папки" >&2; usage 1; }
  local here; here=$(pwd -P)
  local paths=() opts=() src rel
  mkdir -p "$VERIFIED"
  while (($#)); do
    src=$1; shift
    case $src in            # параметры загрузчика: --workers N, --no-llm, --reindex
      --workers) opts+=("$src" "${1:?после --workers нужно число}"); shift; continue ;;
      -*) opts+=("$src"); continue ;;
    esac
    src=$(readlink -f "$(abs "$src")")
    [[ -e $src ]] || { echo "нет такого пути: $src" >&2; exit 1; }
    if [[ $src == "$here/$VERIFIED"/* || $src == "$here/$VERIFIED" ]]; then
      rel=${src#"$here/"}            # уже в storage/verified — не копируем
    else
      cp -r "$src" "$VERIFIED/"      # контейнер видит только storage/
      # JSON от OCR: картинки рисунков — в папке рядом, «<имя без .json>/» (image_path)
      if [[ $src == *.json && -d ${src%.json} ]]; then rm -rf "$VERIFIED/$(basename "${src%.json}")"; cp -r "${src%.json}" "$VERIFIED/"; fi
      rel=$VERIFIED/$(basename "$src")
    fi
    paths+=("$rel")
  done
  ((${#paths[@]})) || { echo "укажите файлы или папки" >&2; usage 1; }
  ingest "${opts[@]}" "${paths[@]}"
}

cmd_from_ocr() {
  (($#)) || { echo "укажите проект OCR, storage или storage/verified" >&2; usage 1; }
  local mounts=() args=() src parent storage rel n=0
  while (($#)); do
    src=$1; shift
    case $src in
      --workers) args+=("$src" "${1:?после --workers нужно число}"); shift; continue ;;
      -*) args+=("$src"); continue ;;
    esac
    src=$(readlink -f "$(abs "$src")")
    [[ -e $src ]] || { echo "нет такого пути: $src" >&2; exit 1; }
    # Keep the storage/verified path visible in the container even when the user
    # supplied verified itself or one file. Its sibling meta contains names/hashes.
    storage=
    if [[ -d $src/storage/verified ]]; then
      storage=$src/storage
    elif [[ -d $src/verified && $(basename "$src") == storage ]]; then
      storage=$src
    else
      parent=$src
      [[ -f $parent ]] && parent=$(dirname "$parent")
      while [[ $parent != / ]]; do
        if [[ $(basename "$parent") == verified && $(basename "$(dirname "$parent")") == storage ]]; then
          storage=$(dirname "$parent")
          break
        fi
        parent=$(dirname "$parent")
      done
    fi
    [[ -n $storage ]] || { echo "Нет storage/verified для $src; storage/rag и сырой OCR не импортируются." >&2; exit 1; }
    rel=verified
    [[ $src == "$storage/verified"/* ]] && rel=verified/${src#"$storage/verified/"}
    mounts+=(-v "$storage:/import/$n/storage:ro")
    args+=("/import/$n/storage/$rel")
    n=$((n + 1))
  done
  ((n)) || { echo "укажите хотя бы один путь к OCR" >&2; exit 1; }
  docker compose run --rm "${mounts[@]}" backend ocr-import "${args[@]}"
  reload_catalog
}

cmd_test() {
  docker build --target test -t rag-go-test .
  docker run --rm rag-go-test
}

case ${1:-} in
  up)       cmd_up ;;
  rebuild)  cmd_rebuild ;;
  stop)     cmd_stop ;;
  status)   cmd_status ;;
  add)      shift; cmd_add "$@" ;;
  from-ocr) shift; cmd_from_ocr "$@" ;;
  test)     cmd_test ;;
  logs)     docker compose logs -f backend ;;
  bundle)   shift; cmd_bundle "$@" ;;
  -h|--help|help|"") usage ;;
  *) echo "неизвестная команда: $1" >&2; usage 1 ;;
esac
