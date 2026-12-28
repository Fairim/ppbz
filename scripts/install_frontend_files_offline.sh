#!/usr/bin/env bash
# Установка полного готового frontend из офлайн-комплекта на диск проекта.
set -euo pipefail

BUNDLE_ROOT=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
PROJECT=${1:-$HOME/rag}
[[ -f $PROJECT/docker-compose.yml ]] || { echo "В $PROJECT нет docker-compose.yml" >&2; exit 1; }
[[ -f $BUNDLE_ROOT/SHA256SUMS ]] || { echo "Распакуйте полный комплект вместе с SHA256SUMS." >&2; exit 1; }
[[ $BUNDLE_ROOT != "$(cd -- "$PROJECT" && pwd)" ]] || {
  echo "Распакуйте комплект в отдельную папку, например ~/rag-frontend-update." >&2; exit 1;
}
(cd "$BUNDLE_ROOT" && sha256sum --check --quiet SHA256SUMS)

BACKUP=$PROJECT/frontend-backups/$(date +%Y%m%d-%H%M%S)-$$
mkdir -p "$BACKUP" "$PROJECT/frontend"
for part in index.html src vendor plain login package.json scripts tests README.md; do
  if [[ -e $PROJECT/frontend/$part ]]; then
    cp -R "$PROJECT/frontend/$part" "$BACKUP/"
  fi
done
cp -R "$BUNDLE_ROOT/frontend/." "$PROJECT/frontend/"
if [[ -f $BACKUP/src/model-names.js ]]; then
  cp "$BACKUP/src/model-names.js" "$PROJECT/frontend/src/model-names.js"
  echo "Существующий файл названий моделей сохранён."
fi
cp "$BUNDLE_ROOT/Dockerfile.offline-frontend" "$PROJECT/Dockerfile.offline-frontend"
cp "$BUNDLE_ROOT/Dockerfile.offline-frontend.dockerignore" "$PROJECT/Dockerfile.offline-frontend.dockerignore"

echo "Полный frontend установлен в $PROJECT/frontend"
echo "Резервная копия: $BACKUP"
echo "Готовые render-функции включены; npm и интернет не требуются."
echo "Теперь повторите сборку Dockerfile.offline-frontend из каталога $PROJECT."
