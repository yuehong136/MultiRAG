package parser

import (
	"encoding/json"
	"fmt"
	"strconv"
	"strings"
)

// tableRows projects one sheet before the HTML renderer loses cell types and
// coordinates. Column names describe discovery, not a positional schema. Even
// in automatic mode an explicit role must not leak a cell to the other channel.
func tableRows(rows [][]any, sheetIndex int, setup map[string]any) ([]map[string]any, error) {
	roles, err := tableRowRoles(setup)
	if err != nil {
		return nil, err
	}
	out := make([]map[string]any, 0)
	var names []string
	for rowIndex, row := range rows {
		if len(names) == 0 {
			names = tableRowHeaders(row)
			continue
		}
		var lines []string
		data := make(map[string]any)
		for i, cell := range row {
			text := tableCellText(cell)
			if text == "" {
				continue
			}
			if i >= len(names) {
				names = extendTableHeaders(names, len(row))
			}
			name := names[i]
			role := roles[name]
			if role != "metadata" {
				lines = append(lines, "- "+name+": "+text)
			}
			if role != "indexing" {
				data[name] = cell
			}
		}
		if len(lines) == 0 {
			if len(data) == 0 {
				continue
			}
			lines = append(lines, "Row "+strconv.Itoa(rowIndex))
		}
		out = append(out, map[string]any{
			"text":              strings.Join(lines, "\n"),
			"doc_type_kwd":      "text",
			"chunk_data":        data,
			"__table_row_key__": fmt.Sprintf("%d:%d", sheetIndex, rowIndex),
		})
	}
	return out, nil
}

func tableRowRoles(setup map[string]any) (map[string]string, error) {
	switch setup["column_mode"] {
	case nil, "", "auto", "manual":
	default:
		return nil, fmt.Errorf("invalid table column mode")
	}
	roles := make(map[string]string)
	switch source := setup["column_roles"].(type) {
	case nil:
	case map[string]string:
		for name, role := range source {
			roles[name] = role
		}
	case map[string]any:
		for name, role := range source {
			roles[name], _ = role.(string)
		}
	default:
		return nil, fmt.Errorf("invalid table column roles")
	}
	for name, role := range roles {
		switch role {
		case "vectorize":
			roles[name] = "indexing"
		case "indexing", "both", "metadata":
		default:
			return nil, fmt.Errorf("invalid table column role")
		}
	}
	return roles, nil
}

func tableCellText(cell any) string {
	switch v := cell.(type) {
	case string:
		if strings.TrimSpace(v) != "" {
			return v
		}
	case bool, int, int8, int16, int32, int64, uint, uint8, uint16, uint32, uint64, float32, float64, json.Number:
		if b, err := json.Marshal(v); err == nil {
			return string(b)
		}
	}
	return ""
}

func tableRowHeaders(row []any) []string {
	names := make([]string, len(row))
	nonempty := false
	for i, value := range row {
		names[i] = strings.TrimSpace(strings.TrimPrefix(tableCellText(value), "\uFEFF"))
		if names[i] != "" {
			nonempty = true
		}
	}
	if !nonempty {
		return nil
	}
	return extendTableHeaders(names, len(names))
}

// Reserve all original names before suffixing duplicates. Extending a short
// header never renames a previously emitted field.
func extendTableHeaders(names []string, width int) []string {
	reserved := make(map[string]bool, width)
	for i := 0; i < width; i++ {
		if i >= len(names) {
			names = append(names, "")
		}
		if names[i] == "" {
			names[i] = "Column_" + strconv.Itoa(i+1)
		}
		reserved[names[i]] = true
	}
	next := make(map[string]int)
	for i, name := range names {
		n, seen := next[name]
		if !seen {
			next[name] = 2
			continue
		}
		for {
			candidate := name + "_" + strconv.Itoa(n)
			n++
			if !reserved[candidate] {
				names[i] = candidate
				reserved[candidate] = true
				next[name] = n
				break
			}
		}
	}
	return names
}
