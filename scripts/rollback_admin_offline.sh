#!/usr/bin/env bash
# Копия этого файла помещается активатором в каталог резервной копии.
set -euo pipefail
BACKUP=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
[[ -f $BACKUP/image-before.txt && -f $BACKUP/image-target.txt ]] || {
  echo 'Запускайте rollback.sh из каталога admin-backups/<дата>.' >&2; exit 1;
}
PROJECT=$(cd -- "$BACKUP/../.." && pwd)
[[ -f $PROJECT/docker-compose.yml ]] || { echo 'Не найден рабочий проект.' >&2; exit 1; }
BASE=$(cat "$BACKUP/image-before.txt")
TARGET=$(cat "$BACKUP/image-target.txt")
docker image inspect "$BASE" >/dev/null
cd -- "$PROJECT"
for part in frontend backend/app .env; do
  if [[ -e $BACKUP/source/$part ]]; then
    rm -rf -- "$PROJECT/$part"
    mkdir -p -- "$(dirname -- "$PROJECT/$part")"
    cp -Rp -- "$BACKUP/source/$part" "$PROJECT/$part"
  elif [[ -f $BACKUP/absent-${part//\//-} ]]; then
    rm -rf -- "$PROJECT/$part"
  fi
done
docker tag "$BASE" "$TARGET"
docker compose up -d --no-deps --no-build --pull never --force-recreate backend
echo 'Предыдущая версия возвращена. Документы и база пользователей сохранены.'
