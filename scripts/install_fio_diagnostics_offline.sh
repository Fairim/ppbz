#!/usr/bin/env bash
# Replace only two identity modules; keep the image, dependencies, frontend and environment.
set -euo pipefail
BUNDLE_ROOT=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
PROJECT=${1:-$HOME/rag}
[[ -f $PROJECT/docker-compose.yml ]] || { echo "Нет $PROJECT/docker-compose.yml" >&2; exit 1; }
(cd "$BUNDLE_ROOT" && sha256sum --check --quiet SHA256SUMS)
cd -- "$PROJECT"
[[ -n $(docker compose ps -q backend) ]] || { echo 'Backend должен быть запущен.' >&2; exit 1; }
STAMP=$(date +%Y%m%d-%H%M%S)-$$
STAGING=/tmp/ppbz-fio-diagnostics-$STAMP
docker compose exec -T backend mkdir -p "$STAGING"
for name in fio_zip.py fio_identity.py; do
  docker compose cp "$BUNDLE_ROOT/backend/app/$name" "backend:$STAGING/$name"
done
docker compose exec -T backend python - "$STAGING" <<'PY'
import importlib.util
import py_compile
import sys
from pathlib import Path
from app.config import Settings

root = Path(sys.argv[1])
for name in ('fio_zip', 'fio_identity'):
    path = root / (name + '.py')
    py_compile.compile(str(path), doraise=True)
    spec = importlib.util.spec_from_file_location('app.' + name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
settings = Settings(_env_file='/app/.env')
module.FioIdentityVerifier(settings)
print('Identity modules import: OK; key configured:', bool(settings.fio_encryption_key))
PY
BACKUP=$PROJECT/fio-diagnostic-backups/$STAMP
mkdir -p "$BACKUP/container" "$BACKUP/source" "$PROJECT/backend/app"
for name in fio_zip.py fio_identity.py; do
  docker compose cp "backend:/app/backend/app/$name" "$BACKUP/container/$name"
  if [[ -f $PROJECT/backend/app/$name ]]; then cp "$PROJECT/backend/app/$name" "$BACKUP/source/$name"; fi
done
for name in fio_zip.py fio_identity.py; do
  cp "$BUNDLE_ROOT/backend/app/$name" "$PROJECT/backend/app/$name"
  docker compose cp "$BUNDLE_ROOT/backend/app/$name" "backend:/app/backend/app/$name"
done
docker compose restart backend
for ((attempt=0; attempt<30; attempt++)); do
  if docker compose exec -T backend python -c 'from urllib.request import urlopen; urlopen("http://127.0.0.1:8000/api/v1/health",timeout=2).close()' >/dev/null 2>&1; then
    echo "Диагностика включена. Резервная копия: $BACKUP"
    echo 'Отправьте один НОВЫЙ запрос из 1С, затем: docker compose logs --tail=80 backend 2>&1'
    echo 'Нужна строка: fio identity rejected stage=...'
    exit 0
  fi
  sleep 1
done
echo "Backend не прошёл проверку. Резервная копия: $BACKUP" >&2
docker compose logs --tail=40 backend
exit 1
