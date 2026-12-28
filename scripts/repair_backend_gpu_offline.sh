#!/usr/bin/env bash
# Restore GPU access to backend while retaining live app/frontend patches.
set -euo pipefail
umask 077
PROJECT=${1:-$HOME/rag}
cd -- "$PROJECT"
[[ -f docker-compose.yml ]] || { echo "Нет $PROJECT/docker-compose.yml" >&2; exit 1; }
CID=$(docker compose ps -q backend)
[[ $CID =~ ^[0-9a-f]{12,64}$ ]] || { echo 'Нужен один работающий контейнер backend.' >&2; exit 1; }
BACKUP=$PWD/gpu-repair-backups/$(date +%Y%m%d-%H%M%S)-$$
mkdir -p "$BACKUP/app" "$BACKUP/frontend"
docker cp "$CID:/app/backend/app/." "$BACKUP/app/"
docker cp "$CID:/app/frontend/." "$BACKUP/frontend/"
docker compose exec -T backend python -c 'import importlib.metadata as m,json; print(json.dumps({p:m.version(p) for p in ("torch","transformers","FlagEmbedding","pyzipper","cryptography")}))' > "$BACKUP/critical-versions.json"
echo "Код и версии зависимостей сохранены: $BACKUP"

check_cuda() {
  docker compose exec -T backend python -c 'import torch; assert torch.cuda.is_available(), "CUDA unavailable"; x=torch.ones(1,device="cuda"); assert x.item()==1; print("CUDA: OK; GPU:",torch.cuda.get_device_name(0))'
}
check_http() {
  for ((attempt=0; attempt<30; attempt++)); do
    if docker compose exec -T backend python -c 'from urllib.request import urlopen; urlopen("http://127.0.0.1:8000/api/v1/health",timeout=2).close()' >/dev/null 2>&1; then return 0; fi
    sleep 1
  done
  return 1
}

echo '1/3 Перезапуск только backend; изменения контейнера сохраняются.'
docker compose restart backend
if check_cuda; then
  if check_http; then
    echo "GPU восстановлен перезапуском. Резервная копия: $BACKUP"
    exit 0
  fi
  echo 'GPU доступен, но API не отвечает.' >&2
  docker compose logs --tail=50 backend
  exit 1
fi

echo '2/3 Проверка образа в отдельном контейнере до пересоздания рабочего backend.'
PROBE=''
cleanup_probe() {
  if [[ $PROBE =~ ^[0-9a-f]{12,64}$ ]]; then docker rm -f "$PROBE" >/dev/null || true; fi
}
trap cleanup_probe EXIT
PROBE=$(docker compose run -d --rm --no-deps --pull never --entrypoint python backend -c 'import time; time.sleep(600)')
[[ $PROBE =~ ^[0-9a-f]{12,64}$ ]] || { echo 'Не получен ID проверочного контейнера.' >&2; exit 1; }
docker cp "$BACKUP/app/." "$PROBE:/app/backend/app/"
docker cp "$BACKUP/frontend/." "$PROBE:/app/frontend/"
docker cp "$BACKUP/critical-versions.json" "$PROBE:/tmp/ppbz-critical-versions.json"
if ! docker exec -i "$PROBE" python - <<'PY'
import importlib.metadata as m
import json
from pathlib import Path
expected = json.loads(Path('/tmp/ppbz-critical-versions.json').read_text())
different = [p for p,v in expected.items() if m.version(p) != v]
if different:
    raise SystemExit('Версии в образе отличаются от рабочего контейнера: ' + ', '.join(different))
import app.main
import transformers.modeling_attn_mask_utils
from FlagEmbedding import BGEM3FlagModel, FlagReranker
import torch
assert torch.cuda.is_available(), 'CUDA unavailable in fresh container'
assert torch.ones(1,device='cuda').item() == 1
print('Exact live application and inherited dependencies: OK; CUDA: OK')
PY
then
  echo "Пересоздание отменено: образ не прошёл проверку. Текущий backend и его файлы сохранены. Backup: $BACKUP" >&2
  exit 1
fi
cleanup_probe
PROBE=''

echo '3/3 Пересоздание только backend с восстановлением кода ДО запуска.'
docker compose up --no-start --no-deps --no-build --pull never --force-recreate backend
CID=$(docker compose ps -a -q backend)
[[ $CID =~ ^[0-9a-f]{12,64}$ ]] || { echo "Не получен ID нового backend. Backup: $BACKUP" >&2; exit 1; }
docker cp "$BACKUP/app/." "$CID:/app/backend/app/"
docker cp "$BACKUP/frontend/." "$CID:/app/frontend/"
docker compose start backend
if check_cuda && check_http; then
  echo "GPU восстановлен. Код backend и frontend сохранён. Backup: $BACKUP"
  echo 'Отправьте новый запрос из 1С.'
else
  echo "Проверка backend не прошла. Код сохранён: $BACKUP" >&2
  docker compose logs --tail=50 backend
  exit 1
fi
