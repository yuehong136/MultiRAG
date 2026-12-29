package knowledgecompiler

import (
	"fmt"
	"maps"
	"regexp"
	"strings"
	"unicode/utf8"

	"multirag/internal/ingestion/component/knowledge_compiler/common"
	"multirag/internal/tokenizer"
)

const candidateTokens = 128
const minSplitRunes = 24

var (
	paragraphEnd = regexp.MustCompile("\n\n|\r\n|\r|\n")
	sentenceEnd  = regexp.MustCompile("[.!?] |[。！？；;]")
	fencedLine   = regexp.MustCompile("(?m)^\\s*(" + "\x60" + "{3,}|~{3,})")
	htmlTable    = regexp.MustCompile("(?i)<table(?:\\s|>)")
	tableCell    = regexp.MustCompile("^:?-{3,}:?$")
)

func splitPassages(text string, level int) []string {
	if strings.TrimSpace(text) == "" {
		return nil
	}
	if level >= 2 {
		var pieces []string
		for text != "" {
			// Tokenize a bounded prefix. Re-encoding the entire remaining
			// document for every chunk is quadratic on unbroken prose.
			end := min(len(text), candidateTokens*16)
			for end < len(text) && !utf8.RuneStart(text[end]) {
				end++
			}
			part := tokenizer.TrimContentToTokenLimit(text[:end], candidateTokens)
			if part == "" {
				_, size := utf8.DecodeRuneInString(text)
				part = text[:size]
			}
			if strings.TrimSpace(part) == "" && len(pieces) > 0 {
				pieces[len(pieces)-1] += part
			} else {
				pieces = append(pieces, part)
			}
			text = text[len(part):]
		}
		return pieces
	}
	delimiter := paragraphEnd
	if level == 1 {
		delimiter = sentenceEnd
	}
	var pieces []string
	start := 0
	for _, match := range delimiter.FindAllStringIndex(text, -1) {
		end := match[1]
		if utf8.RuneCountInString(text[start:end]) >= minSplitRunes {
			pieces = append(pieces, text[start:end])
			start = end
		}
	}
	if start < len(text) {
		pieces = append(pieces, text[start:])
	}
	var merged []string
	for _, piece := range pieces {
		if len(merged) > 0 && utf8.RuneCountInString(strings.TrimSpace(piece)) < minSplitRunes {
			merged[len(merged)-1] += piece
		} else if strings.TrimSpace(piece) != "" {
			merged = append(merged, piece)
		}
	}
	if level == 0 && len(merged) <= 1 {
		return splitPassages(text, 1)
	}
	var out []string
	for _, part := range merged {
		if tokenizer.NumTokensFromString(part) > candidateTokens {
			out = append(out, splitPassages(part, level+1)...)
		} else {
			out = append(out, part)
		}
	}
	return out
}

func tableStart(lines []string, index int) bool {
	if index+1 >= len(lines) || !strings.HasPrefix(strings.TrimSpace(lines[index]), "|") {
		return false
	}
	for _, cell := range strings.Split(strings.Trim(strings.TrimSpace(lines[index+1]), "|"), "|") {
		if !tableCell.MatchString(strings.TrimSpace(cell)) {
			return false
		}
	}
	return true
}

func atomicSource(row map[string]any, text string) bool {
	for _, key := range []string{"image", "img_id", "positions", "_pdf_positions", "bbox", "position_int", "__table_row_key__"} {
		if value := row[key]; value != nil && value != "" && value != false {
			return true
		}
	}
	kind, _ := row["doc_type_kwd"].(string)
	layout, _ := row["layout_type"].(string)
	if strings.EqualFold(kind, "table") || strings.EqualFold(kind, "image") || strings.EqualFold(layout, "table") || strings.EqualFold(layout, "figure") || fencedLine.MatchString(text) || htmlTable.MatchString(text) {
		return true
	}
	lines := strings.Split(text, "\n")
	for i := range lines {
		if tableStart(lines, i) {
			return true
		}
	}
	return false
}

