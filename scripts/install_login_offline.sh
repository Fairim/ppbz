#!/usr/bin/env bash
# Run on the offline Linux server after extracting the bundle separately from ~/rag.
set -euo pipefail
BUNDLE_ROOT=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
PROJECT=${1:-$HOME/rag}
[[ -f $PROJECT/docker-compose.yml ]] || { echo "Нет $PROJECT/docker-compose.yml" >&2; exit 1; }
(cd "$BUNDLE_ROOT" && sha256sum --check --quiet SHA256SUMS)
cd -- "$PROJECT"
CID=$(docker compose ps -q backend)
[[ -n $CID ]] || { echo 'Сначала запустите существующий backend.' >&2; exit 1; }
TARGET=$(docker inspect --format '{{.Config.Image}}' "$CID")
[[ $TARGET != sha256:* && $TARGET != *@* ]] || { echo "Нужен тег образа backend, сейчас: $TARGET" >&2; exit 1; }
STAMP=$(date +%Y%m%d-%H%M%S)-$$
BASE=rag_model-backend:before-login-$STAMP
NEW=rag_model-backend:login-$STAMP
BACKUP=$PROJECT/login-backups/$STAMP
CONTEXT=$(mktemp -d)
trap 'rm -rf -- "$CONTEXT"' EXIT
cp -R "$BUNDLE_ROOT/frontend" "$BUNDLE_ROOT/backend" "$CONTEXT/"
cp "$BUNDLE_ROOT/Dockerfile.offline-frontend" "$BUNDLE_ROOT/Dockerfile.offline-frontend.dockerignore" "$CONTEXT/"
if [[ -f $PROJECT/frontend/src/model-names.js ]]; then
  cp "$PROJECT/frontend/src/model-names.js" "$CONTEXT/frontend/src/model-names.js"
fi
docker tag "$(docker inspect --format '{{.Image}}' "$CID")" "$BASE"
docker build --pull=false --network=none --build-arg "RAG_FRONTEND_BASE=$BASE" -f "$CONTEXT/Dockerfile.offline-frontend" -t "$NEW" "$CONTEXT"
# Import the actual inherited ML dependencies before replacing the running service.
docker run --rm --network=none --entrypoint python -e PYTHONPATH=/app/backend "$NEW" -c 'import app.main; from app.email_auth import EmailAuth; print("Backend with login imports: OK")'
mkdir -p "$BACKUP"
for part in frontend backend Dockerfile.offline-frontend Dockerfile.offline-frontend.dockerignore; do
  if [[ -e $PROJECT/$part ]]; then cp -R "$PROJECT/$part" "$BACKUP/"; fi
done
cp -R "$CONTEXT/frontend/." "$PROJECT/frontend/"
mkdir -p "$PROJECT/backend/app"
cp -R "$CONTEXT/backend/app/." "$PROJECT/backend/app/"
cp "$CONTEXT/Dockerfile.offline-frontend" "$CONTEXT/Dockerfile.offline-frontend.dockerignore" "$PROJECT/"
docker tag "$NEW" "$TARGET"
if ! docker compose up -d --no-deps --no-build --pull never --force-recreate backend; then
  docker tag "$BASE" "$TARGET"
  echo "Запуск не удался. Старый тег восстановлен: $BASE. Код сохранён: $BACKUP" >&2
  exit 1
fi
echo "Установлен интерфейс с кнопкой Войти: $NEW"
echo "Откройте http://localhost:8000/ и обновите Ctrl+Shift+R. Отдельная форма: /login/"
echo "Панель администратора: /admin/. Создайте первого администратора командой:"
echo 'docker compose exec backend python -m app.user_auth create-admin --username admin'
echo 'Сохраните выданный пароль. Для входа по логину SMTP не требуется.'
echo "Дополнительный вход по письму требует RAG_AUTH_CODE_SECRET и RAG_SMTP_* в $PROJECT/.env."
echo "Исходники до обновления: $BACKUP"
echo "Прежний образ: $BASE"
echo "Для отката образа: docker tag $BASE $TARGET"
echo 'Затем: docker compose up -d --no-deps --no-build --pull never --force-recreate backend'
