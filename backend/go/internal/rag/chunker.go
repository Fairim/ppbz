package rag

import (
	"context"
	"encoding/json"
	"fmt"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"time"
	"unicode"
)

var dateRX = regexp.MustCompile(`(?:^|\D)(\d{1,2})[.\-/](\d{1,2})[.\-/](\d{4})(?:\D|$)`)
var isoRX = regexp.MustCompile(`\d{4}-\d{2}-\d{2}`)
var monthDateRX = regexp.MustCompile(`(?i)(\d{1,2})\s+(января|февраля|марта|апреля|мая|июня|июля|августа|сентября|октября|ноября|декабря)\s+(\d{4})`)

func capFirst(s string) string {
	r := []rune(strings.ToLower(s))
	if len(r) > 0 {
		r[0] = unicode.ToUpper(r[0])
	}
	return string(r)
}
func firstDate(text string) string {
	for _, m := range dateRX.FindAllStringSubmatch(text, -1) {
		d, _ := strconv.Atoi(m[1])
		mo, _ := strconv.Atoi(m[2])
		y, _ := strconv.Atoi(m[3])
		if date := validDate(fmt.Sprintf("%04d-%02d-%02d", y, mo, d)); date != "" {
			return date
		}
	}
	if m := monthDateRX.FindStringSubmatch(text); len(m) > 0 {
		months := []string{"января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября", "октября", "ноября", "декабря"}
		for i, month := range months {
			if strings.EqualFold(month, m[2]) {
				d, _ := strconv.Atoi(m[1])
				return validDate(fmt.Sprintf("%s-%02d-%02d", m[3], i+1, d))
			}
		}
	}
	return validDate(isoRX.FindString(text))
}
func validDate(s string) string {
	if _, err := time.Parse("2006-01-02", s); err != nil {
		return ""
	}
	return s
}
func ExtractMeta(ctx context.Context, doc InputDocument, cfg Config, useLLM bool) Meta {
	m := Meta{SourceFile: doc.SourceFile, SourceSHA: doc.SHA, SourceKey: doc.Key, Status: "active", Pages: len(doc.Pages), Version: 1, ExtractedBy: map[string]string{}}
	headers := map[string]int{}
	var head strings.Builder
	for i, p := range doc.Pages {
		if p.Header != "" {
			headers[p.Header]++
			if headers[p.Header] > headers[m.PageHeader] {
				m.PageHeader = p.Header
			}
		}
		if i >= 2 {
			continue
		}
		head.WriteString(p.Header + "\n")
		cursor := 0
		runes := []rune(p.Text)
		tables := append([]*InputTable{}, p.Tables...)
		sort.SliceStable(tables, func(i, j int) bool {
			pos := func(t *InputTable) int {
				if t.Position == nil {
					return len(runes)
				}
				return min(len(runes), *t.Position)
			}
			return pos(tables[i]) < pos(tables[j])
		})
		for _, t := range tables {
			pos := len(runes)
			if t.Position != nil {
				pos = min(len(runes), max(cursor, *t.Position))
			}
			head.WriteString(string(runes[cursor:pos]) + "\n\n")
			for _, row := range t.Rows {
				head.WriteString(strings.Join(uniqueValues(row), "\n\n") + "\n\n")
			}
			cursor = pos
		}
		head.WriteString(string(runes[cursor:]) + "\n")
	}
	text := runePrefix(head.String(), 12000)
	inferRequisites(&m, text, doc)
	if useLLM && cfg.UseMeta {
		client := newClient(cfg.LLMURL, cfg.LLMKey, cfg.Timeout, cfg.TrustEnv)
		body := M{"model": fallback(cfg.ExtractModel, cfg.Model), "temperature": 0, "messages": []M{{"role": "system", "content": MetaSystem}, {"role": "user", "content": text}}, "response_format": M{"type": "json_schema", "json_schema": M{"name": "doc_meta", "schema": json.RawMessage(MetaSchema), "strict": true}}}
		if cfg.Reasoning != "" {
			body["reasoning_effort"] = cfg.Reasoning
		}
		var res struct {
			Choices []struct{ Message struct{ Content string } }
		}
		if err := client.json(ctx, "POST", "/chat/completions", body, &res); err == nil && len(res.Choices) > 0 {
			var fields M
			if json.Unmarshal([]byte(res.Choices[0].Message.Content), &fields) == nil {
				for _, field := range []struct {
					name   string
					target *string
				}{{"doc_type", &m.DocType}, {"doc_number", &m.DocNumber}, {"doc_date", &m.DocDate}, {"title", &m.Title}, {"department", &m.Department}, {"organization", &m.Organization}} {
					v := strings.TrimSpace(str(fields, field.name))
					if v == "" || *field.target != "" {
						continue
					}
					switch field.name {
					case "doc_date":
						date := v
						if len(v) == 4 {
							date = v + "-01-01"
						} else if len(v) == 7 {
							date = v + "-01"
						}
						if validDate(date) == "" || !strings.Contains(text, v[:min(4, len(v))]) {
							continue
						}
						m.DatePrecision = map[int]string{4: "year", 7: "month", 10: "full"}[len(v)]
						v = date
					case "doc_number":
						v = normalizeNumber(v)
						if !strings.Contains(normalizedFIO(text), normalizedFIO(v)) {
							continue
						}
					case "title", "organization":
						words := stems(v)
						source := stems(text)
						matched := 0
						for w := range words {
							if source[w] {
								matched++
							}
						}
						if len(words) > 0 && matched*2 < len(words) {
							continue
						}
					}
					*field.target = v
					m.ExtractedBy[field.name] = "llm"
				}
			}
		}
	}
	if m.Title == "" {
		m.Title = fallback(doc.Title, titleFromFilename(doc.SourceFile))
		if doc.Title != "" {
			m.ExtractedBy["title"] = "source"
		} else if m.Title != "" {
			m.ExtractedBy["title"] = "file"
		}
	}
	m.DocID = docID(m)
	return m
}

