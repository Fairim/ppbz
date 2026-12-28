package rag

import (
	"bufio"
	"bytes"
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"io/fs"
	"log"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"
)

func atomicWrite(path string, data []byte, mode fs.FileMode) error {
	if err := os.MkdirAll(filepath.Dir(path), 0755); err != nil {
		return err
	}
	f, err := os.CreateTemp(filepath.Dir(path), ".rag-*")
	if err != nil {
		return err
	}
	defer os.Remove(f.Name())
	if err = f.Chmod(mode); err != nil {
		f.Close()
		return err
	}
	if _, err = f.Write(data); err != nil {
		f.Close()
		return err
	}
	if err = f.Sync(); err != nil {
		f.Close()
		return err
	}
	if err = f.Close(); err != nil {
		return err
	}
	return os.Rename(f.Name(), path)
}
func writeJSON(path string, data any) error {
	raw, err := json.MarshalIndent(data, "", "  ")
	if err != nil {
		return err
	}
	return atomicWrite(path, raw, 0644)
}
func saveMeta(dir string, m Meta) error {
	folder := filepath.Join(dir, m.DocID)
	entries, err := os.ReadDir(folder)
	if err != nil && !os.IsNotExist(err) {
		return err
	}
	last := 0
	for _, f := range entries {
		name := f.Name()
		if strings.HasPrefix(name, "v") && strings.HasSuffix(name, ".json") {
			n, _ := strconv.Atoi(name[1 : len(name)-5])
			last = max(last, n)
		}
	}
	if last > 0 {
		path := filepath.Join(folder, fmt.Sprintf("v%d.json", last))
		var old Meta
		if raw, err := os.ReadFile(path); err == nil && json.Unmarshal(raw, &old) == nil {
			m.Version = last
			left, _ := json.Marshal(old)
			right, _ := json.Marshal(m)
			if string(left) == string(right) {
				now := time.Now()
				return os.Chtimes(path, now, now)
			}
		}
	}
	m.Version = last + 1
	return writeJSON(filepath.Join(folder, fmt.Sprintf("v%d.json", m.Version)), m)
}
func storeDocument(ctx context.Context, cfg Config, index *Index, doc InputDocument, m Meta, chunks []Chunk) error {
	if index != nil {
		if err := index.Sync(ctx, m, chunks); err != nil {
			return err
		}
	}
	figDir := filepath.Join(cfg.Dir("figures"), figureKey(doc.Key))
	written := map[string]bool{}
	for _, page := range doc.Pages {
		for _, f := range page.Figures {
			filename := f.ID + ".png"
			if len(f.Image) == 0 || !figureIDRX.MatchString(filename) {
				continue
			}
			if err := atomicWrite(filepath.Join(figDir, filename), f.Image, 0644); err != nil {
				return err
			}
			written[filename] = true
		}
	}
	if files, err := os.ReadDir(figDir); err == nil {
		for _, file := range files {
			if !file.IsDir() && figureIDRX.MatchString(file.Name()) && !written[file.Name()] {
				if err = os.Remove(filepath.Join(figDir, file.Name())); err != nil {
					return err
				}
			}
		}
	}
	var out strings.Builder
	enc := json.NewEncoder(&out)
	enc.SetEscapeHTML(false)
	for _, c := range chunks {
		if err := enc.Encode(c); err != nil {
			return err
		}
	}
	if err := atomicWrite(filepath.Join(cfg.Dir("chunks"), m.DocID, "chunks.jsonl"), []byte(out.String()), 0644); err != nil {
		return err
	}
	if err := saveMeta(cfg.Dir("meta"), m); err != nil {
		return err
	}
	paths, _ := filepath.Glob(filepath.Join(cfg.Dir("chunks"), "*", "chunks.jsonl"))
	for _, path := range paths {
		if filepath.Base(filepath.Dir(path)) == m.DocID {
			continue
		}
		f, err := os.Open(path)
		if err != nil {
			return err
		}
		scanner := bufio.NewScanner(f)
		scanner.Buffer(make([]byte, 4096), 2<<20)
		var old Chunk
		if scanner.Scan() {
			json.Unmarshal(scanner.Bytes(), &old)
		}
		f.Close()
		if old.SourceFile == m.SourceFile && old.SourceKey == "" || old.SourceKey != "" && old.SourceKey == m.SourceKey {
			if err = os.Remove(path); err != nil {
				return err
			}
		}
	}
	return nil
}

var inputExt = regexp.MustCompile(`(?i)\.(?:json|md|markdown|txt|docx?|rtf|odt)$`)

