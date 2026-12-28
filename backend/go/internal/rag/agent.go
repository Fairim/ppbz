package rag

import (
	"bufio"
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"time"
	"unicode/utf8"
)

type Message struct {
	Role    string `json:"role"`
	Content string `json:"content"`
}
type ToolCall struct {
	ID       string `json:"id"`
	Type     string `json:"type"`
	Function struct {
		Name      string `json:"name"`
		Arguments string `json:"arguments"`
	} `json:"function"`
}
type completion struct {
	Text      string
	Calls     []ToolCall
	Truncated bool
}
type Agent struct {
	cfg     Config
	llm     HTTPClient
	index   *Index
	catalog *Catalog
	oneC    *oneCClient
}

func NewAgent(cfg Config, i *Index, c *Catalog) *Agent {
	return &Agent{
		cfg: cfg, llm: newClient(cfg.LLMURL, cfg.LLMKey, cfg.Timeout, cfg.TrustEnv),
		index: i, catalog: c,
		oneC: newOneCClient(cfg.OneCURL, cfg.OneCUser, cfg.OneCPassword, cfg.Timeout),
	}
}
func (a *Agent) Models(ctx context.Context) []string {
	out := []string{}
	var res struct{ Data []struct{ ID string } }
	if a.llm.json(ctx, "GET", "/models", nil, &res) == nil {
		for _, m := range res.Data {
			if m.ID != "" && !strings.Contains(strings.ToLower(m.ID), "embed") {
				out = append(out, m.ID)
			}
		}
	}
	sort.Strings(out)
	for _, m := range out {
		if m == a.cfg.Model {
			return out
		}
	}
	return append([]string{a.cfg.Model}, out...)
}

var fullWidth = regexp.MustCompile(`【\s*(\d{1,3}(?:\s*,\s*\d{1,3})*)[^】\n]{0,40}】`)
var textTool = regexp.MustCompile(`(?s)<tool_call>\s*(\{.*?\})\s*</tool_call>`)
var generalRefs = regexp.MustCompile("(?s)(```.*?(?:```|$)|`[^`\\n]*`)|\\[[\\d,\\s]+\\]")

func (a *Agent) step(ctx context.Context, client HTTPClient, model string, messages []M, tools bool, maxTokens int, emit func(M), extraTools ...M) (completion, error) {
	var result completion
	body := M{"model": model, "messages": messages, "temperature": 0.1, "stream": true}
	if tools {
		body["tools"] = json.RawMessage(Tools)
		if len(extraTools) > 0 {
			var definitions []M
			if err := json.Unmarshal([]byte(Tools), &definitions); err != nil {
				return result, err
			}
			body["tools"] = append(definitions, extraTools...)
		}
	}
	if maxTokens > 0 {
		body["max_completion_tokens"] = maxTokens
	}
	if a.cfg.Reasoning != "" {
		body["reasoning_effort"] = a.cfg.Reasoning
	}
	res, err := client.request(ctx, http.MethodPost, "/chat/completions", body)
	if err != nil {
		return result, err
	}
	defer res.Body.Close()
	calls := map[int]ToolCall{}
	scanner := bufio.NewScanner(res.Body)
	scanner.Buffer(make([]byte, 65536), 4*1024*1024)
	var raw strings.Builder
	shown := 0
	for scanner.Scan() {
		line := strings.TrimSpace(scanner.Text())
		if !strings.HasPrefix(line, "data:") {
			continue
		}
		data := strings.TrimSpace(strings.TrimPrefix(line, "data:"))
		if data == "[DONE]" {
			break
		}
		var event struct {
			Choices []struct {
				Finish string `json:"finish_reason"`
				Delta  struct {
					Content   string
					ToolCalls []struct {
						Index    int
						ID       string
						Function struct{ Name, Arguments string }
					} `json:"tool_calls"`
				}
			}
		}
		if err = json.Unmarshal([]byte(data), &event); err != nil {
			return result, err
		}
		if len(event.Choices) == 0 {
			continue
		}
		choice := event.Choices[0]
		result.Truncated = result.Truncated || choice.Finish == "length"
		for _, t := range choice.Delta.ToolCalls {
			call := calls[t.Index]
			if call.ID == "" {
				call.ID = fallback(t.ID, "call_"+randomToken(6))
				call.Type = "function"
			}
			call.Function.Name += t.Function.Name
			call.Function.Arguments += t.Function.Arguments
			calls[t.Index] = call
		}
		raw.WriteString(choice.Delta.Content)
		result.Text = fullWidth.ReplaceAllString(raw.String(), "[$1]")
		if emit != nil && len(calls) == 0 && !strings.HasPrefix("<tool_call>", strings.TrimSpace(result.Text)[:min(len(strings.TrimSpace(result.Text)), len("<tool_call>"))]) {
			end := len(result.Text)
			if pos := strings.LastIndex(result.Text, "【"); pos >= 0 && !strings.Contains(result.Text[pos:], "】") {
				end = pos
			}
			if end > shown {
				emit(M{"type": "token", "text": result.Text[shown:end]})
				shown = end
			}
		}
	}
	if err = scanner.Err(); err != nil {
		return result, err
	}
	keys := []int{}
	for k := range calls {
		keys = append(keys, k)
	}
	sort.Ints(keys)
	for _, k := range keys {
		result.Calls = append(result.Calls, calls[k])
	}
	if len(result.Calls) == 0 {
		for _, match := range textTool.FindAllStringSubmatch(result.Text, -1) {
			var args M
			if json.Unmarshal([]byte(match[1]), &args) != nil {
				continue
			}
			call := ToolCall{ID: "call_" + randomToken(6), Type: "function"}
			call.Function.Name = str(args, "name")
			b, _ := json.Marshal(args["arguments"])
			call.Function.Arguments = string(b)
			result.Calls = append(result.Calls, call)
		}
		if len(result.Calls) > 0 {
			result.Text = strings.TrimSpace(textTool.ReplaceAllString(result.Text, ""))
		} else if emit != nil && shown < len(result.Text) {
			emit(M{"type": "token", "text": result.Text[shown:]})
		}
	}
	return result, nil
}

