package rag

import (
	"bytes"
	"context"
	"encoding/base64"
	"encoding/json"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"unicode"
	"unicode/utf8"

	"golang.org/x/net/html"
)

type InputDocument struct {
	SourceFile, SHA, Key, Title string
	Pages                       []InputPage
}
type InputPage struct {
	Page         int
	Text, Header string
	Tables       []*InputTable
	Figures      []InputFigure
}
type InputFigure struct {
	ID, Caption string
	Position    *int
	Image       []byte
}
type InputTable struct {
	ID, Continues, Caption string
	Position, HeaderRows   *int
	ContinuesRow           bool
	Rows                   [][]string
	Groups                 map[int]bool
	Pages, Ends            []int
}
type cell struct {
	row, col, rs, cs int
	text             string
}

func intValue(x any, fallback int) int {
	switch v := x.(type) {
	case float64:
		return int(v)
	case int:
		return v
	case string:
		if n, err := strconv.Atoi(v); err == nil {
			return n
		}
	}
	return fallback
}
func intPtr(x any) *int {
	if x == nil {
		return nil
	}
	n := intValue(x, 0)
	if n < 0 {
		return nil
	}
	return &n
}
func firstString(data M, keys ...string) string {
	for _, k := range keys {
		if v := str(data, k); v != "" {
			return v
		}
	}
	return ""
}
func anyText(x any) string {
	if x == nil {
		return ""
	}
	return fmt.Sprint(x)
}
func cleanLine(s string) string {
	return strings.Join(strings.Fields(strings.ReplaceAll(s, "\u00ad", "")), " ")
}
func cleanText(s string) string {
	s = strings.ReplaceAll(strings.ReplaceAll(s, "\r\n", "\n"), "\r", "\n")
	lines := strings.Split(s, "\n")
	for i, l := range lines {
		lines[i] = cleanLine(l)
	}
	return strings.TrimSpace(regexp.MustCompile(`\n{3,}`).ReplaceAllString(strings.Join(lines, "\n"), "\n\n"))
}
func runeLen(s string) int              { return utf8.RuneCountInString(s) }
func runePrefix(s string, n int) string { r := []rune(s); return string(r[:min(len(r), max(0, n))]) }
func expandCells(cells []cell, nRows int) ([][]string, map[int]bool) {
	width := 0
	for _, c := range cells {
		nRows = max(nRows, c.row+c.rs)
		width = max(width, c.col+c.cs)
	}
	if nRows < 1 || width < 1 || nRows > 100000 || width > 512 || int64(nRows)*int64(width) > 5000000 {
		return nil, nil
	}
	rows := make([][]string, nRows)
	for i := range rows {
		rows[i] = make([]string, width)
	}
	for _, c := range cells {
		if c.row < 0 || c.col < 0 || c.row+c.rs > nRows || c.col+c.cs > width {
			continue
		}
		for r := c.row; r < c.row+c.rs; r++ {
			for k := c.col; k < c.col+c.cs; k++ {
				rows[r][k] = c.text
			}
		}
	}
	groups := map[int]bool{}
	for r := range rows {
		own := []cell{}
		above := []cell{}
		for _, c := range cells {
			if c.row == r && c.text != "" {
				own = append(own, c)
			} else if c.row < r && c.row+c.rs > r && c.text != "" {
				above = append(above, c)
			}
		}
		if len(own) == 1 && len(above) == 0 && hasLetter(own[0].text) && width > 1 {
			groups[r] = true
		}
		if len(own) == 1 && len(above) > 0 && own[0].cs > 1 && hasLetter(own[0].text) {
			label := own[0]
			end := nRows
			for _, c := range above {
				end = min(end, c.row+c.rs)
			}
			for rr := r + 1; rr < end; rr++ {
				var rowCells []cell
				for _, c := range cells {
					if c.row == rr && c.text != "" {
						rowCells = append(rowCells, c)
					}
				}
				if len(rowCells) == 1 && rowCells[0].cs > 1 {
					break
				}
				for _, c := range rowCells {
					if c.col <= label.col && c.col+c.cs > label.col {
						for k := c.col; k < c.col+c.cs; k++ {
							rows[rr][k] = label.text + ": " + c.text
						}
					}
				}
			}
		}
	}
	return rows, groups
}
func hasLetter(text string) bool {
	for _, r := range text {
		if unicode.IsLetter(r) {
			return true
		}
	}
	return false
}
func nodeText(n *html.Node) string {
	var out strings.Builder
	var visit func(*html.Node)
	visit = func(n *html.Node) {
		if n.Type == html.TextNode {
			out.WriteString(n.Data)
		}
		if n.Type == html.ElementNode && n.Data == "br" {
			out.WriteByte('\n')
		}
		for c := n.FirstChild; c != nil; c = c.NextSibling {
			visit(c)
		}
		if n.Type == html.ElementNode && (n.Data == "p" || n.Data == "div") {
			out.WriteByte(' ')
		}
	}
	visit(n)
	return cleanLine(out.String())
}
func attrInt(n *html.Node, key string, fallback int) int {
	for _, a := range n.Attr {
		if a.Key == key {
			return intValue(a.Val, fallback)
		}
	}
	return fallback
}
func htmlTable(root *html.Node) *InputTable {
	rows := []*html.Node{}
	var walk func(*html.Node)
	walk = func(n *html.Node) {
		if n != root && n.Type == html.ElementNode && n.Data == "table" {
			return
		}
		if n.Type == html.ElementNode && n.Data == "tr" {
			rows = append(rows, n)
			return
		}
		for c := n.FirstChild; c != nil; c = c.NextSibling {
			walk(c)
		}
	}
	walk(root)
	cells := []cell{}
	occupied := map[[2]int]bool{}
	heads := 0
	for r, row := range rows {
		col := 0
		heading := false
		for n := row.FirstChild; n != nil; n = n.NextSibling {
			if n.Type != html.ElementNode || (n.Data != "td" && n.Data != "th") {
				continue
			}
			for occupied[[2]int{r, col}] {
				col++
			}
			rs, cs := min(100000, max(1, attrInt(n, "rowspan", 1))), min(512, max(1, attrInt(n, "colspan", 1)))
			if int64(rs)*int64(cs) > 5000000 || col+cs > 512 {
				return nil
			}
			cells = append(cells, cell{r, col, rs, cs, nodeText(n)})
			for rr := r; rr < r+rs; rr++ {
				for k := col; k < col+cs; k++ {
					occupied[[2]int{rr, k}] = true
				}
			}
			col += cs
			heading = heading || n.Data == "th"
		}
		if heading && heads == r {
			heads++
		}
	}
	grid, groups := expandCells(cells, len(rows))
	if len(grid) == 0 {
		return nil
	}
	t := &InputTable{Rows: grid, Groups: groups}
	if heads > 0 {
		t.HeaderRows = &heads
	}
	return t
}
func parseHTMLTable(markup string) *InputTable {
	root, err := html.Parse(strings.NewReader(markup))
	if err != nil {
		return nil
	}
	var find func(*html.Node) *InputTable
	find = func(n *html.Node) *InputTable {
		if n.Type == html.ElementNode && n.Data == "table" {
			return htmlTable(n)
		}
		for c := n.FirstChild; c != nil; c = c.NextSibling {
			if t := find(c); t != nil {
				return t
			}
		}
		return nil
	}
	return find(root)
}