type block struct {
	text          string
	page          int
	table         *InputTable
	figure        *InputFigure
	before, after string
}

func cleanRows(t *InputTable, page int) {
	width := 0
	for _, row := range t.Rows {
		width = max(width, len(row))
	}
	rows := [][]string{}
	known := t.Groups != nil
	groups := map[int]bool{}
	head := 0
	for i, row := range t.Rows {
		row = append(row, make([]string, width-len(row))...)
		nonempty := false
		for j, v := range row {
			row[j] = cleanLine(v)
			nonempty = nonempty || row[j] != ""
		}
		if !nonempty {
			continue
		}
		if t.Groups[i] {
			groups[len(rows)] = true
		}
		if t.HeaderRows != nil && i < *t.HeaderRows {
			head++
		}
		rows = append(rows, row)
	}
	t.Rows = rows
	if t.HeaderRows != nil {
		t.HeaderRows = &head
	}
	if known {
		t.Groups = groups
	}
	for range rows {
		t.Pages = append(t.Pages, page)
		t.Ends = append(t.Ends, page)
	}
}
func equalRow(a, b []string) bool { return strings.Join(a, "\x00") == strings.Join(b, "\x00") }
func appendTable(t, part *InputTable) {
	if len(part.Rows) == 0 || len(t.Rows) == 0 {
		return
	}
	skip := 0
	if part.HeaderRows != nil {
		skip = min(*part.HeaderRows, len(part.Rows))
	} else {
		head := 1
		if t.HeaderRows != nil {
			head = max(1, *t.HeaderRows)
		}
		for skip < len(part.Rows) && skip < head && skip < len(t.Rows) && equalRow(part.Rows[skip], t.Rows[skip]) {
			skip++
		}
	}
	width := max(len(t.Rows[0]), len(part.Rows[0]))
	for i := range t.Rows {
		t.Rows[i] = append(t.Rows[i], make([]string, width-len(t.Rows[i]))...)
	}
	for i := range part.Rows {
		part.Rows[i] = append(part.Rows[i], make([]string, width-len(part.Rows[i]))...)
	}
	if part.ContinuesRow && skip < len(part.Rows) {
		last := t.Rows[len(t.Rows)-1]
		for i, v := range part.Rows[skip] {
			if v != "" && last[i] == "" {
				delete(t.Groups, len(t.Rows)-1)
				break
			}
		}
		for i, v := range part.Rows[skip] {
			if v != "" && v != last[i] {
				if last[i] != "" && strings.HasSuffix(last[i], "-") && unicode.IsLower([]rune(v)[0]) {
					last[i] = strings.TrimSuffix(last[i], "-") + v
				} else {
					last[i] = joinNonempty("\n", last[i], v)
				}
			}
		}
		t.Ends[len(t.Ends)-1] = part.Ends[skip]
		skip++
	}
	offset := len(t.Rows) - skip
	if t.Groups != nil {
		for g := range part.Groups {
			if g >= skip {
				t.Groups[g+offset] = true
			}
		}
	}
	t.Rows = append(t.Rows, part.Rows[skip:]...)
	t.Pages = append(t.Pages, part.Pages[skip:]...)
	t.Ends = append(t.Ends, part.Ends[skip:]...)
}
func linearize(doc InputDocument) []block {
	blocks := []block{}
	byID := map[string]*InputTable{}
	for _, p := range doc.Pages {
		runes := []rune(p.Text)
		type event struct {
			pos int
			t   *InputTable
			f   *InputFigure
		}
		events := []event{}
		for _, t := range p.Tables {
			pos := len(runes)
			if t.Position != nil {
				pos = min(pos, max(0, *t.Position))
			}
			events = append(events, event{pos, t, nil})
		}
		for i := range p.Figures {
			f := &p.Figures[i]
			pos := len(runes)
			if f.Position != nil {
				pos = min(pos, max(0, *f.Position))
			}
			events = append(events, event{pos, nil, f})
		}
		sort.SliceStable(events, func(i, j int) bool { return events[i].pos < events[j].pos })
		cur := 0
		addText := func(text string) {
			if text = cleanText(text); text != "" {
				blocks = append(blocks, block{text: text, page: p.Page})
			}
		}
		first := true
		for _, e := range events {
			if fragment := string(runes[cur:e.pos]); strings.TrimSpace(fragment) != "" {
				addText(fragment)
				first = false
			}
			if e.t != nil {
				original := e.t
				copyTable := *original
				copyTable.Rows = make([][]string, len(original.Rows))
				for i, row := range original.Rows {
					copyTable.Rows[i] = append([]string{}, row...)
				}
				if original.Groups != nil {
					copyTable.Groups = map[int]bool{}
					for k, v := range original.Groups {
						copyTable.Groups[k] = v
					}
				}
				copyTable.Pages = nil
				copyTable.Ends = nil
				t := &copyTable
				cleanRows(t, p.Page)
				if len(t.Rows) > 0 {
					target := byID[t.Continues]
					if target == nil && first && len(blocks) > 0 && blocks[len(blocks)-1].table != nil {
						prev := blocks[len(blocks)-1].table
						if len(prev.Rows[0]) == len(t.Rows[0]) && (t.ID == "" || t.Continues == "" && (t.Caption == "" || t.Caption == prev.Caption) && p.Page == prev.Ends[len(prev.Ends)-1]+1 && sameDirectoryHeader(prev, t)) {
							target = prev
						}
					}
					if target != nil {
						appendTable(target, t)
						if t.ID != "" {
							byID[t.ID] = target
						}
					} else {
						if t.ID != "" {
							byID[t.ID] = t
						}
						if stampTable(t, p.Page, doc.Pages[0].Page, e.pos) {
							for _, row := range t.Rows {
								for _, value := range uniqueValues(row) {
									addText(value)
								}
							}
						} else {
							blocks = append(blocks, block{page: p.Page, table: t})
						}
					}
				}
			} else {
				if e.f.Caption != "" {
					addText(e.f.Caption)
				}
				before := cleanLine(string(runes[max(0, e.pos-300):e.pos]))
				after := cleanLine(string(runes[e.pos:min(len(runes), e.pos+300)]))
				after = strings.TrimSpace(strings.TrimPrefix(after, e.f.Caption))
				blocks = append(blocks, block{page: p.Page, figure: e.f, before: before, after: after})
			}
			cur = e.pos
			first = false
		}
		addText(string(runes[cur:]))
	}
	return blocks
}
func numberRow(row []string) bool {
	if len(row) < 2 {
		return false
	}
	for i, s := range row {
		if strings.TrimSpace(s) != strconv.Itoa(i+1) {
			return false
		}
	}
	return true
}
func uniqueValues(row []string) []string {
	seen := map[string]bool{}
	out := []string{}
	for _, s := range row {
		if s != "" && !seen[s] {
			seen[s] = true
			out = append(out, s)
		}
	}
	return out
}
func mdRowText(row []string) string {
	cells := []string{}
	for _, s := range row {
		cells = append(cells, strings.ReplaceAll(cleanLine(s), "|", `\|`))
	}
	return "| " + strings.Join(cells, " | ") + " |"
}

