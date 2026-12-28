package rag

import (
	"regexp"
	"strings"
	"unicode"
)

var docKinds = map[string]string{"ПРИКАЗ": "Приказ", "РАСПОРЯЖЕНИЕ": "Распоряжение", "ПОСТАНОВЛЕНИЕ": "Постановление", "РЕШЕНИЕ": "Решение", "СТАНДАРТ": "Стандарт", "ИНСТРУКЦИЯ": "Инструкция", "ПОЛОЖЕНИЕ": "Положение", "РЕГЛАМЕНТ": "Регламент", "ПОРЯДОК": "Порядок", "ПРАВИЛА": "Правила", "МЕТОДИКА": "Методика", "СТАНДАРТ ОРГАНИЗАЦИИ": "Стандарт организации", "НАЦИОНАЛЬНЫЙ СТАНДАРТ РОССИЙСКОЙ ФЕДЕРАЦИИ": "Стандарт", "НАЦИОНАЛЬНЫЙ СТАНДАРТ": "Стандарт", "МЕЖГОСУДАРСТВЕННЫЙ СТАНДАРТ": "Стандарт", "ТЕХНИЧЕСКИЕ УСЛОВИЯ": "Технические условия", "СВОД ПРАВИЛ": "Свод правил", "РУКОВОДЯЩИЙ ДОКУМЕНТ": "Руководящий документ", "МЕТОДИЧЕСКИЕ УКАЗАНИЯ": "Методические указания", "МЕТОДИЧЕСКИЕ РЕКОМЕНДАЦИИ": "Методические рекомендации"}
var spacedCaps = regexp.MustCompile(`(?:[А-ЯЁ] ){3,}[А-ЯЁ]`)
var titleKind = regexp.MustCompile(`(?i)^(?:(?:Примерное|Типовое|Временное)\s+)?(НАЦИОНАЛЬНЫЙ СТАНДАРТ РОССИЙСКОЙ ФЕДЕРАЦИИ|НАЦИОНАЛЬНЫЙ СТАНДАРТ|МЕЖГОСУДАРСТВЕННЫЙ СТАНДАРТ|СТАНДАРТ ОРГАНИЗАЦИИ|ТЕХНИЧЕСКИЕ УСЛОВИЯ|СВОД ПРАВИЛ|РУКОВОДЯЩИЙ ДОКУМЕНТ|МЕТОДИЧЕСКИЕ УКАЗАНИЯ|МЕТОДИЧЕСКИЕ РЕКОМЕНДАЦИИ|ПРИКАЗ|РАСПОРЯЖЕНИЕ|ПОСТАНОВЛЕНИЕ|РЕШЕНИЕ|СТАНДАРТ|ИНСТРУКЦИЯ|ПОЛОЖЕНИЕ|РЕГЛАМЕНТ|ПОРЯДОК|ПРАВИЛА|МЕТОДИКА)(?:\s+(.*))?$`)
var titleLead = regexp.MustCompile(`(?i)^(?:о|об|обо|по|на)\s`)
var titleStop = regexp.MustCompile(`(?i)^(?:\d+(?:\.\d+)*\.?\s|В\s+(?:целях|соответствии|связи)|ПРИКАЗЫВАЮ|ПОСТАНОВЛЯЮ|Принят|СОГЛАСОВАН|УТВЕРЖДЕН|Раздел|Глава|ОБЩИЕ)`)
var numSign = regexp.MustCompile(`(?:№|N[2qoº°]?)\s*(\d[0-9A-Za-zА-Яа-яЁё\-–—/.]*)(?:[ \t]+([а-яё]{2,4})(?:\s|$))?`)
var lawNumber = regexp.MustCompile(`(?i)-(?:ФЗ|ФКЗ|ОЗ|0З|КЗ)$`)
var cityLine = regexp.MustCompile(`^(?:г\.\s*)?[А-ЯЁ][а-яё]+(?:-[А-ЯЁ][а-яё]+)*$`)
var yearRX = regexp.MustCompile(`(?:^|\D)((?:19|20)\d{2})\s*(?:г\.|года|год)(?:\s|$)`)
var approvalRX = regexp.MustCompile(`(?i)утвержден[аоы]?`)
var parentRX = regexp.MustCompile(`(?i)(?:^|\s)к\s+(приказу|постановлению|распоряжению|решению)`)
var actRX = regexp.MustCompile(`(?i)приказ|постановлен|распоряжен|решени`)
var codeRX = regexp.MustCompile(`(?i)^(?:шифр документа:\s*)?((?:СТО|CTO|ГОСТ(?:\s+Р)?|ТУ|РД|СП|СНИП|САНПИН)\s*[\pL\pN.]+(?:\s+[\pL]+)?\s*[\d.]+(?:\s*[-–]\s*[\pL\pN.]+)+)`)
var uninformativeName = regexp.MustCompile(`(?i)^(?:[a-f0-9]{16,}(?:_[a-f0-9]+)?|scan[_ -]?\d+|(?:microsoft word - )?документ\d*)$`)