func CollectFiles(paths []string) ([]string, error) {
	unique := map[string]bool{}
	for _, path := range paths {
		info, err := os.Stat(path)
		if err != nil {
			return nil, err
		}
		if !info.IsDir() {
			if inputExt.MatchString(path) {
				unique[path] = true
			}
			continue
		}
		err = filepath.WalkDir(path, func(p string, d fs.DirEntry, err error) error {
			if err != nil {
				return err
			}
			if !d.IsDir() && inputExt.MatchString(p) {
				unique[p] = true
			}
			return nil
		})
		if err != nil {
			return nil, err
		}
	}
	files := []string{}
	for p := range unique {
		files = append(files, p)
	}
	sort.Strings(files)
	return files, nil
}
func Ingest(ctx context.Context, cfg Config, paths []string, useLLM, indexed, reindex bool) error {
	files, err := CollectFiles(paths)
	if err != nil {
		return err
	}
	if len(files) == 0 {
		return errors.New("нет поддерживаемых документов")
	}
	var index *Index
	if indexed {
		index = NewIndex(cfg)
		if reindex {
			err = index.Recreate(ctx)
		} else {
			err = index.Ensure(ctx)
		}
		if err != nil {
			return err
		}
	}
	type prepared struct {
		path   string
		doc    InputDocument
		meta   Meta
		chunks []Chunk
		err    error
	}
	jobs := make(chan string)
	llmSlots := make(chan struct{}, max(1, cfg.LLMParallel))
	results := make(chan prepared)
	var wg sync.WaitGroup
	for n := 0; n < min(cfg.Workers, len(files)); n++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for p := range jobs {
				doc, err := LoadDocument(ctx, p)
				res := prepared{path: p, doc: doc, err: err}
				if err == nil {
					if useLLM && cfg.UseMeta {
						llmSlots <- struct{}{}
					}
					res.meta = ExtractMeta(ctx, doc, cfg, useLLM)
					if useLLM && cfg.UseMeta {
						<-llmSlots
					}
					res.chunks = ChunkDocument(doc, res.meta, cfg)
				}
				results <- res
			}
		}()
	}
	go func() {
		defer close(jobs)
		for _, p := range files {
			jobs <- p
		}
	}()
	go func() { wg.Wait(); close(results) }()
	failed := 0
	for res := range results {
		err := res.err
		if err == nil {
			err = storeDocument(ctx, cfg, index, res.doc, res.meta, res.chunks)
		}
		if err != nil {
			failed++
			log.Printf("%s: %v", res.path, err)
		} else {
			log.Printf("%s: %d чанков", res.path, len(res.chunks))
		}
	}
	if failed > 0 {
		return fmt.Errorf("ошибок при загрузке: %d из %d", failed, len(files))
	}
	return nil
}

var runFile = regexp.MustCompile(`^\d{3}(?:\.tables)?\.json$`)
var sourceID = regexp.MustCompile(`^[0-9a-f]{32}(?:[0-9a-f]{32})?$`)

