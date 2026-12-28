#!/usr/bin/env bash
# build КОМПЛЕКТ — скачать образ и веса на машине с интернетом.
# install ПРОЕКТ — установить из папки скрипта на офлайн-DGX Spark.
# build-full КОМПЛЕКТ — собрать чистую установку RAG на машине с интернетом.
# install-full ПРОЕКТ — развернуть RAG из полного комплекта на офлайн-DGX Spark.
set -euo pipefail

IMAGE=ollama/ollama:0.40.22
OLLAMA_ARM64_DIGEST=sha256:14ba5b5d249fbd8d1dc80f588765c4a44d5dd45efe6d958b887c437450e220fc
QDRANT_ARM64_DIGEST=sha256:3dca702100fee14a814f65a13d561b839a895e56b1f481b98a2a05091aafcea5
QWEN=qwen4:35b-a3b-q4_K_M
GEMMA=gemma4:26b-a4b-it-mtp-q4_K_M
ARCHIVE=ollama-linux-arm64.tar.gz
RAG_IMAGES=rag-images-linux-arm64.tar.gz
RAG_PROJECT=rag-project.tar.gz
BACKEND_IMAGE=rag_model-backend:latest
OLLAMA_ARM64_IMAGE=${IMAGE}-dgx-arm64
BACKEND_ARM64_IMAGE=${BACKEND_IMAGE}-dgx-arm64
ARM64_TAGS=ARM64_IMAGE_TAGS
SCRIPT_DIR=$(cd -- "$(dirname -- "$0")" && pwd -P)
SCRIPT_NAME=$(basename -- "$0")

die() { echo "$*" >&2; exit 1; }

manifest_path() {
  printf 'models/manifests/registry.ollama.ai/library/%s/%s\n' "${1%:*}" "${1#*:}"
}

wait_ollama() {
  for ((attempt=0; attempt<30; attempt++)); do
    "$@" ollama list >/dev/null 2>&1 && return
    sleep 2
  done
  die 'Ollama не запустилась за 60 секунд. Проверьте логи Docker.'
}

require_arm64_image() {
  [[ $(docker image inspect --format '{{.Os}}/{{.Architecture}}' "$1") == linux/arm64 ]] \
    || die "Образ $1 должен быть для Linux ARM64."
}