var followup = regexp.MustCompile(`(?i)^\s*(?:а|и|ещ[её]|тогда)(?:\s|$)|(?:^|\s)(?:там|него|н[её]м)(?:\s|$)|(?:этом|этому|этого|указанном|данном)\s+(?:документ|файл|положени|приказ|пункт|таблиц)`)
var newDoc = regexp.MustCompile(`(?i)\.(?:pdf|docx?|rtf|odt|txt)|№\s*\S+|(?:в|из|по|согласно)\s+(?:документ|файл|приказ|постановлени|положени|инструкци|регламент|стандарт)`)
var smalltalk = regexp.MustCompile(`(?i)^\s*(?:привет|здравствуй\pL*|добр\pL+ (?:утро|день|вечер)|спасибо|благодарю|пока|до свидания|кто ты|что ты умеешь|как дела|ок|окей|понятно|хорошо)[\s.!?,]*$`)
var catalogRequest = regexp.MustCompile(`(?i)^\s*(?:(?:покажи|выведи|дай|предоставь|перечисли)\s+)?(?:список|перечень)|^\s*(?:перечисли|покажи|выведи|какие)\s+(?:все\s+|есть\s+)?(?:документ|приказ|постановлени|положени|инструкци|регламент|стандарт)`)
var askedWhich = regexp.MustCompile(`(?i)уточн|как(?:ой|ого)\s+(?:именно\s+)?документ|из\s+какого`)

func scopeQuestion(history []Message) string {
	questions := []string{}
	for _, m := range history {
		if m.Role == "user" {
			questions = append(questions, m.Content)
		}
	}
	if len(questions) == 0 {
		return ""
	}
	start := len(questions) - 1
	for start > 0 && followup.MatchString(questions[start]) && !newDoc.MatchString(questions[start]) {
		start--
	}
	return strings.Join(questions[start:], "\n")
}
func effectiveQuestion(history []Message) string {
	last := history[len(history)-1].Content
	if len(history) >= 3 && parseObject(last) == nil && history[len(history)-2].Role == "assistant" && askedWhich.MatchString(history[len(history)-2].Content) && parseObject(history[len(history)-3].Content) != nil {
		return strings.TrimRight(history[len(history)-3].Content, "?.!") + " из документа: " + last
	}
	return last
}
func (a *Agent) Run(ctx context.Context, history []Message, model string, expanded bool, selected *Meta, emit func(M)) {
	a.run(ctx, history, model, expanded, false, selected, emit)
}

