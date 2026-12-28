#!/usr/bin/env bash
# Компилирует именно шаблоны из рабочего проекта и обновляет только frontend.
set -Eeuo pipefail
umask 077
KIT=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
PROJECT=${1:-$HOME/rag}
[[ $# -le 1 && -f $PROJECT/docker-compose.yml ]] || { echo 'Запуск: bash update.sh /путь/к/rag' >&2; exit 1; }
PROJECT=$(cd -- "$PROJECT" && pwd)
[[ -f $KIT/SHA256SUMS ]] || { echo 'Нужен полный распакованный комплект с SHA256SUMS.' >&2; exit 1; }
(cd -- "$KIT" && sha256sum --check --quiet SHA256SUMS)
case $(uname -m) in
  aarch64|arm64) ARCH=arm64 ;;
  x86_64|amd64) ARCH=x64 ;;
  *) echo 'Комплект поддерживает Linux ARM64 и x86_64.' >&2; exit 1 ;;
esac
[[ $(uname -s) == Linux ]] || { echo 'Запускайте этот комплект на Linux-системе MSI.' >&2; exit 1; }
WORK=$(mktemp -d)
CHANGED=0
trap 'rm -rf -- "$WORK"' EXIT
cd -- "$PROJECT"
CID=$(docker compose ps -q backend)
[[ -n $CID ]] || { echo 'Backend должен быть запущен. Используйте docker compose start backend.' >&2; exit 1; }
TARGET=$(docker inspect --format '{{.Config.Image}}' "$CID")
[[ -n $TARGET && $TARGET != sha256:* && $TARGET != *@* ]] || { echo 'Backend должен использовать тег локального образа.' >&2; exit 1; }

# Только запуск переносимого бинарного файла, без установки Node/npm в систему.
tar -xJf "$KIT/runtime/node-linux-$ARCH.tar.xz" -C "$WORK" --strip-components=1 --wildcards '*/bin/node'
NODE=$WORK/bin/node
"$NODE" --version
mkdir -p "$WORK/context/frontend"
for part in index.html src vendor plain login admin; do
  if [[ -e $PROJECT/frontend/$part ]]; then cp -R -- "$PROJECT/frontend/$part" "$WORK/context/frontend/"; fi
done
"$NODE" "$KIT/compile.mjs" "$PROJECT/frontend" "$WORK/context/frontend"
chmod -R a+rX "$WORK/context/frontend"

STAMP=$(date +%Y%m%d-%H%M%S)-$$
BASE=rag_model-backend:before-frontend-$STAMP
NEW=rag_model-backend:frontend-$STAMP
BACKUP=$PROJECT/frontend-backups/$STAMP
mkdir -p "$BACKUP/source-renders"
docker cp "$CID:/app/frontend" "$BACKUP/container-frontend"
for render in "$WORK/context/frontend/src/components/"*.render.js; do
  name=$(basename -- "$render")
  if [[ -f frontend/src/components/$name ]]; then cp -p -- "frontend/src/components/$name" "$BACKUP/source-renders/$name";
  else touch "$BACKUP/absent-$name"; fi
done
docker commit "$CID" "$BASE" >/dev/null
printf '%s\n' "$BASE" > "$BACKUP/image-before.txt"
printf '%s\n' "$TARGET" > "$BACKUP/image-target.txt"
cp -- "$KIT/rollback.sh" "$BACKUP/rollback.sh"
cat > "$WORK/context/Dockerfile" <<'DOCKERFILE'
ARG FRONTEND_BASE
FROM ${FRONTEND_BASE}
COPY frontend/ /app/frontend/
DOCKERFILE
echo 'Сохраняю ваш frontend в локальном образе без сети…'
docker build --pull=false --network=none --build-arg "FRONTEND_BASE=$BASE" -t "$NEW" "$WORK/context"

rollback() {
  local code=$?
  trap - ERR
  if [[ $CHANGED == 1 ]]; then
    echo "Не удалось проверить обновление. Возвращаю frontend из $BACKUP" >&2
    if ! bash "$BACKUP/rollback.sh"; then
      echo "Ошибка отката. Резервная копия сохранена: $BACKUP" >&2
    fi
  fi
  exit "$code"
}
trap rollback ERR
CHANGED=1
cp -p -- "$WORK/context/frontend/src/components/"*.render.js frontend/src/components/
docker cp "$WORK/context/frontend/." "$CID:/app/frontend/"
docker cp "$WORK/context/frontend-manifest.json" "$CID:/tmp/frontend-manifest-$STAMP.json"
# Проверяются и файлы контейнера, и то, что реально отдаёт HTTP-сервер.
docker exec -i "$CID" python - "/tmp/frontend-manifest-$STAMP.json" <<'PY'
import hashlib
import json
import sys
from pathlib import Path
from urllib.parse import quote
from urllib.request import Request, urlopen
files = json.loads(Path(sys.argv[1]).read_text())['files']
for relative, digest in files.items():
    path = Path('/app/frontend') / relative
    assert hashlib.sha256(path.read_bytes()).hexdigest() == digest, 'Файл контейнера отличается: ' + relative
    if relative.endswith(('.js', '.css', '.html')) and not relative.endswith('.template.html'):
        request = Request('http://127.0.0.1:8000/' + quote(relative), headers={'Cache-Control': 'no-cache'})
        with urlopen(request, timeout=10) as response:
            assert hashlib.sha256(response.read()).hexdigest() == digest, 'HTTP отдаёт другую версию: ' + relative
print('Файлы и HTTP-ответы проверены: сайт отдаёт новый frontend.')
PY
docker tag "$NEW" "$TARGET"
CHANGED=0
echo "Готово. Обновлены ваш frontend, render-файлы и образ $TARGET."
echo 'В браузере нажмите Ctrl+Shift+R. Backend перезапускать не требуется.'
echo "Резервная копия: $BACKUP"
echo "Откат: bash \"$BACKUP/rollback.sh\""
