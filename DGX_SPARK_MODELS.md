# Локальные модели RAG на NVIDIA DGX Spark

Для установки выбраны **Qwen4-35B-A3B Q4** как основная модель чата и **Gemma 4 26B-A4B Q4 с MTP** как второй вариант. Вместе они занимают около 56 ГБ на диске. Для параллельных запросов доступен отдельный профиль vLLM с Qwen3.6 NVFP4. [Рецепт vLLM для DGX Spark](https://recipes.vllm.ai/Qwen/Qwen3.6-35B-A3B)

| Модель | Вес на диске | Роль в сравнении | Источник весов |
| --- | ---: | --- | --- |
| `qwen3.6:35b-a3b-q4_K_M` | ~24 ГБ | Контрольный вариант чата для сравнения скорости | [Ollama](https://ollama.com/library/qwen3.6:35b-a3b-q4_K_M) |
| `qwen3.5:9b-q4_K_M` | ~6,6 ГБ | Реквизиты при индексации и лёгкий вариант для чата | [Ollama](https://ollama.com/library/qwen3.5:9b-q4_K_M) |
| `qwen4:35b-a3b-q4_K_M` | ~37 ГБ | Модель чата по умолчанию | [Ollama](https://ollama.com/library/qwen4:35b-a3b-q4_K_M) |
| `qwen3.8:27b` | ~18 ГБ | Плотная модель с MTP для сравнения качества ответов | [Ollama](https://ollama.com/library/qwen3.8:27b) |
| `nemotron-3.5-lightning:30b-a3b-q4_K_M` | ~25 ГБ | Быстрая MoE другой модельной семьи для проверки поиска и цитат | [Ollama](https://ollama.com/library/nemotron-3.5-lightning:30b-a3b-q4_K_M) |
| `mimo-v2.6:9b-q4_K_M` | ~6,6 ГБ | Кандидат на замену 9B-модели для реквизитов | [Ollama](https://ollama.com/library/mimo-v2.6:9b-q4_K_M) |
| `gemma4:26b-a4b-it-mtp-q4_K_M` | ~19 ГБ | Вторая модель в списке чата | [Ollama](https://ollama.com/library/gemma4:26b-a4b-it-mtp-q4_K_M) |
| `gpt-oss:20b` | ~14 ГБ | Сравнение на сложных вопросах с коротким режимом рассуждений | [Ollama](https://ollama.com/library/gpt-oss:20b) |
| `qwen2.5:7b-instruct` | ~4,7 ГБ | Исходная модель проекта для контрольного замера | [Ollama](https://ollama.com/library/qwen2.5:7b-instruct) |
| `nvidia/Qwen3.6-35B-A3B-NVFP4` | ~23,5 ГБ | Профиль vLLM с пакетной обработкой запросов и MTP | [Hugging Face](https://huggingface.co/nvidia/Qwen3.6-35B-A3B-NVFP4/tree/main) |

Размеры в таблице относятся к скачиванию. Во время работы единую память GB10 делят веса, KV-кэш, эмбеддер, реранкер, Qdrant и ОС. Профиль начинает с контекста 16k и держит в памяти одну LLM за раз. [Характеристики DGX Spark](https://www.nvidia.com/en-us/products/workstations/dgx-spark/)

## Только веса в models/hf/hub

На машине с интернетом можно скачать только нужные репозитории Hugging Face. Скрипт пишет штатный кэш Hub в `models/hf/hub`. Образы Docker и код приложения в этот комплект не входят. [Устройство кэша Hugging Face](https://huggingface.co/docs/huggingface_hub/en/guides/manage-cache)

```bash
python3 -m venv "$HOME/.venv-hf"
"$HOME/.venv-hf/bin/python" -m pip install -U huggingface_hub
"$HOME/.venv-hf/bin/python" scripts/download_hf_models.py openai/gpt-oss-20b
"$HOME/.venv-hf/bin/python" scripts/download_hf_models.py --check openai/gpt-oss-20b
```

`openai/gpt-oss-20b` подходит для текущего SGLang-профиля с парсерами gpt-oss. Скачиваются около 14 ГБ весов Safetensors и конфигурация. На DGX задайте `SGLANG_MODEL=openai/gpt-oss-20b` и `HF_HUB_OFFLINE=1` в `.env`. Для Qwen4 и Gemma 4 в формате Hugging Face скачайте их отдельной командой. Потребуется около 112 ГБ на диске. Для запуска понадобится сервер инференса, который поддерживает соответствующую архитектуру и её парсер инструментов. [Вес gpt-oss-20b](https://huggingface.co/openai/gpt-oss-20b/tree/main) · [Вес Qwen4](https://huggingface.co/Qwen/Qwen4-35B-A3B-FP8/tree/main) · [Вес Gemma 4](https://huggingface.co/google/gemma-4-26B-A4B-it/tree/main)

```bash
"$HOME/.venv-hf/bin/python" scripts/download_hf_models.py \
  Qwen/Qwen4-35B-A3B-FP8 google/gemma-4-26B-A4B-it
```

Скрипт скачивания оставляет кэш на диске. Архив и контрольную сумму для переноса создайте отдельно. Архив `tar` сохранит символические ссылки между `snapshots` и `blobs` при переносе через exFAT. Пример для gpt-oss-20b на Linux:

```bash
# На машине с интернетом
ssd=/путь/к/SSD
tar -C models/hf/hub -cf "$ssd/gpt-oss-20b-hf.tar" models--openai--gpt-oss-20b &&
  (cd "$ssd" && sha256sum gpt-oss-20b-hf.tar > gpt-oss-20b-hf.tar.sha256)

# На DGX из папки проекта
(cd "$ssd" && sha256sum -c gpt-oss-20b-hf.tar.sha256) &&
  mkdir -p models/hf/hub &&
  tar -C models/hf/hub -xf "$ssd/gpt-oss-20b-hf.tar"
```

На macOS для создания `.sha256` используйте `shasum -a 256` вместо `sha256sum`. Если архив уже готов, достаточно создать его контрольную сумму на исходном ПК и перенести оба файла.

Для Qwen4 и Gemma 4 укажите в команде упаковки `models--Qwen--Qwen4-35B-A3B-FP8` и `models--google--gemma-4-26B-A4B-it`. Модели поиска скачиваются тем же скриптом, если их ещё нет: `BAAI/bge-m3` и `BAAI/bge-reranker-v2-m3`.

## Полное офлайн-развёртывание на DGX Spark

Этот вариант разворачивает RAG с нуля на **DGX Spark с Linux ARM64**. Он включает backend, Qdrant, Ollama, Qwen4, Gemma 4, эмбеддер `BAAI/bge-m3`, реранкер `BAAI/bge-reranker-v2-m3` и файлы запуска. Сборщик берёт код из текущей папки проекта и использует пример настроек DGX. Рабочие документы, индекс и секреты из исходного `.env` в комплект не попадают.

**На компьютере с интернетом** нужны Python 3 и работающий Docker с Compose и Buildx. На Apple Silicon и Linux ARM64 сборка идёт нативно. На x86-64 сборщик выбирает ARM64-варианты образов отдельно, а Docker должен уметь выполнять их через эмуляцию. GPU на машине сборки не нужен. Для папки комплекта удобен SSD от 128 ГБ с поддержкой файлов больше 4 ГБ. Docker также требуется свободное место под образы и кеш сборки. [Сборка для другой архитектуры](https://docs.docker.com/build/building/multi-platform/)

```bash
bash scripts/dgx_models_offline.sh build-full /путь/к/SSD/dgx-rag
```

Запускайте сборку из полной папки проекта с `Dockerfile`. Команда `bash scripts/dgx_models_offline.sh --help` должна показывать `build-full` и `install-full`. Если Bash сообщает `$'\r': command not found`, на Linux можно восстановить переносы строк командой `sed -i 's/\r$//' scripts/dgx_models_offline.sh rag.sh`. Если `docker info` указывает на недоступный сокет Podman, проверьте системный Docker Engine через `sudo -H env -u DOCKER_HOST DOCKER_CONTEXT=default docker info` и используйте тот же префикс при сборке. [Контексты Docker](https://docs.docker.com/engine/manage-resources/contexts/)

При `TLS handshake timeout` сначала проверьте связь с Docker Hub командой `curl -I --max-time 15 https://registry-1.docker.io/v2/`. `401 Unauthorized` на этом адресе без авторизации означает, что соединение с реестром установлено. Если снова выходит таймаут, повторите сборку с подключением, через которое доступен Docker Hub. Сборщик скачивает закреплённые ARM64-образы по digest и использует уже скачанные локальные слои. [Загрузка образов по digest](https://docs.docker.com/reference/cli/docker/image/pull/#pull-an-image-by-digest-immutable-identifier)

На Linux x86-64 с Docker Engine, если проверка запуска ARM64 выдаёт `exec format error`, включите эмуляцию на компьютере сборки и повторите ту же команду. [Настройка QEMU в Docker](https://docs.docker.com/build/building/multi-platform/#install-qemu-manually)

```bash
sudo -H env -u DOCKER_HOST DOCKER_CONTEXT=default \
  docker run --privileged --rm tonistiigi/binfmt --install arm64
```

**На офлайн-DGX Spark** предварительно должны работать Docker, Compose, драйвер NVIDIA и NVIDIA Container Toolkit. Перенесите всю папку `dgx-rag` и укажите новую папку проекта на внутреннем диске DGX:

```bash
bash /путь/к/SSD/dgx-rag/dgx_models_offline.sh install-full "$HOME/rag"
```

Установщик сверит контрольные суммы, импортирует образы, скопирует веса и запустит сервисы из локального комплекта. Он проверит генерацию обеих LLM и их наличие в чате на `http://localhost:8000`. Для проверки поиска добавьте документ и задайте вопрос, на который в нём есть ответ:

```bash
cd "$HOME/rag"
./rag.sh add /путь/к/документу.docx
```

Установщик рассчитан на целевой ARM64. Для обычного ПК с Intel или AMD нужен комплект под `linux/amd64` с профилем его GPU или CPU. [Базовая офлайн-инструкция](OFFLINE.md)

## Офлайн-обновление Qwen4 и Gemma 4

Комплект обновляет Ollama в уже развёрнутом RAG на DGX Spark. В комплект входят образ Ollama 0.40.22 для Linux ARM64, обе модели и контрольные суммы. На накопителе для переноса нужно примерно 59 ГБ. Сборка пишет веса сразу в папку комплекта, поэтому можно указать внешний SSD с поддержкой файлов больше 4 ГБ. Docker на машине сборки должен видеть этот путь и запускать контейнеры Linux ARM64.

На машине с интернетом:

```bash
bash scripts/dgx_models_offline.sh build /путь/на/SSD/dgx-models
```

Перенесите папку целиком. На офлайн-DGX укажите путь к установленному проекту RAG:

```bash
bash /путь/на/SSD/dgx-models/dgx_models_offline.sh install ~/rag
```

Установщик проверяет суммы, импортирует образ, добавляет веса в `models/ollama` и локально проверяет генерацию обеих моделей. Затем он задаёт Qwen4 как модель по умолчанию и проверяет, что `/api/v1/models` возвращает обе модели. Для запуска используются `--no-build --pull never`. Явно заданная модель реквизитов сохраняется. Если она отсутствует в настройках, реквизиты обрабатывает Qwen4.

Для новой машины используйте `build-full` и `install-full` из предыдущего раздела.

## Опубликованные замеры на одном DGX Spark

Данные на 14 декабря 2026 года. Скорости указаны для одного активного запроса, если явно не указано другое число. TTFT — время до первого токена на входах из соответствующего теста. Версия движка, формат весов, длина входа и режим рассуждения влияют и на скорость, и на задержку. Время RAG в этом проекте измеряется отдельно после поиска и проверки источников.

При 60 ток/с на генерацию 300 токенов уйдёт около 5 секунд, при 100 ток/с — около 3 секунд. В рабочем профиле окно 16 384 токена делят системный промпт, вопрос, история, результаты поиска и ответ. Бенчмарк Ollama по умолчанию запрашивает до 512 токенов на выходе.

| Модель и конфигурация | Выход, ток/с | TTFT | Условия и источник |
| --- | ---: | ---: | --- |
| Qwen3.6-35B-A3B Q4_K_M, Ollama | 59,6 | 0,36 с | Точный тег профиля, рассуждение выключено. [Майский тест Ollama](https://github.com/Kleybrink/dgx-spark-bench/blob/main/results/20260504_031837/REPORT.md) |
| Qwen3.6-35B-A3B NVFP4 + MTP, vLLM 0.28.0 | 97,7 | — | Версия из профиля проекта, 8192 токена на входе и 256 на выходе, среднее полное время 3,95 с. [Рецепт vLLM](https://recipes.vllm.ai/Qwen/Qwen3.6-35B-A3B) |
| Qwen3.6-35B-A3B NVFP4 + MTP, vLLM 0.34.1rc1 | 120,0 | — | Декабрьский тест с 512 выходными токенами. При 4 запросах — 66,5 ток/с на запрос, при 16 — 30,9 ток/с на запрос. [GPUwerk](https://gpuwerk.com/docs/benchmarks/) |
| Qwen4-35B-A3B Q4_K_M, llama.cpp | 54,6 / 64,4 | — | Без MTP / с MTP. Сопоставимый тест Qwen3.6 Q4 с MTP на llama.cpp дал 98,3 ток/с. [GPUwerk](https://gpuwerk.com/blog/qwen4-35b-a3b-dgx-spark/) |
| Qwen4-35B-A3B NVFP4, vLLM nightly | 60,4 / 71,5 / 101,5 | 0,127 / 0,145 / 0,162 с | Без ускорителя / MTP / DFlash2. Синтетика 512 входных и 256 выходных токенов. С DFlash2 при 8 запросах — 268,6 ток/с суммарно. [Замер и веса автора](https://forums.developer.nvidia.com/t/qwen4-35b-a3b-single-spark-native-vllm-nvfp4-c1-60-4-71-5-101-5-tps-base-mtp-dflash/391496) |
| Nemotron 3.5 Lightning 30B-A3B NVFP4, TensorRT Edge-LLM | 72,8 / 105,3 | 0,330 / 0,332 с | Без / с DSpark, вход в среднем 2247 токенов, лимит выхода 128, DGX Spark 64 ГБ. [Замер NVIDIA](https://developer.nvidia.com/blog/run-ai-models-for-edge-application-development-with-just-a-few-commands) |
| Nemotron 3.5 Bolt 74B-A9B 24GB + LiLiCorr, vLLM | ~140 | — | Переписывание кода, измерение автора на 128 ГБ. У NVIDIA есть [веса](https://huggingface.co/nvidia/NVIDIA-Nemotron-3.5-Bolt-74B-A9B-24GB) и [инструкция запуска](https://github.com/NVIDIA/dgx-spark-playbooks/blob/main/nvidia/playbook-vllm/README.md). [Замер](https://alzeo.ai/models/nemotron-3-5-bolt/) |
| Qwen3.8-27B Q4_K_M + MTP, Ollama | 24,6 | 0,277 с | Рассуждение выключено, Ollama 0.40.11. [Замер GB10](https://github.com/bschwab/ollama-load-test/blob/main/ollama-tuning.md) |
| Gemma 4 26B-A4B + MTP, Ollama | 49,6 | 0,511 с | Вариант с MTP. [Замер движков](https://gpuwerk.com/docs/benchmarks/) |
| gpt-oss-20b MXFP4, Ollama | 52,7 | 0,33 с | С рассуждением. [Майский тест Ollama](https://github.com/Kleybrink/dgx-spark-bench/blob/main/results/20260504_031837/REPORT.md) |
| Qwen3.5-9B, Ollama | 32,2 | 0,29 с | Майский тег `qwen3.5:9b`, рассуждение выключено. [Майский тест Ollama](https://github.com/Kleybrink/dgx-spark-bench/blob/main/results/20260504_031837/REPORT.md) |
| MiMo-V2.6-9B Q4 и Qwen2.5-7B Instruct Q4 | — | — | Для этих точных тегов нет подтверждённых цифр в приведённых тестах. Замеряйте через `bench_ollama.py`. |

**Что проверять первым.** Сравните Qwen4 и Qwen3.6 на одинаковых вопросах к русскоязычным таблицам, включая запросы без подтверждения в источниках. Qwen4 вышла 4 декабря, а 7 декабря авторы обновили её MTP. У обеих моделей есть локальные веса, а самые быстрые результаты зависят от конфигурации движка. Для официальных весов Qwen4 FP8 доступен отдельный [рецепт vLLM для GB10](https://recipes.vllm.ai/Qwen/Qwen4-35B-A3B). [Карточка релиза Qwen4](https://huggingface.co/Qwen/Qwen4-35B-A3B)

Lightning — кандидат на высокий темп генерации, Bolt — на задачи с более сложными цепочками вызовов. Их опубликованные цифры получены в TensorRT Edge-LLM и vLLM соответственно. Для реквизитов имеет смысл сравнить MiMo с Qwen3.5 по доле правильно извлечённых полей JSON и документам в минуту. [Карточка MiMo](https://huggingface.co/XiaomiMiMo/MiMo-V2.6-Distill-Qwen-9B)

В двух сохранённых прогонах проекта Qwen2.5-7B на наборе из 34 вопросов получила 85,3–88,2% строгой точности. Среднее время до первого текста было 4,2–4,4 с, полное время — 11,3–11,8 с. Аппаратная конфигурация в этих отчётах не указана. [Прогон 4](storage/eval/answers_doc_run4.json) · [Прогон 5](storage/eval/answers_doc_run5.json)

## Ollama с переключением моделей в чате

Команды выполняются из корня репозитория на DGX Spark с Docker и NVIDIA Container Toolkit. Перенесите значения из [профиля DGX](.env.dgx-spark.example) в `.env`, сохранив настройки доступа и почты. Для новой установки можно скопировать профиль целиком командой `cp -n .env.dgx-spark.example .env`. При переходе с SGLang или vLLM остановите тот сервис и уберите его файл из `COMPOSE_FILE`.

```bash
docker compose pull ollama qdrant
docker compose build backend
docker compose up -d ollama
docker compose exec -T ollama ollama pull qwen4:35b-a3b-q4_K_M
docker compose exec -T ollama ollama pull gemma4:26b-a4b-it-mtp-q4_K_M
```

На новой машине без кэша скачайте модели поиска отдельно. Если в `.env` заданы свои модели поиска, команда возьмёт их имена из конфигурации проекта.

```bash
docker compose run --rm --no-deps -e HF_HUB_OFFLINE=0 backend python -c \
  'from huggingface_hub import snapshot_download; from app.config import get_settings; s = get_settings(); snapshot_download(s.embed_model); snapshot_download(s.rerank_model)'
docker compose up -d
curl -fsS http://localhost:8000/api/v1/models
```

Дополнительные веса скачивайте по мере необходимости. Каждый тег можно выбрать в чате после обновления страницы. Чтобы сменить модель по умолчанию, поменяйте `RAG_LLM_MODEL` в `.env` и выполните `docker compose up -d backend`.

```bash
docker compose exec -T ollama ollama pull qwen3.6:35b-a3b-q4_K_M
docker compose exec -T ollama ollama pull qwen3.5:9b-q4_K_M
docker compose exec -T ollama ollama pull qwen3.8:27b
docker compose exec -T ollama ollama pull nemotron-3.5-lightning:30b-a3b-q4_K_M
docker compose exec -T ollama ollama pull mimo-v2.6:9b-q4_K_M
docker compose exec -T ollama ollama pull gpt-oss:20b
docker compose exec -T ollama ollama pull qwen2.5:7b-instruct
docker compose exec -T ollama ollama run qwen4:35b-a3b-q4_K_M --think=false 'Кратко объясни, как читать таблицу сроков.'
docker compose exec -T ollama ollama ps
```

После пробного запроса `ollama ps` должен показать `100% GPU` в колонке `PROCESSOR`. Профиль фиксирует версию Ollama с поддержкой Qwen4 на Linux ARM64 и отключает облачные функции. Параметр `RAG_LLM_REASONING_EFFORT=none` сокращает скрытую генерацию на шагах поиска и проверки ответа. Для моделей с обязательным рассуждением, включая gpt-oss, Ollama запрашивает минимальный доступный уровень. [Образы Ollama](https://hub.docker.com/r/ollama/ollama/tags) · [Режимы рассуждения](https://docs.ollama.com/capabilities/thinking)

## vLLM с Qwen3.6 NVFP4

Docker Compose 2.24.4+ нужен для переключения зависимостей backend. Профиль использует один локальный сервер для чата и реквизитов, контекст 16k, до восьми активных запросов и 8 ГиБ KV-кэша. Кэш закреплён по размеру для совместной работы с поиском на GB10. Параметры ядра и MTP взяты из опубликованного профиля для Spark. На одном GB10 авторы рецепта измерили **97,7 токена/с при декодировании** с 8192 входными и 256 выходными токенами, одним запросом и vLLM 0.28.0. Результат относится к их конфигурации и синтетической нагрузке. [Рецепт и замер vLLM](https://recipes.vllm.ai/Qwen/Qwen3.6-35B-A3B)

Сначала подготовьте кэш моделей поиска по команде выше. Скачайте веса vLLM и только после загрузки переключите backend. Если сейчас работает Ollama, выполните `docker compose stop ollama` до изменения `COMPOSE_FILE`.

```bash
docker compose -f docker-compose.yml -f docker-compose.dgx-vllm.yml pull vllm
docker compose -f docker-compose.yml -f docker-compose.dgx-vllm.yml run --rm --no-deps \
  -e HF_HUB_OFFLINE=0 --entrypoint python3 vllm -c \
  'from huggingface_hub import snapshot_download; snapshot_download("nvidia/Qwen3.6-35B-A3B-NVFP4")'
```

Задайте в `.env` `COMPOSE_FILE=docker-compose.yml:docker-compose.dgx-vllm.yml`. Затем выполните:

```bash
docker compose up -d
curl -fsS http://localhost:18000/v1/models
curl -fsS http://localhost:8000/api/v1/models
curl -fsS http://localhost:18000/v1/chat/completions -H 'Content-Type: application/json' \
  -d '{"model":"nvidia/Qwen3.6-35B-A3B-NVFP4","messages":[{"role":"user","content":"Что такое архив документов? Ответь одним предложением."}],"max_tokens":128}'
```

Сервер готов, когда в обоих ответах появляется `nvidia/Qwen3.6-35B-A3B-NVFP4`. В случае ошибки запуска проверьте `docker compose logs vllm`. Если устройству не хватает памяти, начните с `VLLM_MAX_NUM_SEQS=4` и `VLLM_KV_CACHE_BYTES=4294967296`. Чтобы вернуться к Ollama, выполните `docker compose stop vllm`, уберите его файл из `COMPOSE_FILE` и запустите `docker compose up -d`.

Веса Ollama сохраняются в `models/ollama`, веса vLLM и модели поиска — в `models/hf`. Для переноса на другой Spark скопируйте соответствующие каталоги целиком с сохранением символических ссылок Hugging Face. На офлайн-машину также перенесите ARM64-образы через `docker image save` и `docker image load`, затем запустите `docker compose up -d --no-build --pull never`. При запуске vLLM использует локальный кэш, а backend по умолчанию читает модели поиска из него же.

## Замер на корпусе проекта

Для сырой скорости Ollama достаточно стандартного Python. Скрипт прогревает каждую модель и выводит медианы скорости декодирования, задержки до первого видимого текста, полного времени и числа выходных токенов. Можно передать один общий длинный промпт через `--prompt-file`. Счётчик декодирования включает скрытые токены, если модель их генерирует.

```bash
python3 scripts/bench_ollama.py qwen4:35b-a3b-q4_K_M gemma4:26b-a4b-it-mtp-q4_K_M
```

Для сырой скорости vLLM используйте его встроенный бенчмарк. Здесь 16 запросов, до четырёх одновременно, вход 8192 токена и выход до 256 токенов. [Параметры бенчмарка vLLM](https://docs.vllm.ai/en/v0.28.0/cli/bench/serve/)

```bash
docker compose exec -T vllm vllm bench serve --backend openai-chat --endpoint /v1/chat/completions \
  --model nvidia/Qwen3.6-35B-A3B-NVFP4 --dataset-name random --input-len 8192 --output-len 256 \
  --num-prompts 16 --max-concurrency 4
```

Сравнение качества и задержки RAG запускайте с одинаковым индексом и вопросами. Для проверки качества прогоните `app.eval --answers` с каждым выбранным тегом. Для замера задержки на живом чате укажите вопросы по реально загруженным документам. Пример для Ollama:

```bash
for model in qwen4:35b-a3b-q4_K_M gemma4:26b-a4b-it-mtp-q4_K_M; do
  report="${model/:/-}"
  docker compose exec -T backend python -m app.eval --answers --model "$model" \
    --out "/app/storage/eval/dgx-answers-${report}.json"
  python3 scripts/load_test.py --model "$model" --users 1,4 --per-user 4 \
    --questions вопросы.txt --out "storage/eval/dgx-load-${report}.json"
done
```

В отчётах сверяйте ответы и ссылки на источники, долю «не найдено», ошибки и задержку до ответа на p50/p90. Агент выполняет поиск и проверяет источники до выдачи текста, поэтому время первого текста в чате включает эти шаги.
