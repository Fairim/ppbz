# RAG-ассистент по нормативным документам

Чат-бот над корпусом документов после OCR: локальная LLM (Ollama) сама решает, когда искать
в базе (tool calling), и отвечает со ссылками [N] на пункты и таблицы.

```
storage/verified/*.json ─► rag ingest (Go) ─► storage/meta, storage/chunks, Qdrant
браузер ─► Go :8000 (/api/v1/chat, SSE) ─► агент ─► Ollama + поиск BGE-M3 в Qdrant
```

В ветке `llm-tables-go` четыре сервиса: `qdrant` (векторная БД), `ollama` (LLM), `backend` (Go API + веб-чат) и `inference` (BGE-M3 и реранкер).
Подробности реализации, настройки и команды нового сервиса — [backend/go/README.md](backend/go/README.md).
Интернет нужен только при первом запуске — скачать образы и модели; дальше всё офлайн.

Вход по логину и паролю, панель администратора `/admin/`, создание пользователей
и настройка расширенных ответов: [README-admin.md](README-admin.md).

MSI EdgeXpert / NVIDIA DGX Spark (ARM, GPU Blackwell GB10) — [установка проекта](EDGEXPERT.md) и [локальные модели Ollama и vLLM](DGX_SPARK_MODELS.md).

Частые команды — `./rag.sh` (`./rag.sh help` — список):

```bash
./rag.sh up                      # запустить → http://localhost:8000; после git pull: ./rag.sh rebuild
./rag.sh from-ocr ~/ocr/ppbz     # только документы из storage/verified, без storage/rag и сырого OCR
./rag.sh from-ocr ~/ocr/ppbz/storage/verified  # можно указать проверенную папку напрямую
./rag.sh add файл.docx папка/    # загрузить документы
./rag.sh status                  # документов и чанков в базе
./rag.sh test
```

Два способа запуска:

- **Из готового комплекта `rag_bundle`** (флешка/диск) — ничего не скачивается, не собирается и
  не индексируется. Раздел ниже.
