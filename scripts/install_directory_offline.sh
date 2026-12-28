#!/usr/bin/env bash
# Deploy directory chunking and the verified-only importer without rebuilding images.
set -euo pipefail
umask 077
BUNDLE_ROOT=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
PROJECT=${1:-$HOME/rag}
[[ -f $PROJECT/docker-compose.yml ]] || { echo "Нет $PROJECT/docker-compose.yml" >&2; exit 1; }
PROJECT=$(cd -- "$PROJECT" && pwd)
(cd "$BUNDLE_ROOT" && sha256sum --check --quiet SHA256SUMS)
bash -n "$BUNDLE_ROOT/rag.sh"
cd -- "$PROJECT"
[[ -n $(docker compose ps -q backend) ]] || { echo 'Backend должен быть запущен.' >&2; exit 1; }
STAMP=$(date +%Y%m%d-%H%M%S)-$$
STAGING=/tmp/ppbz-directory-$STAMP
BACKUP=$PROJECT/directory-backups/$STAMP
MODULES=(config.py ingest.py b1_core/models.py b5_chunking/table_parser.py b5_chunking/directory_parser.py
         b5_chunking/linearizer.py b5_chunking/chunker.py rag/index.py ocr_verified.py ocr_import.py)
FILES=(rag.sh)
for name in "${MODULES[@]}"; do FILES+=("backend/app/$name"); done
docker compose exec -T backend mkdir -p "$STAGING"
docker compose cp "$BUNDLE_ROOT/backend/app" "backend:$STAGING/app"
docker compose exec -T backend python - "$STAGING/app" <<'PY'
import importlib.util
import py_compile
import sys
from pathlib import Path
import app.b1_core
import app.b5_chunking
import app.rag
root = Path(sys.argv[1])
names = ('config', 'b1_core.models', 'b5_chunking.table_parser', 'b5_chunking.directory_parser',
         'b5_chunking.linearizer', 'b5_chunking.chunker', 'rag.index', 'ingest', 'ocr_verified', 'ocr_import')
