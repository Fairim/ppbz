#!/usr/bin/env bash
# Replace importer code on disk and in the live container; preserve GPU/dependencies.
set -euo pipefail
umask 077
BUNDLE_ROOT=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
PROJECT=${1:-$HOME/rag}
if (($#)); then shift; fi
[[ -f $PROJECT/docker-compose.yml ]] || { echo "Нет $PROJECT/docker-compose.yml" >&2; exit 1; }
PROJECT=$(cd -- "$PROJECT" && pwd)
(cd "$BUNDLE_ROOT" && sha256sum --check --quiet SHA256SUMS)
bash -n "$BUNDLE_ROOT/rag.sh"
cd -- "$PROJECT"
[[ -n $(docker compose ps -q backend) ]] || { echo 'Backend должен быть запущен.' >&2; exit 1; }
STAMP=$(date +%Y%m%d-%H%M%S)-$$
STAGING=/tmp/ppbz-verified-import-$STAMP
BACKUP=$PROJECT/verified-import-backups/$STAMP
FILES=(backend/app/ocr_import.py backend/app/ocr_verified.py rag.sh)
docker compose exec -T backend mkdir -p "$STAGING"
for name in ocr_import.py ocr_verified.py; do
  docker compose cp "$BUNDLE_ROOT/backend/app/$name" "backend:$STAGING/$name"
done
# Import the new adapter first, then the importer, using existing dependencies only.
docker compose exec -T backend python - "$STAGING" <<'PY'
import importlib.util
import py_compile
import sys
from pathlib import Path
import app
root = Path(sys.argv[1])
for name in ('ocr_verified', 'ocr_import'):
    path = root / (name + '.py')
    py_compile.compile(str(path), doraise=True)
    spec = importlib.util.spec_from_file_location('app.' + name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    setattr(app, name, module)
assert app.ocr_import.rag_files is app.ocr_verified.rag_files
assert app.ocr_verified.rag_files(Path('/tmp/not-an-ocr-project')) == []
print('Verified-only importer preflight: OK')
PY
mkdir -p "$BACKUP/source/backend/app" "$BACKUP/container"
for rel in "${FILES[@]}"; do
  if [[ -f $PROJECT/$rel ]]; then cp "$PROJECT/$rel" "$BACKUP/source/$rel"; fi
done
docker compose cp backend:/app/backend/app/ocr_import.py "$BACKUP/container/ocr_import.py"
if docker compose exec -T backend test -f /app/backend/app/ocr_verified.py; then
  docker compose cp backend:/app/backend/app/ocr_verified.py "$BACKUP/container/ocr_verified.py"
fi
rollback() {
  trap - ERR
  echo "Обновление не завершилось; восстанавливаю файлы из $BACKUP" >&2
  for rel in "${FILES[@]}"; do
    if [[ -f $BACKUP/source/$rel ]]; then cp "$BACKUP/source/$rel" "$PROJECT/$rel"; else rm -f "$PROJECT/$rel"; fi
  done
  docker compose cp "$BACKUP/container/ocr_import.py" backend:/app/backend/app/ocr_import.py || true
  if [[ -f $BACKUP/container/ocr_verified.py ]]; then
    docker compose cp "$BACKUP/container/ocr_verified.py" backend:/app/backend/app/ocr_verified.py || true
  else
    docker compose exec -T backend rm -f /app/backend/app/ocr_verified.py || true
  fi
  exit 1
}
trap rollback ERR
mkdir -p "$PROJECT/backend/app"
for rel in "${FILES[@]}"; do cp "$BUNDLE_ROOT/$rel" "$PROJECT/$rel"; done
chmod +x "$PROJECT/rag.sh"
for name in ocr_import.py ocr_verified.py; do
  docker compose cp "$BUNDLE_ROOT/backend/app/$name" "backend:/app/backend/app/$name"
done
docker compose exec -T backend python -c 'import py_compile; from pathlib import Path; import app.ocr_import as m; import app.ocr_verified as v; assert m.rag_files is v.rag_files; assert v.rag_files(Path("/tmp/not-an-ocr-project")) == []; [py_compile.compile(x.__file__, doraise=True) for x in (m, v)]; print("Live verified-only importer: OK")'
trap - ERR
docker compose exec -T backend rm -rf "$STAGING"
echo "Импортёр и rag.sh обновлены. Резервная копия: $BACKUP"
echo 'Контейнер не пересоздавался. Новые from-ocr запускают актуальные модули с диска через read-only mounts.'
echo 'Старые документы в индексе сохранены; автоматически удалить ранее импортированный сырой OCR нельзя.'
if (($#)); then
  bash "$PROJECT/rag.sh" from-ocr "$@"
else
  echo 'Загрузка: cd ~/rag && ./rag.sh from-ocr ~/ocr/ppbz'
fi
