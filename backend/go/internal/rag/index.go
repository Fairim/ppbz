package rag

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"net/url"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"
)

type Catalog struct {
	dir  string
	mu   sync.RWMutex
	docs map[string]Meta
}

func NewCatalog(dir string) (*Catalog, error) {
	c := &Catalog{dir: dir, docs: map[string]Meta{}}
	return c, c.Reload()
}
func (c *Catalog) Reload() error {
	type dated struct {
		meta Meta
		when time.Time
	}
	latest := map[string]dated{}
	dirs, err := os.ReadDir(c.dir)
	if os.IsNotExist(err) {
		dirs = nil
	} else if err != nil {
		return err
	}
	for _, dir := range dirs {
		if !dir.IsDir() {
			continue
		}
		files, err := os.ReadDir(filepath.Join(c.dir, dir.Name()))
		if err != nil {
			return err
		}
		version := -1
		path := ""
		for _, f := range files {
			if !strings.HasPrefix(f.Name(), "v") || !strings.HasSuffix(f.Name(), ".json") {
				continue
			}
			n, e := strconv.Atoi(strings.TrimSuffix(strings.TrimPrefix(f.Name(), "v"), ".json"))
			if e == nil && n > version {
				version = n
				path = filepath.Join(c.dir, dir.Name(), f.Name())
			}
		}
		if path == "" {
			continue
		}
		var m Meta
		raw, err := os.ReadFile(path)
		if err != nil {
			return err
		}
		if err = json.Unmarshal(raw, &m); err != nil {
			return fmt.Errorf("%s: %w", path, err)
		}
		info, err := os.Stat(path)
		if err != nil {
			return err
		}
		key := fallback(m.SourceKey, "file:"+m.SourceFile)
		if old, ok := latest[key]; !ok || info.ModTime().After(old.when) {
			latest[key] = dated{m, info.ModTime()}
		}
	}
	renewed := map[string]time.Time{}
	for _, m := range latest {
		if m.meta.SourceKey != "" && m.when.After(renewed[m.meta.SourceFile]) {
			renewed[m.meta.SourceFile] = m.when
		}
	}
	docs := map[string]Meta{}
	for _, m := range latest {
		if m.meta.SourceKey != "" || renewed[m.meta.SourceFile].Before(m.when) {
			docs[m.meta.DocID] = m.meta
		}
	}
	c.mu.Lock()
	c.docs = docs
	c.mu.Unlock()
	return nil
}
func (c *Catalog) Get(id string) (Meta, bool) {
	c.mu.RLock()
	defer c.mu.RUnlock()
	m, ok := c.docs[id]
	return m, ok
}
func (c *Catalog) Count() int { c.mu.RLock(); defer c.mu.RUnlock(); return len(c.docs) }
func (c *Catalog) Find(filters M, limit int) []Meta {
	c.mu.RLock()
	defer c.mu.RUnlock()
	out := []Meta{}
	for _, m := range c.docs {
		if v := str(filters, "doc_id"); v != "" && m.DocID != v {
			continue
		}
		if v := str(filters, "doc_type"); v != "" && !strings.EqualFold(v, m.DocType) {
			continue
		}
		if v := str(filters, "doc_number"); v != "" && !strings.EqualFold(normalizeNumber(v), m.DocNumber) {
			continue
		}
		if v := str(filters, "date_from"); v != "" && (m.DocDate == "" || m.DocDate < v) {
			continue
		}
		if v := str(filters, "date_to"); v != "" && (m.DocDate == "" || m.DocDate > v) {
			continue
		}
		if v := str(filters, "title_contains"); v != "" && !strings.Contains(strings.ToLower(m.Title+" "+m.Organization), strings.ToLower(v)) {
			continue
		}
		out = append(out, m)
	}
	sort.Slice(out, func(i, j int) bool {
		if out[i].DocDate == out[j].DocDate {
			return out[i].DocID < out[j].DocID
		}
		return out[i].DocDate > out[j].DocDate
	})
	return out[:min(limit, len(out))]
}