type normalizedTable struct {
	header      []string
	body        [][]string
	groups      map[int]string
	pages, ends []int
}

func normalizeTable(t *InputTable) normalizedTable {
	head := 1
	if t.HeaderRows != nil {
		head = *t.HeaderRows
	} else {
		for i, row := range t.Rows[:min(len(t.Rows), 4)] {
			if numberRow(row) {
				head = i
				if i == 0 {
					head = 2
				}
				break
			}
		}
	}
	head = min(head, len(t.Rows), 8)
	width := len(t.Rows[0])
	out := normalizedTable{header: make([]string, width), groups: map[int]string{}}
	for col := 0; col < width; col++ {
		parts := []string{}
		for _, row := range t.Rows[:head] {
			if numberRow(row) {
				continue
			}
			if v := row[col]; v != "" && (len(parts) == 0 || parts[len(parts)-1] != v) {
				parts = append(parts, v)
			}
		}
		out.header[col] = strings.Join(parts, " / ")
	}
	for i := head; i < len(t.Rows); i++ {
		row := t.Rows[i]
		if numberRow(row) {
			continue
		}
		values := uniqueValues(row)
		if len(values) == 1 && hasLetter(values[0]) && (t.Groups[i] || t.Groups == nil && len(row) > 1) {
			out.groups[len(out.body)] = values[0]
		}
		out.body = append(out.body, append([]string{}, row...))
		out.pages = append(out.pages, t.Pages[i])
		out.ends = append(out.ends, t.Ends[i])
	}
	for i := 1; i < len(out.header); {
		compatible := out.header[i-1] == out.header[i] || out.header[i-1] == "" || out.header[i] == ""
		for r, row := range out.body {
			if out.groups[r] == "" && row[i-1] != "" && row[i] != "" && row[i-1] != row[i] {
				compatible = false
				break
			}
		}
		if !compatible {
			i++
			continue
		}
		out.header[i-1] = fallback(out.header[i-1], out.header[i])
		out.header = append(out.header[:i], out.header[i+1:]...)
		for r, row := range out.body {
			row[i-1] = fallback(row[i-1], row[i])
			out.body[r] = append(row[:i], row[i+1:]...)
		}
	}
	return out
}
func (t normalizedTable) line(i int) string {
	if group := t.groups[i]; group != "" {
		row := make([]string, len(t.header))
		row[0] = group
		return mdRowText(row)
	}
	return mdRowText(t.body[i])
}

