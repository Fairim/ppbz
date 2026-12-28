#!/usr/bin/env bash
# Persist the no_borders fix in the existing Python backend image and live container.
set -euo pipefail

BUNDLE=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
PROJECT=${1:-$HOME/rag}
cd "$PROJECT"
PROJECT=$PWD
[[ -f docker-compose.yml ]] || { echo "В $PROJECT нет docker-compose.yml" >&2; exit 1; }

CID=$(docker compose ps -q backend)
[[ $CID =~ ^[0-9a-f]{12,64}$ ]] || { echo "Нужен один работающий контейнер backend." >&2; exit 1; }
IMAGE=$(docker inspect --format '{{.Config.Image}}' "$CID")
if [[ -z "$IMAGE" || "$IMAGE" == sha256:* || "$IMAGE" == *@* ]] || ! docker compose config --images | grep -Fx -- "$IMAGE" >/dev/null; then
  echo "Не удалось определить тег образа backend из текущего Docker Compose." >&2
  exit 1
fi
docker compose exec -T backend python -c 'from app.rag import agent, prompt_no_borders; print("Python backend: OK")'

IMAGE_ID=$(docker image inspect --format '{{.Id}}' "$IMAGE")
STAMP=$(date +%Y%m%d-%H%M%S)-$$
BACKUP_IMAGE=ppbz-no-borders:backup-$STAMP
PATCHED_IMAGE=ppbz-no-borders:patched-$STAMP
docker image tag "$IMAGE_ID" "$BACKUP_IMAGE"
echo "Резервный образ: $BACKUP_IMAGE"

# The base image is local. No dependencies, model weights or packages are downloaded.
docker build --pull=false --network=none \
  --build-arg "BASE_IMAGE=$BACKUP_IMAGE" \
  --tag "$PATCHED_IMAGE" \
  --file "$BUNDLE/scripts/Dockerfile.no-borders-offline" "$BUNDLE"
PATCHED_ID=$(docker image inspect --format '{{.Id}}' "$PATCHED_IMAGE")

# Avoid recreating the live container now. The v2 installer backs up and tests its files.
bash "$BUNDLE/scripts/install_no_borders_offline.sh" "$PROJECT"

# Future Compose containers will be created from this patched image under the original tag.
docker image tag "$PATCHED_ID" "$IMAGE"
[[ $(docker image inspect --format '{{.Id}}' "$IMAGE") == "$PATCHED_ID" ]]
echo "Исправление сохранено в образе $IMAGE и в работающем контейнере."
echo "Резервный образ: $BACKUP_IMAGE"
