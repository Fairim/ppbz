#!/usr/bin/env bash
# Update the running Python website backend and keep its source files in sync.
set -euo pipefail

BUNDLE=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
PROJECT=${1:-$HOME/rag}
cd "$PROJECT"
PROJECT=$PWD
FILES=(
  backend/app/api/chat.py
  backend/app/rag/agent.py
  backend/app/rag/prompt_no_borders.py
  backend/app/rag/catalog.py
  backend/app/rag/tools.py
)

[[ -f docker-compose.yml ]] || { echo "В $PROJECT нет docker-compose.yml" >&2; exit 1; }
for file in "${FILES[@]}"; do
  [[ -f "$BUNDLE/$file" ]] || { echo "В комплекте отсутствует $file" >&2; exit 1; }
done
[[ -f "$BUNDLE/scripts/check_no_borders_offline.py" ]] || { echo "В комплекте отсутствует проверка веб-чата" >&2; exit 1; }
docker compose exec -T backend python -c 'from app.rag import agent, prompt_no_borders; print("Python backend: OK")'

BACKUP=$(mktemp -d "$PROJECT/no-borders-web-backup.XXXXXX")
for file in "${FILES[@]}"; do
  mkdir -p "$BACKUP/live/$(dirname "$file")" "$BACKUP/source/$(dirname "$file")"
  docker compose cp "backend:/app/$file" "$BACKUP/live/$file"
  if [[ -f "$file" ]]; then
    cp "$file" "$BACKUP/source/$file"
  fi
done
echo "Резервная копия: $BACKUP"

rollback() {
  status=$?
  if (( status == 0 )); then return; fi
  trap - EXIT
  set +e
  echo "Ошибка установки, восстанавливаем сохранённые файлы." >&2
  for file in "${FILES[@]}"; do
    docker compose cp "$BACKUP/live/$file" "backend:/app/$file"
    if [[ -f "$BACKUP/source/$file" ]]; then
      cp "$BACKUP/source/$file" "$file"
    else
      rm -f "$file"
    fi
  done
  docker compose restart backend
  exit "$status"
}
trap rollback EXIT

for file in "${FILES[@]}"; do
  if [[ "$BUNDLE" != "$PROJECT" ]]; then
    mkdir -p "$(dirname "$file")"
    cp "$BUNDLE/$file" "$file"
  fi
  docker compose cp "$BUNDLE/$file" "backend:/app/$file"
done
docker compose exec -T backend python - < "$BUNDLE/scripts/check_no_borders_offline.py"
docker compose restart backend

for ((attempt=0; attempt<60; attempt++)); do
  if docker compose exec -T backend python -c 'from urllib.request import urlopen; urlopen("http://127.0.0.1:8000/api/v1/health", timeout=2).close()' >/dev/null 2>&1; then
    echo "Backend отвечает. Расширенные ответы и фильтр документов обновлены."
    exit 0
  fi
  sleep 1
done
echo "Backend не прошёл проверку здоровья." >&2
exit 1
