# RAG на MSI EdgeXpert (NVIDIA GB10)

MSI EdgeXpert устроен как NVIDIA DGX Spark: процессор **ARM (aarch64)**, GPU **Blackwell (GB10)**,
128 ГБ памяти, общей для CPU и GPU. Поэтому:

- **офлайн-комплект `./rag.sh bundle` / `install_rag.sh` с x86-компьютера здесь не подходит**:
  образы Docker в нём собраны под x86. Собирайте на самом EdgeXpert из git, с интернетом.
  Комплект для других EdgeXpert без интернета — `./rag.sh bundle ПАПКА` на настроенном EdgeXpert:
  образы (ARM, свежая Ollama, SGLang при `COMPOSE_FILE`) и `.env` берутся с него;
- PyTorch нужен с **CUDA 13** (`cu130`): в `cu126` (по умолчанию) нет ядер для Blackwell,
  эмбеддинги на GPU падают с `no kernel image is available`, а на `cu128` нет torch 2.14.1 под ARM;
- **Ollama нужна свежая**: в 0.9.0 (по умолчанию) поддержки GB10 нет, модель уходит на CPU;
- памяти много: эмбеддер и реранкер держим на GPU постоянно, LLM можно взять крупнее 7B.

Всё это задаётся одним файлом `.env` (в git не попадает).

> Инструкция написана по устройству проекта, на самом EdgeXpert ещё не проверялась.
> Если шаг упал — сохраните вывод команды.

## 1. Что должно быть на машине

DGX OS (Ubuntu) обычно уже содержит Docker и NVIDIA Container Toolkit. Проверка:

```bash
docker run --rm --gpus all ubuntu nvidia-smi    # должна показаться GB10
docker compose version                           # v2.x
```

Если `docker` требует `sudo`: `sudo usermod -aG docker $USER`, затем перелогиниться.
Если на порту 11434 уже работает системная Ollama: `sudo systemctl disable --now ollama`.

## 2. Код

Подставьте адрес репозитория в команду или распакуйте архив исходников.

```bash
git clone https://example.org/project.git rag
cd rag
```

## 3. Настройки (`.env`)

```bash
cat > .env <<'EOF'
# Blackwell: PyTorch с CUDA 13 и свежая Ollama
TORCH_INDEX=https://download.pytorch.org/whl/cu130
OLLAMA_IMAGE=ollama/ollama:latest

# Памяти хватает: эмбеддинги и реранкер на GPU постоянно
RAG_EMBED_DEVICE=cuda:0
RAG_USE_RERANKER=true
RAG_RERANK_CANDIDATES=30
RAG_RERANK_MAX_LENGTH=1024

# Модель чата (см. раздел 8 про модели крупнее)
RAG_LLM_MODEL=qwen2.5:7b-instruct

# Ollama отвечает на 4 запроса сразу; загрузка документов идёт по 4 документа одновременно
OLLAMA_NUM_PARALLEL=4
EOF
```

## 4. Сборка и модели

```bash
docker compose build backend          # 10–30 мин: PyTorch с CUDA (~3 ГБ), LibreOffice
docker compose up -d qdrant ollama
docker compose exec ollama ollama pull qwen2.5:7b-instruct

# bge-m3 и реранкер → models/hf (~6.5 ГБ), один раз; дальше backend работает без интернета
docker compose run --rm --no-deps -e HF_HUB_OFFLINE=0 backend python -c "
from huggingface_hub import snapshot_download
for m in ('BAAI/bge-m3', 'BAAI/bge-reranker-v2-m3'):
    snapshot_download(m); print(m, 'есть')"
```

**Вместо скачивания можно скопировать модели** с другого компьютера с этим проектом: папка
`models/` (`models/hf` и `models/ollama`, ~13 ГБ) не зависит от архитектуры. Положите её в
`rag/models/` и пропустите `ollama pull` и `snapshot_download`.

`cu130` требует драйвер NVIDIA 580 или новее (`nvidia-smi`, верхняя строка).

## 5. Запуск

```bash
./rag.sh up
```

Чат: `http://<адрес EdgeXpert>:8000` (порт 8000 открыт в сети; Qdrant и Ollama — только локально).

