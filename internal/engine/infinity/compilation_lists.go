package infinity

import (
	"encoding/json"
	"fmt"
	"strings"

	infinity "github.com/infiniflow/infinity-go-sdk"
)

type columnInfo = struct {
	Type    string
	Default any
}

// Use the table already checked out by this request. Different KBs in a
// single scatter search can have different encodings for the same column.
func tableColumns(table *infinity.Table) (map[string]columnInfo, error) {
	raw, err := table.ShowColumns()
	if err != nil {
		return nil, fmt.Errorf("read Infinity columns: %w", err)
	}
	result, ok := raw.(*infinity.QueryResult)
	if !ok || result == nil {
		return nil, fmt.Errorf("unexpected Infinity columns response %T", raw)
	}
	names, kinds, defaults := result.Data["name"], result.Data["type"], result.Data["default"]
	if len(names) == 0 || len(names) != len(kinds) {
		return nil, fmt.Errorf("incomplete Infinity columns")
	}
	columns := make(map[string]columnInfo, len(names))
	for i, rawName := range names {
		name, _ := rawName.(string)
		kind, _ := kinds[i].(string)
		if name == "" || kind == "" {
			return nil, fmt.Errorf("invalid Infinity column at %d", i)
		}
		info := columnInfo{Type: kind}
		if i < len(defaults) {
			info.Default = defaults[i]
		}
		columns[name] = info
	}
	return columns, nil
}

func compilationList(field string) bool {
	switch field {
	case "source_chunk_ids", "source_doc_ids", "compilation_template_ids", "doc_ids_kwd",
		"entity_names_kwd", "outlinks_kwd", "related_kb_pages_kwd", "rechunked_from_chunk_ids":
		return true
	}
	return false
}

func hasCompilationFilter(condition map[string]any) bool {
	for field := range condition {
		if compilationList(field) {
			return true
		}
	}
	return false
}

func compilationStrings(value any) ([]string, error) {
	switch items := value.(type) {
	case []string:
		return items, nil
	case []any:
		result := make([]string, 0, len(items))
		for _, item := range items {
			text, ok := item.(string)
			if !ok {
				return nil, fmt.Errorf("invalid compilation member %T", item)
			}
			result = append(result, text)
		}
		return result, nil
	}
	return nil, fmt.Errorf("expected compilation list, got %T", value)
}

func encodeCompilationList(value any, kind string) (string, error) {
	items, err := compilationStrings(value)
	if err != nil {
		return "", err
	}
	for _, item := range items {
		if item == "" {
			return "", fmt.Errorf("empty compilation member")
		}
		if strings.EqualFold(kind, "varchar") && strings.Contains(item, "###") {
			return "", fmt.Errorf("ambiguous legacy compilation separator")
		}
	}
	switch strings.ToLower(kind) {
	case "json":
		if len(items) == 0 {
			return "[]", nil
		}
		payload, err := json.Marshal(items)
		return string(payload), err
	case "varchar":
		return strings.Join(items, "###"), nil
	}
	return "", fmt.Errorf("invalid compilation column type %q", kind)
}

func decodeCompilationList(value string) []string {
	var items []string
	if strings.HasPrefix(strings.TrimSpace(value), "[") && json.Unmarshal([]byte(value), &items) == nil {
		return items
	}
	items = []string{}
	for _, s := range strings.Split(value, "###") {
		if s != "" {
			items = append(items, s)
		}
	}
	return items
}

// Expand JSON buffers before building rows, including projections without id.
func splitCompilationColumns(data map[string][]any) error {
	count := -1
	if ids, ok := data["id"]; ok {
		count = len(ids)
	}
	for field, values := range data {
		if !compilationList(field) {
			continue
		}
		values, err := splitJSONColumn(values, count)
		if err != nil {
			return fmt.Errorf("read %s: %w", field, err)
		}
		count = len(values)
		for i, value := range values {
			if raw, ok := value.([]byte); ok {
				var items []string
				if err := json.Unmarshal(raw, &items); err != nil {
					return fmt.Errorf("read %s: %w", field, err)
				}
				values[i] = string(raw)
			}
		}
		data[field] = values
	}
	return nil
}

func decodeCompilationFields(chunk map[string]any) {
	for k, v := range chunk {
		if !compilationList(k) {
			continue
		}
		switch raw := v.(type) {
		case string:
			chunk[k] = decodeCompilationList(raw)
		case []any:
			if values, err := compilationStrings(raw); err == nil {
				chunk[k] = values
			}
		}
	}
}

func encodeCompilationFields(chunk map[string]any, columns map[string]columnInfo) error {
	// A pre-scope table can only represent document rows. Check before
	// deleting any previous version of this row.
	if scope, ok := chunk["scope_kwd"]; ok && columns["scope_kwd"].Type == "" {
		if scope != "doc" {
			return fmt.Errorf("missing Infinity scope_kwd column")
		}
		delete(chunk, "scope_kwd")
	}
	for k, v := range chunk {
		if !compilationList(k) {
			continue
		}
		payload, err := encodeCompilationList(v, columns[k].Type)
		if err != nil {
			return fmt.Errorf("encode %s: %w", k, err)
		}
		chunk[k] = payload
	}
	return nil
}

func compilationContains(field, kind string, values []any) (string, error) {
	var parts []string
	for _, value := range values {
		item, ok := value.(string)
		if !ok || item == "" {
			return "", fmt.Errorf("invalid %s filter value", field)
		}
		switch strings.ToLower(kind) {
		case "json":
			// The Go SDK does not decode SQL doubled quotes. Escape apostrophes
			// within the JSON string instead, leaving the SQL delimiter unambiguous.
			b, err := json.Marshal(item)
			if err != nil {
				return "", err
			}
			literal := strings.ReplaceAll(string(b), "'", "\\u0027")
			parts = append(parts, fmt.Sprintf("json_contains(%s, '%s')", field, literal))
		case "varchar":
			if strings.Contains(item, "###") {
				return "", fmt.Errorf("ambiguous legacy separator in %s", field)
			}
			literal, err := filterLiteral(item)
			if err != nil {
				return "", err
			}
			parts = append(parts, field+" = "+literal)
			pattern := strings.NewReplacer("\\", "\\\\", "%", "\\%", "_", "\\_").Replace(item)
			for _, term := range []string{pattern + "###%", "%###" + pattern + "###%", "%###" + pattern} {
				quoted, err := filterLiteral(term)
				if err != nil {
					return "", err
				}
				parts = append(parts, field+" LIKE "+quoted)
			}
		default:
			return "", fmt.Errorf("unsupported compilation column %s", field)
		}
	}
	if len(parts) == 0 {
		return "", fmt.Errorf("empty compilation condition")
	}
	return "(" + strings.Join(parts, " OR ") + ")", nil
}
