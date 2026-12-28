#!/usr/bin/env bash
# Установка RAG (чат по документам) на компьютере без интернета из комплекта ./rag.sh bundle.
#
#   bash install_rag.sh [ПАПКА]       по умолчанию ПАПКА = ~, проект — ПАПКА/rag
#
# Повторный запуск с новым комплектом — обновление: код и образы заменяются, модели — если они
# есть в комплекте; индекс и документы (ПАПКА/rag/storage) остаются.
set -euo pipefail
BUNDLE=$(dirname "$(readlink -f "$0")")
TARGET=${1:-$HOME}
PROJECT=$TARGET/rag

command -v docker >/dev/null || { echo "Docker не установлен (см. OFFLINE.md: .deb-пакеты)" >&2; exit 1; }
docker info >/dev/null 2>&1 || { echo "Docker не запущен или нет прав: sudo usermod -aG docker \$USER, затем перелогиниться" >&2; exit 1; }
if [[ -d $PROJECT/.git ]]; then
  echo "$PROJECT — копия из git, а не из комплекта; укажите другую папку: bash install_rag.sh ~/rag_offline" >&2
  exit 1
fi

echo "1/5 проверка файлов комплекта (минуту-две: десятки ГБ)"
for f in SHA256SUMS_rag rag_images.tar.gz rag_code.tar.gz; do
  [[ -f $BUNDLE/$f ]] || { echo "в комплекте нет $f" >&2; exit 1; }
done
# rag_models.tar необязателен (без него остаются прежние модели) — отсутствующие файлы пропускаем
(cd "$BUNDLE" && sha256sum -c --quiet --ignore-missing SHA256SUMS_rag)

echo "2/5 образы Docker (5–15 минут)"
gunzip -c "$BUNDLE/rag_images.tar.gz" | docker load

echo "3/5 код → $PROJECT"
mkdir -p "$TARGET"
tar -xzf "$BUNDLE/rag_code.tar.gz" -C "$TARGET"

if [[ -f $BUNDLE/rag_models.tar ]]; then
  echo "4/5 модели → $PROJECT/models (~13 ГБ, несколько минут)"
  mkdir -p "$PROJECT/models"
  # прошлые модели могли записать контейнеры (root) — распаковываем тоже из контейнера
  docker run --rm --network none -v "$BUNDLE":/b:ro -v "$PROJECT/models":/m --entrypoint tar \
    rag_model-go-backend:latest -xf /b/rag_models.tar -C /m
else
  echo "4/5 модели: в комплекте нет — остаются прежние ($PROJECT/models)"
  [[ -d $PROJECT/models/hf ]] || echo "   внимание: моделей нет — чат не ответит; нужен комплект с моделями" >&2
fi

echo "5/5 запуск"
if ss -ltn 2>/dev/null | grep -q ':11434 ' && ! docker ps --format '{{.Ports}}' | grep -q 11434; then
  echo "   порт 11434 занят системной Ollama: sudo systemctl disable --now ollama" >&2
fi
cd "$PROJECT"
./rag.sh up
echo
echo "Готово. Чат: http://localhost:8000 (первый ответ — через 10–30 с после запуска)."
echo "Проверка на тестовых документах: cd $PROJECT && ./rag.sh add examples/demo_policy.json"
echo "Без видеокарты NVIDIA: перед ./rag.sh up — export COMPOSE_FILE=docker-compose.yml:docker-compose.cpu.yml"