Проверка, что всё на GPU:

```bash
docker compose exec ollama ollama ps          # PROCESSOR: 100% GPU
docker compose exec backend python -c "import torch; print(torch.cuda.is_available(), torch.cuda.get_device_name(0))"
```

## 6. Документы

`storage/` в git не хранится — база пустая. Варианты:

- скопировать с другого компьютера `storage/verified/` (JSON от OCR **вместе с папками картинок**
  рядом с ними и файлы Word) и загрузить:
  ```bash
  ./rag.sh add storage/verified/
  ```
- загрузить JSON от OCR из проекта OCR, сбора или флешки: `./rag.sh from-ocr ПАПКА`.

Индекс (`storage/qdrant`) копировать не нужно: он собирается при загрузке.
В конце загрузки должно быть `Готово: N файлов, ошибок 0`.

Документы загружаются параллельно: сколько Ollama обрабатывает запросов сразу (`OLLAMA_NUM_PARALLEL`
в `.env`), столько документов одновременно читается, отправляется в LLM за реквизитами и нарезается;
эмбеддинги и запись в индекс идут по одному. После правки `OLLAMA_NUM_PARALLEL` — `docker compose up -d`.
Число документов можно задать отдельно: `RAG_INGEST_WORKERS` в `.env` или разово
`./rag.sh add storage/verified/ --workers 4`; запросов к LLM всё равно будет не больше `OLLAMA_NUM_PARALLEL`.
Если модель реквизитов другая, чем у чата (`RAG_LLM_EXTRACT_MODEL`), добавьте `OLLAMA_MAX_LOADED_MODELS=2`,
иначе Ollama будет выгружать одну модель ради другой.

`./rag.sh add` и `./rag.sh from-ocr` сами обновляют в работающем чате список документов, по
которому ищется «таблица 3 из СТО …». Если загружали вручную (`python -m app.ingest …`), обновите
его сами — иначе новые документы не находятся по названию:

```bash
curl -X POST http://localhost:8000/api/v1/catalog/reload     # или: docker compose restart backend
```

## 7. Обновление

```bash
git pull
./rag.sh rebuild        # TORCH_INDEX и OLLAMA_IMAGE берутся из .env
```

## 8. Модели крупнее

Для DGX Spark и других машин с GB10 см. [подбор моделей, готовый профиль и команды замера](DGX_SPARK_MODELS.md).

С 128 ГБ памяти в Ollama помещаются модели крупнее 7B, например:

```bash
docker compose exec ollama ollama pull qwen2.5:32b-instruct
```

Модель выбирается в чате (список моделей Ollama) или по умолчанию — `RAG_LLM_MODEL` в `.env`,
затем `docker compose up -d backend`. Реквизиты документов при загрузке извлекает та же модель;
чтобы загрузка шла быстрее, для неё можно оставить 7B: `RAG_LLM_EXTRACT_MODEL=qwen2.5:7b-instruct`.

**qwen3 и другие «думающие» модели** перед каждым ответом пишут скрытое рассуждение (~1000 токенов),
а агент вызывает модель 2–4 раза на вопрос — чат становится очень медленным. Объём размышлений
задаётся в `.env`, затем `docker compose up -d backend` (пересборка не нужна):

```bash
RAG_LLM_REASONING_EFFORT=none    # qwen3: выключить совсем
RAG_LLM_REASONING_EFFORT=low     # gpt-oss: выключить нельзя, только low / medium (по умолчанию) / high
```

Без строки — как решит модель. Действует и на чат, и на извлечение реквизитов при загрузке.

Нужна свежая Ollama (`OLLAMA_IMAGE=ollama/ollama:latest`). С qwen2.5 эта строка не проверялась: если с ней
чат на qwen2.5 выдаёт ошибку — уберите строку.

Крупная модель отвечает медленнее. Сравнить качество можно замером на тестовых вопросах
(`backend/app/eval_objects.py`).

## 9. Много пользователей: SGLang вместо Ollama