var mdRow = regexp.MustCompile(`^\s*\|.*\|\s*$`)
var mdSep = regexp.MustCompile(`^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$`)
var htmlTableRX = regexp.MustCompile(`(?is)<table\b.*?</table>`)

func mdCells(s string) []string {
	parts := strings.Split(strings.ReplaceAll(strings.Trim(strings.TrimSpace(s), "|"), `\|`, "\x00"), "|")
	for i := range parts {
		parts[i] = strings.TrimSpace(strings.ReplaceAll(parts[i], "\x00", "|"))
	}
	return parts
}
func extractTables(text string) (string, []*InputTable) {
	tables := []*InputTable{}
	var out strings.Builder
	emitMD := func(piece string) {
		lines := strings.Split(piece, "\n")
		for i := 0; i < len(lines); {
			if i+1 < len(lines) && mdRow.MatchString(lines[i]) && mdSep.MatchString(lines[i+1]) {
				rows := [][]string{mdCells(lines[i])}
				j := i + 2
				for j < len(lines) && mdRow.MatchString(lines[j]) {
					rows = append(rows, mdCells(lines[j]))
					j++
				}
				pos := runeLen(out.String())
				tables = append(tables, &InputTable{Rows: rows, Position: &pos})
				i = j
				continue
			}
			out.WriteString(lines[i])
			if i < len(lines)-1 {
				out.WriteByte('\n')
			}
			i++
		}
	}
	cursor := 0
	for _, span := range htmlTableRX.FindAllStringIndex(text, -1) {
		emitMD(text[cursor:span[0]])
		if t := parseHTMLTable(text[span[0]:span[1]]); t != nil {
			pos := runeLen(out.String())
			t.Position = &pos
			tables = append(tables, t)
		}
		cursor = span[1]
	}
	emitMD(text[cursor:])
	return out.String(), tables
}
func tableFrom(value any) *InputTable {
	if list, ok := value.([]any); ok {
		t := &InputTable{}
		for _, r := range list {
			row, ok := r.([]any)
			if !ok {
				continue
			}
			cells := []string{}
			for _, c := range row {
				cells = append(cells, anyText(c))
			}
			t.Rows = append(t.Rows, cells)
		}
		return t
	}
	if text, ok := value.(string); ok {
		_, tables := extractTables(text)
		if len(tables) > 0 {
			return tables[0]
		}
		return nil
	}
	raw, ok := value.(M)
	if !ok {
		return nil
	}
	t := &InputTable{}
	if cellsRaw, ok := raw["cells"].([]any); ok && len(cellsRaw) > 0 {
		cells := []cell{}
		for _, v := range cellsRaw {
			c, ok := v.(M)
			if !ok {
				continue
			}
			r, k := intValue(c["row"], -1), intValue(c["col"], -1)
			if r < 0 || r > 100000 || k < 0 || k > 512 {
				continue
			}
			cells = append(cells, cell{r, k, min(100000, max(1, intValue(c["rowspan"], 1))), min(512, max(1, intValue(c["colspan"], 1))), strings.TrimSpace(anyText(c["text"]))})
		}
		t.Rows, t.Groups = expandCells(cells, intValue(raw["n_rows"], 0))
	} else if rows, ok := raw["rows"].([]any); ok {
		t = tableFrom(rows)
	} else {
		t = tableFrom(firstString(raw, "markdown", "html", "content", "text"))
		if t == nil {
			return nil
		}
	}
	t.ID = str(raw, "id")
	t.Continues = str(raw, "continues")
	t.Caption = str(raw, "caption")
	t.Position = intPtr(raw["position"])
	if v := intPtr(raw["header_rows"]); v != nil {
		t.HeaderRows = v
	}
	t.ContinuesRow, _ = raw["continues_row"].(bool)
	if len(t.Rows) == 0 {
		return nil
	}
	return t
}
func within(root, path string) bool {
	r, err := filepath.EvalSymlinks(root)
	if err != nil {
		return false
	}
	p, err := filepath.EvalSymlinks(path)
	if err != nil {
		return false
	}
	rel, err := filepath.Rel(r, p)
	return err == nil && rel != ".." && !strings.HasPrefix(rel, ".."+string(filepath.Separator))
}
func readFigure(raw M, base string) []byte {
	if image := str(raw, "image"); strings.HasPrefix(image, "data:image/png;base64,") {
		b, _ := base64.StdEncoding.DecodeString(strings.TrimPrefix(image, "data:image/png;base64,"))
		return b
	}
	if path := str(raw, "image_path"); path != "" {
		local := filepath.Join(base, path)
		if within(base, local) {
			b, _ := os.ReadFile(local)
			return b
		}
	}
	return nil
}
func parsePage(raw any, base string, n int, zeroBased bool) InputPage {
	p := InputPage{Page: n}
	if s, ok := raw.(string); ok {
		p.Text, p.Tables = extractTables(s)
		return p
	}
	m, ok := raw.(M)
	if !ok {
		return p
	}
	for _, k := range []string{"page", "page_number", "page_no", "page_num", "number"} {
		if m[k] != nil {
			p.Page = intValue(m[k], n)
			break
		}
	}
	if m["index"] != nil && p.Page == n {
		p.Page = intValue(m["index"], n)
		if zeroBased {
			p.Page++
		}
	}
	if p.Page < 1 {
		p.Page = n
	}
	p.Text = firstString(m, "text", "markdown", "md", "content", "page_content")
	p.Header = str(m, "header")
	if tables, ok := m["tables"].([]any); ok {
		for _, raw := range tables {
			if t := tableFrom(raw); t != nil {
				p.Tables = append(p.Tables, t)
			}
		}
	} else {
		p.Text, p.Tables = extractTables(p.Text)
	}
	if figs, ok := m["figures"].([]any); ok {
		for _, f := range figs {
			raw, ok := f.(M)
			if !ok {
				continue
			}
			id := str(raw, "id")
			if id == "" {
				continue
			}
			p.Figures = append(p.Figures, InputFigure{ID: id, Caption: str(raw, "caption"), Position: intPtr(raw["position"]), Image: readFigure(raw, base)})
		}
	}
	return p
}