- **С нуля** — сборка образа, скачивание моделей, индексация. Раздел
  [«Запуск на новом компьютере через Docker»](#запуск-на-новом-компьютере-через-docker).

---

## Быстрый старт из `rag_bundle`

В папке `rag_bundle` — всё для запуска:

| Файл | Что внутри |
|---|---|
| `images.tar.gz` | образы Docker: backend (API + чат), Ollama (LLM), Qdrant (поиск) |
| `rag_model.tar.gz` | проект: код, модели (qwen2.5 7B и 3B, bge-m3, реранкер), документы и готовый индекс |
| `SHA256SUMS` | контрольные суммы для проверки после копирования |
| `README.md` | эта инструкция |

### Что должно быть установлено на компьютере

1. **Docker** — Linux: шаг 2 ниже (`curl -fsSL https://get.docker.com | sudo sh`);
   Windows: Docker Desktop с WSL 2.
2. **Для видеокарты NVIDIA на Linux** — драйвер и NVIDIA Container Toolkit (шаг 3 ниже).
   На Windows с Docker Desktop достаточно обычного драйвера NVIDIA.

Без видеокарты тоже работает, но медленно и только с моделью 3B.

### Запуск

Команды для Linux (на Windows — в терминале WSL; диск D: там виден как `/mnt/d`):

```bash
# 1. Перейти в папку комплекта на флешке/диске
cd "/media/$USER/Big Mini/rag_bundle"        # путь к вашему носителю

# 2. Проверить, что файлы скопировались без ошибок (оба — OK)
sha256sum -c SHA256SUMS

# 3. Загрузить образы в Docker (5–10 минут)
gunzip -c images.tar.gz | docker load

# 4. Распаковать проект в домашнюю папку (~16 ГБ на диске; папку можно потом переименовать)
tar xzf rag_model.tar.gz -C ~
cd ~/rag_model

# 5. Выбрать режим — ОДИН из вариантов:
cp .env.gpu12.example .env                                   # NVIDIA от 12 ГБ (RTX 3060 12 GB и выше): реранкер на GPU
#   (ничего не делать)                                       # NVIDIA 6–8 ГБ: модель 7B, реранкер выключен
#   export COMPOSE_FILE=docker-compose.yml:docker-compose.cpu.yml   # без NVIDIA: всё на CPU, модель 3B

# 6. Запустить
docker compose up -d

# 7. Проверить: documents 9, chunks 921 (как на тестовом наборе)
curl http://localhost:8000/api/v1/health
```

Открыть **http://localhost:8000**. Первый ответ — через 10–30 с (модели загружаются в память),
дальше быстрее. Модель можно выбрать в шапке чата.

После перезагрузки компьютера всё поднимается само. Остановить — `docker compose down`
в папке `~/rag_model`.

Если что-то не так — раздел [«Если что-то не работает»](#если-что-то-не-работает). Как собрать
такой комплект заново — [«Перенос на другой компьютер на флешке»](#перенос-на-другой-компьютер-на-флешке-без-сборки-и-скачивания).

---

## Запуск на новом компьютере через Docker

### 1. Что нужно

| | Минимум | Комфортно |
|---|---|---|
| ОС | Linux (Ubuntu 22.04+) или Windows 10/11 с Docker Desktop (WSL 2) | Linux |
| RAM | 16 ГБ | 32 ГБ |
| Диск | 40 ГБ свободно | |
| GPU | не обязательна (будет медленно, модель 3B) | NVIDIA от 6 ГБ VRAM (модель 7B), от 12 ГБ — с реранкером на GPU ([см. ниже](#видеокарта-от-12-гб-реранкер-на-gpu)) |

Сколько места займёт: образ backend ~12 ГБ (PyTorch + CUDA), модели эмбеддингов ~6.5 ГБ,
LLM 2–5 ГБ на модель.

### 2. Установить Docker

**Linux (Ubuntu):**
```bash
curl -fsSL https://get.docker.com | sudo sh
sudo usermod -aG docker $USER      # затем выйти и войти заново
docker run --rm hello-world        # проверка
```

**Windows:** установить [Docker Desktop](https://www.docker.com/products/docker-desktop/),
в настройках включить «Use the WSL 2 based engine». Команды ниже выполнять в терминале WSL
(Ubuntu) или PowerShell.

### 3. Только для NVIDIA GPU на Linux: драйвер и NVIDIA Container Toolkit

На Windows с Docker Desktop этот шаг не нужен — достаточно обычного драйвера NVIDIA.

```bash
sudo ubuntu-drivers install && sudo reboot
nvidia-smi                                   # должна появиться видеокарта

curl -fsSL https://nvidia.github.io/libnvidia-container/gpgkey \
  | sudo gpg --dearmor -o /usr/share/keyrings/nvidia-container-toolkit-keyring.gpg
curl -s -L https://nvidia.github.io/libnvidia-container/stable/deb/nvidia-container-toolkit.list \
  | sed 's#deb https://#deb [signed-by=/usr/share/keyrings/nvidia-container-toolkit-keyring.gpg] https://#g' \
  | sudo tee /etc/apt/sources.list.d/nvidia-container-toolkit.list
sudo apt update && sudo apt install -y nvidia-container-toolkit
sudo nvidia-ctk runtime configure --runtime=docker
sudo systemctl restart docker

docker run --rm --gpus all ubuntu nvidia-smi # видеокарта видна внутри контейнера
```

### 4. Скопировать проект

Нужна вся папка проекта, включая `storage/verified/` (документы для индексации).
Папки `.venv`, `models`, `storage/qdrant`, `storage/meta`, `storage/chunks` копировать не нужно —
они создаются заново.

```bash
# с машины, где лежит проект (вместо user@host — адрес нового компьютера)
rsync -a --exclude .venv --exclude __pycache__ --exclude models \
      --exclude storage/qdrant --exclude storage/meta --exclude storage/chunks \
      ./ user@host:~/rag_model/
```
Или просто архивом / с флешки. Дальше все команды — в папке проекта на новом компьютере:
```bash
cd ~/rag_model
```

### 5. Выбрать режим

Чтобы не писать файлы compose в каждой команде, задайте их один раз в текущем терминале:

```bash
# есть NVIDIA GPU:
export COMPOSE_FILE=docker-compose.yml

# нет NVIDIA GPU (всё на процессоре, модель 3B):
export COMPOSE_FILE=docker-compose.yml:docker-compose.cpu.yml
```
На Windows в PowerShell: `$env:COMPOSE_FILE="docker-compose.yml;docker-compose.cpu.yml"`
(разделитель — точка с запятой).

### 6. Запустить базу и LLM, скачать модель

```bash
docker compose up -d qdrant ollama

# с GPU:
docker compose exec ollama ollama pull qwen2.5:7b-instruct
# без GPU:
docker compose exec ollama ollama pull qwen2.5:3b-instruct
```

### 7. Собрать backend

```bash
docker compose build backend        # 10–30 минут: скачивается PyTorch с CUDA (~3 ГБ)
```

### 8. Проиндексировать документы

Документы после OCR кладутся в `storage/verified/`: JSON постранично (разные варианты имён полей),
Markdown или текст (`.json`, `.md`, `.txt`), документы Word и RTF (`.doc`, `.docx`, `.rtf`, `.odt`) —
формат определяется автоматически, см. `backend/app/loader.py`.
Рисунки из JSON OCR (`page.figures`: подпись и PNG — `image_path` относительно папки JSON или
data URI в `image`) индексируются отдельными фрагментами; картинки — в `storage/figures`, чат
показывает их под ответом. Папку `<имя JSON>/` с картинками кладите рядом с JSON.
Word конвертируется через LibreOffice (есть в образе backend): номера пунктов и таблицы сохраняются,
но страниц у таких файлов нет — все фрагменты получают стр. 1.

Backend работает с `HF_HUB_OFFLINE=1`: модели bge-m3 и реранкера берутся только из `models/hf`.
Если папка пустая (первая установка), запустите первую индексацию с `HF_HUB_OFFLINE=0` —
модели (~6.5 ГБ) скачаются в `models/hf`, дальше интернет не нужен.

```bash
# эмбеддинги на CPU (по умолчанию; для видеокарт 6–8 ГБ — только так)
HF_HUB_OFFLINE=0 docker compose up -d inference
docker compose run --rm backend ingest storage/verified/

# видеокарта от 12 ГБ: эмбеддинги на GPU рядом с LLM.
# На 6–8 ГБ так нельзя: индексация вызывает LLM для реквизитов, она занимает видеокарту → CUDA out of memory
RAG_EMBED_DEVICE=cuda:0 HF_HUB_OFFLINE=0 docker compose up -d inference
docker compose run --rm backend ingest storage/verified/
```
В конце должно быть `Готово: N файлов, ошибок 0`. Повторный запуск инкрементальный: неизменённые
фрагменты не пересчитываются. Новые документы — положить JSON в `storage/verified/` и запустить снова.

### 9. Запустить чат

Если видеокарта от 12 ГБ — перед этим шагом включите профиль с реранкером на GPU:
`cp .env.gpu12.example .env` (подробности — [ниже](#видеокарта-от-12-гб-реранкер-на-gpu)).

```bash
docker compose up -d backend
curl http://localhost:8000/api/v1/health   # {"documents": N, "chunks": M, "llm_model": ...}
```
Открыть в браузере **http://localhost:8000**. С другого компьютера в той же сети —
`http://<IP-компьютера>:8000`.

Первый ответ после простоя приходит через 10–20 с (модель загружается в память).
Без GPU ответ на вопрос по документам занимает 1–3 минуты.

### Проверка

Спросите «Привет» (ответ без поиска), затем вопрос по одному из документов — справа должны
появиться источники. Демо интерфейса без модели: http://localhost:8000/?mock=1

---

## Перенос на другой компьютер на флешке (без сборки и скачивания)

Готовый комплект — образы Docker, скачанные модели и уже проиндексированные документы — переносится
целиком: на новом компьютере ничего не скачивается, не собирается и не индексируется.
**Docker на новом компьютере всё равно нужен** (и для видеокарты — драйвер NVIDIA и
NVIDIA Container Toolkit, шаги 2–3).

### Что в комплекте (`~/rag_bundle` на сервере)

| Файл | Что внутри | Размер |
|---|---|---|
| `images.tar.gz` | образы `rag_model-backend`, `ollama/ollama:0.9.0`, `qdrant/qdrant:v1.13.4` | 5.8 ГБ |
| `rag_model.tar.gz` | проект: код, `storage/` (документы, карточки, индекс Qdrant), `models/` (LLM 7B и 3B, bge-m3, реранкер) | 10.5 ГБ |
| `SHA256SUMS` | контрольные суммы | |
| `README.md` | эта инструкция | |

Флешка — **от 32 ГБ, файловая система exFAT или NTFS**. На FAT32 файл не может быть больше
4 ГБ — либо отформатировать в exFAT (стирает всё), либо разрезать архивы на части:
`split -b 3900M images.tar.gz images.tar.gz.part_` (и так же `rag_model.tar.gz`), а на новом
компьютере склеить: `cat images.tar.gz.part_* > images.tar.gz`.

### 1. Собрать комплект на сервере

```bash
ssh gpu
mkdir -p ~/rag_bundle && cd ~
docker save rag_model-go-backend:latest rag_model-inference:latest ollama/ollama:0.9.0 qdrant/qdrant:v1.13.4 | pigz > rag_bundle/images.tar.gz
tar --exclude='rag_model/models/ollama/id_ed25519*' --exclude='*/__pycache__' --exclude='rag_model/.env' \
    -cf - rag_model | pigz > rag_bundle/rag_model.tar.gz
cp rag_model/README.md rag_bundle/ && (cd rag_bundle && sha256sum *.tar.gz > SHA256SUMS)
```
(`pigz` — многопоточный gzip; без него — `gzip`, просто дольше. Ключ `id_ed25519` Ollama
не копируем — на новом месте создастся свой.)

Скопировать на флешку: вставить её в сервер (`cp -r ~/rag_bundle /media/$USER/<флешка>/`)
или забрать на ноутбук: `scp -r gpu:~/rag_bundle .`

### 2. Развернуть на новом компьютере

См. [«Быстрый старт из `rag_bundle`»](#быстрый-старт-из-rag_bundle) в начале README.

Проверено на сервере: архивы проходят `sha256sum -c`, образы загружаются, проект из распакованной
в другую папку копии поднимается без сборки и видит все документы и индекс; модели эмбеддингов
и реранкера загружаются из `models/hf` без доступа к интернету.

### Ограничения

- После изменения кода образ нужно пересобрать (`docker compose build backend`) — для этого
  нужен интернет (скачиваются Python-пакеты). Без интернета можно собрать на сервере и перенести
  только `images.tar.gz` заново.
- Новые документы индексируются на месте без интернета (шаг 8): модели уже в комплекте.
- Docker без интернета на Linux ставится из `.deb`-пакетов: скачать заранее
  `containerd.io`, `docker-ce`, `docker-ce-cli`, `docker-buildx-plugin`, `docker-compose-plugin`
  с https://download.docker.com/linux/ubuntu/dists/<версия>/pool/stable/amd64/ и
  `sudo dpkg -i *.deb`. На Windows — установщик Docker Desktop.

---

## Видеокарта от 12 ГБ: реранкер на GPU

На 6 ГБ видеопамяти помещается только LLM, поэтому по умолчанию эмбеддинг запроса считается
на CPU, а реранкер выключен. На карте от 12 ГБ (RTX 3060 12 GB, 4070, 3090 …) всё помещается
вместе — включите профиль:

```bash
cp .env.gpu12.example .env
docker compose up -d backend          # пересоздаст контейнер с новыми настройками
```

Что делает профиль (`.env` подхватывается автоматически: и для подстановки в compose,
и как переменные окружения контейнера backend):

| Переменная | Значение | Зачем |
|---|---|---|
| `RAG_EMBED_DEVICE` | `cuda:0` | bge-m3 и реранкер работают на видеокарте |
| `RAG_USE_RERANKER` | `true` | переранжирование кандидатов кросс-энкодером bge-reranker-v2-m3 |
| `RAG_RERANK_CANDIDATES` | `20` | сколько лучших кандидатов гибридного поиска переранжировать |
| `RAG_RERANK_MAX_LENGTH` | `1024` | обрезка фрагмента для реранкера, токенов |

Бюджет видеопамяти: qwen2.5:7b с контекстом 12k ≈ 5.5 ГБ, bge-m3 + реранкер в процессе backend
≈ 2.9 ГБ (замерено) — около 8.5 ГБ из 12.

**Проверка.** Задайте в чате любой вопрос по документам (модели эмбеддингов загружаются
на GPU при первом запросе, он будет на 10–20 с дольше), затем:

```bash
nvidia-smi                                   # процессы ollama (~5.5 ГБ) и python3.12 (~2.9 ГБ)
docker compose exec ollama ollama ps         # PROCESSOR: 100% GPU
docker compose exec backend rag eval   # sec_avg ≈ 0.1–1 с на поиск
```

Эффект на наборе вопросов (29 шт.): с реранкером hit@1 0.83 и MRR 0.90 против 0.66 и 0.79 без него;
hit@5 в обоих случаях 1.0. Время поиска с реранкером на GPU ≈ 1 с (на CPU — 50–240 с, поэтому
на CPU его не включайте).

**Если не хватает памяти** (`CUDA out of memory` в `docker compose logs backend` или в
`ollama ps` появился процент CPU): уменьшите `RAG_RERANK_CANDIDATES` до 12 и
`RAG_RERANK_MAX_LENGTH` до 512, либо `OLLAMA_CONTEXT_LENGTH=8192`.

**Индексация** при работающем backend: видеопамять уже занята LLM и моделями backend, поэтому
перед индексацией выгрузите LLM (она загрузится обратно при следующем вопросе):

```bash
docker compose exec ollama ollama stop qwen2.5:7b-instruct
docker compose run --rm backend ingest storage/verified/
```
(`RAG_EMBED_DEVICE=cuda:0` уже задан в `.env`.)

**Модель крупнее.** В 12 ГБ помещается и `qwen2.5:14b-instruct` (~9 ГБ с контекстом), но тогда
реранкеру и эмбеддингам места на GPU не останется — оставьте их на CPU с выключенным реранкером
(без `.env`). Что лучше для ваших документов — покажет `rag eval --answers --model ...`.

---

## Повседневные команды

```bash
docker compose ps                         # что запущено
docker compose logs -f backend            # логи (Ctrl+C — выйти)
docker compose restart backend            # перезапуск после правок настроек
docker compose down                       # остановить всё (данные сохраняются)
docker compose up -d                      # запустить всё снова
docker compose build backend && docker compose up -d backend   # после изменения кода
```

После перезагрузки компьютера контейнеры поднимаются сами (`restart: unless-stopped`).
Данные лежат в папках проекта: `storage/` (документы, карточки, индекс), `models/` (модели).

## Если что-то не работает

| Симптом | Что делать |
|---|---|
| `permission denied ... docker.sock` | `sudo usermod -aG docker $USER`, выйти и войти заново |
| `could not select device driver "" with capabilities: [[gpu]]` | не установлен NVIDIA Container Toolkit (шаг 3) или нет GPU — используйте `docker-compose.cpu.yml` |
| `health` показывает `"documents": 0` | не выполнена индексация (шаг 8) |
| Ответ «не найдено» / ошибка модели | `docker compose exec ollama ollama list` — скачана ли модель из `RAG_LLM_MODEL` |
| Очень медленные ответы | `docker compose exec ollama ollama ps`: колонка PROCESSOR должна быть `100% GPU`; если много CPU — модель не помещается в VRAM, возьмите 3B |
| Порт 8000 занят | в `docker-compose.yml` поменять `"8000:8000"` на, например, `"8080:8000"` |

## Настройки

Переменные окружения `RAG_*` (все — в `backend/app/config.py`). Задаются в файле `.env` рядом
с `docker-compose.yml` (после правки — `docker compose up -d backend`) или прямо в команде
(`RAG_LLM_MODEL=... docker compose up -d backend`).

| Переменная | По умолчанию | Зачем |
|---|---|---|
| `RAG_LLM_MODEL` | `qwen2.5:7b-instruct` (CPU: `3b`) | модель чата; должна быть скачана в Ollama |
| `RAG_NO_BORDERS_FIOS` | `[]` | JSON-массив полных ФИО с доступом к общим вопросам; пример в `.env.access.example` |
| `RAG_FIO_ENCRYPTION_KEY` | не задан | общий случайный ключ в закрытой константе 1С и backend; без ключа доступен лишь гостевой режим |
| `RAG_FIO_TOKEN_TTL_SECONDS` | `300` | срок действия зашифрованного идентификатора в секундах |
| `RAG_USE_RERANKER` | `false` | переранжирование результатов; включать только на GPU вместе с `RAG_EMBED_DEVICE=cuda:0` |
| `RAG_EMBED_DEVICE` | `cpu` | `cuda:0` — эмбеддинги и реранкер на GPU |
| `RAG_RERANK_CANDIDATES` | `12` | сколько кандидатов переранжировать |
| `RAG_RERANK_MAX_LENGTH` | `512` | обрезка фрагмента для реранкера, токенов |
| `RAG_AGENT_CONTEXT_CHARS` | `16000` | сколько текста источников отдаётся модели |
| `OLLAMA_CONTEXT_LENGTH` | `12288` | контекст Ollama; при 4096 (умолчание Ollama) промпт обрезается |

Порты Qdrant (6333) и Ollama (11434) открыты только на `127.0.0.1` — снаружи доступен лишь чат.

Сервер 1С передаёт `messages`, необязательное `model` и заголовок `X-Employee-Identity`:
зашифрованный встроенным ZIP AES-256 пакет с ФИО, временем и отпечатком тела запроса.
После проверки и расшифровки ФИО из `RAG_NO_BORDERS_FIOS` включает `prompt_no_borders`.
Открытое `fio` расширенный доступ не даёт; веб-чат остаётся гостевым.
На сервере 1С внешние скрипты не запускаются: используются два общих модуля и закрытая константа.
[Настройка бэкенда и контракт зашифрованного идентификатора](backend/README-access.md).
После обновления зависимостей пересоберите backend; изменение ключа/списка в `.env`
требует пересоздания контейнера, но не пересборки.

## Оценка качества

В `backend/eval/questions.jsonl` есть вопрос к вымышленному примеру.
Сначала загрузите пример командой `./rag.sh add examples/demo_policy.json`.

```bash
docker compose exec backend rag eval                        # поиск: hit@1, hit@5, MRR
docker compose exec backend rag eval --answers --model qwen2.5:3b-instruct \
       --out storage/eval/answers_3b.json                             # + ответы агента
```

## Разработка без Docker

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python -m pytest -q
```

Структура: `backend/app/b1_core` (модели, нормализация, идентификаторы), `b4_extract` (реквизиты:
regex → LLM), `b5_chunking` (пункты, таблицы, балансировка), `rag` (эмбеддинги, Qdrant, агент),
`backend/go` (Go API), `frontend/` (Vue без сборки, см. `frontend/README.md`).
