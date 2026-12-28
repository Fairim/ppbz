# Перенос RAG (чат по документам) на компьютер без интернета

В ветке `llm-tables-go` используйте `./rag.sh bundle` и `install_rag.sh` из этой же ветки. Комплект включает образы Go API и inference. Описанные ниже отдельные Python-патчи FastAPI относятся к предыдущей ветке `llm-tables`. Для Go обновление API выполняется заменой его собранного образа, а настройки BGE применяются в `inference`. См. [backend/go/README.md](backend/go/README.md).

Комплект собирается на компьютере с интернетом одной командой и ставится на офлайн-компьютере
одной командой. Комплект OCR — отдельный: `./ppbz.sh bundle` в его папке (ветка `ocr-tables`).

Для DGX Spark используйте [полный комплект ARM64](DGX_SPARK_MODELS.md#полное-офлайн-развёртывание-на-dgx-spark) для установки с нуля или [комплект Qwen4 и Gemma 4](DGX_SPARK_MODELS.md#офлайн-обновление-qwen4-и-gemma-4) для обновления существующего чата.

| | Размер | Что внутри |
|---|---|---|
| `rag_images.tar.gz` | ~5 ГБ | образы Docker: backend (с чатом), Ollama, Qdrant |
| `rag_code.tar.gz` | ~1 МБ | код последнего коммита, `.env` (если есть) и метка `.offline` |
| `rag_models.tar` | ~13 ГБ | bge-m3 и реранкер (`models/hf`), LLM чата (`models/ollama`) |
| `install_rag.sh` | | установка: проверка → образы → код → модели → запуск |
| `SHA256SUMS_rag` | | контрольные суммы |

Флешка — **exFAT или NTFS от 32 ГБ**: на FAT32 файлы больше 4 ГБ не помещаются.
Документы и индекс (`storage/`) в комплект не входят — кроме тестовых Word-файлов из git.

## 1. Компьютер с интернетом: собрать комплект

```bash
cd ~/rag_model/ppbz                 # папка RAG (ветка llm-tables)
git pull
./rag.sh bundle ~/rag_bundle        # 15–40 минут; недостающие модели докачиваются
```

- Модель чата — `RAG_LLM_MODEL` из `.env` (по умолчанию `qwen2.5:7b-instruct`); в комплект идут все
  модели из `models/ollama`, в том числе скачанные раньше (`qwen2.5:3b`, `14b`).
- `.env` (профиль видеокарты) кладётся в комплект как есть — если на офлайн-компьютере видеокарта
  другая, поправить его там после установки.
- Поменялся только код (модели на офлайн-компьютере уже есть) — `./rag.sh bundle ~/rag_bundle --no-models`:
  комплект без `rag_models.tar`, ~5 ГБ.

Скопировать папку `~/rag_bundle` на флешку, затем `sync` и извлечь флешку (⏏).

## 2. Компьютер без интернета: установить

Нужны Docker и (для GPU) драйвер NVIDIA с `nvidia-container-toolkit`. Если их нет — `.deb`-пакеты
скачать заранее: Docker — `containerd.io`, `docker-ce`, `docker-ce-cli`, `docker-buildx-plugin`,
`docker-compose-plugin` с https://download.docker.com/linux/ubuntu/dists/ (каталог `pool/stable/amd64/`);
GPU — `apt download` на машине с той же версией Ubuntu. Поставить:

```bash
sudo dpkg -i *.deb
sudo nvidia-ctk runtime configure --runtime=docker && sudo systemctl restart docker   # только GPU
sudo usermod -aG docker $USER          # затем выйти из системы и войти снова
```

Установка (проект — в `~/rag`):

```bash
bash /run/media/$USER/<флешка>/rag_bundle/install_rag.sh
```

Без видеокарты NVIDIA перед запуском: `export COMPOSE_FILE=docker-compose.yml:docker-compose.cpu.yml`.
Если занят порт 11434 (системная Ollama) — `sudo systemctl disable --now ollama`.

Проверка на вымышленном документе:

```bash
cd ~/rag
./rag.sh add examples/demo_policy.json
./rag.sh status
```

Откройте http://localhost:8000 и спросите, сколько рабочих дней рассматривают заявку.

## 3. Убрать тестовые документы и загрузить свои

```bash
cd ~/rag
./rag.sh stop
# --reindex не подходит: карточки (storage/meta) и чанки (storage/chunks) тестовых документов остались бы
docker compose run --rm --no-deps backend rm -rf storage/meta storage/chunks storage/qdrant storage/verified/doc
./rag.sh up
./rag.sh add /путь/к/документам/       # .json (из OCR) .md .txt .doc .docx .rtf .odt
```

## 4. Обновление

На компьютере с интернетом — `git pull` и снова `./rag.sh bundle` (с `--no-models`, если модели
не менялись), на офлайн-компьютере — снова `install_rag.sh` с новой флешки. Код и образы
заменяются, индекс и документы в `~/rag/storage` остаются.

## Что на офлайн-компьютере работает и что нет

| Работает | Нет |
|---|---|
| чат, `./rag.sh up / stop / status / add / from-ocr / logs / test` | `./rag.sh rebuild` и `bundle` — образ собирают там, где есть интернет |
| копия чата без Vue: http://localhost:8000/plain/ | новые модели (`ollama pull`) — только в новом комплекте |

Без интернета `./rag.sh up` ничего не собирает и не скачивает (метка `.offline` в корне проекта).
После перезагрузки компьютера чат поднимается сам.

### Ошибка `No module named 'transformers.modeling_attn_mask_utils'`

При загрузке эмбеддингов FlagEmbedding импортирует этот модуль. Hugging Face удалил его
в Transformers 5.24; в `requirements.txt` указан диапазон `transformers>=4.44.2,<5.24`,
чтобы новые сборки не получали эту несовместимость. Это ограничение не меняет библиотеки
в уже собранном и работающем контейнере.

Сначала узнайте установленные версии без импорта моделей и без обращения к интернету:

```bash
docker compose exec -T backend python -c "from importlib.metadata import version; print('transformers:', version('transformers')); print('FlagEmbedding:', version('FlagEmbedding'))"
```

Для офлайн-исправления нужен готовый совместимый образ backend либо локальный комплект
Python wheels с совместимыми зависимостями. Менять только `requirements.txt` и перезапускать
старый контейнер недостаточно. Не заменяйте старые функции масок произвольными функциями
из `masking_utils`: у них другой интерфейс.

Для установленной пары Transformers 5.24.0 + FlagEmbedding 1.4.2 минимальное исправление
этого отсутствующего модуля — замена Transformers на 5.23.0, где старый API ещё присутствует.
Перенесите официальный универсальный wheel `transformers-5.23.0-py3-none-any.whl` на сервер.
Веса моделей и PyTorch повторно скачивать не требуется. При установке `--no-deps` сохраняет
существующие зависимости, а `--no-index` запрещает обращения к пакетным индексам:

```bash
docker compose cp /путь/к/transformers-5.23.0-py3-none-any.whl backend:/tmp/transformers-5.23.0-py3-none-any.whl
docker compose exec -T backend python -m pip install --no-index --no-deps /tmp/transformers-5.23.0-py3-none-any.whl
docker compose exec -T backend python -m pip check
docker compose exec -T backend python -c "import transformers.modeling_attn_mask_utils; from FlagEmbedding import BGEM3FlagModel, FlagReranker; print('Imports OK')"
```

Если обе проверки прошли, выполните `docker compose restart backend` и повторите вопрос в чате.
Проверка импорта не загружает веса; успешную работу поиска нужно подтвердить реальным вопросом.
Установленный в контейнер wheel сохранится при перезапуске, но после пересоздания контейнера
из старого образа потребуется повторная установка. Для постоянного обновления нужен новый
backend-образ с ограничением из `requirements.txt`.

Если ошибка повторяется именно в `./rag.sh from-ocr`, `add` или другом `compose run`,
проверьте версию в новом контейнере: установка wheel через `compose exec` изменила только
работающий backend. Новые контейнеры создаются из прежнего образа и получают прежние пакеты.
Для закрепления исправления в образе используйте готовый wheel и отдельную локальную сборку:

```bash
bash /путь/к/комплекту/scripts/fix_transformers_image_offline.sh ~/rag /путь/к/transformers-5.23.0-py3-none-any.whl
```

Скрипт берёт базовый образ из текущего backend, сохраняет его под отдельным тегом и копирует
из работающего контейнера только код `backend/app` и фронтенд. Данные моделей, storage и
переменные окружения в новый образ не переносятся. Wheel устанавливается с `--no-index --no-deps`,
сетевой доступ в инструкциях RUN отключён, принудительное скачивание базового образа отключено.
Нужен стандартный локальный Docker builder, которому доступен сохранённый базовый образ.
После проверки импортов отдельным контейнером скрипт обновляет исходный тег образа и
проверяет его через свежий `compose run`. При ошибке последней проверки исходный тег
восстанавливается. Работающий backend не пересоздаётся, конфигурация `.env` сохраняется.
После успешного обновления повторите загрузку OCR.

При ручной сборке из переписанного `backend/` используйте `Dockerfile.offline-code`.
Он устанавливает локальный wheel до копирования кода и проверяет импорт FlagEmbedding
при сборке. Скопируйте `transformers-5.23.0-py3-none-any.whl` в корень проекта рядом
с Dockerfile, затем выполните:

```bash
docker tag rag_model-backend:latest rag_model-backend:before-transformers-fix
docker build --pull=false --network=none -f Dockerfile.offline-code -t rag_model-backend:latest .
docker compose run --rm --no-deps --pull never backend python -c "import transformers; from FlagEmbedding import BGEM3FlagModel; print(transformers.__version__)"
```

Именно последняя команда проверяет зависимости нового контейнера загрузчика. Копирование
одного кода backend поверх старой базы не исправляет Transformers в образе.

На DGX общий `pip check` может сообщать о платформе уже установленного NVIDIA-пакета,
например `nvidia-cusparselt-cu13 0.8.1 is not supported on this platform`. Это отдельная
проверка метаданных wheel; работоспособность CUDA по одному такому сообщению не установлена.
Офлайн-Dockerfile сравнивают отчёты `pip check` до и после замены Transformers: новые ошибки
останавливают сборку, прежние выводятся в журнал. Затем отдельно проверяются импорты
Torch, старого модуля масок, FlagEmbedding и backend. CUDA-пакеты при этом не меняются.
Успешный импорт не заменяет проверку реальной загрузки модели на целевой машине.

Источники: [изменение в Transformers 5.24](https://github.com/huggingface/transformers/releases/tag/v5.24.0),
[импорт в FlagEmbedding](https://github.com/FlagOpen/FlagEmbedding/blob/master/FlagEmbedding/inference/reranker/decoder_only/models/modeling_minicpm_reranker.py).

## Вместе с OCR

Когда OCR и RAG стоят на одном компьютере (`~/ocr/ppbz` и `~/rag`), проверенные документы
передаются в чат так: в верификаторе — «Отправить», затем `cd ~/rag && ./rag.sh from-ocr ~/ocr/ppbz`.
Содержимое берётся только из `storage/verified`, рекурсивно по подпапкам документов.
`storage/rag`, `ocr_raw`, черновики `.editor.json` и отчёты `.submitted.json` не являются
источниками текста для импорта. При отсутствии проверенных документов загрузка не начинается;
подстановки из `rag/` нет, даже если там указан `verified_at`.

Для внутреннего формата OCR импортируется `NNN.tables.json` с исправленным текстом, таблицами,
колонтитулами и рисунками; дата проверки — из соответствующего `NNN.submitted.json` рядом.
Служебные `source_id` и `run_id` должны совпадать. Для старого прогона без table_v1 читается
исправленный `NNN.json` из verified с сохранением реальных номеров страниц. Имена исходников
и SHA берутся из `storage/meta/*.manifest.json`, если он доступен; текст оттуда не читается.
Готовые постраничные JSON внутри verified должны содержать `source_file`, `source_sha256`
и корректный `verified_at`.

Можно передать проект OCR, его `storage`, `storage/verified`, подпапку или отдельный JSON
внутри verified. Для нескольких машин передайте несколько таких путей. На флешке сохраняйте
структуру `OCR/storage/verified` и, для оригинальных имён, `OCR/storage/meta`. Старые сборы
`collect/merge`, содержащие только `rag/`, команда `from-ocr` больше не принимает.
По одному исходнику выбирается более поздняя проверка. Копии в RAG называются по идентификатору
источника: одноимённые `001.tables.json` разных документов не затирают друг друга.
PNG из verified включаются в копию JSON, затем сохраняются в `storage/figures` для чата.

### Офлайн-замена импортёра

Распакуйте `rag-verified-import-offline.tar.gz` в отдельную папку и выполните:

```bash
mkdir -p ~/rag-verified-import-update
tar -xzf ~/rag-verified-import-offline.tar.gz -C ~/rag-verified-import-update
bash ~/rag-verified-import-update/scripts/install_verified_import_offline.sh ~/rag
cd ~/rag
./rag.sh from-ocr ~/ocr/ppbz
```

Установщик проверяет контрольные суммы и импорты, сохраняет резервную копию, обновляет
`rag.sh`, два Python-модуля на диске и в работающем backend. При ошибке замены файлы
восстанавливаются. Пересоздание/перезапуск backend, сборка образа и установка библиотек не нужны.
`from-ocr` подключает актуальные два модуля с диска в новый контейнер через read-only mounts,
поэтому старый офлайн-образ не возвращает прежнюю логику импортёра. Образ при этом не меняется;
прямой вызов `docker compose run ... python -m app.ocr_import` без этих mounts использует код образа.
Зависимости, модели, `.env` и остальные файлы backend сохраняются.

Установка и загрузка одной командой:

```bash
bash ~/rag-verified-import-update/scripts/install_verified_import_offline.sh ~/rag ~/ocr/ppbz
```

Ранее загруженные в индекс непроверенные документы автоматически не удаляются. Повторный
импорт обновляет совпадающие источники; отдельную очистку старых источников нужно выполнять
по списку документов, чтобы не удалить нужные данные.
