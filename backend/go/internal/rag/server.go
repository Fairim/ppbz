package rag

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"net"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"unicode/utf8"
)

type Server struct {
	Config  Config
	Auth    *Auth
	Catalog *Catalog
	Index   *Index
	Agent   *Agent
}

func NewServer(cfg Config) (*Server, error) {
	auth, err := NewAuth(cfg)
	if err != nil {
		return nil, err
	}
	catalog, err := NewCatalog(cfg.Dir("meta"))
	if err != nil {
		auth.Close()
		return nil, err
	}
	index := NewIndex(cfg)
	return &Server{cfg, auth, catalog, index, NewAgent(cfg, index, catalog)}, nil
}
func jsonResponse(w http.ResponseWriter, status int, data any) {
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.WriteHeader(status)
	if err := json.NewEncoder(w).Encode(data); err != nil {
		log.Printf("write json: %v", err)
	}
}
func respondError(w http.ResponseWriter, err error) {
	var e *apiError
	if errors.As(err, &e) {
		jsonResponse(w, e.status, M{"detail": e.detail})
		return
	}
	log.Printf("request failed: %T", err)
	jsonResponse(w, 503, M{"detail": "Сервис временно недоступен. Попробуйте позже."})
}
func decode(w http.ResponseWriter, r *http.Request, value any) error {
	d := json.NewDecoder(http.MaxBytesReader(w, r.Body, 8<<20))
	if err := d.Decode(value); err != nil {
		return fail(422, "Неверный формат запроса")
	}
	var extra any
	if d.Decode(&extra) != io.EOF {
		return fail(422, "Неверный формат запроса")
	}
	return nil
}
func cookie(r *http.Request, name string) string {
	c, err := r.Cookie(name)
	if err != nil {
		return ""
	}
	return c.Value
}
func (s *Server) setCookie(w http.ResponseWriter, name, value string) {
	age := sessionTTL
	if value == "" {
		age = -1
	}
	http.SetCookie(w, &http.Cookie{Name: name, Value: value, Path: "/", MaxAge: age, HttpOnly: true, Secure: s.Config.CookieSecure, SameSite: http.SameSiteStrictMode})
}
func protectOrigin(w http.ResponseWriter, r *http.Request) error {
	w.Header().Set("Cache-Control", "no-store")
	if r.Method == "GET" || r.Method == "HEAD" || r.Method == "OPTIONS" {
		return nil
	}
	if r.Header.Get("Sec-Fetch-Site") == "cross-site" {
		return fail(403, "Запрос должен быть отправлен с этого сайта.")
	}
	if origin := r.Header.Get("Origin"); origin != "" {
		u, err := url.Parse(origin)
		scheme := "http"
		if r.TLS != nil {
			scheme = "https"
		}
		if err != nil || u.Scheme != scheme || !strings.EqualFold(u.Host, r.Host) {
			return fail(403, "Запрос должен быть отправлен с этого сайта.")
		}
	}
	return nil
}
func ipAddress(r *http.Request) string {
	host, _, err := net.SplitHostPort(r.RemoteAddr)
	if err != nil {
		return r.RemoteAddr
	}
	return host
}
func validateInputPass(p string) error {
	n := utf8.RuneCountInString(p)
	if n < 1 || n > 128 {
		return fail(400, "Пароль должен содержать от 1 до 128 символов.")
	}
	return nil
}
func (s *Server) Handler() http.Handler {
	mux := http.NewServeMux()
	route := func(pattern string, handler func(http.ResponseWriter, *http.Request) error) {
		mux.HandleFunc(pattern, func(w http.ResponseWriter, r *http.Request) {
			if err := handler(w, r); err != nil {
				respondError(w, err)
			}
		})
	}
	authRoute := func(pattern string, handler func(http.ResponseWriter, *http.Request) error) {
		route(pattern, func(w http.ResponseWriter, r *http.Request) error {
			if err := protectOrigin(w, r); err != nil {
				return err
			}
			return handler(w, r)
		})
	}
	route("GET /api/v1/health", func(w http.ResponseWriter, r *http.Request) error {
		count, _ := s.Index.Count(r.Context())
		jsonResponse(w, 200, M{"documents": s.Catalog.Count(), "chunks": count, "llm_model": s.Config.Model})
		return nil
	})
	route("GET /api/v1/models", func(w http.ResponseWriter, r *http.Request) error {
		jsonResponse(w, 200, M{"default": s.Config.Model, "models": s.Agent.Models(r.Context())})
		return nil
	})
	route("GET /api/v1/documents", func(w http.ResponseWriter, r *http.Request) error {
		limit := 200
		if raw := r.URL.Query().Get("limit"); raw != "" {
			n, err := strconv.Atoi(raw)
			if err != nil || n < 0 {
				return fail(422, "Неверный limit")
			}
			limit = n
		}
		jsonResponse(w, 200, s.Catalog.Find(M{"doc_type": r.URL.Query().Get("doc_type")}, limit))
		return nil
	})
	route("GET /api/v1/documents/{id}", func(w http.ResponseWriter, r *http.Request) error {
		doc, ok := s.Catalog.Get(r.PathValue("id"))
		if !ok {
			return fail(404, "Документ не найден")
		}
		jsonResponse(w, 200, doc)
		return nil
	})
	route("GET /api/v1/documents/{id}/chunks", func(w http.ResponseWriter, r *http.Request) error {
		chunks, err := s.Index.Chunks(r.Context(), r.PathValue("id"))
		if err != nil {
			return err
		}
		if len(chunks) == 0 {
			return fail(404, "Чанки документа не найдены")
		}
		jsonResponse(w, 200, chunks)
		return nil
	})
	route("GET /api/v1/figures/{key}/{figure}", s.figure)
	route("POST /api/v1/catalog/reload", func(w http.ResponseWriter, r *http.Request) error {
		if err := s.Catalog.Reload(); err != nil {
			return err
		}
		jsonResponse(w, 200, M{"documents": s.Catalog.Count()})
		return nil
	})
	route("POST /api/v1/chat", s.chat)
	authRoute("POST /api/v1/auth/login", s.accountLogin)
	authRoute("POST /api/v1/auth/password", s.changePassword)
	authRoute("POST /api/v1/auth/start", s.emailStart)
	authRoute("POST /api/v1/auth/verify", s.emailVerify)
	authRoute("GET /api/v1/auth/session", s.session)
	authRoute("POST /api/v1/auth/logout", s.logout)
	authRoute("GET /api/v1/admin/users", func(w http.ResponseWriter, r *http.Request) error {
		users, err := s.Auth.ListUsers(cookie(r, accountCookie))
		if err != nil {
			return err
		}
		jsonResponse(w, 200, M{"users": users})
		return nil
	})
	authRoute("POST /api/v1/admin/users", func(w http.ResponseWriter, r *http.Request) error {
		var req struct {
			Username string
			Password *string
		}
		if err := decode(w, r, &req); err != nil {
			return err
		}
		result, err := s.Auth.CreateUser(cookie(r, accountCookie), req.Username, req.Password)
		if err != nil {
			return err
		}
		jsonResponse(w, 201, result)
		return nil
	})
	manage := func(w http.ResponseWriter, r *http.Request) error {
		id, err := strconv.ParseInt(r.PathValue("id"), 10, 64)
		if err != nil {
			return fail(422, "Неверный id")
		}
		result, err := s.Auth.ManageUser(cookie(r, accountCookie), id, r.Method == "DELETE")
		if err != nil {
			return err
		}
		jsonResponse(w, 200, result)
		return nil
	}
	authRoute("POST /api/v1/admin/users/{id}/password", manage)
	authRoute("DELETE /api/v1/admin/users/{id}", manage)
	mux.HandleFunc("/api/", func(w http.ResponseWriter, r *http.Request) { jsonResponse(w, 404, M{"detail": "Not Found"}) })
	fs := http.FileServer(http.Dir(s.Config.Frontend))
	mux.HandleFunc("/", func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Cache-Control", "no-cache")
		local := filepath.Join(s.Config.Frontend, filepath.FromSlash(strings.TrimPrefix(r.URL.Path, "/")))
		if info, err := os.Stat(local); err == nil && info.IsDir() {
			if _, err = os.Stat(filepath.Join(local, "index.html")); err != nil {
				http.NotFound(w, r)
				return
			}
		}
		fs.ServeHTTP(w, r)
	})
	return mux
}

