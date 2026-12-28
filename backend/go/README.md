# Бэкенд RAG на Go

Ветка `llm-tables-go` запускает Go-сервис на порту 8000. Его обычные точки входа — `rag`, `./rag.sh` и Docker Compose. Веб-интерфейс использует прежний API `/api/v1` и SSE.

```mermaid
flowchart LR
    UI[Веб-интерфейс / 1С] --> Go[Go RAG :8000]
    Go --> DB[(SQLite: учётные записи, сессии)]
    Go --> Storage[(storage: проверенные документы, карточки, чанки, рисунки)]
    Go --> Q[Qdrant: dense + sparse, RRF]
    Go --> LLM[Ollama / vLLM / SGLang]
    Go --> ML[Сервис инференса: BGE-M3, BGE reranker]
```

Go отвечает за HTTP API, выбор режима доступа, агентный цикл, проверку ответов по источникам, поиск, загрузку документов и обновление индекса. Инференс моделей BGE-M3 выполняется в отдельном сервисе `inference` через FlagEmbedding. Это позволяет использовать прежние веса в `models/hf` и существующую коллекцию Qdrant с векторами `dense` (1024 измерения) и `sparse`.

## Запуск

```bash
# Из корня репозитория
./rag.sh up
# Или без NVIDIA GPU
COMPOSE_FILE=docker-compose.yml:docker-compose.cpu.yml ./rag.sh up
```

В Compose у этой ветки имя проекта `rag_model_go`, образ API `rag_model-go-backend:latest`. Для запуска с теми же портами и данными остановите старый экземпляр RAG. Для параллельной проверки используйте отдельные порты, каталог storage и коллекцию Qdrant. Сборка API поддерживает Linux AMD64 и ARM64, с системной библиотекой C для SQLite.

Настройки приложения читаются из прежних `RAG_*` переменных окружения. `RAG_INFERENCE_URL` задаёт HTTP-адрес сервиса инференса (в Compose `http://inference:8081`). Настройки устройства и моделей BGE (`RAG_EMBED_DEVICE`, `RAG_EMBED_MODEL`, `RAG_EMBED_BATCH_SIZE`, `RAG_RERANK_MODEL`, `RAG_RERANK_MAX_LENGTH`, `HF_HUB_OFFLINE`) применяются в контейнере `inference`.

## Команды

| Назначение | Команда |
|---|---|
| Загрузка документов | `./rag.sh add storage/verified/` |
| Импорт проверенного OCR | `./rag.sh from-ocr /path/to/ocr/project` |
| Чанкинг без LLM и Qdrant | `docker compose run --rm --no-deps backend ingest --no-llm --no-index storage/verified/` |
| Создание администратора | `docker compose exec backend rag create-admin --username admin` |
| Генерация ключа 1С | `docker compose run --rm --no-deps backend keygen` |
| Шифрование запроса 1С (AES-GCM v1) | `rag encrypt --input request.json --output encrypted.json` |
| Одиночный запрос | `docker compose exec backend rag ask 'Каков срок оформления?'` |
| Оценка поиска | `docker compose exec backend rag eval` |
| Оценка ответов | `docker compose exec backend rag eval --answers --out storage/eval/go.json` |
| Проверка таблиц и рисунков | `docker compose exec backend rag eval-objects --tools` |
| Замер времени ответов | `docker compose exec backend rag profile-latency --questions backend/eval/questions.jsonl --repeat 3` |
| Тесты | `./rag.sh test` |

Файлы SQLite `storage/security/users.sqlite3`, `email_auth.sqlite3`, `fio_tokens.sqlite3` используют совместимые схемы и хеши. Карточки документов, чанки и PNG также читаются из существующих каталогов storage. Перед пересозданием индекса (`--reindex`) убедитесь, что выбрана нужная коллекция.

## Локальная разработка

Требуются Go 1.25 и C-компилятор (CGO для SQLite), для чтения Word/RTF — LibreOffice.

```bash
cd backend/go
go test ./...
go test -race ./...
go build -o /tmp/rag ./cmd/rag
cd ../..
RAG_ADDRESS=:8000 /tmp/rag serve
```

Для локальной разработки внешние зависимости задаются `RAG_QDRANT_URL`, `RAG_LLM_BASE_URL` и `RAG_INFERENCE_URL`. Проверка HTTP/SSE и транзакций SQLite выполняется через тесты Go с подставными ответами модельных сервисов. Для оценки качества на реальном корпусе нужны запущенные Qdrant, LLM и inference с весами.

Python-реализация `backend/app` и прежние pytest/офлайн-патчи оставлены в репозитории для сравнения и работы с предыдущей веткой. Они не включены в образ Go API. Форматы отчётов экспериментальных команд Go могут отличаться от прежних Python eval-скриптов.