func (a *Agent) run(ctx context.Context, history []Message, model string, expanded, reportAllowed bool, selected *Meta, emit func(M)) {
	sources := []M{}
	defer func() { emit(M{"type": "sources", "items": sources}); emit(M{"type": "done"}) }()
	if len(history) == 0 {
		return
	}
	model = fallback(model, a.cfg.Model)
	expanded = expanded && selected == nil
	question := effectiveQuestion(history)
	scope := scopeQuestion(history)
	documentsAnswer := selected != nil || (!expanded && !smalltalk.MatchString(question))
	system, finalNote := SystemPrompt, FinalAnswerNote
	if expanded {
		system, finalNote = expandedSystemPrompt, expandedFinalAnswerNote
	}
	var reportTools []M
	var reportResults []string
	if expanded && reportAllowed && a.cfg.OneCURL != "" {
		if a.oneC == nil {
			system += "\nПодключение отчета товарной сдачи 1С не настроено. Если пользователь просит эти данные, сообщи об этом и не придумывай показатели."
		} else if tool, err := a.oneC.reportTool(ctx); err == nil {
			reportTools = append(reportTools, tool)
			system += "\n" + productionReportPrompt
			system += "\nСегодня (московское время): " + time.Now().In(time.FixedZone("MSK", 3*60*60)).Format("2006-01-02")
			finalNote += "\nЕсли получен отчет 1С, используй его фактические данные и явно называй источник."
		} else {
			system += "\nФактический отчет товарной сдачи 1С сейчас недоступен. Если пользователь просит эти данные, сообщи о недоступности и не придумывай показатели."
		}
	}
	if selected != nil {
		system += "\nПользователь выбрал документ. Отвечай только по его фрагментам."
	}
	messages := []M{{"role": "system", "content": system}}
	for _, m := range history[max(0, len(history)-a.cfg.History):] {
		messages = append(messages, M{"role": m.Role, "content": m.Content})
	}
	messages[len(messages)-1]["content"] = question
	exec := newExecutor(a, indexScope{question, scope, selected})
	answer := ""
	catalogAnswer := ""
	forced := false
	emitTool := func(name string, args M) { emit(M{"type": "tool", "name": name, "args": args}) }
	handleError := func(err error) { emit(M{"type": "error", "message": err.Error()}) }
	if a.cfg.Direct && documentsAnswer && !followup.MatchString(question) && !catalogRequest.MatchString(question) && parseObject(question) == nil {
		args := M{"query": question}
		emitTool("search_documents", args)
		found, err := exec.run(ctx, "search_documents", args)
		if err != nil {
			handleError(err)
			return
		}
		if len(exec.evidence) > 0 {
			input := append(append([]M{}, messages...), M{"role": "user", "content": ForcedSearchNote + "\n\n" + found + "\n\n" + finalNote + " Вопрос: " + question})
			draft, err := a.step(ctx, a.llm, model, input, false, a.cfg.DirectTokens, nil)
			if err == nil && !draft.Truncated && len(draft.Calls) == 0 && a.grounded(ctx, model, history, question, draft.Text, exec) {
				emit(M{"type": "token", "text": draft.Text})
				sources = exec.cited(draft.Text)
				return
			}
		}
		exec = newExecutor(a, indexScope{question, scope, selected})
	}
	for n := 0; n <= a.cfg.Steps; n++ {
		last := n == a.cfg.Steps
		if last {
			messages = append(messages, M{"role": "user", "content": finalNote})
		}
		var streaming func(M)
		if !documentsAnswer && !expanded {
			streaming = emit
		}
		result, err := a.step(ctx, a.llm, model, messages, !last, 0, streaming, reportTools...)
		if err != nil {
			handleError(err)
			return
		}
		if expanded {
			for _, call := range result.Calls {
				if call.Function.Name != productionReportTool || len(reportTools) == 0 {
					documentsAnswer = true
				}
			}
		}
		if len(result.Calls) == 0 || last {
			answer = result.Text
			if documentsAnswer && len(exec.evidence) == 0 && !forced && catalogAnswer == "" && len(reportResults) == 0 {
				args := M{"query": question}
				emitTool("search_documents", args)
				data, err := exec.run(ctx, "search_documents", args)
				if err != nil {
					handleError(err)
					return
				}
				forced = true
				if len(exec.evidence) == 0 {
					answer = NotFoundAnswer
					break
				}
				messages = append(messages, M{"role": "user", "content": ForcedSearchNote + "\n\n" + data + "\n\nОтветь на вопрос: " + question})
				if last {
					r, e := a.step(ctx, a.llm, model, messages, false, 0, nil)
					if e != nil {
						handleError(e)
						return
					}
					answer = r.Text
					break
				}
				continue
			}
			break
		}
		messages = append(messages, M{"role": "assistant", "content": result.Text, "tool_calls": result.Calls})
		for _, call := range result.Calls {
			var args M
			if json.Unmarshal([]byte(call.Function.Arguments), &args) != nil || args == nil {
				args = M{}
			}
			emitTool(call.Function.Name, args)
			if call.Function.Name == productionReportTool {
				data := reportError("Инструмент отчета 1С недоступен для этого запроса")
				if len(reportTools) > 0 {
					data = a.oneC.callReport(ctx, args)
					reportResults = append(reportResults, data)
				}
				messages = append(messages, M{"role": "tool", "tool_call_id": call.ID, "content": data})
				continue
			}
			data, err := exec.run(ctx, call.Function.Name, args)
			if err != nil {
				handleError(err)
				return
			}
			if call.Function.Name == "list_documents" && catalogRequest.MatchString(question) {
				catalogAnswer = data
			}
			messages = append(messages, M{"role": "tool", "tool_call_id": call.ID, "content": data})
		}
	}
	if strings.TrimSpace(answer) == "" && ((documentsAnswer && len(exec.evidence) > 0 && catalogAnswer == "") || (expanded && !documentsAnswer) || len(reportResults) > 0) {
		messages = append(messages, M{"role": "user", "content": finalNote})
		result, err := a.step(ctx, a.llm, model, messages, false, 0, nil)
		if err == nil && len(result.Calls) == 0 {
			answer = result.Text
		}
	}
	if !documentsAnswer || (len(reportResults) > 0 && len(exec.evidence) == 0 && catalogAnswer == "") {
		if expanded {
			if strings.TrimSpace(answer) == "" {
				answer = expandedNotFoundAnswer
			}
			emit(M{"type": "token", "text": answer})
		} else if strings.TrimSpace(answer) == "" {
			emit(M{"type": "token", "text": NotFoundAnswer})
		}
		return
	}
	supported := a.grounded(ctx, model, history, question, answer, exec, reportResults...)
	if !supported && len(exec.evidence) > 0 && catalogAnswer == "" && exec.validRefs(answer) {
		payload := M{"question": question, "conversation": history, "draft": answer, "sources": exec.evidence}
		repairPrompt := RepairPrompt
		if len(reportResults) > 0 {
			payload["production_reports"] = reportResults
			repairPrompt += "\nУчитывай данные production_reports для фактов отчета 1С, называй отчет источником без ссылки [N]."
		}
		body, _ := json.Marshal(payload)
		r, err := a.step(ctx, a.llm, model, []M{{"role": "system", "content": repairPrompt}, {"role": "user", "content": string(body)}}, false, 0, nil)
		if err == nil && len(r.Calls) == 0 && a.grounded(ctx, model, history, question, r.Text, exec, reportResults...) {
			answer = r.Text
			supported = true
		}
	}
	if supported {
		sources = exec.cited(answer)
	} else if catalogAnswer != "" {
		answer = catalogAnswer
	} else if len(reportResults) > 0 {
		answer = "Не удалось подтвердить совместный ответ по отчету 1С и документам. Уточните, какие показатели отчета или требования документов необходимо показать."
	} else if expanded {
		input := []M{{"role": "system", "content": expandedGeneralExplanationPrompt}}
		input = append(input, messages[1:min(len(messages), 1+min(a.cfg.History, len(history)))]...)
		r, err := a.step(ctx, a.llm, model, input, false, 0, nil)
		if err != nil || len(r.Calls) > 0 || strings.TrimSpace(r.Text) == "" {
			answer = expandedGeneralExplanationOffer
		} else {
			explanation := strings.TrimSpace(generalRefs.ReplaceAllString(r.Text, "$1"))
			if explanation == "" {
				answer = expandedGeneralExplanationOffer
			} else {
				answer = expandedGeneralExplanationPrefix + explanation
			}
		}
	} else {
		answer = NotFoundAnswer
	}
	emit(M{"type": "token", "text": answer})
}
func (a *Agent) grounded(ctx context.Context, model string, history []Message, question, answer string, e *executor, reportResults ...string) bool {
	if !e.validRefs(answer) {
		return false
	}
	cited := e.cited(answer)
	if len(cited) == 0 && len(reportResults) == 0 {
		return false
	}
	evidence := map[int]string{}
	for _, s := range cited {
		n := s["n"].(int)
		if v, ok := e.evidence[n]; ok {
			evidence[n] = v
		} else {
			return false
		}
	}
	payload := M{"question": question, "conversation": history[max(0, len(history)-a.cfg.History):], "answer": answer, "sources": evidence}
	groundingPrompt := GroundingPrompt
	if len(reportResults) > 0 {
		payload["production_reports"] = reportResults
		groundingPrompt += "\nФакты о товарной сдаче должны следовать из production_reports. Для них достаточно назвать отчет 1С источником без [N]. Для фактических утверждений по документам по-прежнему нужны ссылки [N]."
	}
	raw, _ := json.Marshal(payload)
	client := a.llm
	if a.cfg.GroundingURL != "" {
		client = newClient(a.cfg.GroundingURL, a.cfg.LLMKey, a.cfg.Timeout, a.cfg.TrustEnv)
	}
	r, err := a.step(ctx, client, fallback(a.cfg.GroundingModel, model), []M{{"role": "system", "content": groundingPrompt}, {"role": "user", "content": string(raw)}}, false, 0, nil)
	if err != nil || r.Truncated || len(r.Calls) > 0 {
		return false
	}
	text := strings.TrimSpace(r.Text)
	text = strings.TrimSpace(strings.TrimSuffix(strings.TrimPrefix(strings.TrimPrefix(text, "```json"), "```"), "```"))
	var verdict struct{ Supported bool }
	return json.Unmarshal([]byte(text), &verdict) == nil && verdict.Supported
}