var pointRX = regexp.MustCompile(`^\s*(\d+(?:\.\d+)*)(?:\.|\))?\s+(.+)`)
var appendixHeading = regexp.MustCompile(`(?i)^\s*приложение\s*(?:№\s*)?([А-ЯЁA-Z]|\d+)(?:\s|$)`)
var numericPage = regexp.MustCompile(`^[-–— ]*\d{1,3}[-–— ]*$`)

func splitText(text string, limit int) []string {
	runes := []rune(text)
	out := []string{}
	for len(runes) > limit {
		end := limit
		for j := limit - 1; j >= limit/2; j-- {
			if runes[j] == '\n' || unicode.IsSpace(runes[j]) {
				end = j
				break
			}
		}
		out = append(out, strings.TrimSpace(string(runes[:end])))
		runes = runes[end:]
		for len(runes) > 0 && unicode.IsSpace(runes[0]) {
			runes = runes[1:]
		}
	}
	if s := strings.TrimSpace(string(runes)); s != "" {
		out = append(out, s)
	}
	return out
}
func figureKey(key string) string {
	if strings.HasPrefix(key, "sha256:") && figureKeyRX.MatchString(key[7:]) {
		return key[7:]
	}
	return sha([]byte(key))[:40]
}
func ChunkDocument(doc InputDocument, m Meta, cfg Config) []Chunk {
	chunks := []Chunk{}
	occ := map[string]int{}
	appendix, section, ref := "", "", "преамбула"
	headings := map[string]string{}
	tableCount := 0
	add := func(kind, ref, section, text string, page, end int, figure []Figure, entry *Chunk) {
		if text == "" {
			return
		}
		if figure == nil {
			figure = []Figure{}
		}
		if appendix != "" && !strings.HasPrefix(ref, "приложение") {
			ref = appendix + ", " + ref
		}
		c := Chunk{ID: chunkID(m.DocID, ref, occ[ref]), DocID: m.DocID, Seq: len(chunks), Kind: kind, Ref: ref, Section: section, Text: text, Page: page, End: end, Hash: sha([]byte(text)), DocType: m.DocType, DocNumber: m.DocNumber, DocDate: m.DocDate, Title: truncateTitle(m.Title, cfg.TitleLimit), Organization: m.Organization, Status: m.Status, SourceFile: m.SourceFile, SourceKey: m.SourceKey, Figures: figure}
		occ[ref]++
		if kind == "directory_entry" || kind == "table" && strings.Contains(ref, ", строка ") {
			row := ref[strings.LastIndex(ref, " ")+1:]
			prefix := "directory-unparsed"
			if kind == "directory_entry" {
				prefix = "directory"
			}
			c.ID = chunkID(m.DocID, fmt.Sprintf("%s:%s:%d:%s", prefix, fallback(doc.Key, doc.SHA), tableCount, row), 0)
		}
		if kind == "figure" && len(figure) > 0 {
			c.ID = chunkID(m.DocID, "figure:"+figure[0].ID, 0)
		}
		if entry != nil {
			c.FullName = entry.FullName
			c.ContactName = entry.ContactName
			c.Phone = entry.Phone
			c.BackupPhone = entry.BackupPhone
			c.IPPhone = entry.IPPhone
			c.AnalogPhone = entry.AnalogPhone
			c.CityPhone = entry.CityPhone
			c.Profession = entry.Profession
			c.Department = entry.Department
		}
		chunks = append(chunks, c)
	}
	var pending []string
	var pendingPages []int
	start, end := 0, 0
	flush := func() {
		if len(pending) == 0 {
			return
		}
		text := strings.Join(pending, "\n")
		parts := splitText(text, min(cfg.ChunkTarget, cfg.ChunkLimit))
		lineOffsets := []int{}
		offset := 0
		for _, ln := range pending {
			lineOffsets = append(lineOffsets, offset)
			offset += len(ln) + 1
		}
		pageAt := func(pos int) int {
			j := sort.Search(len(lineOffsets), func(i int) bool { return lineOffsets[i] > pos }) - 1
			if j >= 0 && j < len(pendingPages) {
				return pendingPages[j]
			}
			return start
		}
		cursor := 0
		for i, p := range parts {
			point := ref
			if len(parts) > 1 {
				point += fmt.Sprintf(" (ч. %d)", i+1)
			}
			partStart, partEnd := start, end
			if local := strings.Index(text[cursor:], p); local >= 0 {
				begin := cursor + local
				finish := begin + len(p)
				partStart = pageAt(begin)
				partEnd = pageAt(finish - 1)
				cursor = finish
			}
			add("text", point, section, p, partStart, partEnd, nil, nil)
		}
		pending = nil
		pendingPages = nil
	}
	for _, b := range linearize(doc) {
		if b.table != nil {
			flush()
			t := b.table
			tableCount++
			table := normalizeTable(t)
			number := strconv.Itoa(tableCount)
			if t.Caption == "" && len(chunks) > 0 {
				last := chunks[len(chunks)-1]
				tail := strings.Split(last.Text, "\n")
				candidate := tail[len(tail)-1]
				if obj := parseObject(candidate); obj != nil && obj.kind == "table" && strings.HasPrefix(strings.ToLower(strings.TrimSpace(candidate)), "табл") {
					t.Caption = candidate
				}
			}
			if obj := parseObject(t.Caption); obj != nil && obj.kind == "table" {
				number = obj.number
			}
			tableRef := "таблица " + number
			caption := fallback(t.Caption, "Таблица "+number)
			directory, ok := directoryColumns(table.header)
			if ok || cfg.Directory {
				department := ""
				for i, row := range table.body {
					values := uniqueValues(row)
					if group := table.groups[i]; group != "" && ok {
						if heading := directoryDepartment(row, directory, group); heading != "" {
							department = heading
							continue
						}
					}
					if len(values) == 0 {
						continue
					}
					if ok {
						entry := directoryEntry(directory, row, department)
						if entry != nil {
							txt := entryText(entry)
							add("directory_entry", fmt.Sprintf("%s, строка %d", tableRef, i+1), section, txt, table.pages[i], table.ends[i], nil, entry)
							continue
						}
					}
					add("table", fmt.Sprintf("%s, строка %d", tableRef, i+1), section, mdRowText(table.header)+"\n"+"|"+strings.Repeat(" --- |", len(table.header))+"\n"+mdRowText(row), table.pages[i], table.ends[i], nil, nil)
				}
				continue
			}
			head := caption + "\n\n" + mdRowText(table.header) + "\n" + "|" + strings.Repeat(" --- |", len(table.header))
			limit := min(cfg.TableLimit, cfg.ChunkLimit)
			if len(table.body) == 0 {
				add("table", tableRef, section, head, b.page, b.page, nil, nil)
				continue
			}
			type part struct {
				first, last int
				text        string
			}
			parts := []part{}
			first := 0
			group := ""
			current := head
			for i := range table.body {
				line := table.line(i)
				if i > first && runeLen(current)+1+runeLen(line) > limit {
					parts = append(parts, part{first, i - 1, current})
					first = i
					current = head
					if group != "" && table.groups[i] == "" {
						row := make([]string, len(table.header))
						row[0] = group
						current += "\n" + mdRowText(row)
					}
				}
				if table.groups[i] != "" {
					group = table.groups[i]
				}
				current += "\n" + line
			}
			parts = append(parts, part{first, len(table.body) - 1, current})
			for _, part := range parts {
				ref := tableRef
				if len(parts) > 1 {
					ref += fmt.Sprintf(" (строки %d–%d)", part.first+1, part.last+1)
				}
				page := table.pages[part.first]
				last := table.ends[part.last]
				if len(parts) == 1 {
					page = t.Pages[0]
					last = t.Ends[len(t.Ends)-1]
				}
				add("table", ref, section, part.text, page, last, nil, nil)
			}
			continue
		}
		if b.figure != nil {
			flush()
			f := b.figure
			figure := Figure{ID: f.ID, Page: b.page, Caption: f.Caption, Key: figureKey(doc.Key), Image: len(f.Image) > 0}
			figureRef := "рисунок без номера"
			if obj := parseObject(f.Caption); obj != nil && obj.kind == "figure" {
				figureRef = "рисунок " + obj.number
			}
			if len(chunks) > 0 && chunks[len(chunks)-1].Page <= b.page && chunks[len(chunks)-1].End >= b.page && chunks[len(chunks)-1].Kind == "text" {
				chunks[len(chunks)-1].Figures = append(chunks[len(chunks)-1].Figures, figure)
			}
			text := fmt.Sprintf("Рисунок на странице %d (без подписи).", b.page)
			if f.Caption != "" {
				text = f.Caption + fmt.Sprintf("\nРисунок на странице %d.", b.page)
			}
			if b.before != "" {
				text += "\nТекст перед рисунком: …" + b.before
			}
			if b.after != "" {
				text += "\nТекст после рисунка: " + b.after + "…"
			}
			if f.Caption != "" && figureRef == "рисунок без номера" {
				figureRef = "рисунок"
			} else if f.Caption == "" {
				figureRef = "рисунок без подписи"
			}
			add("figure", figureRef, section, text, b.page, b.page, []Figure{figure}, nil)
			continue
		}
		firstContent := true
		for _, line := range strings.Split(b.text, "\n") {
			if numericPage.MatchString(line) || strings.TrimSpace(line) == "" {
				continue
			}
			if match := appendixHeading.FindStringSubmatch(line); len(match) > 0 && (firstContent || officeSuffix.MatchString(doc.SourceFile)) {
				flush()
				appendix = "приложение " + objectNumber(match[1])
				ref = appendix
				section = line
				headings = map[string]string{}
			} else if match := pointRX.FindStringSubmatch(line); len(match) > 0 && validDatePoint(match[1], match[2]) {
				next := match[1]
				old := strings.TrimPrefix(ref, "п. ")
				if len(pending) == 1 && strings.HasPrefix(next, old+".") && runeLen(pending[0]) < cfg.ChunkTarget {
					pending = nil
					pendingPages = nil
				} else {
					flush()
				}
				ref = "п. " + next
				heading := strings.TrimSpace(match[2])
				headings[next] = "п. " + next + " " + heading
				path := []string{}
				if appendix != "" {
					path = append(path, appendix)
				}
				numbers := strings.Split(next, ".")
				for i := 1; i < len(numbers); i++ {
					if label := headings[strings.Join(numbers[:i], ".")]; label != "" {
						path = append(path, label)
					}
				}
				if len(numbers) == 1 {
					path = append(path, line)
				}
				section = strings.Join(path, " › ")
			}
			if len(pending) == 0 {
				start = b.page
			}
			end = b.page
			pending = append(pending, line)
			pendingPages = append(pendingPages, b.page)
			firstContent = false
		}
	}
	flush()
	if len(chunks) > 0 {
		var prefix []string
		if m.PageHeader != "" && !strings.Contains(chunks[0].Text, m.PageHeader) {
			prefix = append(prefix, m.PageHeader)
		}
		if runeLen(m.Title) > cfg.TitleLimit && !strings.Contains(chunks[0].Text, m.Title) {
			prefix = append(prefix, m.Title)
		}
		if len(prefix) > 0 {
			chunks[0].Text = strings.Join(prefix, "\n\n") + "\n\n" + chunks[0].Text
			chunks[0].Hash = sha([]byte(chunks[0].Text))
		}
	}
	return chunks
}
func directoryColumns(headers []string) (map[string]int, bool) {
	cols := map[string]int{}
	for i, label := range headers {
		l := normalizedFIO(label)
		compact := regexp.MustCompile(`[^а-яa-z]`).ReplaceAllString(l, "")
		field := ""
		switch {
		case strings.HasPrefix(compact, "фио") || compact == "фамилияимяотчество" || compact == "fullname":
			field = "name"
		case strings.Contains(l, "должност") || strings.Contains(l, "професси"):
			field = "profession"
		case strings.Contains(l, "подразделение") || l == "отдел":
			field = "department"
		case strings.Contains(l, "тел") || strings.Contains(l, "номер") || strings.Contains(l, "phone"):
			switch {
			case strings.Contains(l, "запас") || strings.Contains(l, "резерв") || strings.Contains(l, "дополнитель"):
				field = "backup"
			case strings.Contains(l, "ip") || strings.Contains(l, "айпи"):
				field = "ip"
			case strings.Contains(l, "аналог"):
				field = "analog"
			case strings.Contains(l, "город"):
				field = "city"
			default:
				field = "phone"
			}
		}
		if field != "" {
			if _, ok := cols[field]; ok {
				return nil, false
			}
			cols[field] = i
		}
	}
	_, name := cols["name"]
	phone := false
	for _, f := range []string{"phone", "backup", "ip", "analog", "city"} {
		_, ok := cols[f]
		phone = phone || ok
	}
	return cols, name && phone
}
func directoryEntry(cols map[string]int, row []string, department string) *Chunk {
	get := func(key string) string {
		i, ok := cols[key]
		if !ok || i >= len(row) {
			return ""
		}
		return row[i]
	}
	name := restoreName(get("name"))
	if name == "" {
		return nil
	}
	c := &Chunk{Profession: get("profession"), Department: fallback(get("department"), department), Phone: get("phone"), BackupPhone: get("backup"), IPPhone: get("ip"), AnalogPhone: get("analog"), CityPhone: get("city")}
	if joinNonempty("", c.Phone, c.BackupPhone, c.IPPhone, c.AnalogPhone, c.CityPhone) == "" {
		return nil
	}
	words := strings.Fields(name)
	person := len(words) >= 2 && len(words) <= 4 && !regexp.MustCompile(`(?i)^(?:при |в случае )|(?:отдел|управлени|служб|департамент|сектор|лаборатори|цех|дирекци|при[её]мн)`).MatchString(name)
	for _, word := range words {
		if !unicode.IsUpper([]rune(word)[0]) {
			person = false
		}
	}
	if person {
		c.FullName = name
	} else {
		c.ContactName = name
	}
	return c
}
func entryText(c *Chunk) string {
	lines := []string{}
	for _, pair := range [][2]string{{"ФИО", c.FullName}, {"Контакт", c.ContactName}, {"Должность", c.Profession}, {"Подразделение", c.Department}, {"Номер телефона", c.Phone}, {"Запасной номер", c.BackupPhone}, {"IP-телефон", c.IPPhone}, {"Аналоговый телефон", c.AnalogPhone}, {"Городской телефон", c.CityPhone}} {
		if pair[1] != "" {
			lines = append(lines, pair[0]+": "+pair[1])
		}
	}
	return strings.Join(lines, "\n")
}

