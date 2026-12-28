package rag

import (
	"crypto/sha1"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"regexp"
	"strings"
	"time"
)

type M = map[string]any

type Meta struct {
	DocID         string            `json:"doc_id"`
	DocType       string            `json:"doc_type"`
	DocNumber     string            `json:"doc_number"`
	DocDate       string            `json:"doc_date"`
	DatePrecision string            `json:"doc_date_precision"`
	Title         string            `json:"title"`
	Department    string            `json:"department"`
	Organization  string            `json:"organization"`
	PageHeader    string            `json:"page_header"`
	Status        string            `json:"status"`
	SupersededBy  string            `json:"superseded_by"`
	SourceFile    string            `json:"source_file"`
	SourceSHA     string            `json:"source_sha256"`
	SourceKey     string            `json:"source_key"`
	Pages         int               `json:"pages"`
	ExtractedBy   map[string]string `json:"extracted_by"`
	Version       int               `json:"version"`
}

type Figure struct {
	ID      string `json:"id"`
	Page    int    `json:"page"`
	Caption string `json:"caption"`
	Key     string `json:"key"`
	Image   bool   `json:"image"`
}

type Chunk struct {
	ID           string   `json:"chunk_id"`
	DocID        string   `json:"doc_id"`
	Seq          int      `json:"seq"`
	Kind         string   `json:"chunk_type"`
	Ref          string   `json:"point_ref"`
	Section      string   `json:"section"`
	Text         string   `json:"text"`
	Page         int      `json:"page"`
	End          int      `json:"page_end"`
	Hash         string   `json:"content_hash"`
	DocType      string   `json:"doc_type"`
	DocNumber    string   `json:"doc_number"`
	DocDate      string   `json:"doc_date"`
	Title        string   `json:"title"`
	Organization string   `json:"organization"`
	Status       string   `json:"status"`
	SourceFile   string   `json:"source_file"`
	SourceKey    string   `json:"source_key"`
	Figures      []Figure `json:"figures"`
	FullName     string   `json:"full_name"`
	ContactName  string   `json:"contact_name"`
	Profession   string   `json:"profession"`
	Phone        string   `json:"phone_number"`
	BackupPhone  string   `json:"backup_phone_number"`
	IPPhone      string   `json:"IP_phone_number"`
	AnalogPhone  string   `json:"analog_phone_number"`
	CityPhone    string   `json:"city_phone_number"`
	Department   string   `json:"department"`
}

func (c Chunk) Meta() Meta {
	return Meta{DocID: c.DocID, DocType: c.DocType, DocNumber: c.DocNumber, DocDate: c.DocDate, Title: c.Title, Organization: c.Organization, SourceFile: c.SourceFile, SourceKey: c.SourceKey}
}
func fallback(value, other string) string {
	if value == "" {
		return other
	}
	return value
}
func joinNonempty(sep string, values ...string) string {
	out := []string{}
	for _, v := range values {
		if v != "" {
			out = append(out, v)
		}
	}
	return strings.Join(out, sep)
}
func dateLabel(value string) string {
	if t, err := time.Parse("2006-01-02", value); err == nil {
		return t.Format("02.01.2006")
	}
	return value
}

var codeNumber = regexp.MustCompile(`^[А-ЯЁA-Z]{2,}\s`)

func (m Meta) label() string {
	number := m.DocNumber
	if number != "" {
		number = "№ " + number
	}
	date := m.DocDate
	if date != "" {
		date = "от " + dateLabel(date)
	}
	title := m.Title
	if title != "" {
		title = "«" + title + "»"
	}
	label := joinNonempty(" ", fallback(m.DocType, "Документ"), number, date, title)
	if m.DocNumber == "" && m.Title == "" {
		label += " (файл " + m.SourceFile + ")"
	}
	return joinNonempty(" — ", label, m.Organization)
}
func (c Chunk) EmbedText() string {
	number := c.DocNumber
	if number != "" && !codeNumber.MatchString(number) {
		number = "№ " + number
	}
	date := c.DocDate
	if date != "" {
		date = "от " + dateLabel(date)
	}
	title := c.Title
	if title != "" {
		title = "«" + title + "»"
	}
	head := joinNonempty(" — ", joinNonempty(" ", c.DocType, number, date, title), c.Organization)
	return joinNonempty(" › ", head, joinNonempty(" › ", c.Section, c.Ref)) + "\n\n" + c.Text
}
func sha(data []byte) string { x := sha256.Sum256(data); return hex.EncodeToString(x[:]) }
func uuid5(namespace, name string) string {
	b, _ := hex.DecodeString(strings.ReplaceAll(namespace, "-", ""))
	hash := sha1.New()
	hash.Write(b)
	hash.Write([]byte(name))
	id := hash.Sum(nil)[:16]
	id[6] = (id[6] & 15) | 80
	id[8] = (id[8] & 63) | 128
	return fmt.Sprintf("%x-%x-%x-%x-%x", id[:4], id[4:6], id[6:8], id[8:10], id[10:])
}
func docID(m Meta) string {
	key := "sha256:" + m.SourceSHA
	if m.DocType != "" && m.DocNumber != "" && m.DocDate != "" {
		key = strings.ToUpper(m.DocType) + "|" + m.DocNumber + "|" + m.DocDate
	}
	return uuid5("2a1b3c4d-5e6f-47a8-99aa-bbccddeeff00", key)
}
func chunkID(doc, ref string, occ int) string {
	return uuid5("3b2c4d5e-6f70-48b9-aabb-ccddeeff0011", fmt.Sprintf("%s|%s|%d", doc, ref, occ))
}

// Keep the JSON contract of the previous service, including nullable metadata.
func nullableJSON(value any, keys ...string) ([]byte, error) {
	raw, err := json.Marshal(value)
	if err != nil {
		return nil, err
	}
	var result M
	if err = json.Unmarshal(raw, &result); err != nil {
		return nil, err
	}
	for _, key := range keys {
		if result[key] == "" {
			result[key] = nil
		}
	}
	return json.Marshal(result)
}
func (m Meta) MarshalJSON() ([]byte, error) {
	type alias Meta
	if m.Status == "" {
		m.Status = "active"
	}
	if m.ExtractedBy == nil {
		m.ExtractedBy = map[string]string{}
	}
	if m.Version == 0 {
		m.Version = 1
	}
	return nullableJSON(alias(m), "doc_type", "doc_number", "doc_date", "doc_date_precision", "title", "department", "organization", "page_header", "superseded_by", "source_key")
}
func (c Chunk) MarshalJSON() ([]byte, error) {
	type alias Chunk
	if c.Status == "" {
		c.Status = "active"
	}
	if c.Figures == nil {
		c.Figures = []Figure{}
	}
	return nullableJSON(alias(c), "section", "doc_type", "doc_number", "doc_date", "title", "organization", "source_key", "full_name", "contact_name", "profession", "phone_number", "backup_phone_number", "IP_phone_number", "analog_phone_number", "city_phone_number", "department")
}
func (f Figure) MarshalJSON() ([]byte, error) {
	type alias Figure
	return nullableJSON(alias(f), "caption")
}