type indexScope struct {
	question, scope string
	selected        *Meta
}
type executor struct {
	a *Agent
	indexScope
	sources  []Chunk
	number   map[string]int
	evidence map[int]string
	objects  map[string]bool
	targets  map[string]bool
	used     int
}

func newExecutor(a *Agent, s indexScope) *executor {
	return &executor{a: a, indexScope: s, number: map[string]int{}, evidence: map[int]string{}, objects: map[string]bool{}, targets: map[string]bool{}}
}

var officeSuffix = regexp.MustCompile(`(?i)\.(?:docx?|rtf|odt)$`)

func pageLabel(c Chunk) string {
	if officeSuffix.MatchString(c.SourceFile) {
		return ""
	}
	if c.Page == c.End {
		return fmt.Sprintf("стр. %d", c.Page)
	}
	return fmt.Sprintf("стр. %d–%d", c.Page, c.End)
}
func (e *executor) render(chunks []Chunk) string {
	blocks := []string{}
	for _, c := range chunks {
		if e.selected != nil && c.DocID != e.selected.DocID {
			continue
		}
		n := e.number[c.ID]
		if n == 0 {
			n = len(e.sources) + 1
			e.sources = append(e.sources, c)
			e.number[c.ID] = n
		}
		text := c.Text
		if e.objects[c.ID] && c.Kind == "table" && runeLen(text) > 1500 {
			lines := strings.Split(text, "\n")
			kept := []string{}
			size := 0
			for _, line := range lines {
				if len(kept) > 0 && size+runeLen(line) > 1500 {
					break
				}
				kept = append(kept, line)
				size += runeLen(line) + 1
			}
			text = strings.Join(kept, "\n") + fmt.Sprintf("\n… (таблица целиком показана пользователю, поставь ссылку [%d])", n)
		}
		block := fmt.Sprintf("[%d] %s — %s\n%s", n, c.Meta().label(), joinNonempty(", ", c.Ref, pageLabel(c)), text)
		for _, figure := range c.Figures {
			if figure.Image {
				block += "\n(картинку рисунка пользователь видит под ответом)"
				break
			}
		}
		if _, ok := e.evidence[n]; ok {
			blocks = append(blocks, fmt.Sprintf("Источник [%d] уже показан выше.", n))
			continue
		}
		size := utf8.RuneCountInString(block)
		if e.used+size > e.a.cfg.ContextChars {
			blocks = append(blocks, "(ещё фрагменты не показаны: исчерпан лимит контекста)")
			break
		}
		e.used += size
		e.evidence[n] = block
		blocks = append(blocks, block)
	}
	return fallback(strings.Join(blocks, "\n\n"), "Ничего не найдено.")
}