var figureKeyRX = regexp.MustCompile(`^[0-9a-f]{16,64}$`)
var figureIDRX = regexp.MustCompile(`^[\pL0-9_-]{1,64}\.png$`)

func (s *Server) figure(w http.ResponseWriter, r *http.Request) error {
	key, id := r.PathValue("key"), r.PathValue("figure")
	if !figureKeyRX.MatchString(key) || !figureIDRX.MatchString(id) {
		return fail(404, "Рисунок не найден")
	}
	file := filepath.Join(s.Config.Dir("figures"), key, id)
	info, err := os.Stat(file)
	if err != nil || !info.Mode().IsRegular() || !within(s.Config.Dir("figures"), file) {
		return fail(404, "Рисунок не найден")
	}
	w.Header().Set("Cache-Control", "no-cache")
	w.Header().Set("Content-Type", "image/png")
	http.ServeFile(w, r, file)
	return nil
}

type ChatRequest struct {
	Messages     []Message `json:"messages"`
	Model        *string   `json:"model"`
	DocID        *string   `json:"doc_id"`
	FIOEncrypted *string   `json:"fio_encrypted"`
	FIO          *string   `json:"fio"`
}

func (s *Server) chat(w http.ResponseWriter, r *http.Request) error {
	body, err := io.ReadAll(http.MaxBytesReader(w, r.Body, 8<<20))
	if err != nil {
		return fail(422, "Неверный формат запроса")
	}
	var req ChatRequest
	if json.Unmarshal(body, &req) != nil || len(req.Messages) == 0 {
		return fail(422, "Неверный формат messages")
	}
	for _, m := range req.Messages {
		if m.Role != "user" && m.Role != "assistant" {
			return fail(422, "Неверный формат messages")
		}
	}
	if req.FIOEncrypted != nil && len(*req.FIOEncrypted) > 4096 {
		return fail(422, "Неверный формат fio_encrypted")
	}
	expanded, verified := false, false
	identity, headerPresent := r.Header[http.CanonicalHeaderKey("X-Employee-Identity")]
	if headerPresent && req.FIOEncrypted != nil {
		return fail(401, "Передан неоднозначный идентификатор сотрудника")
	}
	if headerPresent || req.FIOEncrypted != nil {
		token := ""
		if headerPresent && len(identity) > 0 {
			token = identity[0]
		} else if req.FIOEncrypted != nil {
			token = *req.FIOEncrypted
		}
		fio, err := s.Auth.VerifyIdentity(r.Context(), token, req.Messages, req.Model, body, headerPresent)
		if err == nil {
			expanded = s.Auth.Allowed(fio)
			verified = true
		} else if !errors.Is(err, invalidIdentity) {
			return fail(503, "Не удалось проверить идентификатор сотрудника")
		}
	} else if token := cookie(r, accountCookie); token != "" {
		u, err := s.Auth.SessionUser(token)
		if err != nil {
			return err
		}
		expanded = u != nil
	} else if token := cookie(r, emailCookie); token != "" {
		address, err := s.Auth.SessionEmail(token)
		if err != nil {
			return err
		}
		expanded = address != ""
	}
	var selected *Meta
	if req.DocID != nil {
		m, ok := s.Catalog.Get(*req.DocID)
		if !ok {
			return fail(404, "Выбранный документ не найден. Обновите список документов.")
		}
		selected = &m
	}
	model := s.Config.Model
	if req.Model != nil && *req.Model != "" {
		model = *req.Model
		if !slices.Contains(s.Agent.Models(r.Context()), model) {
			return fail(400, fmt.Sprintf("Модель «%s» не скачана в Ollama", model))
		}
	}
	mode := "documents"
	if expanded {
		mode = "no_borders"
	}
	log.Printf("chat mode=%s identity_verified=%t", mode, verified)
	w.Header().Set("Content-Type", "text/event-stream")
	w.Header().Set("Cache-Control", "no-cache")
	w.Header().Set("X-Accel-Buffering", "no")
	w.Header().Set("X-RAG-Mode", mode)
	w.WriteHeader(200)
	controller := http.NewResponseController(w)
	controller.Flush()
	ctx, cancel := context.WithCancel(r.Context())
	defer cancel()
	s.Agent.run(ctx, req.Messages, model, expanded, verified && expanded, selected, func(event M) {
		if ctx.Err() != nil {
			return
		}
		raw, err := json.Marshal(event)
		if err == nil {
			_, err = fmt.Fprintf(w, "data: %s\n\n", raw)
		}
		if err == nil {
			err = controller.Flush()
		}
		if err != nil {
			cancel()
		}
	})
	return nil
}
func (s *Server) accountLogin(w http.ResponseWriter, r *http.Request) error {
	var req struct{ Username, Password string }
	if err := decode(w, r, &req); err != nil {
		return err
	}
	if err := validateInputPass(req.Password); err != nil {
		return err
	}
	user, token, err := s.Auth.Login(req.Username, req.Password, ipAddress(r), cookie(r, accountCookie))
	if err != nil {
		return err
	}
	if err = s.Auth.LogoutEmail(cookie(r, emailCookie)); err != nil {
		return err
	}
	s.setCookie(w, emailCookie, "")
	s.setCookie(w, accountCookie, token)
	jsonResponse(w, 200, M{"user": user, "email": nil})
	return nil
}
func (s *Server) changePassword(w http.ResponseWriter, r *http.Request) error {
	var req struct {
		Current string `json:"current_password"`
		New     string `json:"new_password"`
	}
	if err := decode(w, r, &req); err != nil {
		return err
	}
	if err := validateInputPass(req.Current); err != nil {
		return err
	}
	if err := validateInputPass(req.New); err != nil {
		return err
	}
	user, token, err := s.Auth.ChangePassword(cookie(r, accountCookie), req.Current, req.New, ipAddress(r))
	if err != nil {
		return err
	}
	s.setCookie(w, accountCookie, token)
	jsonResponse(w, 200, M{"user": user, "email": nil})
	return nil
}
func (s *Server) emailStart(w http.ResponseWriter, r *http.Request) error {
	var req struct{ Email string }
	if err := decode(w, r, &req); err != nil {
		return err
	}
	challenge, err := s.Auth.EmailStart(req.Email)
	if err != nil {
		return err
	}
	jsonResponse(w, 200, M{"challenge": challenge})
	return nil
}

