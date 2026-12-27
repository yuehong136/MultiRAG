// Package tagfile shares logical record boundaries between the built-in
// tag chunker and the extractor that reads examples from an uploaded file.
package tagfile

import (
	"encoding/csv"
	"regexp"
	"strings"
)

var quotedQAField = regexp.MustCompile(`"(?:[^"]|"")*"`)

// Delimiter ignores delimiters inside quotes and prefers literal tabs on ties.
func Delimiter(text string) string {
	lines := strings.Split(quotedQAField.ReplaceAllString(text, ""), "\n")
	comma, tab := 0, 0
	for _, line := range lines {
		if len(strings.Split(line, ",")) == 2 {
			comma++
		}
		if len(strings.Split(line, "\t")) == 2 {
			tab++
		}
	}
	if tab >= comma {
		return "\t"
	}
	return ","
}

// Pair is a (content, tags) row extracted from the upstream payload.
type Pair struct {
	Content string
	Tags    string
	RowNum  int // zero-based physical line containing the start of this record
}

// Records preserves malformed records as a prefix of the next labeled row.
func Records(text string) []Pair {
	text = strings.TrimPrefix(strings.ReplaceAll(text, "\r\n", "\n"), "\ufeff")
	if text == "" {
		return nil
	}
	// Unquoted tabs take precedence: commas can separate multiple tags.
	if strings.Contains(quotedQAField.ReplaceAllString(text, ""), "\t") {
		if strings.Count(text, "\"")%2 != 0 {
			// Legacy unbalanced quotes belong to plain tab-delimited text.
			return tabPairs(strings.Split(text, "\n"))
		}
		return csvPairs(text, '\t')
	}
	return csvPairs(text, ',')
}

func tabPairs(lines []string) []Pair {
	var pairs []Pair
	content := ""
	start := -1
	for i, line := range lines {
		if strings.TrimSpace(line) == "" {
			continue
		}
		if start < 0 {
			start = i
		}
		parts := strings.Split(line, "\t")
		if len(parts) != 2 {
			content += "\n" + line
			continue
		}
		content += "\n" + parts[0]
		pairs = append(pairs, Pair{Content: content, Tags: parts[1], RowNum: start})
		start = -1
		content = ""
	}
	return pairs
}

func csvPairs(text string, delimiter rune) []Pair {
	reader := csv.NewReader(strings.NewReader(text))
	reader.Comma = delimiter
	reader.LazyQuotes = true
	reader.FieldsPerRecord = -1
	var pairs []Pair
	var prefix []string
	var prefixStart int
	for {
		start := reader.InputOffset()
		record, err := reader.Read()
		if err != nil {
			break
		}
		if len(record) != 2 {
			if raw := strings.Trim(text[start:reader.InputOffset()], "\n"); strings.TrimSpace(raw) != "" {
				if len(prefix) == 0 {
					prefixStart, _ = reader.FieldPos(0)
				}
				prefix = append(prefix, raw)
			}
			continue
		}
		// FieldPos counts blank lines and quoted newlines, unlike a record counter.
		line, _ := reader.FieldPos(0)
		if len(prefix) > 0 && delimiter == '\t' {
			line = prefixStart
		}
		pairs = append(pairs, Pair{Content: strings.Join(append(prefix, record[0]), "\n"), Tags: record[1], RowNum: line - 1})
		prefix = nil
	}
	return pairs
}

// Tags ports tag.py:beAdoc's tag_kwd construction: split on
// comma, drop empties, and replace "." with "_" (the storage layer
// rejects dots in keyword values).
func Tags(s string) []string {
	parts := strings.Split(s, ",")
	out := make([]string, 0, len(parts))
	for _, p := range parts {
		p = strings.TrimSpace(p)
		p = strings.ReplaceAll(p, ".", "_")
		if p != "" {
			out = append(out, p)
		}
	}
	return out
}
