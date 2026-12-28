#!/usr/bin/env bash
# Обновление обработчика чата без сети и без пересоздания контейнера.
set -euo pipefail

BUNDLE_ROOT=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
PROJECT=${1:-$HOME/rag}
cd -- "$PROJECT"
[[ -f docker-compose.yml ]] || { echo "Нет $PROJECT/docker-compose.yml" >&2; exit 1; }
[[ -f $BUNDLE_ROOT/backend/app/api/chat.py ]] || { echo 'В комплекте нет chat.py' >&2; exit 1; }
if [[ -f $BUNDLE_ROOT/SHA256SUMS ]]; then
  (cd -- "$BUNDLE_ROOT" && sha256sum --check --quiet SHA256SUMS)
fi
[[ -n $(docker compose ps -q backend) ]] || { echo 'Backend должен быть запущен.' >&2; exit 1; }

STAMP=$(date +%Y%m%d-%H%M%S)-$$
STAGING=/tmp/ppbz-guest-fallback-$STAMP
docker compose exec -T backend mkdir -p "$STAGING"
docker compose cp "$BUNDLE_ROOT/backend/app/api/chat.py" "backend:$STAGING/chat.py"
docker compose exec -T backend python - "$STAGING/chat.py" <<'PY'
import importlib.util
import py_compile
import sys
from types import SimpleNamespace as NS
from fastapi import FastAPI
from fastapi.testclient import TestClient
from app.fio_crypto import InvalidFioToken

path = sys.argv[1]
py_compile.compile(path, doraise=True)
spec = importlib.util.spec_from_file_location('app.api.guest_fallback_probe', path)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)

class Verifier:
    def verify_zip(self, token, body):
        raise InvalidFioToken

class Agent:
    async def run(self, history, model=None, *, no_borders=False):
        assert not no_borders
        yield {'type': 'done'}

app = FastAPI()
app.include_router(module.router)
app.state.app = NS(agent=Agent(), settings=NS(no_borders_fios=[]), fio_identity=Verifier())
with TestClient(app) as client:
    response = client.post('/api/v1/chat', json={'messages': [{'role': 'user', 'content': 'Test'}]},
                           headers={'X-Employee-Identity': 'z1.invalid'})
    assert response.status_code == 200, response.status_code
    assert response.headers['X-RAG-Mode'] == 'documents'
    assert '"done"' in response.text
print('Проверка гостевого режима: OK')
PY

BACKUP=$PWD/guest-fallback-backups/$STAMP
mkdir -p "$BACKUP" backend/app/api
docker compose cp backend:/app/backend/app/api/chat.py "$BACKUP/chat.container.py"
if [[ -f backend/app/api/chat.py ]]; then cp backend/app/api/chat.py "$BACKUP/chat.source.py"; fi
echo "Резервная копия: $BACKUP"
if [[ "$BUNDLE_ROOT/backend/app/api/chat.py" != "$PWD/backend/app/api/chat.py" ]]; then
  cp "$BUNDLE_ROOT/backend/app/api/chat.py" backend/app/api/chat.py
fi
docker compose cp "$BUNDLE_ROOT/backend/app/api/chat.py" backend:/app/backend/app/api/chat.py
docker compose restart backend
for ((attempt=0; attempt<30; attempt++)); do
  if docker compose exec -T backend python -c 'from urllib.request import urlopen; urlopen("http://127.0.0.1:8000/api/v1/health",timeout=2).close()' >/dev/null 2>&1; then
    echo 'Обновление установлено. Отправьте новый запрос из 1С.'
    echo 'При ошибке ключа ожидается: chat mode=documents identity_verified=False'
    exit 0
  fi
  sleep 1
done
echo "Backend не прошёл проверку. Восстановление обработчика из $BACKUP" >&2
docker compose cp "$BACKUP/chat.container.py" backend:/app/backend/app/api/chat.py
if [[ -f $BACKUP/chat.source.py ]]; then cp "$BACKUP/chat.source.py" backend/app/api/chat.py; fi
docker compose restart backend
echo 'Возвращена предыдущая версия обработчика. Проверьте docker compose logs --tail=40 backend.' >&2
exit 1
