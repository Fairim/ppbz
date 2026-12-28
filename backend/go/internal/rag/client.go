package rag

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"strings"
	"time"
)

type HTTPClient struct {
	Client    *http.Client
	Base, Key string
}

func newClient(base, key string, timeout time.Duration, proxy bool) HTTPClient {
	transport := http.DefaultTransport.(*http.Transport).Clone()
	if !proxy {
		transport.Proxy = nil
	}
	return HTTPClient{&http.Client{Transport: transport, Timeout: timeout}, strings.TrimRight(base, "/"), key}
}
func (h HTTPClient) request(ctx context.Context, method, path string, body any) (*http.Response, error) {
	var input io.Reader
	if body != nil {
		raw, err := json.Marshal(body)
		if err != nil {
			return nil, err
		}
		input = bytes.NewReader(raw)
	}
	req, err := http.NewRequestWithContext(ctx, method, h.Base+path, input)
	if err != nil {
		return nil, err
	}
	if body != nil {
		req.Header.Set("Content-Type", "application/json")
	}
	if h.Key != "" {
		req.Header.Set("Authorization", "Bearer "+h.Key)
	}
	res, err := h.Client.Do(req)
	if err != nil {
		return nil, err
	}
	if res.StatusCode < 200 || res.StatusCode >= 300 {
		res.Body.Close()
		return nil, &statusError{res.StatusCode, method, path}
	}
	return res, nil
}

type statusError struct {
	Code         int
	Method, Path string
}

func (e *statusError) Error() string { return fmt.Sprintf("%s %s: HTTP %d", e.Method, e.Path, e.Code) }
func (h HTTPClient) json(ctx context.Context, method, path string, body, out any) error {
	res, err := h.request(ctx, method, path, body)
	if err != nil {
		return err
	}
	defer res.Body.Close()
	if out == nil {
		_, err = io.Copy(io.Discard, res.Body)
		return err
	}
	return json.NewDecoder(res.Body).Decode(out)
}