func markdownRows(text string) []any {
	var out []any
	lines := strings.SplitAfter(text, "\n")
	flush := func(start, end int) {
		for _, piece := range splitPassages(strings.Join(lines[start:end], ""), 0) {
			out = append(out, map[string]any{"text": piece})
		}
	}
	start := 0
	for i := 0; i < len(lines); {
		first := i
		row := map[string]any{}
		if fence := fencedLine.FindStringSubmatch(lines[i]); len(fence) > 0 {
			flush(start, i)
			i++
			for i < len(lines) {
				end := strings.TrimSpace(lines[i])
				i++
				if len(end) >= len(fence[1]) && strings.Trim(end, fence[1][:1]) == "" {
					break
				}
			}
		} else if tableStart(lines, i) {
			flush(start, i)
			i += 2
			for i < len(lines) && strings.HasPrefix(strings.TrimSpace(lines[i]), "|") {
				i++
			}
			row["doc_type_kwd"] = "table"
		} else {
			i++
			continue
		}
		row["text"] = strings.Join(lines[first:i], "")
		out = append(out, row)
		start = i
	}
	flush(start, len(lines))
	return out
}

func compilerRows(inputs map[string]any, rechunk bool) ([]any, error) {
	kind := "chunks"
	if raw := inputs["output_format"]; raw != nil && raw != "" {
		var ok bool
		kind, ok = raw.(string)
		if !ok {
			return nil, fmt.Errorf("knowledge_compiler: invalid output format")
		}
	}
	var rows []any
	switch kind {
	case "text", "markdown", "html":
		text, ok := inputs[kind].(string)
		if !ok {
			return nil, fmt.Errorf("knowledge_compiler: expected %s string", kind)
		}
		if strings.TrimSpace(text) == "" {
			return nil, nil
		}
		if kind == "markdown" && rechunk {
			return markdownRows(text), nil
		}
		rows = []any{map[string]any{"text": text}}
	case "json", "chunks":
		var err error
		rows, err = inputRows(inputs[kind])
		if err != nil {
			return nil, err
		}
	default:
		return nil, fmt.Errorf("knowledge_compiler: unsupported output format %q", kind)
	}
	var out []any
	for _, raw := range rows {
		item, ok := raw.(map[string]any)
		if !ok || item == nil {
			return nil, fmt.Errorf("knowledge_compiler: expected an object for each chunk")
		}
		row := maps.Clone(item)
		value := row["text"]
		if value == nil {
			value = row["content_with_weight"]
		}
		text, valid := value.(string)
		if value != nil && !valid {
			return nil, fmt.Errorf("knowledge_compiler: invalid chunk text")
		}
		if row["text"] == nil && valid {
			row["text"] = text
		}
		if !rechunk || !eligibleSource(row) || strings.TrimSpace(text) == "" || atomicSource(row, text) {
			out = append(out, row)
			continue
		}
		for _, part := range splitPassages(text, 0) {
			next := maps.Clone(row)
			next["text"] = part
			out = append(out, next)
		}
	}
	return out, nil
}

// Restore non-source rows in place. Every eligible source is represented
// exactly once by its group, even when a provider omitted its address.
func formalRows(rows []any, groups []common.Chunk) []any {
	first := map[int]map[string]any{}
	for _, group := range groups {
		first[group.Ordinal] = group.Meta
	}
	var result []any
	for i, raw := range rows {
		row := raw.(map[string]any)
		text, _ := row["text"].(string)
		if !eligibleSource(row) || strings.TrimSpace(text) == "" {
			result = append(result, row)
		} else if group, ok := first[i]; ok {
			result = append(result, group)
		}
	}
	return result
}

func groupingTemplate(templates []common.Template) (int, error) {
	selected := -1
	for i, tpl := range templates {
		raw, exists := tpl.ParserConfig["rechunk"]
		enabled, valid := raw.(bool)
		if exists && !valid {
			return -1, fmt.Errorf("knowledge_compiler: rechunk must be a boolean")
		}
		if v, ok := tpl.ParserConfig["rechunk_rules"]; ok {
			if _, valid := v.(string); !valid {
				return -1, fmt.Errorf("knowledge_compiler: rechunk_rules must be text")
			}
		}
		if !enabled {
			continue
		}
		kind, _ := tpl.ParserConfig["kind"].(string)
		switch kind {
		case "knowledge_graph", "mind_map", "page_index", "timeline", "hypergraph", "list", "set":
		default:
			return -1, fmt.Errorf("knowledge_compiler: cannot group %q", kind)
		}
		if tpl.Variant != common.VariantStructure && tpl.Variant != common.VariantMindmap {
			return -1, fmt.Errorf("knowledge_compiler: invalid grouping variant")
		}
		if selected < 0 {
			selected = i
		}
	}
	return selected, nil
}