var refRX = regexp.MustCompile(`\[([\d,\s]+)\]`)

func referenceNumbers(text string) []int {
	out := []int{}
	for _, m := range refRX.FindAllStringSubmatch(text, -1) {
		for _, s := range strings.Fields(strings.ReplaceAll(m[1], ",", " ")) {
			n, err := strconv.Atoi(s)
			if err == nil {
				out = append(out, n)
			}
		}
	}
	return out
}
func (e *executor) resolve(n int) int {
	if _, ok := e.evidence[n]; ok {
		return n
	}
	digits := strconv.Itoa(n)
	if len(digits) > 1 && strings.Trim(digits, string(digits[0])) == "" {
		d := int(digits[0] - '0')
		if _, ok := e.evidence[d]; ok {
			return d
		}
	}
	return 0
}
func (e *executor) validRefs(answer string) bool {
	for _, n := range referenceNumbers(answer) {
		if e.resolve(n) == 0 {
			return false
		}
	}
	return true
}
func (e *executor) cited(answer string) []M {
	numbers := map[int]bool{}
	allowed := map[string]bool{}
	for _, n := range referenceNumbers(answer) {
		n = e.resolve(n)
		if _, ok := e.evidence[n]; ok && n > 0 && n <= len(e.sources) {
			numbers[n] = true
			allowed[e.sources[n-1].DocID] = true
		}
	}
	for id := range e.targets {
		allowed[id] = true
	}
	out := []M{}
	for i, c := range e.sources {
		n := i + 1
		if _, ok := e.evidence[n]; !ok {
			continue
		}
		if !numbers[n] && !(e.objects[c.ID] && allowed[c.DocID]) {
			continue
		}
		var page, end any = c.Page, c.End
		if officeSuffix.MatchString(c.SourceFile) {
			page, end = nil, nil
		}
		figures := []M{}
		for _, f := range c.Figures {
			var url any
			if f.Image {
				url = "/api/v1/figures/" + f.Key + "/" + f.ID + ".png"
			}
			figures = append(figures, M{"id": f.ID, "page": f.Page, "caption": f.Caption, "url": url})
		}
		out = append(out, M{"n": n, "chunk_id": c.ID, "doc_id": c.DocID, "document": c.Meta().label(), "point_ref": c.Ref, "section": c.Section, "page": page, "page_end": end, "chunk_type": c.Kind, "text": c.Text, "source_file": c.SourceFile, "figures": figures})
	}
	return out
}