var wordRX = regexp.MustCompile(`[\pL\pN]+`)
var endings = regexp.MustCompile(`(?:ами|ями|ого|его|ому|ему|ыми|ими|ых|их|ой|ей|ий|ый|ая|яя|ое|ее|ую|юю|ов|ев|ам|ям|ах|ях|ом|ем|ы|и|а|я|о|е|у|ю|ь)$`)

func stems(text string) map[string]bool {
	out := map[string]bool{}
	for _, w := range wordRX.FindAllString(normalizedFIO(text), -1) {
		r := []rune(w)
		if len(r) < 3 || regexp.MustCompile(`^\d+$`).MatchString(w) {
			continue
		}
		if strings.Contains(" для при или что как всех этог этой этом есть года утве внес изме доку табл рису рис прил пока найд како кото номе прик поло пост расп инст регл стан пунк разд файл схем из прив ", " "+string(r[:min(4, len(r))])+" ") {
			continue
		}
		if len(r) > 4 {
			base := endings.ReplaceAllString(w, "")
			if len([]rune(base)) >= 3 {
				r = []rune(base)
			}
		}
		out[string(r[:min(6, len(r))])] = true
	}
	return out
}
func (c *Catalog) Match(text string, explicit bool) ([]Meta, bool) {
	low := normalizedFIO(text)
	if low == "" {
		return nil, false
	}
	all := c.Find(M{}, c.Count())
	strong := []Meta{}
	for _, m := range all {
		name := normalizedFIO(m.SourceFile)
		stem := strings.TrimSuffix(name, filepath.Ext(name))
		number := normalizedFIO(m.DocNumber)
		distinct := len([]rune(stem)) >= 12 || strings.ContainsAny(stem, "0123456789_- ")
		if distinct && strings.Contains(low, stem) || explicit && len([]rune(low)) >= 6 && strings.Contains(name, low) {
			strong = append(strong, m)
			continue
		}
		if number != "" && (explicit || strings.ContainsAny(number, "-/. ") || strings.Contains(low, "№") || regexp.MustCompile(`(?i)(?:приказ|постановление|номер)\s+`).MatchString(low)) && containsToken(low, number) {
			strong = append(strong, m)
		}
	}
	if len(strong) > 0 {
		return strong, true
	}
	query := stems(low)
	type scored struct {
		m Meta
		s float64
	}
	results := []scored{}
	best := 0.0
	byDoc := map[string]map[string]bool{}
	frequency := map[string]int{}
	for _, m := range all {
		words := stems(m.Title + " " + m.Organization + " " + m.PageHeader)
		byDoc[m.DocID] = words
		for w := range words {
			frequency[w]++
		}
	}
	for _, m := range all {
		score := 0.0
		title := stems(m.Title)
		covered := 0
		for w := range query {
			if !byDoc[m.DocID][w] {
				continue
			}
			if title[w] {
				covered++
			}
			weight := 1.0
			if len(all) > 1 {
				weight = math.Log(float64(len(all)+1)/float64(frequency[w])) / math.Log(float64(len(all)+1))
			}
			score += weight
		}
		if explicit && score >= 0.5 || !explicit && (len(title) > 0 && float64(covered) >= 0.6*float64(len(title)) && score >= 0.8 || score >= 1.5) {
			best = max(best, score)
			results = append(results, scored{m, score})
		}
	}
	sort.SliceStable(results, func(i, j int) bool { return results[i].s > results[j].s })
	out := []Meta{}
	for _, r := range results {
		if r.s >= 0.75*best {
			out = append(out, r.m)
		}
	}
	if len(out) > 3 {
		return nil, false
	}
	return out, false
}
func containsToken(text, token string) bool {
	if token == "" {
		return false
	}
	return regexp.MustCompile(`(?i)(?:^|[^\pL\pN./-])` + regexp.QuoteMeta(token) + `(?:$|[^\pL\pN/-])`).MatchString(text)
}
func normalizeNumber(number string) string {
	number = strings.NewReplacer("№", "", "‐", "-", "‑", "-", "‒", "-", "–", "-", "—", "-", "―", "-", "−", "-").Replace(number)
	return strings.Join(strings.Fields(regexp.MustCompile(`\s*([-/])\s*`).ReplaceAllString(number, "$1")), " ")
}
func str(m M, key string) string { v, _ := m[key].(string); return v }