Ollama обслуживает одновременно не больше `OLLAMA_NUM_PARALLEL` запросов, остальные ждут в очереди.
SGLang объединяет запросы всех пользователей в общие пакеты и не пересчитывает общее начало промпта
(системный промпт, инструменты, прошлые шаги агента), поэтому под нагрузкой должен отвечать быстрее.
Ограничения: на сервере одна модель (выбрать другую в чате нельзя), реквизиты при загрузке извлекает
она же, веса нужны с Hugging Face (~65 ГБ для gpt-oss-120b), GGUF из Ollama не подходят.

> Не проверялось на EdgeXpert. Образ `lmsysorg/sglang:spark` — сборка команды SGLang под Spark/GB10;
> если его нет или он не запускается — укажите другой в `.env`: `SGLANG_IMAGE=...`.

Веса модели (один раз, в `models/hf`; папки `original` и `metal` — копии весов в других форматах, не нужны):

```bash
docker compose run --rm --no-deps -e HF_HUB_OFFLINE=0 backend python -c "from huggingface_hub import snapshot_download; snapshot_download('openai/gpt-oss-120b', ignore_patterns=['original/*', 'metal/*']); print('ok')"
```

Включить — в `.env`:

```bash
COMPOSE_FILE=docker-compose.yml:docker-compose.sglang.yml
RAG_LLM_REASONING_EFFORT=low
# по желанию (значения по умолчанию):
# SGLANG_MODEL=openai/gpt-oss-120b     # или openai/gpt-oss-20b (тоже скачать, как выше)
# SGLANG_MEM_FRACTION=0.7              # доля памяти GPU, которую SGLang занимает сразу
# SGLANG_CONTEXT_LENGTH=32768
```

Затем:

```bash
docker compose stop ollama      # чтобы загруженная в Ollama модель не занимала память
docker compose up -d
docker compose logs -f sglang   # загрузка — несколько минут, готово: "The server is fired up"
```

