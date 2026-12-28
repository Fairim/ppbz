package rag

import (
	"bufio"
	"encoding/json"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"time"
)

type Config struct {
	Storage, Frontend, Address                                                                 string
	LLMURL, LLMKey, Model, ExtractModel, GroundingModel, GroundingURL, Reasoning               string
	QdrantURL, Collection, InferenceURL                                                        string
	EmbedBatch, TopK, Candidates, RerankCandidates, Steps, ContextChars, History, DirectTokens int
	ChunkTarget, ChunkLimit, TableLimit, Workers, TitleLimit, LLMParallel                      int
	Timeout                                                                                    time.Duration
	Rerank, Direct, UseMeta, Directory, TrustEnv                                               bool
	CookieSecure                                                                               bool
	FIOKey                                                                                     string
	OneCURL, OneCUser, OneCPassword                                                            string
	FIOTTL                                                                                     int
	AllowedFIOs, EmailDomains                                                                  []string
	CodeSecret, SMTPHost, SMTPFrom, SMTPUser, SMTPPassword, AdminUser, AdminPassword           string
	SMTPPort                                                                                   int
	SMTPImplicitTLS                                                                            bool
}

func LoadConfig() Config {
	// The container exports the same RAG_* variables as the original service.
	if f, err := os.Open(".env"); err == nil {
		defer f.Close()
		scanner := bufio.NewScanner(f)
		for scanner.Scan() {
			line := strings.TrimSpace(scanner.Text())
			if strings.HasPrefix(line, "#") {
				continue
			}
			key, value, ok := strings.Cut(strings.TrimPrefix(line, "export "), "=")
			key = strings.TrimSpace(key)
			if ok {
				if _, exists := os.LookupEnv(key); !exists {
					os.Setenv(key, strings.Trim(strings.TrimSpace(value), "\"'"))
				}
			}
		}
	}
	s := func(key, fallback string) string {
		if value, ok := os.LookupEnv("RAG_" + key); ok {
			return value
		}
		return fallback
	}
	i := func(key string, fallback int) int {
		value, err := strconv.Atoi(s(key, ""))
		if err != nil || value < 1 {
			return fallback
		}
		return value
	}
	b := func(key string, fallback bool) bool {
		value, err := strconv.ParseBool(s(key, ""))
		if err != nil {
			return fallback
		}
		return value
	}
	list := func(key string, fallback []string) []string {
		var values []string
		if json.Unmarshal([]byte(s(key, "")), &values) != nil {
			return fallback
		}
		return values
	}
	timeout, err := strconv.ParseFloat(s("LLM_TIMEOUT", "120"), 64)
	if err != nil || timeout <= 0 {
		timeout = 120
	}
	model := s("LLM_MODEL", "qwen2.5:7b-instruct")
	return Config{
		Storage: s("STORAGE_DIR", "storage"), Frontend: s("FRONTEND_DIR", "frontend"), Address: s("ADDRESS", ":8000"),
		LLMURL: s("LLM_BASE_URL", "http://localhost:11434/v1"), LLMKey: s("LLM_API_KEY", "ollama"), Model: model,
		ExtractModel: s("LLM_EXTRACT_MODEL", model), GroundingModel: s("LLM_GROUNDING_MODEL", ""), GroundingURL: s("LLM_GROUNDING_BASE_URL", ""), Reasoning: s("LLM_REASONING_EFFORT", ""),
		QdrantURL: s("QDRANT_URL", "http://localhost:6333"), Collection: s("QDRANT_COLLECTION", "chunks"), InferenceURL: s("INFERENCE_URL", "http://localhost:8081"),
		EmbedBatch: i("EMBED_BATCH_SIZE", 16), TopK: i("RETRIEVE_TOP_K", 6), Candidates: i("RETRIEVE_CANDIDATES", 30), RerankCandidates: i("RERANK_CANDIDATES", 12), Steps: max(0, intValue(s("AGENT_MAX_STEPS", "4"), 4)), ContextChars: i("AGENT_CONTEXT_CHARS", 16000), History: i("HISTORY_MESSAGES", 10), DirectTokens: i("AGENT_DIRECT_MAX_COMPLETION_TOKENS", 384),
		ChunkTarget: i("CHUNK_TARGET", 2000), ChunkLimit: i("CHUNK_HARD_LIMIT", 8000), TableLimit: i("CHUNK_TABLE_LIMIT", 3000), Workers: i("INGEST_WORKERS", i("LLM_PARALLEL", 1)), LLMParallel: i("LLM_PARALLEL", 1), TitleLimit: i("TITLE_LIMIT", 512),
		Timeout: time.Duration(timeout * float64(time.Second)), Rerank: b("USE_RERANKER", true), Direct: b("AGENT_DIRECT_SEARCH", false), UseMeta: b("LLM_USE_FOR_META", true), Directory: b("DIRECTORY_MODE", false), TrustEnv: b("LLM_TRUST_ENV", false), CookieSecure: b("AUTH_COOKIE_SECURE", true),
		OneCURL: s("ONEC_URL", ""), OneCUser: s("ONEC_USER", ""), OneCPassword: s("ONEC_PASSWORD", ""),
		FIOKey: s("FIO_ENCRYPTION_KEY", ""), FIOTTL: i("FIO_TOKEN_TTL_SECONDS", 300), AllowedFIOs: list("NO_BORDERS_FIOS", nil), EmailDomains: list("AUTH_EMAIL_DOMAINS", []string{"outlook.com"}),
		CodeSecret: s("AUTH_CODE_SECRET", ""), SMTPHost: s("SMTP_HOST", ""), SMTPFrom: s("SMTP_FROM", ""), SMTPUser: s("SMTP_USERNAME", ""), SMTPPassword: s("SMTP_PASSWORD", ""), SMTPPort: i("SMTP_PORT", 587), SMTPImplicitTLS: b("SMTP_IMPLICIT_TLS", false), AdminUser: s("ADMIN_USERNAME", "admin"), AdminPassword: s("ADMIN_PASSWORD", ""),
	}
}
func (c Config) Dir(name string) string { return filepath.Join(c.Storage, name) }
