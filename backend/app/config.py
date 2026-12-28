from functools import lru_cache
from pathlib import Path

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT_DIR = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=ROOT_DIR / ".env", env_prefix="RAG_", extra="ignore")

    storage_dir: Path = ROOT_DIR / "storage"

    # Полные ФИО с доступом к общим вопросам. RAG_NO_BORDERS_FIOS — JSON-массив в .env.
    no_borders_fios: list[str] = Field(default_factory=list)
    # Ключ есть только на сервере 1С и backend; без ключа доступен лишь режим документов.
    fio_encryption_key: SecretStr | None = None
    fio_token_ttl_seconds: int = Field(default=300, ge=1, le=3600)

    # Вход в веб-чат по коду из письма. SMTP должен поддерживать TLS.
    auth_email_domains: list[str] = Field(default_factory=lambda: ["outlook.com"])
    auth_code_secret: SecretStr | None = None
    auth_cookie_secure: bool = True
    # Необязательное создание первого администратора; существующий пароль не перезаписывается.
    admin_username: str = "admin"
    admin_password: SecretStr | None = None
    smtp_host: str = ""
    smtp_port: int = Field(default=587, ge=1, le=65535)
    smtp_implicit_tls: bool = False
    smtp_from: str = ""
    smtp_username: str = ""
    smtp_password: SecretStr | None = None

    # LLM (OpenAI-совместимый API: Ollama / vLLM / llama-server)
    llm_base_url: str = "http://localhost:11434/v1"
    llm_api_key: str = "ollama"
    llm_model: str = "qwen2.5:7b-instruct"
    llm_extract_model: str | None = None  # модель для извлечения реквизитов; по умолчанию = llm_model
    llm_grounding_model: str | None = None  # проверка цитат; по умолчанию = выбранная модель чата
    llm_grounding_base_url: str | None = None  # отдельный OpenAI-совместимый сервер проверки
    llm_use_for_meta: bool = True
    llm_timeout: float = 120.0
    # Брать ли прокси из окружения (HTTP(S)_PROXY/ALL_PROXY). Для локальной LLM — нет.
    llm_trust_env: bool = False
    # Размышления моделей вроде qwen3 (поле reasoning, в чате не видно): "none" — выключить.
    # На qwen3:14b размышление ~1000 токенов на каждый шаг агента. None — не передавать.
    llm_reasoning_effort: str | None = None

    @property
    def llm_extra_body(self) -> dict:
        return {"reasoning_effort": self.llm_reasoning_effort} if self.llm_reasoning_effort else {}

    # Эмбеддинги и реранкер
    embed_model: str = "BAAI/bge-m3"
    rerank_model: str = "BAAI/bge-reranker-v2-m3"
    use_reranker: bool = True
    # На CPU реранкер — самая дорогая часть запроса (~2 с на пару при 1024 токенах):
    # переранжируем только лучшие кандидаты RRF и обрезаем их.
    rerank_candidates: int = 12
    rerank_max_length: int = 512
    embed_device: str | None = None  # "cuda:0" / "cpu"; None — автоопределение
    embed_batch_size: int = 16

    # Загрузка: сколько документов готовится одновременно (чтение, реквизиты через LLM, нарезка).
    # None — как llm_parallel: главное время — LLM, а на слабой машине (Ollama берёт один запрос,
    # эмбеддинги на CPU) лишние потоки только мешают друг другу (замер: 605 с → 659 с на 5 документах)
    ingest_workers: int | None = None
    # Сколько запросов к LLM за реквизитами идёт одновременно — столько, сколько Ollama обрабатывает
    # сразу (docker-compose передаёт сюда OLLAMA_NUM_PARALLEL). Больше — запросы ждут в очереди Ollama
    # дольше llm_timeout, и документ остаётся без реквизитов.
    llm_parallel: int = 1

    # Qdrant
    qdrant_url: str = "http://localhost:6333"
    qdrant_collection: str = "chunks"

    # Чанкинг (Ф6)
    chunk_target: int = 2000
    chunk_hard_limit: int = 8000
    # Часть большой таблицы (шапка и текущая группа повторяются в каждой части); None — chunk_hard_limit.
    # 3000 — по замерам 2000–8000 на вопросах по таблицам и .doc (bench/tables/results/llm.md)
    chunk_table_limit: int | None = 3000
    directory_mode: bool = False  # явно выбранный справочник: нераспознанные таблицы — по одной строке
    title_limit: int = 512

    # Поиск и агент
    retrieve_candidates: int = 30
    retrieve_top_k: int = 6
    agent_max_steps: int = 4
    agent_direct_search: bool = False
    agent_direct_max_completion_tokens: int = Field(default=384, ge=64)
    # Сохранено для совместимости конфигурации. В режиме документов поиск обязателен,
    # а при расширенном доступе модель вызывает его для вопросов о внутренних сведениях.
    agent_force_search: bool = True
    # ~2.5 символа кириллицы на токен Qwen: 16000 символов ≈ 6.5k токенов — с системным промптом,
    # инструментами и ответом укладывается в контекст Ollama 12k (OLLAMA_CONTEXT_LENGTH)
    agent_context_chars: int = 16000
    history_messages: int = 10

    @property
    def ingest_threads(self) -> int:
        return max(1, self.ingest_workers or self.llm_parallel)

    @property
    def verified_dir(self) -> Path:
        return self.storage_dir / "verified"

    @property
    def meta_dir(self) -> Path:
        return self.storage_dir / "meta"

    @property
    def chunks_dir(self) -> Path:
        return self.storage_dir / "chunks"

    @property
    def figures_dir(self) -> Path:
        """Картинки рисунков: figures/<документ>/<id рисунка>.png (app/figures.py)."""
        return self.storage_dir / "figures"


@lru_cache
def get_settings() -> Settings:
    return Settings()