type docObject struct{ kind, number, appendix string }

var tableRX = regexp.MustCompile(`(?i)(?:^|[^\pL])табл(?:иц\pL*|\.)?\s*(?:№\s*)?([А-ЯЁA-Z]?\.?\s?\d+(?:\.\d+)*)`)
var figureRX = regexp.MustCompile(`(?i)(?:^|[^\pL])рис(?:ун\pL*|\.)\s*(?:№\s*)?([А-ЯЁA-Z]?\.?\s?\d+(?:[.-]\d+)*)`)
var appendixRX = regexp.MustCompile(`(?i)(?:^|[^\pL])приложени\pL*\s*(?:№\s*)?(\d+|[А-ЯЁA-Z])(?:$|[^\pL\pN])`)

func objectNumber(s string) string {
	r := strings.NewReplacer("A", "А", "B", "В", "C", "С", "E", "Е", "H", "Н", "K", "К", "M", "М", "O", "О", "P", "Р", "T", "Т", "X", "Х", "Y", "У", "-", ".", " ", "")
	return strings.TrimSuffix(r.Replace(strings.ToUpper(s)), ".")
}
func parseObject(text string) *docObject {
	app := ""
	if m := appendixRX.FindStringSubmatch(text); len(m) > 0 && !strings.Contains("квсоиуа", m[1]) {
		app = objectNumber(m[1])
	}
	if m := tableRX.FindStringSubmatch(text); len(m) > 0 {
		return &docObject{"table", objectNumber(m[1]), app}
	}
	if m := figureRX.FindStringSubmatch(text); len(m) > 0 {
		return &docObject{"figure", objectNumber(m[1]), ""}
	}
	if app != "" {
		return &docObject{"appendix", app, ""}
	}
	return nil
}
func (o *docObject) matches(c Chunk) bool {
	if o.kind == "appendix" {
		return strings.HasPrefix(normalizedFIO(c.Ref), "приложение "+strings.ToLower(o.number))
	}
	if c.Kind != o.kind {
		return false
	}
	for _, text := range []string{c.Ref, strings.SplitN(c.Text, "\n", 2)[0]} {
		other := parseObject(text)
		if other != nil && other.kind == o.kind && other.number == o.number && (o.appendix == "" || other.appendix == o.appendix) {
			return true
		}
	}
	for _, f := range c.Figures {
		other := parseObject(f.Caption)
		if other != nil && other.number == o.number && o.kind == "figure" {
			return true
		}
	}
	return false
}
func (e *executor) target(args M) ([]Meta, bool) {
	if e.selected != nil {
		return []Meta{*e.selected}, true
	}
	found, strong := e.a.catalog.Match(e.scope, false)
	if strong {
		return found, true
	}
	if name := str(args, "document"); name != "" && strings.Contains(normalizedFIO(e.scope), normalizedFIO(name)) {
		if docs, _ := e.a.catalog.Match(name, true); len(docs) > 0 {
			return docs, true
		}
	}
	if n := str(args, "doc_number"); n != "" && containsToken(normalizedFIO(e.scope), normalizedFIO(n)) {
		if docs := e.a.catalog.Find(M{"doc_number": n}, 50); len(docs) > 0 {
			return docs, true
		}
	}
	return found, false
}
func (e *executor) object(ctx context.Context, o *docObject, docs []Meta) (string, bool, error) {
	if len(docs) == 0 {
		if o.kind == "appendix" {
			return "", false, nil
		}
		rows, err := e.a.index.Scroll(ctx, must(match("chunk_type", o.kind)), true)
		if err != nil {
			return "", false, err
		}
		chunks, err := toChunks(rows)
		if err != nil {
			return "", false, err
		}
		seen := map[string]bool{}
		for _, c := range chunks {
			if o.matches(c) && !seen[c.DocID] {
				if m, ok := e.a.catalog.Get(c.DocID); ok {
					docs = append(docs, m)
					seen[c.DocID] = true
				}
			}
		}
		if len(docs) == 0 {
			return "", false, nil
		}
		if len(docs) > 1 {
			lines := []Chunk{}
			for _, c := range chunks {
				if o.matches(c) && seen[c.DocID] {
					lines = append(lines, c)
					delete(seen, c.DocID)
				}
			}
			return "Объект есть в нескольких документах. Уточни, какой документ нужен.\n" + e.render(lines[:min(10, len(lines))]), true, nil
		}
	}
	hits := []Chunk{}
	for _, m := range docs {
		chunks, err := e.a.index.Chunks(ctx, m.DocID)
		if err != nil {
			return "", false, err
		}
		for _, c := range chunks {
			if o.matches(c) {
				hits = append(hits, c)
				e.objects[c.ID] = true
				e.targets[c.DocID] = true
			}
		}
	}
	if len(hits) == 0 {
		return "Запрошенного объекта в выбранном документе нет.", true, nil
	}
	return e.render(hits[:min(12, len(hits))]), true, nil
}
func (e *executor) run(ctx context.Context, name string, args M) (string, error) {
	docs, strong := e.target(args)
	switch name {
	case "list_documents":
		if e.selected != nil {
			args["doc_id"] = e.selected.DocID
		}
		found := e.a.catalog.Find(args, 50)
		lines := []string{}
		for _, m := range found {
			lines = append(lines, "- "+m.label()+" (файл "+m.SourceFile+")")
		}
		if len(lines) == 0 {
			return "Документы не найдены.", nil
		}
		return fmt.Sprintf("Найдено документов: %d\n%s", len(lines), strings.Join(lines, "\n")), nil
	case "search_documents":
		query := fallback(str(args, "query"), e.question)
		obj := parseObject(query)
		if obj == nil && len(e.objects) == 0 {
			obj = parseObject(e.question)
		}
		if obj != nil {
			if text, ok, err := e.object(ctx, obj, docs); ok || err != nil {
				return text, err
			}
		}
		var conditions []M
		if strong {
			ids, keys := []string{}, []string{}
			for _, m := range docs {
				ids = append(ids, m.DocID)
				if m.SourceKey != "" {
					keys = append(keys, m.SourceKey)
				}
				e.targets[m.DocID] = true
			}
			conditions = append(conditions, anyMatch("doc_id", ids))
			if len(keys) == len(ids) && len(keys) > 0 {
				conditions = append(conditions, anyMatch("source_key", keys))
			}
		}
		people, err := e.a.index.Directory(ctx, query+"\n"+e.question, conditions)
		if err != nil {
			return "", err
		}
		if len(people) > 0 {
			return e.render(people), nil
		}
		var filter M
		if len(conditions) > 0 {
			filter = must(conditions...)
		}
		chunks, err := e.a.index.Search(ctx, query, filter)
		if err != nil {
			return "", err
		}
		if !strong {
			soft := []M{}
			if v := str(args, "doc_type"); v != "" {
				soft = append(soft, match("doc_type", capFirst(v)))
			}
			if v := str(args, "doc_number"); v != "" && containsToken(normalizedFIO(e.scope), normalizedFIO(v)) {
				soft = append(soft, match("doc_number", normalizeNumber(v)))
			}
			dateRange := M{}
			if v := validDate(str(args, "date_from")); v != "" {
				dateRange["gte"] = v
			}
			if v := validDate(str(args, "date_to")); v != "" {
				dateRange["lte"] = v
			}
			if len(dateRange) > 0 {
				soft = append(soft, M{"key": "doc_date", "range": dateRange})
			}
			if len(soft) > 0 {
				filtered, err := e.a.index.Search(ctx, query, must(soft...))
				if err != nil {
					return "", err
				}
				chunks = fuse(filtered, chunks)
				chunks = chunks[:min(len(chunks), e.a.cfg.TopK)]
			}
		}
		if query != e.question && strings.TrimSpace(e.question) != "" {
			other, err := e.a.index.Search(ctx, e.question, filter)
			if err != nil {
				return "", err
			}
			chunks = fuse(chunks, other)
			chunks = chunks[:min(len(chunks), e.a.cfg.TopK)]
		}
		return e.render(chunks), nil
	case "get_section":
		ref := str(args, "point_ref")
		if ref != "" && parseObject(ref) == nil {
			if object := parseObject(e.question); object != nil && objectNumber(ref) == object.number {
				if object.kind == "table" {
					ref = "таблица " + ref
				} else if object.kind == "figure" {
					ref = "рисунок " + ref
				}
			}
		}
		if o := parseObject(ref); o != nil && (len(docs) > 0 || args["source"] == nil) {
			if text, ok, err := e.object(ctx, o, docs); ok || err != nil {
				return text, err
			}
		}
		var src *Chunk
		if n, ok := args["source"].(float64); ok && n >= 1 && int(n) <= len(e.sources) {
			src = &e.sources[int(n)-1]
			if len(docs) == 0 {
				docs = []Meta{src.Meta()}
			}
		}
		if len(docs) == 0 && ref != "" {
			found, err := e.a.index.Search(ctx, fallback(e.question, ref), nil)
			if err != nil {
				return "", err
			}
			seen := map[string]bool{}
			for _, c := range found {
				if !seen[c.DocID] {
					docs = append(docs, c.Meta())
					seen[c.DocID] = true
				}
			}
		}
		if len(docs) == 0 {
			return "Укажи source [N] или document, либо сначала найди документ.", nil
		}
		wanted := []Chunk{}
		for _, m := range docs {
			chunks, err := e.a.index.Chunks(ctx, m.DocID)
			if err != nil {
				return "", err
			}
			for _, c := range chunks {
				base := strings.TrimSpace(regexp.MustCompile(`\s*\((?:ч\.|строки|часть) .+\)$`).ReplaceAllString(c.Ref, ""))
				if ref != "" && (base == ref || strings.HasSuffix(base, ", "+ref) || strings.HasPrefix(base, ref+".")) || ref == "" && src != nil && c.Seq >= src.Seq-1 && c.Seq <= src.Seq+1 {
					wanted = append(wanted, c)
				}
			}
		}
		return e.render(wanted[:min(len(wanted), 12)]), nil
	default:
		return "Неизвестный инструмент: " + name, nil
	}
}
