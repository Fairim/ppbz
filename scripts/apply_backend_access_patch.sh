#!/usr/bin/env bash
# Применение готового backend-кода без пересоздания контейнера и без сети.
set -euo pipefail

BUNDLE_ROOT=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
PROJECT=${1:-$HOME/rag}
cd "$PROJECT"
[[ -f docker-compose.yml ]] || { echo "В $PROJECT нет docker-compose.yml" >&2; exit 1; }
[[ -f $BUNDLE_ROOT/backend/app/fio_crypto.py ]] || { echo "В комплекте нет backend/app" >&2; exit 1; }
[[ -n $(docker compose ps -q backend) ]] || { echo "Сначала запустите существующий контейнер backend." >&2; exit 1; }

echo "1/4 Проверка обновлённого кода и зависимостей в отдельном каталоге контейнера"
docker compose exec -T backend mkdir -p /tmp/ppbz-backend-access/app
docker compose cp "$BUNDLE_ROOT/backend/app/." backend:/tmp/ppbz-backend-access/app/
docker compose exec -T -e PYTHONPATH=/tmp/ppbz-backend-access backend python - <<'PY'
from app.api.chat import router
from app.api.deps import AppState
from app.config import Settings
from app.fio_identity import FioIdentityVerifier

settings = Settings(_env_file='/app/.env')
FioIdentityVerifier(settings)
print('Импорт обновлённого backend: OK')
print('Ключ настроен в окружении контейнера:', bool(settings.fio_encryption_key))
print('Записей в списке ФИО:', len(settings.no_borders_fios))
PY

echo "2/4 Резервная копия текущего кода"
BACKUP=$PROJECT/backend-access-backups/$(date +%Y%m%d-%H%M%S)-$$
mkdir -p "$BACKUP/live-app" "$BACKUP/source-app"
docker compose cp backend:/app/backend/app/. "$BACKUP/live-app/"
if [[ -d backend/app ]]; then cp -R backend/app/. "$BACKUP/source-app/"; fi
if [[ -f requirements.txt ]]; then cp requirements.txt "$BACKUP/requirements.txt"; fi
echo "Резервная копия: $BACKUP"

echo "3/4 Обновление исходников и работающего контейнера"
mkdir -p backend/app
if [[ "$BUNDLE_ROOT" != "$PWD" ]]; then
  cp -R "$BUNDLE_ROOT/backend/app/." backend/app/
  cp "$BUNDLE_ROOT/requirements.txt" requirements.txt
fi
docker compose cp "$BUNDLE_ROOT/backend/app/." backend:/app/backend/app/
# restart сохраняет установленный wheel Transformers и исправленный фронтенд.
docker compose restart backend

echo "4/4 Проверка запуска"
for ((attempt=0; attempt<30; attempt++)); do
  if docker compose exec -T backend python -c 'from urllib.request import urlopen; urlopen("http://127.0.0.1:8000/api/v1/health", timeout=2).close()' >/dev/null 2>&1; then
    echo "Backend отвечает. Веб-гость работает в режиме documents."
    echo "После вопроса проверьте режим: docker compose logs --tail=30 backend"
    echo "Фронтенд, модели, документы и настройки .env сохранены."
    exit 0
  fi
  sleep 1
done
echo "Backend не прошёл проверку. Резервная копия кода: $BACKUP" >&2
docker compose logs --tail=40 backend
exit 1
