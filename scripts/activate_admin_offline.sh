#!/usr/bin/env bash
# Полный офлайн-активатор: снимок действующего контейнера, проверка, установка, откат.
set -Eeuo pipefail
umask 077

BUNDLE_ROOT=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
PROJECT=${1:-$HOME/rag}
MODE=${2:---https}
[[ $MODE == --http || $MODE == --https ]] || { echo 'Режим: --http или --https' >&2; exit 1; }
[[ $# -le 2 ]] || { echo 'Запуск: bash activate.sh /путь/к/rag [--http|--https]' >&2; exit 1; }
[[ -f $PROJECT/docker-compose.yml ]] || { echo "Нет $PROJECT/docker-compose.yml" >&2; exit 1; }
PROJECT=$(cd -- "$PROJECT" && pwd)
[[ $PROJECT != "$BUNDLE_ROOT" ]] || { echo 'Распакуйте комплект отдельно от рабочего проекта.' >&2; exit 1; }
[[ -f $BUNDLE_ROOT/SHA256SUMS ]] || { echo 'Нет SHA256SUMS. Нужен полный архив.' >&2; exit 1; }
(cd -- "$BUNDLE_ROOT" && sha256sum --check --quiet SHA256SUMS)
cd -- "$PROJECT"
CID=$(docker compose ps -q backend)
[[ -n $CID ]] || { echo 'Сначала запустите существующий backend.' >&2; exit 1; }
TARGET=$(docker inspect --format '{{.Config.Image}}' "$CID")
[[ $TARGET != sha256:* && $TARGET != *@* && -n $TARGET ]] || {
  echo "У backend должен быть тег локального образа, сейчас: $TARGET" >&2; exit 1;
}
STORAGE=$(docker compose exec -T backend python -c 'from app.config import get_settings; print(get_settings().storage_dir.resolve())')
MOUNTS=$(docker inspect --format '{{range .Mounts}}{{println .Destination}}{{end}}' "$CID")
PERSISTENT=0
while IFS= read -r mount; do
  if [[ -n $mount && ( $STORAGE == "$mount" || $STORAGE == "$mount/"* ) ]]; then PERSISTENT=1; fi
done <<< "$MOUNTS"
[[ $PERSISTENT == 1 ]] || { echo "Каталог $STORAGE не подключён как постоянный том. Установка остановлена до изменений." >&2; exit 1; }
COOKIE=true
[[ $MODE != --http ]] || COOKIE=false
STAMP=$(date +%Y%m%d-%H%M%S)-$$
BASE=rag_model-backend:before-admin-$STAMP
NEW=rag_model-backend:admin-$STAMP
BACKUP=$PROJECT/admin-backups/$STAMP
CONTEXT=$(mktemp -d)
CHANGED=0

restore_files() {
  local part
  for part in frontend backend/app .env; do
    if [[ -e $BACKUP/source/$part ]]; then
      rm -rf -- "$PROJECT/$part" || return 1
      mkdir -p -- "$(dirname -- "$PROJECT/$part")" || return 1
      cp -Rp -- "$BACKUP/source/$part" "$PROJECT/$part" || return 1
    elif [[ -f $BACKUP/absent-${part//\//-} ]]; then
      rm -rf -- "$PROJECT/$part" || return 1
    fi
  done
}

rollback() {
  local code=$?
  local failed=0
  trap - ERR
  set +e
  if [[ $CHANGED == 1 ]]; then
    echo "Ошибка установки. Восстанавливаю предыдущую версию из $BACKUP" >&2
    restore_files || failed=1
    docker tag "$BASE" "$TARGET" || failed=1
    docker compose up -d --no-deps --no-build --pull never --force-recreate backend || failed=1
    if [[ $failed == 0 ]]; then
      echo 'Предыдущая версия возвращена, её контейнер запущен. База пользователей и документы не удалялись.' >&2
    else
      echo "Автоматический откат завершился с ошибкой. Резервная копия сохранена: $BACKUP; повторите rollback.sh после устранения ошибки Docker/диска." >&2
    fi
  else
    echo 'Проверка не пройдена; рабочий код и настройки не менялись.' >&2
  fi
  echo "Резервный образ: $BASE" >&2
  exit "$code"
}
trap rollback ERR
trap 'rm -rf -- "$CONTEXT"' EXIT

cp -R -- "$BUNDLE_ROOT/backend" "$BUNDLE_ROOT/frontend" "$CONTEXT/"
mkdir -p "$CONTEXT/scripts"
cp -- "$BUNDLE_ROOT/scripts/check_admin_offline.py" "$CONTEXT/scripts/"
cp -- "$BUNDLE_ROOT/Dockerfile.admin-offline" "$CONTEXT/"
if [[ -f frontend/src/model-names.js ]]; then
  cp -- frontend/src/model-names.js "$CONTEXT/frontend/src/model-names.js"
fi

echo 'Сохраняю работающий контейнер вместе с исправлениями Python-библиотек…'
docker commit "$CID" "$BASE" >/dev/null
echo 'Собираю локальное обновление без сети…'
docker build --pull=false --network=none --build-arg "RAG_ADMIN_BASE=$BASE" \
  --build-arg "RAG_COOKIE_SECURE=$COOKIE" -f "$CONTEXT/Dockerfile.admin-offline" -t "$NEW" "$CONTEXT"
docker run --rm --network=none --entrypoint python -e PYTHONPATH=/app/backend \
  "$NEW" /tmp/check_admin_offline.py --check-imports

mkdir -p "$BACKUP/source/backend"
for part in frontend backend/app .env; do
  if [[ -e $PROJECT/$part ]]; then
    cp -Rp -- "$PROJECT/$part" "$BACKUP/source/$part"
  else
    touch "$BACKUP/absent-${part//\//-}"
  fi
done
printf '%s\n' "$BASE" > "$BACKUP/image-before.txt"
printf '%s\n' "$TARGET" > "$BACKUP/image-target.txt"
cp -- "$BUNDLE_ROOT/scripts/rollback_admin_offline.sh" "$BACKUP/rollback.sh"

CHANGED=1
mkdir -p frontend backend/app
cp -R -- "$CONTEXT/frontend/." frontend/
cp -R -- "$CONTEXT/backend/app/." backend/app/
# Меняется только настройка cookie; остальные строки .env сохраняются.
ENV_TEMP=$(mktemp "$PROJECT/.admin-env.XXXXXX")
if [[ -f .env ]]; then
  awk '!/^[[:space:]]*(export[[:space:]]+)?RAG_AUTH_COOKIE_SECURE[[:space:]]*=/' .env > "$ENV_TEMP"
fi
printf '\nRAG_AUTH_COOKIE_SECURE=%s\n' "$COOKIE" >> "$ENV_TEMP"
mv -- "$ENV_TEMP" .env
docker tag "$NEW" "$TARGET"
docker compose up -d --no-deps --no-build --pull never --force-recreate backend

echo 'Жду запуска backend и панели администратора…'
READY=0
for ((attempt=0; attempt<180; attempt++)); do
  if docker compose exec -T backend python -c '
import json
from urllib.request import urlopen
for path in ("/api/v1/health", "/admin/", "/api/v1/auth/session"):
    with urlopen("http://127.0.0.1:8000" + path, timeout=3) as response:
        assert response.status == 200
        if path.endswith("/session"):
            assert "email" in json.load(response)
' >/dev/null 2>&1; then
    READY=1
    break
  fi
  sleep 1
done
if [[ $READY != 1 ]]; then
  echo 'Backend не прошёл проверку запуска.' >&2
  docker compose logs --tail=30 backend >&2 || true
  false
fi

# Пароль создаётся на целевом сервере и не записывается в комплект или .env.
docker compose exec -T backend python - <<'PY'
import secrets
from app.config import get_settings
from app.user_auth import UserAuth
password = secrets.token_urlsafe(18)
if UserAuth(get_settings()).bootstrap_admin('admin', password):
    print('\nЛогин администратора: admin')
    print('Пароль администратора:', password)
    print('Сохраните пароль сейчас: повторно он не показывается.\n')
else:
    print('\nАдминистратор уже существует. Его логин и пароль сохранены.\n')
PY
CHANGED=0
echo 'Панель администратора установлена: /admin/'
echo 'В главном чате обновите страницу Ctrl+Shift+R. Вход — по кнопке «Войти».'
echo "Режим cookie: $MODE. Модели, документы и настройки LLM сохранены."
echo "Резервная копия: $BACKUP"
echo "Ручной откат: bash \"$BACKUP/rollback.sh\""
