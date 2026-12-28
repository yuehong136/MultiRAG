package infinity

import (
	"bytes"
	"encoding/json"
	"fmt"
	"strings"
)

// The compiler emits its own variant-specific columns. Only fields without a
// physical column belong in extra. Keep typed lists and vectors on the normal
// schema-validation path, before replacement deletes any existing row.
func projectCompilerRow(row, source map[string]any, columns map[string]columnInfo) error {
	kind, _ := row["compile_kwd"].(string)
	if strings.TrimSpace(kind) == "" {
		return nil
	}
	var overflow map[string]json.RawMessage
	for key, value := range row {
		if key == "extra" || columns[key].Type != "" {
			continue
		}
		if strings.HasPrefix(key, "q_") && strings.HasSuffix(key, "_vec") {
			continue
		}
		switch key {
		case "id", "kb_id", "doc_id", "content", "compile_kwd", "available_int", "scope_kwd":
			return fmt.Errorf("missing Infinity compiler column %s", key)
		}
		delete(row, key)
		// The chunk adapter keeps a copy of the weighted text for downstream nodes.
		if text, ok := value.(string); key == "text" && ok && text == row["content"] {
			continue
		}
		if raw, ok := source[key]; ok {
			value = raw
		}
		encoded, err := json.Marshal(value)
		if err != nil {
			return fmt.Errorf("encode compiler column %s: %w", key, err)
		}
		if overflow == nil {
			overflow = make(map[string]json.RawMessage)
		}
		overflow[key] = encoded
	}
	if len(overflow) == 0 && row["extra"] == nil {
		return nil
	}
	if columns["extra"].Type == "" {
		return fmt.Errorf("missing Infinity compiler column extra")
	}
	// Avoid a map[string]any round trip: extra may contain 64-bit identifiers.
	if existing := row["extra"]; existing != nil && existing != "" {
		var raw []byte
		if s, ok := existing.(string); ok {
			raw = []byte(s)
		} else {
			data, err := json.Marshal(existing)
			if err != nil {
				return fmt.Errorf("encode compiler extra: %w", err)
			}
			raw = data
		}
		var prior map[string]json.RawMessage
		if err := json.Unmarshal(raw, &prior); err != nil || prior == nil {
			return fmt.Errorf("expected compiler extra to be a JSON object")
		}
		for key, value := range overflow {
			if old, ok := prior[key]; ok && !bytes.Equal(old, value) {
				return fmt.Errorf("conflicting compiler extra column %s", key)
			}
			prior[key] = value
		}
		overflow = prior
	}
	if overflow == nil {
		return nil
	}
	data, err := json.Marshal(overflow)
	if err != nil {
		return fmt.Errorf("encode compiler extra: %w", err)
	}
	row["extra"] = string(data)
	return nil
}