Проверка: `curl -s localhost:30000/v1/models` — в ответе `openai/gpt-oss-120b`; в чате модель та же.
Если в журнале ядра есть `Out of memory: Killed process … (sglang::schedul)`, запустите один
диагностический контейнер на переднем плане. Последовательное чтение шардов уменьшает число
одновременных операций загрузки. Отдельный лимит ограничивает весь пул KV-кэша, а отключение
CUDA Graph экономит память на захвате графов. [Аргументы SGLang](https://docs.sglang.io/docs/advanced_features/server_arguments)

```bash
docker compose stop sglang
docker compose run --rm --no-deps --service-ports --use-aliases --pull never \
  -e HF_HUB_OFFLINE=1 sglang python3 -u -m sglang.launch_server \
  --model-path openai/gpt-oss-120b --host 0.0.0.0 --port 30000 \
  --load-format safetensors --model-loader-extra-config '{"enable_multithread_load":false}' \
  --mem-fraction-static 0.70 --context-length 8192 --max-total-tokens 16384 \
  --max-running-requests 2 --chunked-prefill-size 2048 --disable-cuda-graph \
  --tool-call-parser gpt-oss --reasoning-parser gpt-oss
```

Если ядро снова убило процесс до `Load weight end`, переходите к запуску тех же весов
через vLLM в разделе 10. Лимиты KV-кэша начинают влиять на стадии после загрузки модели.
Для GPT-OSS в офлайн-среде также нужны локальные кодировки Harmony,
описанные в [инструкции LMSYS](https://www.lmsys.org/blog/2025-11-03-gpt-oss-on-nvidia-dgx-spark/#1-preparing-the-environment).

Вернуться на Ollama — убрать строку `COMPOSE_FILE` и `docker compose up -d --remove-orphans`.

**Сравнение под нагрузкой** — `scripts/load_test.py` (нужен только python3), одинаково для Ollama и SGLang:

```bash
python3 scripts/load_test.py --users 1,5,10,20 --out storage/eval/load_sglang.json
```

Вопросы по умолчанию — `backend/eval/questions.jsonl`; если этих документов нет в индексе, дайте свои:
`--questions файл.txt` (вопрос в строке). Для Ollama перед замером поставьте `OLLAMA_NUM_PARALLEL=8`
или больше, иначе все запросы встанут в одну очередь.

### Qwen4 FP8 через тот же сервис SGLang

Когда веса `Qwen/Qwen4-35B-A3B-FP8` лежат в `models/hf/hub`, а совместимый образ SGLang есть локально,
задайте эти параметры в `.env`. Сервис выбирает параметры запуска Qwen4 для GB10 по имени модели.
[Рецепт SGLang для Qwen4 на GB10](https://docs.sglang.io/cookbook/autoregressive/Qwen/Qwen4-35B-A3B#22-nvidia-dgx-spark-gb10)

```dotenv
COMPOSE_FILE=docker-compose.yml:docker-compose.sglang.yml
SGLANG_IMAGE=lmsysorg/sglang:qwen4
SGLANG_MODEL=Qwen/Qwen4-35B-A3B-FP8
SGLANG_MEM_FRACTION=0.6
SGLANG_CONTEXT_LENGTH=16384
```

На работающем стеке примените настройки к SGLang и backend с локальными образами.

```bash
docker compose up -d --no-deps --no-build --pull never sglang backend &&
  docker compose logs -f sglang
```

После загрузки весов `curl -fsS http://127.0.0.1:30000/v1/models` должен вернуть `Qwen/Qwen4-35B-A3B-FP8`.

## 10. Запуск GPT-OSS 120B через vLLM без доступа к сети

Профиль `docker-compose.dgx-gpt-oss.yml` подключает RAG к NVIDIA vLLM на GB10.
Он читает уже скачанные веса `openai/gpt-oss-120b` из `models/hf/hub`, оставляет контекст
32 768 токенов и допускает до четырёх одновременных запросов. Сопоставимый запуск на одном
DGX Spark занял около 7–8 минут и показал 66 GiB под модель и около 35 токенов/с для одного
запроса. Веса, KV-кэш, RAG и ОС делят одну физическую память. [Замер на DGX Spark](https://danielzzi.tistory.com/entry/DGX-Spark%EB%A1%9C-OpenClaw-Local-LLM-%EA%B5%AC%EC%84%B1-GPT-OSS-120B-%EC%B5%9C%EC%A0%81%ED%99%94%ED%95%98%EA%B8%B0)

На ПК с интернетом подготовьте образ, если его ещё нет на DGX. Укажите платформу ARM64
и при скачивании, и при сохранении. [Документация `docker image save`](https://docs.docker.com/reference/cli/docker/image/save/)

```bash
docker pull --platform linux/arm64 nvcr.io/nvidia/vllm:26.01-py3
docker image save --platform linux/arm64 -o vllm-26.01-arm64.tar nvcr.io/nvidia/vllm:26.01-py3
```

Скачайте локальные словари токенизатора Harmony (около 5 МБ суммарно). Перенесите оба
файла в `models/hf/tiktoken` на DGX. [Загрузка Harmony без сети](https://github.com/openai/harmony/issues/95)

```bash
mkdir -p models/hf/tiktoken
curl -fLSs --retry 3 -o models/hf/tiktoken/o200k_base.tiktoken \
  https://openaipublic.blob.core.windows.net/encodings/o200k_base.tiktoken
curl -fLSs --retry 3 -o models/hf/tiktoken/cl100k_base.tiktoken \
  https://openaipublic.blob.core.windows.net/encodings/cl100k_base.tiktoken
```

На DGX остановите диагностический `docker compose run` через `Ctrl+C`, если он всё ещё
открыт. Затем выполните из корня проекта:

```bash
docker compose -f docker-compose.yml -f docker-compose.sglang.yml stop sglang ollama
docker image load -i vllm-26.01-arm64.tar # если переносили образ в архиве
docker image inspect --format '{{.Os}}/{{.Architecture}}' nvcr.io/nvidia/vllm:26.01-py3
```

После `linux/arm64` замените строку `COMPOSE_FILE` в `.env` на
`COMPOSE_FILE=docker-compose.yml:docker-compose.dgx-gpt-oss.yml` и запустите сервисы:

```bash
docker compose up -d --no-build --pull never
```

Compose запустит `backend`, когда vLLM ответит на `/health`. В другом терминале можно
смотреть загрузку через `docker compose logs -f vllm`. После запуска проверьте генерацию:

```bash
curl --fail-with-body -sS http://127.0.0.1:18000/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model":"openai/gpt-oss-120b","messages":[{"role":"user","content":"Ответь одним словом: готов"}],"reasoning_effort":"low","max_completion_tokens":256}'
```

Если vLLM завершится с ошибкой, он оставит лог первого запуска. Его можно получить
через `docker compose logs --tail=100 vllm`, а сообщения ядра об OOM через
`sudo journalctl -k -b --no-pager -g 'Out of memory|Killed process'`.

## 11. Задержка RAG с GPT-OSS 20B и 120B

Обычный агент сначала вызывает модель, чтобы выбрать инструмент поиска, затем просит её
ответить по найденным фрагментам и отдельным вызовом проверяет ответ по его цитатам.
При исправлении черновика добавляются генерация и повторная проверка. Переменная
`RAG_LLM_EXTRACT_MODEL` задаёт модель извлечения реквизитов при индексации.

Для коротких вопросов по документам включите прямой поиск. Он использует исходный вопрос,
передаёт найденные фрагменты модели чата и проверяет ответ перед выдачей. Для уточнений,
запросов таблиц и рисунков, каталога и случаев, когда прямой ответ не прошёл проверку,
используется полный агентный цикл. Лимит действует на первую короткую генерацию и включает
видимый текст и токены рассуждения. Если движок завершит её по лимиту, черновик не выдаётся.

В `.env` после обновления backend добавьте:

```dotenv
RAG_AGENT_DIRECT_SEARCH=true
RAG_AGENT_DIRECT_MAX_COMPLETION_TOKENS=384
RAG_LLM_REASONING_EFFORT=low
```

Если 20B уже работает в той же Docker-сети, для проверки цитат можно использовать её.
Например, для сервиса `sglang` в сети проекта задайте путь к его API и точный идентификатор
из `/v1/models`. Без `RAG_LLM_GROUNDING_BASE_URL` модель проверки ищется на сервере чата.
Оба API используют настроенный `RAG_LLM_API_KEY`.

```dotenv
RAG_LLM_GROUNDING_BASE_URL=http://sglang:30000/v1
RAG_LLM_GROUNDING_MODEL=openai/gpt-oss-20b
```

На офлайн-DGX перенесите обновлённые `backend/app/config.py` и `backend/app/rag/agent.py`
в одноимённые файлы проекта. Соберите слой к установленному образу и пересоздайте backend:

```bash
docker image tag rag_model-backend:latest rag_model-backend:before-direct-search
docker build --pull=false --network=none -t rag_model-backend:latest -f - . <<'DOCKERFILE' &&
FROM rag_model-backend:before-direct-search
COPY backend/app/config.py /app/backend/app/config.py
COPY backend/app/rag/agent.py /app/backend/app/rag/agent.py
RUN python -c 'from app.config import Settings; from app.rag.agent import Agent; assert "agent_direct_search" in Settings.model_fields'
DOCKERFILE
docker compose up -d --no-deps --no-build --pull never --force-recreate backend
```

Проверьте скорость после прогрева на одном и том же наборе из 10–20 вопросов по загруженным
документам. Включите в набор короткие вопросы, многочастные вопросы и вопросы без ответа.
Сравните `total_p50`, `total_p90`, ошибки, число ответов «не найдено» и вручную проверьте ссылки.

```bash
python3 scripts/load_test.py --users 1 --per-user 15 --questions questions.jsonl \
  --out storage/eval/latency_direct.json
```

10–15 секунд — цель для коротких подтверждённых ответов на прогретом сервере. При скорости
35 токенов/с 350 выходных токенов, включая рассуждение, занимают около 10 секунд только на
генерацию, ещё потребуется время на поиск, обработку промпта и проверку. Если при лимите 384
короткие ответы стабильно проходят проверку, сравните с лимитом 256. Если значительную долю
времени занимает обработка промпта, отдельно сравните `RAG_RETRIEVE_TOP_K=4` и
`RAG_AGENT_CONTEXT_CHARS=10000` с текущими настройками на тех же вопросах и цитатах.