type Sparse struct {
	Indices []int     `json:"indices"`
	Values  []float32 `json:"values"`
}
type Embedding struct {
	Dense  []float32 `json:"dense"`
	Sparse Sparse    `json:"sparse"`
}
type Index struct {
	cfg          Config
	q, inference HTTPClient
	path         string
}

func NewIndex(cfg Config) *Index {
	return &Index{cfg: cfg, q: newClient(cfg.QdrantURL, "", 60*time.Second, false), inference: newClient(cfg.InferenceURL, "", cfg.Timeout, false), path: "/collections/" + url.PathEscape(cfg.Collection)}
}
func (i *Index) Count(ctx context.Context) (*int, error) {
	var result struct{ Result struct{ Count int } }
	err := i.q.json(ctx, "POST", i.path+"/points/count", M{"exact": true}, &result)
	if err != nil {
		return nil, err
	}
	return &result.Result.Count, nil
}
func (i *Index) Ensure(ctx context.Context) error {
	var out struct {
		Result struct {
			Schema map[string]any `json:"payload_schema"`
		}
	}
	err := i.q.json(ctx, "GET", i.path, nil, &out)
	var status *statusError
	if errors.As(err, &status) && status.Code == 404 {
		err = i.q.json(ctx, "PUT", i.path, M{"vectors": M{"dense": M{"size": 1024, "distance": "Cosine"}}, "sparse_vectors": M{"sparse": M{}}}, nil)
	}
	if err != nil {
		return err
	}
	fields := map[string]string{"doc_id": "keyword", "doc_type": "keyword", "doc_number": "keyword", "chunk_type": "keyword", "status": "keyword", "source_file": "keyword", "source_key": "keyword", "surname_normalized": "keyword", "full_name_normalized": "keyword", "contact_name_tokens": "keyword", "doc_date": "datetime", "seq": "integer"}
	for field, typ := range fields {
		if _, ok := out.Result.Schema[field]; !ok {
			if err = i.q.json(ctx, "PUT", i.path+"/index?wait=true", M{"field_name": field, "field_schema": typ}, nil); err != nil {
				return err
			}
		}
	}
	return nil
}
func (i *Index) Recreate(ctx context.Context) error {
	err := i.q.json(ctx, "DELETE", i.path, nil, nil)
	var status *statusError
	if err != nil && !(errors.As(err, &status) && status.Code == 404) {
		return err
	}
	return i.Ensure(ctx)
}
func match(key string, value any) M          { return M{"key": key, "match": M{"value": value}} }
func anyMatch(key string, values []string) M { return M{"key": key, "match": M{"any": values}} }
func must(conditions ...M) M                 { return M{"must": conditions} }
func sourceFilter(key, file string) M {
	if key == "" {
		return must(match("source_file", file))
	}
	return M{"should": []M{match("source_key", key), must(match("source_file", file), M{"is_empty": M{"key": "source_key"}})}}
}

type record struct {
	ID      string          `json:"id"`
	Payload json.RawMessage `json:"payload"`
}