var pageMark = regexp.MustCompile(`(?im)^\s*(?:<!--\s*page(?:break|\s*\d+)?\s*-->|-{3,}\s*page\s*\d+\s*-{3,}|={3,}\s*page\s*\d+\s*={3,})\s*$`)

func officeText(ctx context.Context, path string) (string, error) {
	dir, err := os.MkdirTemp("", "ppbz-office-")
	if err != nil {
		return "", err
	}
	defer os.RemoveAll(dir)
	cmd := exec.CommandContext(ctx, "soffice", "-env:UserInstallation=file://"+filepath.ToSlash(filepath.Join(dir, "profile")), "--headless", "--convert-to", "html:HTML (StarWriter)", "--outdir", dir, path)
	if out, err := cmd.CombinedOutput(); err != nil {
		return "", fmt.Errorf("LibreOffice: %w: %s", err, out)
	}
	markup, err := os.ReadFile(filepath.Join(dir, strings.TrimSuffix(filepath.Base(path), filepath.Ext(path))+".html"))
	if err != nil {
		return "", err
	}
	root, err := html.Parse(bytes.NewReader(markup))
	if err != nil {
		return "", err
	}
	var out strings.Builder
	var walk func(*html.Node)
	walk = func(n *html.Node) {
		if n.Type == html.TextNode {
			out.WriteString(n.Data)
			return
		}
		if n.Type == html.ElementNode {
			switch n.Data {
			case "head", "style", "script":
				return
			case "table":
				html.Render(&out, n)
				out.WriteByte('\n')
				return
			case "br":
				out.WriteByte('\n')
				return
			case "ol":
				start := attrInt(n, "start", 1)
				for c := n.FirstChild; c != nil; c = c.NextSibling {
					if c.Type == html.ElementNode && c.Data == "li" {
						out.WriteString(fmt.Sprintf("\n%d. ", start))
						start++
						walk(c)
					}
				}
				return
			case "ul":
				for c := n.FirstChild; c != nil; c = c.NextSibling {
					if c.Type == html.ElementNode && c.Data == "li" {
						out.WriteString("\n- ")
						walk(c)
					}
				}
				return
			case "p", "div", "h1", "h2", "h3", "h4", "li":
				defer out.WriteByte('\n')
			}
		}
		for c := n.FirstChild; c != nil; c = c.NextSibling {
			walk(c)
		}
	}
	walk(root)
	return out.String(), nil
}
func LoadDocument(ctx context.Context, path string) (InputDocument, error) {
	raw, err := os.ReadFile(path)
	if err != nil {
		return InputDocument{}, err
	}
	doc := InputDocument{SHA: sha(raw), SourceFile: strings.TrimSuffix(filepath.Base(path), filepath.Ext(path)) + ".pdf"}
	ext := strings.ToLower(filepath.Ext(path))
	if ext == ".json" {
		var data any
		if err = json.Unmarshal(bytes.TrimPrefix(raw, []byte{0xef, 0xbb, 0xbf}), &data); err != nil {
			return doc, err
		}
		var pages []any
		if m, ok := data.(M); ok {
			doc.SourceFile = fallback(firstString(m, "source_file", "original_name", "source_name", "file_name", "filename", "source", "file"), doc.SourceFile)
			doc.Title = firstString(m, "source_title", "doc_title", "title")
			if given := firstString(m, "source_sha256", "sha256"); given != "" {
				doc.SHA = given
				doc.Key = "sha256:" + given
			}
			pages, _ = m["pages"].([]any)
			if pages == nil && firstString(m, "text", "markdown", "md", "content", "page_content") != "" {
				pages = []any{m}
			}
		} else {
			pages, _ = data.([]any)
		}
		if len(pages) == 0 {
			return doc, fmt.Errorf("%s: в JSON нет списка страниц", path)
		}
		zero := false
		if m, ok := pages[0].(M); ok && m["index"] != nil && intValue(m["index"], -1) == 0 {
			zero = true
		}
		for n, p := range pages {
			doc.Pages = append(doc.Pages, parsePage(p, filepath.Dir(path), n+1, zero))
		}
	} else {
		text := string(raw)
		if officeSuffix.MatchString(path) {
			doc.SourceFile = filepath.Base(path)
			text, err = officeText(ctx, path)
			if err != nil {
				return doc, err
			}
		}
		var pages []string
		if strings.Contains(text, "\f") {
			pages = strings.Split(text, "\f")
		} else {
			pages = pageMark.Split(text, -1)
		}
		if len(pages) > 1 && strings.TrimSpace(pages[0]) == "" {
			pages = pages[1:]
		}
		for n, text := range pages {
			p := InputPage{Page: n + 1}
			p.Text, p.Tables = extractTables(text)
			doc.Pages = append(doc.Pages, p)
		}
	}
	doc.Key = fallback(doc.Key, "file:"+doc.SourceFile)
	sort.SliceStable(doc.Pages, func(i, j int) bool { return doc.Pages[i].Page < doc.Pages[j].Page })
	return doc, nil
}
