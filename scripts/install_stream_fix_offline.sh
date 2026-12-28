#!/usr/bin/env bash
# Build a two-file patch over the installed image, without downloads.
set -euo pipefail
BUNDLE_ROOT=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
PROJECT=${1:-$HOME/rag}
[[ -f $PROJECT/docker-compose.yml ]] || { echo "Нет $PROJECT/docker-compose.yml" >&2; exit 1; }
(cd "$BUNDLE_ROOT" && sha256sum --check --quiet SHA256SUMS)
cd -- "$PROJECT"
CID=$(docker compose ps -q backend)
[[ -n $CID ]] || { echo 'Backend должен быть запущен.' >&2; exit 1; }
TARGET=$(docker inspect --format '{{.Config.Image}}' "$CID")
[[ $TARGET != sha256:* && $TARGET != *@* ]] || { echo "Нужен тег образа backend: $TARGET" >&2; exit 1; }
STAMP=$(date +%Y%m%d-%H%M%S)-$$
BASE=rag_model-backend:before-stream-$STAMP
NEW=rag_model-backend:stream-$STAMP
BACKUP=$PROJECT/stream-backups/$STAMP
docker tag "$(docker inspect --format '{{.Image}}' "$CID")" "$BASE"
docker build --pull=false --network=none --build-arg "RAG_STREAM_BASE=$BASE" -f "$BUNDLE_ROOT/Dockerfile.offline-stream" -t "$NEW" "$BUNDLE_ROOT"
# Check inherited Python dependencies before replacing the running service.
docker run --rm --network=none --entrypoint python -e PYTHONPATH=/app/backend "$NEW" -c 'import app.main; from FlagEmbedding import BGEM3FlagModel, FlagReranker; print("Inherited backend dependencies: OK")'
mkdir -p "$BACKUP" "$PROJECT/frontend/src"
docker cp "$CID:/app/frontend/src" "$BACKUP/container-src"
for name in api.js chat-stream.js; do
  if [[ -f $PROJECT/frontend/src/$name ]]; then cp "$PROJECT/frontend/src/$name" "$BACKUP/host-$name"; fi
  cp "$BUNDLE_ROOT/frontend/src/$name" "$PROJECT/frontend/src/$name"
done
cp "$BUNDLE_ROOT/Dockerfile.offline-stream" "$BUNDLE_ROOT/Dockerfile.offline-stream.dockerignore" "$PROJECT/"
docker tag "$NEW" "$TARGET"
if ! docker compose up -d --no-deps --no-build --pull never --force-recreate backend; then
  docker tag "$BASE" "$TARGET"
  echo "Запуск не удался. Старый тег восстановлен; резервная копия: $BACKUP" >&2
  exit 1
fi
docker compose exec -T backend python -c 'from pathlib import Path; p=Path("/app/frontend/src"); assert "requestChatStream" in (p/"api.js").read_text(); assert "XMLHttpRequest" in (p/"chat-stream.js").read_text(); print("Running container has stream fix: OK")'
echo 'Обновлены api.js и chat-stream.js. Откройте чат и нажмите Ctrl+Shift+R.'
echo "Резервная копия: $BACKUP; прежний образ: $BASE"
echo "Откат образа: docker tag $BASE $TARGET"
echo 'Затем: docker compose up -d --no-deps --no-build --pull never --force-recreate backend'
