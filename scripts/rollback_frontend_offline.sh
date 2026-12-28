#!/usr/bin/env bash
set -euo pipefail
BACKUP=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
[[ -f $BACKUP/image-before.txt && -d $BACKUP/container-frontend ]] || { echo 'Запускайте rollback.sh из frontend-backups/<дата>.' >&2; exit 1; }
PROJECT=$(cd -- "$BACKUP/../.." && pwd)
cd -- "$PROJECT"
CID=$(docker compose ps -q backend)
[[ -n $CID ]] || { echo 'Для отката должен быть запущен backend.' >&2; exit 1; }
FAILED=0
docker cp "$BACKUP/container-frontend/." "$CID:/app/frontend/" || FAILED=1
for render in "$BACKUP/source-renders/"*.render.js; do
  [[ -f $render ]] || continue
  cp -p -- "$render" "$PROJECT/frontend/src/components/" || FAILED=1
done
for marker in "$BACKUP/absent-"*.render.js; do
  [[ -f $marker ]] || continue
  name=$(basename -- "$marker")
  rm -f -- "$PROJECT/frontend/src/components/${name#absent-}" || FAILED=1
done
docker tag "$(cat "$BACKUP/image-before.txt")" "$(cat "$BACKUP/image-target.txt")" || FAILED=1
[[ $FAILED == 0 ]] || { echo "Не все шаги отката прошли. Резервная копия: $BACKUP" >&2; exit 1; }
echo 'Предыдущий frontend и тег образа возвращены. Ваши исходные HTML-шаблоны сохранены.'