var challengeRX = regexp.MustCompile(`^[A-Za-z0-9_-]{43}$`)
var emailCodeRX = regexp.MustCompile(`^[0-9]{6}$`)

func (s *Server) emailVerify(w http.ResponseWriter, r *http.Request) error {
	var req struct{ Challenge, Code string }
	if err := decode(w, r, &req); err != nil {
		return err
	}
	if !challengeRX.MatchString(req.Challenge) || !emailCodeRX.MatchString(req.Code) {
		return fail(422, "Неверный формат challenge или code")
	}
	email, token, err := s.Auth.EmailVerify(req.Challenge, req.Code, cookie(r, emailCookie))
	if err != nil {
		return err
	}
	if err = s.Auth.LogoutAccount(cookie(r, accountCookie)); err != nil {
		return err
	}
	s.setCookie(w, accountCookie, "")
	s.setCookie(w, emailCookie, token)
	jsonResponse(w, 200, M{"email": email})
	return nil
}
func (s *Server) session(w http.ResponseWriter, r *http.Request) error {
	if token := cookie(r, accountCookie); token != "" {
		user, err := s.Auth.SessionUser(token)
		if err != nil {
			return err
		}
		jsonResponse(w, 200, M{"user": user, "email": nil})
		return nil
	}
	address, err := s.Auth.SessionEmail(cookie(r, emailCookie))
	if err != nil {
		return err
	}
	var email any
	if address != "" {
		email = address
	}
	jsonResponse(w, 200, M{"email": email})
	return nil
}
func (s *Server) logout(w http.ResponseWriter, r *http.Request) error {
	if err := s.Auth.LogoutAccount(cookie(r, accountCookie)); err != nil {
		return err
	}
	if err := s.Auth.LogoutEmail(cookie(r, emailCookie)); err != nil {
		return err
	}
	s.setCookie(w, accountCookie, "")
	s.setCookie(w, emailCookie, "")
	jsonResponse(w, 200, M{"email": nil})
	return nil
}