var fullNameRX = regexp.MustCompile(`^([А-ЯЁ][а-яё]+(?:[-‐‑–—][А-ЯЁа-яё][а-яё]+)*)\s*([А-ЯЁ][а-яё]+)\s*([А-ЯЁ][а-яё]+)$`)
var initialNameRX = regexp.MustCompile(`^([А-ЯЁ][а-яё]+(?:[-‐‑–—][А-ЯЁа-яё][а-яё]+)*)\s*([А-ЯЁ]\.)\s*([А-ЯЁ]\.)$`)

func restoreName(name string) string {
	name = cleanLine(name)
	if match := initialNameRX.FindStringSubmatch(name); len(match) > 0 {
		return strings.Join(match[1:], " ")
	}
	if len(strings.Fields(name)) < 3 {
		if match := fullNameRX.FindStringSubmatch(name); len(match) > 0 {
			patronymic := strings.ToLower(match[3])
			if strings.HasSuffix(patronymic, "ич") || strings.HasSuffix(patronymic, "овна") || strings.HasSuffix(patronymic, "евна") || strings.HasSuffix(patronymic, "ична") {
				return strings.Join(match[1:], " ")
			}
		}
	}
	return name
}
func directoryDepartment(row []string, columns map[string]int, group string) string {
	if len(uniqueValues(row)) != 1 || !hasLetter(group) {
		return ""
	}
	nameCol := columns["name"]
	if row[nameCol] != group {
		return ""
	}
	name := restoreName(group)
	parts := strings.Fields(name)
	person := len(parts) >= 2 && len(parts) <= 4
	for _, p := range parts {
		if !unicode.IsUpper([]rune(p)[0]) {
			person = false
		}
	}
	if person && !regexp.MustCompile(`(?i)отдел|управлени|служб|департамент|сектор|лаборатори|цех|дирекци`).MatchString(name) {
		return ""
	}
	return group
}