for name in names:
    path = root / (name.replace('.', '/') + '.py')
    py_compile.compile(str(path), doraise=True)
    spec = importlib.util.spec_from_file_location('app.' + name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    parent, _, attr = spec.name.rpartition('.')
    setattr(sys.modules[parent], attr, module)
from app.b1_core.models import DocMeta, InputDocument, InputPage, InputTable
from app.b5_chunking.chunker import chunk_document
doc = InputDocument(source_file='test.pdf', source_sha256='0'*64, pages=[InputPage(page=1, tables=[InputTable(
    rows=[['ФИО','Должность','Номер','Запасной номер'], ['Первый отдел'],
          ['Иванов Иван Иванович','Начальник','89505059266','0010'],
          ['При пожаре','-','4960','5195717']])])])
meta = DocMeta(doc_id='test', source_file=doc.source_file, source_sha256=doc.source_sha256, pages=1)
person, contact = [c for c in chunk_document(doc, meta) if c.chunk_type == 'directory_entry']
assert person.department == 'Первый отдел' and person.phone_number == '89505059266'
assert person.backup_phone_number == '0010'
assert contact.contact_name == 'При пожаре' and contact.full_name is None
assert contact.phone_number == '4960' and contact.backup_phone_number == '5195717'
doc.pages[0].tables[0].rows = [
    ['ФИО сотрудника', 'Номер', 'Запасной номер'],
    ['Иванов Иван Иванович', '0012', ''],
    ['Петров Пётр Петрович', '0013', ''],
    ['При пожаре', '4960', '5195717'],
]
entries = chunk_document(doc, meta)
assert len(entries) == 3 and all(c.chunk_type == 'directory_entry' for c in entries)
assert len({c.chunk_id for c in entries}) == 3
assert [c.full_name for c in entries[:2]] == ['Иванов Иван Иванович', 'Петров Пётр Петрович']
assert all(c.profession is None for c in entries)
assert entries[2].contact_name == 'При пожаре' and entries[2].phone_number == '4960'
from app.rag.index import _payload
assert _payload(entries[2])['contact_name_tokens'] == ['пожаре']
doc.pages[0].tables[0].rows = [['Получатель', 'Контакт'], ['Иванов Иван Иванович', '0012'],
                            ['Петров Пётр Петрович', '0013']]
assert len(chunk_document(doc, meta, directory_mode=True)) == 2
print('Directory preflight: OK')
PY
for rel in "${FILES[@]}"; do
  mkdir -p "$BACKUP/source/$(dirname "$rel")" "$BACKUP/container/$(dirname "$rel")"
  if [[ -f $PROJECT/$rel ]]; then cp "$PROJECT/$rel" "$BACKUP/source/$rel"; fi
  if [[ $rel != rag.sh ]] && docker compose exec -T backend test -f "/app/$rel"; then
    docker compose cp "backend:/app/$rel" "$BACKUP/container/$rel"
  fi
done
rollback() {
  trap - ERR
  echo "Ошибка обновления. Восстанавливаю файлы из $BACKUP" >&2
  for rel in "${FILES[@]}"; do
    if [[ -f $BACKUP/source/$rel ]]; then cp "$BACKUP/source/$rel" "$PROJECT/$rel"; else rm -f "$PROJECT/$rel"; fi
    if [[ $rel != rag.sh ]]; then
      if [[ -f $BACKUP/container/$rel ]]; then
        docker compose cp "$BACKUP/container/$rel" "backend:/app/$rel" || true
      else
        docker compose exec -T backend rm -f "/app/$rel" || true
      fi
    fi
  done
  docker compose restart backend || true
  exit 1
}
trap rollback ERR
for rel in "${FILES[@]}"; do
  mkdir -p "$PROJECT/$(dirname "$rel")"
  cp "$BUNDLE_ROOT/$rel" "$PROJECT/$rel"
  if [[ $rel != rag.sh ]]; then docker compose cp "$BUNDLE_ROOT/$rel" "backend:/app/$rel"; fi
done
chmod +x "$PROJECT/rag.sh"
# Verify the installed source and container files before restarting the service.
for rel in "${FILES[@]}"; do
  cmp "$BUNDLE_ROOT/$rel" "$PROJECT/$rel"
done
docker compose exec -T backend python - "$STAGING/app" /app/backend/app "${MODULES[@]}" <<'PY'
import hashlib
import sys
from pathlib import Path
staged = Path(sys.argv[1])
installed = Path(sys.argv[2])
for name in sys.argv[3:]:
    path = installed / name
    actual = hashlib.sha256(path.read_bytes()).hexdigest()
    assert actual == hashlib.sha256((staged / name).read_bytes()).hexdigest(), f'Не совпал {name}'
    print(actual + '  backend/app/' + name)
PY
docker compose exec -T backend python - <<'PY'
from app.b5_chunking.directory_parser import directory_columns
from app.b1_core.models import DirectoryEntry
from app.rag.index import _payload
assert directory_columns(['ФИО сотрудника', 'Номер']) == {'full_name': 0, 'phone_number': 1}
assert DirectoryEntry(contact_name='При пожаре').full_name is None
print('Installed directory modules: OK')
PY
docker compose restart backend
for ((attempt=0; attempt<30; attempt++)); do
  if curl -fsS http://localhost:8000/api/v1/health >/dev/null 2>&1; then
    trap - ERR
    docker compose exec -T backend rm -rf "$STAGING"
    echo "Справочник обновлён. Резервная копия: $BACKUP"
    echo 'Теперь повторно загрузите справочник: ./rag.sh from-ocr ПАПКА_OCR или ./rag.sh add ФАЙЛ'
    echo 'Новые add/from-ocr используют актуальные модули с диска, даже со старым офлайн-образом.'
    exit 0
  fi
  sleep 1
done
echo 'Backend не прошёл проверку готовности.' >&2
rollback