func (i *Index) Scroll(ctx context.Context, filter M, fields any) ([]record, error) {
	out := []record{}
	var offset any
	for {
		body := M{"limit": 512, "with_payload": fields, "with_vector": false}
		if filter != nil {
			body["filter"] = filter
		}
		if offset != nil {
			body["offset"] = offset
		}
		var response struct {
			Result struct {
				Points []record
				Next   any `json:"next_page_offset"`
			}
		}
		if err := i.q.json(ctx, "POST", i.path+"/points/scroll", body, &response); err != nil {
			return nil, err
		}
		out = append(out, response.Result.Points...)
		offset = response.Result.Next
		if offset == nil {
			return out, nil
		}
	}
}
func toChunks(records []record) ([]Chunk, error) {
	chunks := make([]Chunk, 0, len(records))
	for _, r := range records {
		var c Chunk
		if err := json.Unmarshal(r.Payload, &c); err != nil {
			return nil, err
		}
		if c.Figures == nil {
			c.Figures = []Figure{}
		}
		chunks = append(chunks, c)
	}
	return chunks, nil
}
func (i *Index) Chunks(ctx context.Context, id string) ([]Chunk, error) {
	records, err := i.Scroll(ctx, must(match("doc_id", id)), true)
	if err != nil {
		return nil, err
	}
	chunks, err := toChunks(records)
	sort.Slice(chunks, func(i, j int) bool { return chunks[i].Seq < chunks[j].Seq })
	return chunks, err
}
func (i *Index) Embed(ctx context.Context, texts []string) ([]Embedding, error) {
	var out struct{ Embeddings []Embedding }
	if err := i.inference.json(ctx, "POST", "/embed", M{"texts": texts}, &out); err != nil {
		return nil, err
	}
	if len(out.Embeddings) != len(texts) {
		return nil, errors.New("invalid embedding response")
	}
	for _, e := range out.Embeddings {
		if len(e.Dense) != 1024 || len(e.Sparse.Indices) != len(e.Sparse.Values) {
			return nil, errors.New("invalid embedding dimensions")
		}
	}
	return out.Embeddings, nil
}
func (i *Index) Hybrid(ctx context.Context, e Embedding, filter M, limit int) ([]Chunk, error) {
	dense := M{"query": e.Dense, "using": "dense", "limit": limit}
	sparse := M{"query": e.Sparse, "using": "sparse", "limit": limit}
	if filter != nil {
		dense["filter"] = filter
		sparse["filter"] = filter
	}
	body := M{"prefetch": []M{dense, sparse}, "query": M{"fusion": "rrf"}, "limit": limit, "with_payload": true}
	var out struct{ Result struct{ Points []record } }
	if err := i.q.json(ctx, "POST", i.path+"/points/query", body, &out); err != nil {
		return nil, err
	}
	return toChunks(out.Result.Points)
}
func fuse(rankings ...[]Chunk) []Chunk {
	out := []Chunk{}
	score := map[string]float64{}
	for _, ranking := range rankings {
		for n, c := range ranking {
			if _, ok := score[c.ID]; !ok {
				out = append(out, c)
			}
			score[c.ID] += 1 / float64(61+n)
		}
	}
	sort.SliceStable(out, func(i, j int) bool { return score[out[i].ID] > score[out[j].ID] })
	return out
}
func (i *Index) Search(ctx context.Context, query string, filter M) ([]Chunk, error) {
	emb, err := i.Embed(ctx, []string{query})
	if err != nil {
		return nil, err
	}
	chunks, err := i.Hybrid(ctx, emb[0], filter, i.cfg.Candidates)
	if err != nil {
		return nil, err
	}
	if i.cfg.Rerank && len(chunks) > 0 {
		chunks = chunks[:min(len(chunks), max(i.cfg.RerankCandidates, i.cfg.TopK))]
		texts := []string{}
		for _, c := range chunks {
			texts = append(texts, c.EmbedText())
		}
		var out struct{ Scores []float64 }
		if err = i.inference.json(ctx, "POST", "/rerank", M{"query": query, "passages": texts}, &out); err != nil {
			return nil, err
		}
		if len(out.Scores) != len(chunks) {
			return nil, errors.New("invalid reranker response")
		}
		scores := map[string]float64{}
		for n, c := range chunks {
			scores[c.ID] = out.Scores[n]
		}
		sort.SliceStable(chunks, func(i, j int) bool { return scores[chunks[i].ID] > scores[chunks[j].ID] })
	}
	return chunks[:min(len(chunks), i.cfg.TopK)], nil
}
func nameTokens(s string) []string {
	return regexp.MustCompile(`[а-яa-z]+(?:[-‐‑–—][а-яa-z]+)*`).FindAllString(normalizedFIO(s), -1)
}
func contactTokens(s string) []string {
	out := []string{}
	for _, w := range nameTokens(s) {
		if !strings.Contains(" при в во на по и для с со к ко о об ", " "+w+" ") {
			out = append(out, w)
		}
	}
	return out
}
func (i *Index) Directory(ctx context.Context, query string, scope []M) ([]Chunk, error) {
	words := nameTokens(query)
	if len(words) == 0 {
		return nil, nil
	}
	conditions := append(append([]M{}, scope...), match("chunk_type", "directory_entry"), M{"should": []M{anyMatch("surname_normalized", words), anyMatch("contact_name_tokens", words)}})
	records, err := i.Scroll(ctx, must(conditions...), true)
	if err != nil {
		return nil, err
	}
	chunks, err := toChunks(records)
	if err != nil {
		return nil, err
	}
	out := []Chunk{}
	set := map[string]bool{}
	for _, w := range words {
		set[w] = true
	}
	for _, c := range chunks {
		valid := true
		for _, w := range contactTokens(c.ContactName) {
			if !set[w] {
				valid = false
			}
		}
		if valid {
			out = append(out, c)
		}
	}
	sort.Slice(out, func(i, j int) bool {
		if out[i].SourceFile == out[j].SourceFile {
			return out[i].Seq < out[j].Seq
		}
		return out[i].SourceFile < out[j].SourceFile
	})
	return out, nil
}
func payload(c Chunk) M {
	var out M
	b, _ := json.Marshal(c)
	json.Unmarshal(b, &out)
	for k, v := range out {
		if v == "" {
			out[k] = nil
		}
	}
	out["embed_hash"] = sha([]byte(c.EmbedText()))
	tokens := nameTokens(c.FullName)
	surname := ""
	if len(tokens) > 0 {
		surname = tokens[0]
	}
	out["surname_normalized"] = surname
	out["full_name_normalized"] = strings.Join(tokens, " ")
	out["contact_name_tokens"] = contactTokens(c.ContactName)
	return out
}
func (i *Index) Sync(ctx context.Context, m Meta, chunks []Chunk) error {
	records, err := i.Scroll(ctx, sourceFilter(m.SourceKey, m.SourceFile), []string{"doc_id", "embed_hash"})
	if err != nil {
		return err
	}
	old := map[string]string{}
	for _, r := range records {
		var data M
		if err = json.Unmarshal(r.Payload, &data); err != nil {
			return err
		}
		old[r.ID] = str(data, "embed_hash")
	}
	changed := []Chunk{}
	for _, c := range chunks {
		if old[c.ID] == sha([]byte(c.EmbedText())) {
			if err = i.q.json(ctx, "PUT", i.path+"/points/payload?wait=true", M{"payload": payload(c), "points": []string{c.ID}}, nil); err != nil {
				return err
			}
		} else {
			changed = append(changed, c)
		}
		delete(old, c.ID)
	}
	for start := 0; start < len(changed); start += i.cfg.EmbedBatch {
		batch := changed[start:min(start+i.cfg.EmbedBatch, len(changed))]
		texts := []string{}
		for _, c := range batch {
			texts = append(texts, c.EmbedText())
		}
		emb, err := i.Embed(ctx, texts)
		if err != nil {
			return err
		}
		points := []M{}
		for n, c := range batch {
			points = append(points, M{"id": c.ID, "vector": M{"dense": emb[n].Dense, "sparse": emb[n].Sparse}, "payload": payload(c)})
		}
		if err = i.q.json(ctx, "PUT", i.path+"/points?wait=true", M{"points": points}, nil); err != nil {
			return err
		}
	}
	if len(old) > 0 {
		ids := []string{}
		for id := range old {
			ids = append(ids, id)
		}
		if err = i.q.json(ctx, "POST", i.path+"/points/delete?wait=true", M{"points": ids}, nil); err != nil {
			return err
		}
	}
	return nil
}