func sameDirectoryHeader(a, b *InputTable) bool {
	if len(a.Rows) == 0 || len(b.Rows) == 0 {
		return false
	}
	ah, bh := normalizeTable(a), normalizeTable(b)
	cols, ok := directoryColumns(ah.header)
	other, otherOK := directoryColumns(bh.header)
	if !ok || !otherOK || len(cols) != len(other) || len(ah.header) != len(bh.header) {
		return false
	}
	for k, n := range cols {
		if j, exists := other[k]; !exists || n != j {
			return false
		}
	}
	for i, h := range ah.header {
		if normalizedFIO(h) != normalizedFIO(bh.header[i]) {
			return false
		}
	}
	return true
}
func stampTable(t *InputTable, page, first, pos int) bool {
	if page != first || pos > 1500 || len(t.Rows) > 3 {
		return false
	}
	size := 0
	rx := regexp.MustCompile(`(?i)^(утвержд|согласован|принят|рассмотрен|приложение)`)
	for _, row := range t.Rows {
		for _, v := range uniqueValues(row) {
			size += runeLen(v)
			if !rx.MatchString(v) {
				return false
			}
		}
	}
	return size > 0 && size <= 600
}
func truncateTitle(text string, limit int) string {
	if runeLen(text) <= limit {
		return text
	}
	cut := runePrefix(text, max(1, limit-3))
	if i := strings.LastIndex(cut, " "); i > 0 {
		cut = cut[:i]
	}
	return strings.TrimRight(cut, " ,;:-") + "…"
}

func validDatePoint(number, tail string) bool {
	if dateRX.MatchString(number) || regexp.MustCompile(`^\d{4}$`).MatchString(number) {
		return false
	}
	if regexp.MustCompile(`^\d{1,2}\.\d{1,2}\.\d{4}$`).MatchString(number) {
		return false
	}
	return strings.TrimSpace(tail) != ""
}
