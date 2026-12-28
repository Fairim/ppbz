package main

import (
	"context"
	"crypto/rand"
	"encoding/base64"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"log"
	"net/http"
	"os"
	"os/signal"
	"strings"
	"syscall"
	"time"

	"ppbz/rag/internal/rag"
)

func main() {
	if err := run(); err != nil {
		log.Print(err)
		os.Exit(1)
	}
}
func run() error {
	cfg := rag.LoadConfig()
	args := os.Args[1:]
	command := "serve"
	if len(args) > 0 {
		command = args[0]
		args = args[1:]
	}
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	switch command {
	case "serve":
		app, err := rag.NewServer(cfg)
		if err != nil {
			return err
		}
		defer app.Auth.Close()
		server := &http.Server{Addr: cfg.Address, Handler: app.Handler(), ReadHeaderTimeout: 10 * time.Second, IdleTimeout: 90 * time.Second}
		go func() {
			<-ctx.Done()
			shutdown, cancel := context.WithTimeout(context.Background(), 15*time.Second)
			defer cancel()
			server.Shutdown(shutdown)
		}()
		log.Printf("RAG Go listening on %s", cfg.Address)
		err = server.ListenAndServe()
		if errors.Is(err, http.ErrServerClosed) {
			return nil
		}
		return err
	case "ingest", "ocr-import":
		flags := flag.NewFlagSet(command, flag.ContinueOnError)
		noLLM := flags.Bool("no-llm", false, "disable LLM metadata extraction")
		noIndex := flags.Bool("no-index", false, "write meta/chunks only")
		reindex := flags.Bool("reindex", false, "recreate Qdrant collection")
		directory := flags.Bool("directory", false, "directory mode")
		workers := flags.Int("workers", cfg.Workers, "parallel preparation workers")
		flags.Bool("trace-chunking", false, "log chunking")
		options, paths := splitArgs(args)
		if err := flags.Parse(options); err != nil {
			return err
		}
		if *workers < 1 {
			return errors.New("workers must be positive")
		}
		cfg.Workers = *workers
		cfg.Directory = cfg.Directory || *directory
		if len(paths) == 0 {
			paths = []string{cfg.Dir("verified")}
		}
		if command == "ocr-import" {
			return rag.ImportVerified(ctx, cfg, paths, !*noLLM, !*noIndex)
		}
		return rag.Ingest(ctx, cfg, paths, !*noLLM, !*noIndex, *reindex)
	case "create-admin":
		flags := flag.NewFlagSet(command, flag.ContinueOnError)
		name := flags.String("username", "admin", "admin username")
		if err := flags.Parse(args); err != nil {
			return err
		}
		a, err := rag.NewAuth(cfg)
		if err != nil {
			return err
		}
		defer a.Close()
		random := make([]byte, 18)
		if _, err = rand.Read(random); err != nil {
			return err
		}
		password := base64.RawURLEncoding.EncodeToString(random)
		created, err := a.Bootstrap(*name, password)
		if err != nil {
			return err
		}
		if !created {
			return errors.New("Администратор уже существует; его пароль не изменён.")
		}
		fmt.Printf("Логин: %s\nПароль: %s\n", *name, password)
		return nil
	case "keygen":
		key := make([]byte, 32)
		if _, err := rand.Read(key); err != nil {
			return err
		}
		fmt.Println(base64.URLEncoding.EncodeToString(key))
		return nil
	case "encrypt":
		flags := flag.NewFlagSet(command, flag.ContinueOnError)
		input := flags.String("input", "", "JSON input")
		output := flags.String("output", "", "JSON output")
		keyFile := flags.String("key-file", "", "key file")
		if err := flags.Parse(args); err != nil {
			return err
		}
		if *keyFile != "" {
			raw, err := os.ReadFile(*keyFile)
			if err != nil {
				return err
			}
			cfg.FIOKey = strings.TrimSpace(strings.TrimPrefix(string(raw), "\ufeff"))
		}
		var raw []byte
		var err error
		if *input != "" {
			raw, err = os.ReadFile(*input)
		} else {
			raw, err = io.ReadAll(os.Stdin)
		}
		if err != nil {
			return err
		}
		var req struct {
			FIO      string
			Messages []rag.Message
			Model    *string
		}
		if json.Unmarshal([]byte(strings.TrimPrefix(string(raw), "\ufeff")), &req) != nil || len(req.Messages) == 0 {
			return errors.New("Неверный JSON запроса")
		}
		token, err := rag.EncryptRequest(cfg.FIOKey, req.FIO, req.Messages, req.Model)
		if err != nil {
			return err
		}
		data, err := json.Marshal(rag.M{"messages": req.Messages, "model": req.Model, "fio_encrypted": token})
		if err != nil {
			return err
		}
		if *output == "" {
			fmt.Println(string(data))
			return nil
		}
		f, err := os.OpenFile(*output, os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0600)
		if err != nil {
			return err
		}
		defer f.Close()
		_, err = f.Write(data)
		return err
	case "eval", "eval-objects", "profile-latency":
		flags := flag.NewFlagSet(command, flag.ContinueOnError)
		defaultQuestions := "backend/eval/questions.jsonl"
		if command == "eval-objects" {
			defaultQuestions = "backend/eval/objects.jsonl"
		}
		questions := flags.String("questions", defaultQuestions, "JSONL questions")
		out := flags.String("out", "", "JSON report")
		model := flags.String("model", "", "override model")
		only := flags.String("only", "", "comma-separated IDs")
		k := flags.Int("k", 5, "top-k")
		answers := flags.Bool("answers", false, "evaluate answers")
		check := flags.Bool("check", false, "validate questions against chunks on disk")
		tools := flags.Bool("tools", false, "tools only")
		toolsOnly := flags.Bool("tools-only", false, "tools only")
		quick := flags.Bool("quick", false, "quick questions")
		repeat := flags.Int("repeat", 1, "repeat answer evaluation")
		if err := flags.Parse(args); err != nil {
			return err
		}
		return rag.Evaluate(ctx, cfg, rag.EvalOptions{Questions: *questions, Out: *out, Model: *model, Only: *only, K: *k, Repeat: *repeat, Answers: *answers || command == "profile-latency", Check: *check, Tools: *tools || *toolsOnly, Objects: command == "eval-objects", Quick: *quick})
	case "ask":
		if len(args) == 0 {
			return errors.New("укажите вопрос")
		}
		s, err := rag.NewServer(cfg)
		if err != nil {
			return err
		}
		defer s.Auth.Close()
		s.Agent.Run(ctx, []rag.Message{{Role: "user", Content: strings.Join(args, " ")}}, cfg.Model, false, nil, func(event rag.M) {
			if event["type"] == "token" {
				fmt.Print(event["text"])
			} else if event["type"] == "error" {
				log.Print(event["message"])
			}
		})
		fmt.Println()
		return nil
	default:
		return fmt.Errorf("unknown command %q (serve, ingest, ocr-import, create-admin, keygen, encrypt, ask, eval, eval-objects, profile-latency)", command)
	}
}
func splitArgs(args []string) (options, paths []string) {
	for i := 0; i < len(args); i++ {
		s := args[i]
		if strings.HasPrefix(s, "-") {
			options = append(options, s)
			if s == "--workers" || s == "-workers" {
				if i+1 < len(args) {
					i++
					options = append(options, args[i])
				}
			}
		} else {
			paths = append(paths, s)
		}
	}
	return
}
