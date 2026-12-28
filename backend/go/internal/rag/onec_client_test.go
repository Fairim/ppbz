package rag

import (
	"bytes"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

func TestProductionReportChat(t *testing.T) {
	for _, authorized := range []bool{true, false} {
		t.Run(fmt.Sprint(authorized), func(t *testing.T) {
			cfg := testConfig(t)
			cfg.AllowedFIOs = []string{"Иванов Иван Иванович"}
			listCalls, reportCalls := 0, 0
			onec := fakeTransport(func(r *http.Request) (*http.Response, error) {
				user, password, ok := r.BasicAuth()
				if !ok || user != "integration" || password != "secret" {
					t.Errorf("missing 1C authentication")
					return nil, io.ErrUnexpectedEOF
				}
				switch r.URL.Path {
				case "/hs/ai/tools/list":
					listCalls++
					return fakeResponse(`{"tools":[{"name":"ping","description":"Ping","inputSchema":{"type":"object"}},{"name":"get_production_report","description":"Отчёт","inputSchema":{"type":"object","properties":{"date_from":{"type":"string"},"date_to":{"type":"string"}},"required":["date_from","date_to"]}}]}`), nil
				case "/hs/ai/tools/call":
					reportCalls++
					var req struct {
						Name      string
						Arguments M
					}
					if err := json.NewDecoder(r.Body).Decode(&req); err != nil || req.Name != productionReportTool ||
						req.Arguments["date_from"] != "2026-12-01" || req.Arguments["date_to"] != "2026-12-20" {
						t.Errorf("invalid report tool request: %+v, %v", req, err)
					}
					return fakeResponse(`{"ok":true,"result":{"totals":{"products":{"quantity":123}},"rows":[],"rows_total":0}}`), nil
				default:
					t.Errorf("unexpected 1C request %s", r.URL.Path)
					return nil, io.ErrUnexpectedEOF
				}
			})
			cfg.OneCURL = "https://onec.example/hs/ai"
			cfg.OneCUser = "integration"
			cfg.OneCPassword = "secret"

			server, err := NewServer(cfg)
			if err != nil {
				t.Fatal(err)
			}
			defer server.Auth.Close()
			server.Agent.oneC.http.Transport = onec
			noSearch := fakeTransport(func(r *http.Request) (*http.Response, error) {
				t.Errorf("unexpected document search: %s", r.URL.Path)
				return nil, io.ErrUnexpectedEOF
			})
			server.Index.q.Client.Transport = noSearch
			server.Index.inference.Client.Transport = noSearch

			llmCalls := 0
			server.Agent.llm.Client.Transport = fakeTransport(func(r *http.Request) (*http.Response, error) {
				llmCalls++
				var req struct {
					Messages []M
					Tools    []M
				}
				if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
					return nil, err
				}
				hasReport := false
				for _, tool := range req.Tools {
					if function, ok := tool["function"].(M); ok {
						if function["name"] == productionReportTool {
							hasReport = true
						}
						if function["name"] == "ping" {
							t.Error("unrelated 1C tool exposed")
						}
					}
				}
				if hasReport != authorized {
					t.Errorf("report availability = %t, authorized = %t", hasReport, authorized)
				}
				delta := M{"content": "Здравствуйте!"}
				if authorized {
					if llmCalls == 1 {
						delta = M{"tool_calls": []M{{
							"index": 0, "id": "report1", "type": "function",
							"function": M{"name": productionReportTool,
								"arguments": `{"date_from":"2026-12-01","date_to":"2026-12-20"}`},
						}}}
					} else {
						last := req.Messages[len(req.Messages)-1]
						if last["role"] != "tool" || last["tool_call_id"] != "report1" ||
							!strings.Contains(fmt.Sprint(last["content"]), `"quantity":123`) {
							t.Errorf("tool result was not passed to model: %+v", last)
						}
						delta = M{"content": "По отчету 1С сдано 123 изделия."}
					}
				}
				raw, _ := json.Marshal(M{"choices": []M{{"delta": delta}}})
				return fakeResponse("data: " + string(raw) + "\n\ndata: [DONE]\n\n"), nil
			})

			question := "Здравствуйте!"
			if authorized {
				question = "Сколько изделий сдали с 1 по 20 декабря 2026?"
			}
			request := ChatRequest{Messages: []Message{{"user", question}}}
			if authorized {
				identity, err := server.Auth.EncryptIdentity(cfg.AllowedFIOs[0], request.Messages, nil)
				if err != nil {
					t.Fatal(err)
				}
				request.FIOEncrypted = &identity
			}
			raw, _ := json.Marshal(request)
			w := httptest.NewRecorder()
			server.Handler().ServeHTTP(w, httptest.NewRequest(http.MethodPost, "/api/v1/chat", bytes.NewReader(raw)))
			if w.Code != http.StatusOK {
				t.Fatalf("HTTP %d: %s", w.Code, w.Body.String())
			}
			if authorized {
				if listCalls != 1 || reportCalls != 1 || llmCalls != 2 || !strings.Contains(w.Body.String(), "123 изделия") {
					t.Fatalf("list=%d report=%d llm=%d SSE=%s", listCalls, reportCalls, llmCalls, w.Body.String())
				}
			} else if listCalls != 0 || reportCalls != 0 || !strings.Contains(w.Body.String(), "Здравствуйте!") {
				t.Fatalf("guest called 1C: list=%d report=%d SSE=%s", listCalls, reportCalls, w.Body.String())
			}
		})
	}
}
