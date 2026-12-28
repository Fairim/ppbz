package rag

import (
	"bufio"
	"context"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"time"
)

type EvalOptions struct {
	Questions, Out, Model, Only           string
	K, Repeat                             int
	Answers, Check, Objects, Tools, Quick bool
}

func readQuestions(path, only string) ([]M, error) {
	file, err := os.Open(path)
	if err != nil {
		return nil, err
	}
	defer file.Close()
	ids := map[string]bool{}
	for _, id := range strings.Split(only, ",") {
		if id != "" {
			ids[id] = true
		}
	}
	rows := []M{}
	scanner := bufio.NewScanner(file)
	scanner.Buffer(make([]byte, 4096), 4<<20)
	for scanner.Scan() {
		line := strings.TrimSpace(scanner.Text())
		if line == "" || strings.HasPrefix(line, "//") {
			continue
		}
		var row M
		if err = json.Unmarshal([]byte(line), &row); err != nil {
			return nil, err
		}
		if len(ids) == 0 || ids[str(row, "id")] {
			rows = append(rows, row)
		}
	}
	return rows, scanner.Err()
}
func squash(s string) string { return strings.ReplaceAll(normalizedFIO(s), " ", "") }
func matchesExpected(c Chunk, q M) bool {
	return strings.HasPrefix(c.SourceFile, str(q, "source")) && strings.Contains(squash(c.Text), squash(str(q, "expect")))
}
func answerOK(q M, answer string, tools []string) bool {
	if str(q, "kind") == "smalltalk" {
		return len(tools) == 0 && strings.TrimSpace(answer) != ""
	}
	patterns, _ := q["answer"].([]any)
	for _, raw := range patterns {
		rx, err := regexp.Compile(squash(anyText(raw)))
		if err != nil || !rx.MatchString(squash(answer)) {
			return false
		}
	}
	return len(patterns) > 0 && answer != ""
}
func Evaluate(ctx context.Context, cfg Config, opt EvalOptions) error {
	questions, err := readQuestions(opt.Questions, opt.Only)
	if err != nil {
		return err
	}
	if len(questions) == 0 {
		return fmt.Errorf("no evaluation questions")
	}
	cfg.TopK = max(1, opt.K)
	if opt.Model != "" {
		cfg.Model = opt.Model
	}
	index := NewIndex(cfg)
	catalog, err := NewCatalog(cfg.Dir("meta"))
	if err != nil {
		return err
	}
	agent := NewAgent(cfg, index, catalog)
	if opt.Check {
		chunks := []Chunk{}
		files, _ := filepath.Glob(filepath.Join(cfg.Dir("chunks"), "*", "chunks.jsonl"))
		for _, path := range files {
			f, err := os.Open(path)
			if err != nil {
				return err
			}
			scan := bufio.NewScanner(f)
			scan.Buffer(make([]byte, 4096), 4<<20)
			for scan.Scan() {
				var c Chunk
				if err = json.Unmarshal(scan.Bytes(), &c); err != nil {
					f.Close()
					return err
				}
				chunks = append(chunks, c)
			}
			err = scan.Err()
			f.Close()
			if err != nil {
				return err
			}
		}
		for _, q := range questions {
			if str(q, "expect") == "" {
				continue
			}
			n := 0
			for _, c := range chunks {
				if matchesExpected(c, q) {
					n++
				}
			}
			if n != 1 {
				fmt.Printf("%s: совпадений %d\n", str(q, "id"), n)
			}
		}
		return nil
	}
	retrieval := []M{}
	answers := []M{}
	hit1, hitK, correct, strict := 0, 0, 0, 0
	mrr := 0.0
	for _, q := range questions {
		if opt.Quick && q["quick"] != true {
			continue
		}
		question := str(q, "q")
		if !opt.Objects && str(q, "expect") != "" {
			start := time.Now()
			chunks, err := index.Search(ctx, question, nil)
			if err != nil {
				return err
			}
			var rank any
			top := []string{}
			for n, c := range chunks {
				if n < 3 {
					top = append(top, c.SourceFile+" "+c.Ref)
				}
				if rank == nil && matchesExpected(c, q) {
					rank = n + 1
					hitK++
					mrr += 1 / float64(n+1)
					if n == 0 {
						hit1++
					}
				}
			}
			retrieval = append(retrieval, M{"id": q["id"], "rank": rank, "sec": time.Since(start).Seconds(), "top": top})
		}
		if opt.Answers || opt.Objects {
			for repeat := 0; repeat < max(1, opt.Repeat); repeat++ {
				start := time.Now()
				var first float64
				var answer strings.Builder
				calls := []string{}
				sources := []M{}
				var message any
				if opt.Tools {
					e := newExecutor(agent, indexScope{question, question, nil})
					data, err := e.run(ctx, "search_documents", M{"query": question})
					if err != nil {
						return err
					}
					answer.WriteString(data)
					refs := []string{}
					for n := range e.evidence {
						refs = append(refs, fmt.Sprintf("[%d]", n))
					}
					sources = e.cited(strings.Join(refs, " "))
					calls = append(calls, "search_documents")
				} else {
					request, cancel := context.WithTimeout(ctx, 5*time.Minute)
					agent.Run(request, []Message{{"user", question}}, cfg.Model, false, nil, func(event M) {
						switch event["type"] {
						case "token":
							if first == 0 {
								first = time.Since(start).Seconds()
							}
							answer.WriteString(str(event, "text"))
						case "tool":
							calls = append(calls, str(event, "name"))
						case "sources":
							sources, _ = event["items"].([]M)
						case "error":
							message = event["message"]
						}
					})
					cancel()
				}
				text := answer.String()
				ok := answerOK(q, text, calls)
				cite := "missing"
				if opt.Objects {
					ok = objectEval(q, sources, text)
					if ok {
						cite = "ok"
					}
				} else {
					for _, source := range sources {
						if strings.HasPrefix(str(source, "source_file"), str(q, "source")) {
							cite = "ok"
							break
						} else {
							cite = "wrong"
						}
					}
				}
				if ok {
					correct++
					if cite == "ok" || str(q, "kind") == "smalltalk" {
						strict++
					}
				}
				row := M{"id": q["id"], "answer": text, "tools": calls, "sources": sources, "error": message, "ok": ok, "cite": cite, "ttft": first, "sec": time.Since(start).Seconds()}
				answers = append(answers, row)
				fmt.Printf("%s: %v (%.1fs)\n", q["id"], ok, row["sec"])
			}
		}
	}
	summary := M{}
	if n := len(retrieval); n > 0 {
		summary["hit@1"] = float64(hit1) / float64(n)
		summary[fmt.Sprintf("hit@%d", opt.K)] = float64(hitK) / float64(n)
		summary["mrr"] = mrr / float64(n)
	}
	if n := len(answers); n > 0 {
		summary["accuracy"] = float64(correct) / float64(n)
		summary["strict_accuracy"] = float64(strict) / float64(n)
	}
	report := M{"summary": summary, "retrieval": retrieval, "answers": answers}
	raw, _ := json.MarshalIndent(summary, "", "  ")
	fmt.Println(string(raw))
	if opt.Out != "" {
		return writeJSON(opt.Out, report)
	}
	return nil
}
func objectEval(q M, sources []M, answer string) bool {
	kind := str(q, "kind")
	gold, _ := q["gold"].([]any)
	if kind == "absent" {
		for _, s := range sources {
			if !strings.HasPrefix(str(s, "source_file"), str(q, "doc")) {
				return false
			}
		}
		return regexp.MustCompile(`(?i)нет|не найден|отсутств`).MatchString(answer)
	}
	if kind == "ambiguous" {
		docs := map[string]bool{}
		for _, s := range sources {
			docs[str(s, "doc_id")] = true
		}
		return len(docs) > 1 || askedWhich.MatchString(answer)
	}
	for _, v := range gold {
		g, ok := v.(M)
		if !ok {
			continue
		}
		for _, s := range sources {
			if strings.HasPrefix(str(s, "source_file"), str(g, "source")) && strings.Contains(str(s, "point_ref"), str(g, "ref")) {
				if kind != "figure" {
					return true
				}
				if figs, ok := s["figures"].([]M); ok {
					for _, f := range figs {
						if str(f, "url") != "" {
							return true
						}
					}
				}
			}
		}
	}
	return false
}
