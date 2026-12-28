package rag

import (
	"bytes"
	"context"
	"encoding/base64"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func testConfig(t *testing.T) Config {
	t.Helper()
	c := LoadConfig()
	c.Storage = t.TempDir()
	c.Frontend = t.TempDir()
	c.FIOKey = base64.URLEncoding.EncodeToString(bytes.Repeat([]byte{42}, 32))
	c.AdminPassword = ""
	c.CookieSecure = false
	c.Timeout = 2 * time.Second
	c.Rerank = false
	c.Direct = false
	c.UseMeta = false
	return c
}
func TestTablesKeepHeaderGroupAndPages(t *testing.T) {
	c := testConfig(t)
	c.TableLimit = 120
	head, zero := 2, 0
	doc := InputDocument{SourceFile: "sample.pdf", SHA: "123", Key: "file:sample.pdf", Pages: []InputPage{
		{Page: 2, Tables: []*InputTable{{ID: "p2t1", Caption: "Таблица 1", HeaderRows: &head, Rows: [][]string{{"Должность", "Оклад", "Оклад"}, {"Должность", "2013", "2014"}, {"Группа А", "", ""}, {"Инженер", "100", "200"}, {"Старший инже-", "", ""}}}}},
		{Page: 3, Tables: []*InputTable{{ID: "p3t1", Continues: "p2t1", ContinuesRow: true, HeaderRows: &zero, Rows: [][]string{{"нер", "300", "400"}, {"1", "2", "3"}, {"Ведущий инженер", "500", "600"}}}}},
	}}
	m := ExtractMeta(context.Background(), doc, c, false)
	chunks := ChunkDocument(doc, m, c)
	if len(chunks) < 2 {
		t.Fatalf("expected split table, got %d", len(chunks))
	}
	found := false
	for _, chunk := range chunks {
		if !strings.Contains(chunk.Text, "Оклад / 2014") || !strings.Contains(chunk.Text, "Группа А") {
			t.Fatalf("missing table context: %s", chunk.Text)
		}
		if strings.Contains(chunk.Text, "| 1 | 2 | 3 |") {
			t.Fatal("column numbers leaked")
		}
		if strings.Contains(chunk.Text, "Старший инженер") {
			found = true
			if chunk.End != 3 || !strings.Contains(chunk.Text, "300") || !strings.Contains(chunk.Text, "400") {
				t.Fatalf("broken continued row: %+v", chunk)
			}
		}
	}
	if !found {
		t.Fatal("continued row missing")
	}
}
func TestExampleTableV1(t *testing.T) {
	path := filepath.Join("..", "..", "..", "..", "bench", "tables", "example_table_v1.json")
	if _, err := os.Stat(path); err != nil {
		t.Skip("repository benchmark fixture unavailable")
	}
	cfg := testConfig(t)
	doc, err := LoadDocument(context.Background(), path)
	if err != nil {
		t.Fatal(err)
	}
	chunks := ChunkDocument(doc, ExtractMeta(context.Background(), doc, cfg, false), cfg)
	var table string
	for _, c := range chunks {
		if c.Kind == "table" {
			table += c.Text
		}
	}
	if !strings.Contains(table, "Оклад, руб. / 2020") || !strings.Contains(table, "45 000") {
		t.Fatalf("table_v1 fields not retained: %s", table)
	}
}
func TestAccountSessionAndIdentity(t *testing.T) {
	cfg := testConfig(t)
	cfg.AllowedFIOs = []string{"Иванов Иван Иванович"}
	a, err := NewAuth(cfg)
	if err != nil {
		t.Fatal(err)
	}
	defer a.Close()
	if ok, err := a.Bootstrap("admin", "strong-password-1"); err != nil || !ok {
		t.Fatalf("bootstrap: %v %v", ok, err)
	}
	admin, token, err := a.Login("admin", "strong-password-1", "127.0.0.1", "")
	if err != nil || admin.Role != "admin" {
		t.Fatal(err)
	}
	data, err := a.CreateUser(token, "employee", nil)
	if err != nil {
		t.Fatal(err)
	}
	user := data["user"].(User)
	_, employeeToken, err := a.Login(user.Username, data["password"].(string), "127.0.0.1", "")
	if err != nil {
		t.Fatal(err)
	}
	if _, err = a.ListUsers(employeeToken); err == nil {
		t.Fatal("employee accessed admin listing")
	}
	if _, err = a.ManageUser(token, user.ID, false); err != nil {
		t.Fatal(err)
	}
	if session, err := a.SessionUser(employeeToken); err != nil || session != nil {
		t.Fatalf("reset did not revoke sessions: %v %v", session, err)
	}
	msg := []Message{{"user", "Привет"}}
	identity, err := a.EncryptIdentity("Иванов Иван Иванович", msg, nil)
	if err != nil {
		t.Fatal(err)
	}
	fio, err := a.VerifyIdentity(context.Background(), identity, msg, nil, nil, false)
	if err != nil || !a.Allowed(fio) {
		t.Fatalf("verify: %v", err)
	}
	if _, err = a.VerifyIdentity(context.Background(), identity, msg, nil, nil, false); err != invalidIdentity {
		t.Fatalf("replay: %v", err)
	}
	changed := []Message{{"user", "другой вопрос"}}
	identity, err = a.EncryptIdentity("Иванов Иван Иванович", msg, nil)
	if err != nil {
		t.Fatal(err)
	}
	if _, err = a.VerifyIdentity(context.Background(), identity, changed, nil, nil, false); err != invalidIdentity {
		t.Fatal("modified request accepted")
	}
}

type fakeTransport func(*http.Request) (*http.Response, error)

func (f fakeTransport) RoundTrip(r *http.Request) (*http.Response, error) { return f(r) }
func fakeResponse(body string) *http.Response {
	return &http.Response{StatusCode: 200, Body: io.NopCloser(strings.NewReader(body)), Header: make(http.Header)}
}
func TestChatProtocolAndGrounding(t *testing.T) {
	t.Run("guest", func(t *testing.T) { testChatProtocolAndGrounding(t, false) })
	t.Run("expanded", func(t *testing.T) { testChatProtocolAndGrounding(t, true) })
}

func testChatProtocolAndGrounding(t *testing.T, expanded bool) {
	cfg := testConfig(t)
	cfg.AllowedFIOs = []string{"Иванов Иван Иванович"}
	server, err := NewServer(cfg)
	if err != nil {
		t.Fatal(err)
	}
	defer server.Auth.Close()
	c := Chunk{ID: "a", DocID: "d", SourceFile: "test.pdf", Ref: "п. 1", Kind: "text", Text: "Срок 5 дней.", Page: 1, End: 1}
	point, _ := json.Marshal(M{"id": "a", "payload": c})
	server.Index.q.Client.Transport = fakeTransport(func(r *http.Request) (*http.Response, error) {
		switch {
		case strings.HasSuffix(r.URL.Path, "/scroll"):
			return fakeResponse(`{"result":{"points":[],"next_page_offset":null}}`), nil
		case strings.HasSuffix(r.URL.Path, "/query"):
			return fakeResponse(`{"result":{"points":[` + string(point) + `]}}`), nil
		default:
			return fakeResponse(`{"result":{"count":1}}`), nil
		}
	})
	server.Index.inference.Client.Transport = fakeTransport(func(r *http.Request) (*http.Response, error) {
		raw, _ := json.Marshal(M{"embeddings": []Embedding{{Dense: make([]float32, 1024), Sparse: Sparse{[]int{1}, []float32{1}}}}})
		return fakeResponse(string(raw)), nil
	})
	calls := 0
	server.Agent.llm.Client.Transport = fakeTransport(func(r *http.Request) (*http.Response, error) {
		if strings.HasSuffix(r.URL.Path, "/models") {
			return fakeResponse(`{"data":[]}`), nil
		}
		calls++
		text := ""
		switch calls {
		case 1:
			return fakeResponse("data: {\"choices\":[{\"delta\":{\"tool_calls\":[{\"index\":0,\"id\":\"call1\",\"function\":{\"name\":\"search_documents\",\"arguments\":\"{\\\"query\\\":\\\"Срок?\\\"}\"}}]}}]}\n\ndata: [DONE]\n\n"), nil
		case 2:
			text = "Срок 5 дней [1]."
		default:
			text = `{"supported":true}`
		}
		data, _ := json.Marshal(M{"choices": []M{{"delta": M{"content": text}}}})
		return fakeResponse("data: " + string(data) + "\n\ndata: [DONE]\n\n"), nil
	})
	request := ChatRequest{Messages: []Message{{"user", "Срок?"}}, FIO: &cfg.AllowedFIOs[0]}
	mode := "documents"
	if expanded {
		identity, err := server.Auth.EncryptIdentity(cfg.AllowedFIOs[0], request.Messages, nil)
		if err != nil {
			t.Fatal(err)
		}
		request.FIOEncrypted = &identity
		mode = "no_borders"
	}
	raw, _ := json.Marshal(request)
	r := httptest.NewRequest("POST", "/api/v1/chat", bytes.NewReader(raw))
	w := httptest.NewRecorder()
	server.Handler().ServeHTTP(w, r)
	if w.Code != 200 || w.Header().Get("X-RAG-Mode") != mode {
		t.Fatalf("chat status: %d %s", w.Code, w.Body.String())
	}
	body := w.Body.String()
	for _, expected := range []string{`"type":"tool"`, `"text":"Срок 5 дней [1]."`, `"type":"sources"`, `"source_file":"test.pdf"`, `"type":"done"`} {
		if !strings.Contains(body, expected) {
			t.Fatalf("missing %s in %s", expected, body)
		}
	}
	if calls != 3 {
		t.Fatalf("expected grounding call, got %d requests", calls)
	}
}

func TestExpandedChatAnswersGeneralQuestion(t *testing.T) {
	cfg := testConfig(t)
	cfg.Direct = true
	cfg.AllowedFIOs = []string{"Иванов Иван Иванович", "Петров Пётр Петрович"}
	server, err := NewServer(cfg)
	if err != nil {
		t.Fatal(err)
	}
	defer server.Auth.Close()
	noSearch := fakeTransport(func(r *http.Request) (*http.Response, error) {
		t.Errorf("unexpected document search: %s", r.URL.Path)
		return nil, io.ErrUnexpectedEOF
	})
	server.Index.q.Client.Transport = noSearch
	server.Index.inference.Client.Transport = noSearch
	code := "```cpp\nint board[20][10] = {};\n```"
	calls := 0
	server.Agent.llm.Client.Transport = fakeTransport(func(r *http.Request) (*http.Response, error) {
		calls++
		var request struct {
			Messages []Message
			Tools    json.RawMessage
		}
		if err := json.NewDecoder(r.Body).Decode(&request); err != nil {
			return nil, err
		}
		if len(request.Messages) == 0 || request.Messages[0].Content != expandedSystemPrompt || len(request.Tools) == 0 {
			t.Errorf("unexpected general prompt or tools: %+v", request)
		}
		data, _ := json.Marshal(M{"choices": []M{{"delta": M{"content": code}}}})
		return fakeResponse("data: " + string(data) + "\n\ndata: [DONE]\n\n"), nil
	})
	messages := []Message{{"user", "Напиши тетрис на C++"}}
	identity, err := server.Auth.EncryptIdentity(cfg.AllowedFIOs[1], messages, nil)
	if err != nil {
		t.Fatal(err)
	}
	request, _ := json.Marshal(ChatRequest{Messages: messages, FIOEncrypted: &identity})
	r := httptest.NewRequest("POST", "/api/v1/chat", bytes.NewReader(request))
	w := httptest.NewRecorder()
	server.Handler().ServeHTTP(w, r)
	encoded, _ := json.Marshal(code)
	if w.Code != 200 || w.Header().Get("X-RAG-Mode") != "no_borders" || calls != 1 ||
		!strings.Contains(w.Body.String(), `"text":`+string(encoded)) ||
		!strings.Contains(w.Body.String(), `"items":[]`) || strings.Contains(w.Body.String(), `"type":"tool"`) {
		t.Fatalf("general chat: status=%d, calls=%d, body=%s", w.Code, calls, w.Body.String())
	}
}

func TestHTTPOriginAndGuestSession(t *testing.T) {
	cfg := testConfig(t)
	s, err := NewServer(cfg)
	if err != nil {
		t.Fatal(err)
	}
	defer s.Auth.Close()
	h := s.Handler()
	r := httptest.NewRequest("POST", "http://localhost/api/v1/auth/logout", nil)
	r.Header.Set("Origin", "https://attacker.invalid")
	w := httptest.NewRecorder()
	h.ServeHTTP(w, r)
	if w.Code != 403 {
		t.Fatalf("origin accepted: %d", w.Code)
	}
	r = httptest.NewRequest("GET", "/api/v1/auth/session", nil)
	w = httptest.NewRecorder()
	h.ServeHTTP(w, r)
	if w.Code != 200 || !strings.Contains(w.Body.String(), `"email":null`) {
		t.Fatal(w.Body.String())
	}
}

func TestExistingOCRFixture(t *testing.T) {
	path := filepath.Join("..", "..", "..", "tests", "fixtures", "ocr_rag", "example_resolution.json")
	doc, err := LoadDocument(context.Background(), path)
	if os.IsNotExist(err) {
		t.Skip("legacy fixture unavailable")
	}
	if err != nil {
		t.Fatal(err)
	}
	cfg := testConfig(t)
	meta := ExtractMeta(context.Background(), doc, cfg, false)
	if meta.DocType != "Постановление" || meta.DocNumber != "107" || meta.DocDate != "2025-02-14" {
		t.Fatalf("wrong metadata: %+v", meta)
	}
	var tables []Chunk
	for _, c := range ChunkDocument(doc, meta, cfg) {
		if c.Kind == "table" {
			tables = append(tables, c)
		}
	}
	if len(tables) != 2 || tables[0].Page != 1 || tables[0].End != 2 || !strings.HasPrefix(tables[1].Ref, "приложение 2") {
		t.Fatalf("wrong tables: %v", tables)
	}
}

func TestWinZipAESCompatibility(t *testing.T) {
	files, err := filepath.Glob("testdata/winzip-aes-*.zip")
	if err != nil || len(files) != 4 {
		t.Fatal("missing public pyzipper test vectors")
	}
	for _, file := range files {
		t.Run(filepath.Base(file), func(t *testing.T) {
			raw, err := os.ReadFile(file)
			if err != nil {
				t.Fatal(err)
			}
			decrypted, err := decryptZIP(raw, "go-migration-public-test-password")
			if err != nil {
				t.Fatal(err)
			}
			if string(decrypted) != `{"fio":"Петров Пётр Петрович"}` {
				t.Fatal("unexpected decrypted payload")
			}
			if _, err = decryptZIP(raw, "wrong-password"); err != invalidIdentity {
				t.Fatal("wrong password accepted")
			}
		})
	}
}

func TestVerifiedImportChoosesLatestAndPreservesStorage(t *testing.T) {
	cfg := testConfig(t)
	root := filepath.Join(t.TempDir(), "storage", "verified")
	if err := os.MkdirAll(root, 0755); err != nil {
		t.Fatal(err)
	}
	makeDoc := func(path, when, text string) {
		t.Helper()
		data := M{"source_file": "prikaz.pdf", "source_sha256": strings.Repeat("a", 64), "verified_at": when, "pages": []M{{"page": 1, "text": text}}}
		if err := writeJSON(filepath.Join(root, path), data); err != nil {
			t.Fatal(err)
		}
	}
	makeDoc("old.json", "2026-12-01T00:00:00Z", "Старый текст")
	makeDoc("new.json", "2026-12-02T00:00:00Z", "Новый текст")
	if err := ImportVerified(context.Background(), cfg, []string{root}, false, false); err != nil {
		t.Fatal(err)
	}
	paths, err := filepath.Glob(filepath.Join(cfg.Dir("chunks"), "*", "chunks.jsonl"))
	if err != nil || len(paths) != 1 {
		t.Fatalf("unexpected files: %v, %v", paths, err)
	}
	raw, err := os.ReadFile(paths[0])
	if err != nil || !strings.Contains(string(raw), "Новый текст") || strings.Contains(string(raw), "Старый текст") {
		t.Fatalf("wrong verified content: %s", raw)
	}
	if err := ImportVerified(context.Background(), cfg, []string{filepath.Join(root, "old.json")}, false, false); err != nil {
		t.Fatal(err)
	}
	raw, err = os.ReadFile(paths[0])
	if err != nil || !strings.Contains(string(raw), "Новый текст") {
		t.Fatal("older import replaced newer document")
	}
}
