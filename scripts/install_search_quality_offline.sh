#!/usr/bin/env bash
# Update only the RAG agent/tools/prompts; preserve current GPU container and identity code.
set -euo pipefail
umask 077
BUNDLE_ROOT=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
PROJECT=${1:-$HOME/rag}
[[ -f $PROJECT/docker-compose.yml ]] || { echo "Нет $PROJECT/docker-compose.yml" >&2; exit 1; }
(cd "$BUNDLE_ROOT" && sha256sum --check --quiet SHA256SUMS)
cd -- "$PROJECT"
[[ -n $(docker compose ps -q backend) ]] || { echo 'Backend должен быть запущен.' >&2; exit 1; }
STAMP=$(date +%Y%m%d-%H%M%S)-$$
STAGING=/tmp/ppbz-search-quality-$STAMP
FILES=(prompts.py prompt_no_borders.py tools.py agent.py)
docker compose exec -T backend mkdir -p "$STAGING"
for name in "${FILES[@]}"; do
  docker compose cp "$BUNDLE_ROOT/backend/app/rag/$name" "backend:$STAGING/$name"
done
docker compose exec -T backend python - "$STAGING" <<'PY'
import importlib.util
import py_compile
import sys
from pathlib import Path
import app.rag

root = Path(sys.argv[1])
for name in ('prompts', 'prompt_no_borders', 'tools', 'agent'):
    path = root / (name + '.py')
    py_compile.compile(str(path), doraise=True)
    spec = importlib.util.spec_from_file_location('app.rag.' + name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    setattr(app.rag, name, module)
assert hasattr(app.rag.prompts, 'REPAIR_PROMPT')
assert 'scope_question' in app.rag.tools.ToolExecutor.__dataclass_fields__
print('RAG search-quality modules import: OK')
PY
BACKUP=$PROJECT/search-quality-backups/$STAMP
mkdir -p "$BACKUP/container" "$BACKUP/source" "$PROJECT/backend/app/rag"
for name in "${FILES[@]}"; do
  docker compose cp "backend:/app/backend/app/rag/$name" "$BACKUP/container/$name"
  if [[ -f $PROJECT/backend/app/rag/$name ]]; then cp "$PROJECT/backend/app/rag/$name" "$BACKUP/source/$name"; fi
done
for name in "${FILES[@]}"; do
  cp "$BUNDLE_ROOT/backend/app/rag/$name" "$PROJECT/backend/app/rag/$name"
  docker compose cp "$BUNDLE_ROOT/backend/app/rag/$name" "backend:/app/backend/app/rag/$name"
done
docker compose restart backend
for ((attempt=0; attempt<30; attempt++)); do
  if docker compose exec -T backend python -c 'from urllib.request import urlopen; urlopen("http://127.0.0.1:8000/api/v1/health",timeout=2).close()' >/dev/null 2>&1; then
    echo "Обновлены поиск и промпты. Резервная копия: $BACKUP"
    echo 'Сравните один и тот же вопрос без имени файла в обычном и расширенном режиме.'
    exit 0
  fi
  sleep 1
done
echo "Backend не прошёл проверку. Резервная копия: $BACKUP" >&2
docker compose logs --tail=50 backend
exit 1