func verifiedRoot(path string) string {
	p, err := filepath.EvalSymlinks(path)
	if err != nil {
		return ""
	}
	p, err = filepath.Abs(p)
	if err != nil {
		return ""
	}
	for {
		if filepath.Base(p) == "verified" && filepath.Base(filepath.Dir(p)) == "storage" {
			return p
		}
		parent := filepath.Dir(p)
		if parent == p {
			return ""
		}
		p = parent
	}
}
func readMap(path string) (M, error) {
	raw, err := os.ReadFile(path)
	if err != nil {
		return nil, err
	}
	var m M
	err = json.Unmarshal(bytes.TrimPrefix(raw, []byte{0xef, 0xbb, 0xbf}), &m)
	if m == nil && err == nil {
		err = errors.New("нет JSON объекта")
	}
	return m, err
}
func verifiedTime(s string) time.Time {
	for _, layout := range []string{time.RFC3339Nano, "2006-01-02T15:04:05.999999999", "2006-01-02 15:04:05", "2006-01-02"} {
		if t, err := time.Parse(layout, s); err == nil {
			return t
		}
	}
	return time.Time{}
}
func readVerified(path string) (M, error) {
	root := verifiedRoot(path)
	if root == "" {
		return nil, errors.New("документ должен находиться внутри storage/verified")
	}
	m, err := readMap(path)
	if err != nil {
		return nil, err
	}
	name := filepath.Base(path)
	if runFile.MatchString(name) {
		sid := filepath.Base(filepath.Dir(path))
		run := name[:3]
		report, err := readMap(filepath.Join(filepath.Dir(path), run+".submitted.json"))
		if err != nil {
			return nil, err
		}
		if !sourceID.MatchString(sid) || str(report, "source_id") != sid || str(report, "run_id") != run || fallback(str(m, "source_id"), sid) != sid {
			return nil, errors.New("идентификаторы документа и отчёта не совпадают")
		}
		m["verified_at"] = report["verified_at"]
		manifest, err := readMap(filepath.Join(filepath.Dir(root), "meta", sid+".manifest.json"))
		if err != nil && !os.IsNotExist(err) {
			return nil, err
		}
		if fallback(str(manifest, "source_id"), sid) != sid {
			return nil, errors.New("идентификатор манифеста не совпадает")
		}
		m["source_file"] = fallback(str(manifest, "original_name"), fallback(str(m, "source_file"), sid+".pdf"))
		m["source_sha256"] = fallback(str(manifest, "sha256"), fallback(str(m, "source_sha256"), sid))
		if !strings.HasSuffix(name, ".tables.json") {
			if pages, ok := m["pages"].([]any); ok {
				for _, v := range pages {
					p, ok := v.(M)
					if !ok || p["text"] != nil {
						continue
					}
					if lines, ok := p["lines"].([]any); ok {
						out := []string{}
						for _, line := range lines {
							l, ok := line.(M)
							if !ok {
								continue
							}
							row := []string{}
							if words, ok := l["words"].([]any); ok {
								for _, word := range words {
									if w, ok := word.(M); ok {
										row = append(row, anyText(w["text"]))
									}
								}
							}
							out = append(out, strings.Join(row, " "))
						}
						p["text"] = strings.Join(out, "\n")
					}
				}
			}
		}
	}
	if verifiedTime(str(m, "verified_at")).IsZero() || str(m, "source_file") == "" || str(m, "source_sha256") == "" {
		return nil, errors.New("нет корректного verified_at, source_file или source_sha256")
	}
	pages, ok := m["pages"].([]any)
	if !ok || len(pages) == 0 {
		return nil, errors.New("нет страниц документа")
	}
	for _, v := range pages {
		p, ok := v.(M)
		if !ok {
			return nil, errors.New("неверная страница")
		}
		has := false
		for _, k := range []string{"text", "markdown", "content", "tables", "figures"} {
			if _, ok := p[k]; ok {
				has = true
			}
		}
		if !has {
			return nil, errors.New("страница без содержимого")
		}
	}
	return m, nil
}
func ImportVerified(ctx context.Context, cfg Config, paths []string, useLLM, indexed bool) error {
	candidates := []string{}
	for _, path := range paths {
		if root := verifiedRoot(path); root != "" {
			files, err := CollectFiles([]string{path})
			if err != nil {
				return err
			}
			candidates = append(candidates, files...)
		} else {
			for _, root := range []string{filepath.Join(path, "storage", "verified"), filepath.Join(path, "verified")} {
				if verifiedRoot(root) != "" {
					files, err := CollectFiles([]string{root})
					if err != nil {
						return err
					}
					candidates = append(candidates, files...)
				}
			}
		}
	}
	sort.Strings(candidates)
	type selected struct {
		path string
		m    M
		when time.Time
	}
	best := map[string]selected{}
	for _, path := range candidates {
		name := filepath.Base(path)
		if filepath.Ext(path) != ".json" || name == "manifest.json" || strings.HasSuffix(name, ".submitted.json") || strings.HasSuffix(name, ".editor.json") {
			continue
		}
		if runFile.MatchString(name) && !strings.HasSuffix(name, ".tables.json") {
			if _, err := os.Stat(strings.TrimSuffix(path, ".json") + ".tables.json"); err == nil {
				continue
			}
		}
		m, err := readVerified(path)
		if err != nil {
			log.Printf("%s: %v", path, err)
			continue
		}
		key := str(m, "source_sha256")
		when := verifiedTime(str(m, "verified_at"))
		if prev, ok := best[key]; !ok || when.After(prev.when) {
			best[key] = selected{path, m, when}
		}
	}
	if len(best) == 0 {
		return errors.New("нет верифицированных JSON для RAG")
	}
	files := []string{}
	for key, sel := range best {
		dst := filepath.Join(cfg.Dir("verified"), "ocr", "ocr_"+sha([]byte(key))+".json")
		if existing, err := readMap(dst); err == nil && verifiedTime(str(existing, "verified_at")).After(sel.when) {
			files = append(files, dst)
			continue
		}
		for _, p := range sel.m["pages"].([]any) {
			page := p.(M)
			if figures, ok := page["figures"].([]any); ok {
				for _, v := range figures {
					f, ok := v.(M)
					if !ok {
						continue
					}
					if path := str(f, "image_path"); path != "" {
						image := filepath.Join(filepath.Dir(sel.path), path)
						if !within(verifiedRoot(sel.path), image) {
							return errors.New("рисунок находится вне storage/verified")
						}
						raw, err := os.ReadFile(image)
						if err != nil {
							return err
						}
						f["image"] = "data:image/png;base64," + base64.StdEncoding.EncodeToString(raw)
						delete(f, "image_path")
					}
				}
			}
		}
		if err := writeJSON(dst, sel.m); err != nil {
			return err
		}
		files = append(files, dst)
	}
	return Ingest(ctx, cfg, files, useLLM, indexed, false)
}