pull_arm64_image() {
  local image=$1 bundle_tag=$2 digest=${3:-} reference manifest_index architecture
  if [[ -z $digest ]]; then
    manifest_index=$(docker buildx imagetools inspect --raw "$image") \
      || die "Не удалось получить манифест $image. Проверьте доступ к registry-1.docker.io."
    digest=$(python3 -c '
import json, re, sys

try:
    manifests = json.load(sys.stdin).get("manifests", [])
except (ValueError, AttributeError):
    sys.exit(f"Реестр вернул некорректный манифест для {sys.argv[1]}")
for manifest in manifests:
    platform = manifest.get("platform", {})
    digest = manifest.get("digest", "")
    if (platform.get("os") == "linux" and platform.get("architecture") == "arm64"
            and platform.get("variant") in (None, "v8") and re.fullmatch(r"sha256:[a-f0-9]{64}", digest)):
        print(digest)
        break
else:
    sys.exit(f"В реестре нет образа Linux ARM64 для {sys.argv[1]}")
' "$image" <<< "$manifest_index")
  fi
  # Общий тег может продолжать указывать на amd64 в локальном Docker на x86-ПК.
  reference=${image%:*}@$digest
  architecture=$(docker image inspect --format '{{.Os}}/{{.Architecture}}' "$reference" 2>/dev/null) || architecture=
  if [[ $architecture != linux/arm64 ]]; then
    echo "Загрузка $image для Linux ARM64…"
    if ! docker pull --platform linux/arm64 "$reference"; then
      echo "Повтор загрузки ${image}…" >&2
      sleep 2
      docker pull --platform linux/arm64 "$reference" \
        || die "Не удалось скачать $image. Проверьте доступ к registry-1.docker.io на компьютере сборки."
    fi
  fi
  require_arm64_image "$reference"
  docker image tag "$reference" "$bundle_tag"
}

activate_bundle_image() {
  if [[ -f $SCRIPT_DIR/$ARM64_TAGS ]]; then
    require_arm64_image "${1}-dgx-arm64"
    docker image tag "${1}-dgx-arm64" "$1"
  else
    require_arm64_image "$1"
  fi
}

build_rag() {
  local source qdrant qdrant_arm64 qdrant_digest=
  source=$(cd -- "$SCRIPT_DIR/.." && pwd -P)
  [[ -f $source/Dockerfile ]] || die 'Запускайте build-full из исходной копии проекта RAG.'
  qdrant=$(docker compose --env-file "$source/.env.dgx-spark.example" \
    -f "$source/docker-compose.yml" config --images qdrant)
  qdrant_arm64=${qdrant}-dgx-arm64
  if [[ $qdrant == qdrant/qdrant:v1.13.4 ]]; then qdrant_digest=$QDRANT_ARM64_DIGEST; fi

  echo 'Сборка backend и загрузка Qdrant для Linux ARM64…'
  COPYFILE_DISABLE=1 tar --exclude=.DS_Store --exclude=__pycache__ --exclude=.env -czf "$RAG_PROJECT.tmp" \
    -C "$source" Dockerfile .dockerignore requirements.txt pytest.ini docker-compose.yml \
    .env.dgx-spark.example rag.sh backend bench/tables/example_table_v1.json examples frontend/index.html frontend/admin frontend/login \
    frontend/plain frontend/src frontend/vendor
  mv -f -- "$RAG_PROJECT.tmp" "$RAG_PROJECT"
  docker buildx build --platform linux/arm64 --load --tag "$BACKEND_ARM64_IMAGE" \
    --build-arg TORCH_INDEX=https://download.pytorch.org/whl/cu130 - < "$RAG_PROJECT"
  require_arm64_image "$BACKEND_ARM64_IMAGE"
  pull_arm64_image "$qdrant" "$qdrant_arm64" "$qdrant_digest"
  docker image save "$BACKEND_ARM64_IMAGE" "$qdrant_arm64" | gzip -1 > "$RAG_IMAGES.tmp"
  mv -f -- "$RAG_IMAGES.tmp" "$RAG_IMAGES"

  echo 'Скачивание эмбеддера и реранкера…'
  mkdir -p hf
  docker run --rm --platform linux/arm64 --pull never --user "$(id -u):$(id -g)" \
    -e HF_HOME=/tmp/hf-cache -e HF_HUB_OFFLINE=0 -e HF_HUB_DISABLE_XET=1 \
    -v "$PWD/hf:/transfer" --entrypoint python3 "$BACKEND_ARM64_IMAGE" -c '
from huggingface_hub import snapshot_download

for name in ("bge-m3", "bge-reranker-v2-m3"):
    snapshot_download(f"BAAI/{name}", local_dir=f"/transfer/{name}")
'
}

build_bundle() {
  command -v python3 >/dev/null || die 'Для сборки нужен Python 3.'
  docker buildx version >/dev/null || die 'Для сборки нужен плагин Docker Buildx.'
  if [[ $2 == full && ! -f $SCRIPT_DIR/../Dockerfile ]]; then
    die 'Для build-full нужна целая папка исходного проекта. Запустите scripts/dgx_models_offline.sh из неё.'
  fi
  mkdir -p -- "$1/models"
  cd -- "$1"
  local destination=$PWD mode=$2
  local checksum=(sha256sum)
  if ! command -v sha256sum >/dev/null; then checksum=(shasum -a 256); fi

  if [[ $mode != full && -e $RAG_PROJECT ]]; then
    die 'Эта папка содержит полный комплект. Используйте build-full или другую папку.'
  fi

  pull_arm64_image "$IMAGE" "$OLLAMA_ARM64_IMAGE" "$OLLAMA_ARM64_DIGEST"
  docker run --rm --platform linux/arm64 --pull never --entrypoint /bin/true "$OLLAMA_ARM64_IMAGE" \
    || die 'Docker не смог выполнить ARM64-контейнер. На x86-64 проверьте поддержку эмуляции ARM64 (QEMU/binfmt).'
  if [[ $mode == full ]]; then build_rag; fi

  builder_container=$(docker run -d --platform linux/arm64 --pull never \
    --user "$(id -u):$(id -g)" -e HOME=/tmp -e OLLAMA_MODELS=/weights \
    -v "$destination/models:/weights" "$OLLAMA_ARM64_IMAGE")
  trap 'docker rm -f "$builder_container" >/dev/null 2>&1 || true' EXIT
  wait_ollama docker exec "$builder_container"
  docker exec "$builder_container" ollama pull "$QWEN"
  docker exec "$builder_container" ollama pull "$GEMMA"
  docker rm -f "$builder_container" >/dev/null
  trap - EXIT

  docker image save "$OLLAMA_ARM64_IMAGE" | gzip -1 > "$ARCHIVE.tmp"
  mv -f -- "$ARCHIVE.tmp" "$ARCHIVE"
  if [[ $SCRIPT_DIR/$SCRIPT_NAME != "$destination/dgx_models_offline.sh" ]]; then
    cp -- "$SCRIPT_DIR/$SCRIPT_NAME" dgx_models_offline.sh
  fi

  printf 'dgx-arm64\n' > "$ARM64_TAGS"
  local asset
  local assets=("$ARCHIVE" "$(manifest_path "$QWEN")" "$(manifest_path "$GEMMA")")
  for asset in models/blobs/sha256-*; do
    [[ ${asset##*/} =~ ^sha256-[0-9a-f]{64}$ ]] && assets+=("$asset")
  done
  ((${#assets[@]} > 3)) || die 'В комплекте отсутствуют файлы весов.'
  assets+=("$ARM64_TAGS")
  if [[ $mode == full ]]; then
    [[ -s hf/bge-m3/config.json && -s hf/bge-reranker-v2-m3/config.json ]] \
      || die 'В комплекте отсутствуют модели поиска.'
    assets+=("$RAG_PROJECT" "$RAG_IMAGES")
    while IFS= read -r -d '' asset; do
      assets+=("$asset")
    done < <(find hf/bge-m3 hf/bge-reranker-v2-m3 -type d -name .cache -prune -o -type f -print0)
  fi
  "${checksum[@]}" "${assets[@]}" > SHA256SUMS.tmp
  mv -f -- SHA256SUMS.tmp SHA256SUMS
  echo "Комплект готов: $destination"
}

init_full_project() {
  local target=$1 staging
  if [[ -f $target/.offline ]] && grep -Fxq 'DGX Spark full bundle' "$target/.offline"; then
    return
  fi
  mkdir -p -- "$(dirname -- "$target")"
  staging=$(mktemp -d "$(dirname -- "$target")/.dgx-rag.XXXXXX")
  if (
      tar -xzf "$SCRIPT_DIR/$RAG_PROJECT" -C "$staging" &&
      cp -- "$staging/.env.dgx-spark.example" "$staging/.env" &&
      cat >> "$staging/.env" <<'ENV' &&
RAG_EMBED_MODEL=/models/hf/bge-m3
RAG_RERANK_MODEL=/models/hf/bge-reranker-v2-m3
HF_HUB_OFFLINE=1
TRANSFORMERS_OFFLINE=1
ENV
      printf 'DGX Spark full bundle\n' > "$staging/.offline" &&
      chmod +x "$staging/rag.sh" &&
      mv -T -- "$staging" "$target"
  ); then
    return
  fi
  rm -rf -- "$staging"
  die 'Для полной установки укажите новую или пустую папку. Рабочий проект обновляется командой install.'
}

install_bundle() {
  [[ $(uname -s) == Linux && $(uname -m) =~ ^(aarch64|arm64)$ ]] \
    || die 'Установщик предназначен для Linux ARM64 на DGX Spark.'
  local mode=$2 asset

  echo 'Проверка контрольных сумм комплекта…'
  (cd -- "$SCRIPT_DIR" && [[ -s $ARCHIVE && -s $(manifest_path "$QWEN") && -s $(manifest_path "$GEMMA") ]] \
    && sha256sum --quiet -c SHA256SUMS) || die 'Комплект неполный или повреждён.'
  if [[ -f $SCRIPT_DIR/$ARM64_TAGS ]]; then
    awk -v asset="$ARM64_TAGS" '$2 == asset { found=1 } END { exit !found }' "$SCRIPT_DIR/SHA256SUMS" \
      || die 'В списке контрольных сумм отсутствуют сведения об образах ARM64.'
  fi
  if [[ $mode == full ]]; then
    for asset in "$RAG_IMAGES" "$RAG_PROJECT" hf/bge-m3/config.json hf/bge-reranker-v2-m3/config.json; do
      [[ -s $SCRIPT_DIR/$asset ]] && awk -v asset="$asset" '$2 == asset { found=1 } END { exit !found }' "$SCRIPT_DIR/SHA256SUMS" \
        || die "Нужен полный комплект. В списке контрольных сумм нет $asset."
    done
    init_full_project "$1"
    docker image load --input "$SCRIPT_DIR/$RAG_IMAGES"
  fi
  cd -- "$1"
  local project=$PWD
  [[ -f docker-compose.yml ]] || die "В $project нет docker-compose.yml проекта RAG."
  local image images
  images=$(docker compose config --format json | python3 -c '
import json, sys
services = json.load(sys.stdin)["services"]
backend = services["backend"]["environment"]
if "ollama" not in services or backend.get("RAG_LLM_BASE_URL") != "http://ollama:11434/v1":
    sys.exit("Установщик рассчитан на проект с Ollama. Переключите COMPOSE_FILE на профиль Ollama.")
for name in ("backend", "qdrant"):
    print(services[name]["image"])
')
  while IFS= read -r image; do
    if [[ $mode == full ]]; then
      activate_bundle_image "$image"
    else
      docker image inspect "$image" >/dev/null || die "На DGX отсутствует образ $image из базового комплекта RAG."
    fi
  done <<< "$images"

  docker image load --input "$SCRIPT_DIR/$ARCHIVE"
  activate_bundle_image "$IMAGE"

  echo 'Копирование моделей в существующее хранилище Ollama…'
  mkdir -p models
  docker run --rm --pull never --network none \
    -v "$SCRIPT_DIR:/bundle:ro" -v "$project/models:/target-models" --entrypoint bash "$IMAGE" -ec '
    temp=
    trap '\''[[ -z $temp ]] || rm -f -- "$temp"'\'' EXIT
    copy_asset() {
      local relative=$1 target=$2
      if cmp -s -- "/bundle/$relative" "$target"; then return; fi
      mkdir -p -- "${target%/*}"
      temp=$(mktemp "$target.XXXXXX")
      cp -- "/bundle/$relative" "$temp"
      mv -fT -- "$temp" "$target"
      temp=
    }
    # Сначала блобы. Манифест модели публикуется после полной записи её весов.
    exec 3< "/bundle/SHA256SUMS"
    while read -r checksum path <&3; do
      if [[ $path =~ ^models/blobs/sha256-[0-9a-f]{64}$ ]]; then
        copy_asset "$path" "/target-models/ollama/$path"
      elif [[ $3 == full && ( $path == hf/bge-m3/* || $path == hf/bge-reranker-v2-m3/* ) ]]; then
        copy_asset "$path" "/target-models/$path"
      fi
    done
    exec 3<&-
    copy_asset "$1" "/target-models/ollama/$1"
    copy_asset "$2" "/target-models/ollama/$2"
  ' bash "$(manifest_path "$QWEN")" "$(manifest_path "$GEMMA")" "$mode"

  export OLLAMA_IMAGE="$IMAGE" OLLAMA_MAX_LOADED_MODELS=1 OLLAMA_NO_CLOUD=1
  docker compose up -d --no-build --pull never --no-deps ollama
  wait_ollama docker compose exec -T ollama

  local model
  for model in "$QWEN" "$GEMMA"; do
    echo "Проверка генерации $model"
    python3 - "$model" <<'PY'
import json
import sys
import urllib.request

body = {
    "model": sys.argv[1],
    "messages": [{"role": "user", "content": "Напиши по-русски короткое приветствие."}],
    "think": False,
    "stream": False,
    "options": {"num_predict": 64},
}
request = urllib.request.Request(
    "http://127.0.0.1:11434/api/chat",
    data=json.dumps(body).encode(),
    headers={"Content-Type": "application/json"},
)
with urllib.request.urlopen(request, timeout=300) as response:
    result = json.load(response)
content = result.get("message", {}).get("content", "").strip()
if not result.get("done") or not content:
    sys.exit(f"Ollama не вернула текст для {sys.argv[1]}")
print(content)
PY
    docker compose exec -T ollama ollama ps
  done

  export RAG_LLM_MODEL="$QWEN" RAG_LLM_REASONING_EFFORT=none
  python3 <<'PY'
import os
from pathlib import Path
import re
import stat
import tempfile

path = Path(".env").resolve()
updates = {key: os.environ[key] for key in (
    "OLLAMA_IMAGE", "OLLAMA_MAX_LOADED_MODELS", "OLLAMA_NO_CLOUD", "RAG_LLM_MODEL", "RAG_LLM_REASONING_EFFORT",
)}
original = path.read_text(encoding="utf-8") if path.exists() else ""
assignment = re.compile(r"^\s*(?:export\s+)?([A-Z_][A-Z_0-9]*)\s*=")
lines = []
for line in original.splitlines(keepends=True):
    match = assignment.match(line)
    if not match or match[1] not in updates:
        lines.append(line)
unchanged = "".join(lines)
content = unchanged.rstrip("\n") + ("\n" if unchanged else "")
content += "".join(f"{key}={value}\n" for key, value in updates.items())
if content != original:
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".env.dgx-", delete=False, mode="w", encoding="utf-8") as temp:
        if path.exists():
            os.fchmod(temp.fileno(), stat.S_IMODE(path.stat().st_mode))
        temp.write(content)
    os.replace(temp.name, path)
PY
  docker compose up -d --no-build --pull never backend
  python3 - "$QWEN" "$GEMMA" <<'PY'
import json
import sys
import time
import urllib.request

default, alternative = sys.argv[1:]
for _ in range(30):
    try:
        with urllib.request.urlopen("http://127.0.0.1:8000/api/v1/models", timeout=3) as response:
            result = json.load(response)
        if result.get("default") == default and {default, alternative} <= set(result.get("models", [])):
            break
    except (OSError, ValueError):
        pass
    time.sleep(2)
else:
    sys.exit("Backend ещё не показал обе модели. Проверьте docker compose logs backend.")
PY
  echo "Готово. В чате по умолчанию $QWEN. В списке моделей доступна $GEMMA."
  echo 'Чат: http://localhost:8000'
}

if [[ $# == 1 && $1 == --help ]]; then
  sed -n '2,5p' "$0"
  exit 0
fi
[[ $# == 2 ]] || die "Использование: bash $0 --help"
docker info >/dev/null || die 'Нужен запущенный Docker.'
case $1 in
  build) build_bundle "$2" models ;;
  build-full) build_bundle "$2" full ;;
  install) install_bundle "$2" models ;;
  install-full) install_bundle "$2" full ;;
  *) die "Использование: bash $0 --help" ;;
esac