func despaceText(text string) string {
	return spacedCaps.ReplaceAllStringFunc(text, func(s string) string { return strings.ReplaceAll(s, " ", "") })
}
func upperFirst(s string) string {
	r := []rune(strings.TrimSpace(s))
	if len(r) > 0 {
		r[0] = unicode.ToUpper(r[0])
	}
	return string(r)
}
func registrationNumber(text string) string {
	for _, match := range numSign.FindAllStringSubmatch(text, -1) {
		number := strings.TrimRight(match[1], ".")
		suffix := match[2]
		if lawNumber.MatchString(number) {
			continue
		}
		if suffix != "" && !strings.Contains(" от год года и в на по об о ", " "+suffix+" ") {
			number += " " + suffix
		}
		return normalizeNumber(number)
	}
	return ""
}
func registrationDate(text string) (string, string) {
	text = regexp.MustCompile(`\s*\.\s*`).ReplaceAllString(text, ".")
	text = strings.NewReplacer("«", "", "»", "").Replace(text)
	if date := firstDate(text); date != "" {
		return date, "full"
	}
	if m := yearRX.FindStringSubmatch(text); len(m) > 0 {
		return m[1] + "-01-01", "year"
	}
	return "", ""
}
func serviceLine(line string) bool {
	if line == "" || runeLen(line) < 4 || strings.Contains(line, "__") || cityLine.MatchString(line) {
		return true
	}
	if runeLen(line) < 60 {
		date, _ := registrationDate(line)
		if date != "" || numSign.MatchString(line) || strings.Contains(line, "№") {
			return true
		}
	}
	letters := 0
	for _, r := range line {
		if unicode.IsLetter(r) {
			letters++
		}
	}
	return float64(letters) < float64(runeLen(line))*.5
}
func inferRequisites(m *Meta, text string, doc InputDocument) {
	text = despaceText(runePrefix(text, 3000))
	lines := strings.Split(text, "\n")
	for i := range lines {
		lines[i] = strings.TrimSpace(lines[i])
	}
	typeIndex := -1
	inline := ""
	for i, line := range lines {
		match := titleKind.FindStringSubmatch(line)
		if len(match) == 0 {
			continue
		}
		if match[1] != strings.ToUpper(match[1]) && match[2] != "" && !titleLead.MatchString(match[2]) {
			continue
		}
		m.DocType = docKinds[strings.ToUpper(match[1])]
		inline = match[2]
		typeIndex = i
		break
	}
	setReg := func(block string) {
		m.DocNumber = registrationNumber(block)
		m.DocDate, m.DatePrecision = registrationDate(block)
	}
	if typeIndex >= 0 && inline == "" {
		service := []string{}
		for _, line := range lines[typeIndex+1 : min(typeIndex+8, len(lines))] {
			if !serviceLine(line) {
				break
			}
			service = append(service, line)
		}
		setReg(strings.Join(service, "\n"))
	}
	if m.DocNumber == "" && m.DocDate == "" {
		end := len(lines)
		if typeIndex >= 0 {
			end = typeIndex
		}
		for i, line := range lines[:end] {
			pos := approvalRX.FindStringIndex(line)
			if pos == nil {
				continue
			}
			block := []string{line[pos[0]:]}
			for _, ln := range lines[i+1 : min(len(lines), i+12)] {
				if ln != "" && len(block) < 6 {
					block = append(block, ln)
				}
			}
			for j, ln := range block {
				if at := actRX.FindStringIndex(ln); at != nil {
					setReg(ln[at[0]:] + "\n" + strings.Join(block[j+1:min(j+3, len(block))], "\n"))
					if m.DocNumber != "" || m.DocDate != "" {
						break
					}
				}
			}
			if m.DocNumber == "" && m.DocDate == "" && !strings.Contains(strings.ToLower(strings.Join(block, " ")), "протокол") {
				setReg(strings.Join(block, "\n"))
			}
			if m.DocNumber != "" || m.DocDate != "" {
				break
			}
		}
	}
	if m.DocNumber == "" && m.DocDate == "" {
		for i, line := range lines[:min(15, len(lines))] {
			match := parentRX.FindStringSubmatch(line)
			if len(match) == 0 {
				continue
			}
			at := parentRX.FindStringIndex(line)
			setReg(line[at[0]:] + "\n" + strings.Join(lines[i+1:min(i+4, len(lines))], "\n"))
			if m.DocNumber != "" || m.DocDate != "" {
				if m.DocType == "" {
					m.DocType = map[string]string{"приказу": "Приказ", "постановлению": "Постановление", "распоряжению": "Распоряжение", "решению": "Решение"}[strings.ToLower(match[1])]
				}
				break
			}
		}
	}
	if typeIndex >= 0 {
		collected := []string{}
		if inline != "" {
			collected = append(collected, inline)
		}
		i := typeIndex + 1
		if len(collected) == 0 {
			for i < len(lines) && serviceLine(lines[i]) {
				i++
			}
		}
		for _, line := range lines[i:min(i+8, len(lines))] {
			if line == "" || titleStop.MatchString(line) || codeRX.MatchString(line) {
				break
			}
			collected = append(collected, line)
		}
		title := strings.Join(collected, " ")
		if runeLen(title) >= 8 {
			m.Title = upperFirst(title)
		}
	}
	// Codes in page headers and at the beginning of pages are document identifiers.
	for _, p := range doc.Pages {
		for _, s := range []string{p.Header, strings.SplitN(p.Text, "\n", 2)[0]} {
			for _, line := range strings.Split(s, "\n") {
				match := codeRX.FindStringSubmatch(strings.TrimSpace(line))
				if len(match) == 0 {
					continue
				}
				code := normalizeNumber(strings.ToUpper(match[1]))
				code = strings.ReplaceAll(code, "CTO", "СТО")
				if strings.HasPrefix(code, "СТО") {
					code = "СТО " + strings.TrimSpace(strings.TrimPrefix(code, "СТО"))
					m.DocType = "Стандарт организации"
				} else if strings.HasPrefix(code, "ТУ") {
					m.DocType = "Технические условия"
				} else if m.DocType == "" {
					m.DocType = "Стандарт"
				}
				m.DocNumber = code
				if m.Title == "" && p.Header != "" {
					for _, candidate := range strings.Split(p.Header, "\n") {
						candidate = strings.TrimSpace(candidate)
						if runeLen(candidate) > 15 && !codeRX.MatchString(candidate) && !strings.HasPrefix(strings.ToLower(candidate), "страница") {
							m.Title = upperFirst(candidate)
							break
						}
					}
				}
				break
			}
		}
		if codeNumber.MatchString(m.DocNumber) {
			break
		}
	}
	if m.DocType == "" {
		low := strings.ToLower(text)
		types := map[string]string{"настоящих ту": "Технические условия", "настоящего положения": "Положение", "настоящей инструкции": "Инструкция", "настоящего регламента": "Регламент", "настоящего стандарта": "Стандарт"}
		for needle, kind := range types {
			if strings.Contains(low, needle) {
				m.DocType = kind
				break
			}
		}
	}
	for key, value := range map[string]string{"doc_type": m.DocType, "doc_number": m.DocNumber, "doc_date": m.DocDate, "title": m.Title} {
		if value != "" {
			m.ExtractedBy[key] = "regex"
		}
	}
}
func titleFromFilename(filename string) string {
	name := strings.TrimSuffix(filename, regexp.MustCompile(`\.[^.]+$`).FindString(filename))
	if uninformativeName.MatchString(name) {
		return ""
	}
	return upperFirst(strings.Join(strings.Fields(strings.ReplaceAll(name, "_", " ")), " "))
}
