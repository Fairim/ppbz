#!/usr/bin/env bash
# Update the existing Python backend on an offline server.
set -euo pipefail

BUNDLE=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
PROJECT=${1:-$HOME/rag}
cd "$PROJECT"
PROJECT=$PWD
RAG_DIR=backend/app/rag
LIVE_DIR=/app/backend/app/rag
FILES=(agent.py prompt_no_borders.py)

[[ -f docker-compose.yml ]] || { echo "В $PROJECT нет docker-compose.yml" >&2; exit 1; }
for file in "${FILES[@]}"; do
  [[ -f "$BUNDLE/$RAG_DIR/$file" ]] || { echo "В комплекте отсутствует $file" >&2; exit 1; }
done
[[ -f "$BUNDLE/scripts/check_no_borders_offline.py" ]] || { echo "В комплекте отсутствует проверка агента" >&2; exit 1; }
docker compose exec -T backend python -c 'from app.rag import agent, prompt_no_borders; print("Python backend: OK")'

BACKUP=$(mktemp -d "$PROJECT/no-borders-backup.XXXXXX")
mkdir -p "$BACKUP/live" "$BACKUP/source" "$RAG_DIR"
for file in "${FILES[@]}"; do
  docker compose cp "backend:$LIVE_DIR/$file" "$BACKUP/live/$file"
  if [[ -f "$RAG_DIR/$file" ]]; then
    cp "$RAG_DIR/$file" "$BACKUP/source/$file"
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
    docker compose cp "$BACKUP/live/$file" "backend:$LIVE_DIR/$file"
    if [[ -f "$BACKUP/source/$file" ]]; then
      cp "$BACKUP/source/$file" "$RAG_DIR/$file"
    else
      rm -f "$RAG_DIR/$file"
    fi
  done
  docker compose restart backend
  exit "$status"
}
trap rollback EXIT

for file in "${FILES[@]}"; do
  if [[ "$BUNDLE" != "$PROJECT" ]]; then
    cp "$BUNDLE/$RAG_DIR/$file" "$RAG_DIR/$file"
  fi
  docker compose cp "$BUNDLE/$RAG_DIR/$file" "backend:$LIVE_DIR/$file"
done
docker compose exec -T backend python - < "$BUNDLE/scripts/check_no_borders_offline.py"
docker compose restart backend

for ((attempt=0; attempt<30; attempt++)); do
  if docker compose exec -T backend python -c 'from urllib.request import urlopen; urlopen("http://127.0.0.1:8000/api/v1/health", timeout=2).close()' >/dev/null 2>&1; then
    echo "Backend отвечает. Режим no_borders обновлён."
    exit 0
  fi
  sleep 1
done
echo "Backend не прошёл проверку здоровья." >&2
exit 1
