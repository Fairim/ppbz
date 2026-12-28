#!/usr/bin/env bash
# Закрепить исправление Transformers в образе для будущих compose run / from-ocr.
# bash fix_transformers_image_offline.sh [ПАПКА_RAG] [ПУТЬ_К_WHEEL]
set -euo pipefail

SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
PROJECT=${1:-$HOME/rag}
WHEEL=${2:-$SCRIPT_DIR/../transformers-5.23.0-py3-none-any.whl}
[[ -f $WHEEL ]] || { echo "Не найден wheel: $WHEEL" >&2; exit 1; }
[[ -f $SCRIPT_DIR/Dockerfile.transformers-offline ]] || { echo "Рядом со скриптом нет Dockerfile.transformers-offline" >&2; exit 1; }
cd "$PROJECT"
[[ -f docker-compose.yml ]] || { echo "В $PROJECT нет docker-compose.yml" >&2; exit 1; }

CONTAINER=$(docker compose ps -q backend)
[[ -n $CONTAINER && $CONTAINER != *$'\n'* ]] || { echo "Нужен один запущенный контейнер backend." >&2; exit 1; }
TARGET_IMAGE=$(docker inspect --format '{{.Config.Image}}' "$CONTAINER")
BASE_ID=$(docker inspect --format '{{.Image}}' "$CONTAINER")
[[ $TARGET_IMAGE != *@* && $TARGET_IMAGE != sha256:* ]] || {
  echo "Backend запущен по digest; нужен обычный тег образа в docker-compose.yml." >&2; exit 1;
}
STAMP=$(date +%Y%m%d-%H%M%S)-$$
BASE_TAG=ppbz-backend-offline-base:$STAMP
CHECK_TAG=ppbz-backend-offline-check:$STAMP
BUILD_DIR=$(mktemp -d "${TMPDIR:-/tmp}/ppbz-transformers-image.XXXXXX")

echo "1/4 Сохранение базового образа и работающего кода"
docker image tag "$BASE_ID" "$BASE_TAG"
mkdir -p "$BUILD_DIR/backend/app" "$BUILD_DIR/frontend"
docker compose cp backend:/app/backend/app/. "$BUILD_DIR/backend/app/"
docker compose cp backend:/app/frontend/. "$BUILD_DIR/frontend/"
cp "$WHEEL" "$BUILD_DIR/transformers-5.23.0-py3-none-any.whl"
cp "$SCRIPT_DIR/Dockerfile.transformers-offline" "$BUILD_DIR/Dockerfile"
cat > "$BUILD_DIR/.dockerignore" <<'IGNORE'
**/.env
**/.env.*
**/.git
**/__pycache__
**/*.pyc
**/node_modules
frontend/dist
IGNORE

echo "2/4 Локальная сборка слоя Transformers 5.23.0"
echo "Исходный образ: $BASE_TAG; каталог сборки: $BUILD_DIR"
docker build --load --pull=false --network=none --progress=plain \
  --build-arg "RAG_OFFLINE_BASE=$BASE_TAG" -t "$CHECK_TAG" "$BUILD_DIR"

echo "3/4 Проверка нового образа в отдельном контейнере без сети"
docker run --rm --pull=never --network=none -e HF_HUB_OFFLINE=1 \
  --entrypoint python "$CHECK_TAG" -c \
  "import transformers; assert transformers.__version__ == '5.23.0'; import transformers.modeling_attn_mask_utils; from FlagEmbedding import BGEM3FlagModel, FlagReranker; import app.main; print('New image: imports OK')"

echo "4/4 Обновление тега для будущих контейнеров"
docker image tag "$CHECK_TAG" "$TARGET_IMAGE"
if ! docker compose run --rm --no-deps --pull=never -e HF_HUB_OFFLINE=1 \
  backend python -c "import transformers; assert transformers.__version__ == '5.23.0'; from FlagEmbedding import BGEM3FlagModel, FlagReranker; print('Fresh compose container: OK')"; then
  docker image tag "$BASE_TAG" "$TARGET_IMAGE"
  echo "Проверка compose завершилась ошибкой; восстановлен исходный тег $TARGET_IMAGE." >&2
  exit 1
fi
echo "Образ $TARGET_IMAGE исправлен. Повторите ./rag.sh from-ocr с вашей папкой."
echo "Работающий backend, его окружение и тома сохранены."
echo "Предыдущий базовый образ: $BASE_TAG"
