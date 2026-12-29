package pipeline

import (
	"regexp"
	"strings"
	"unicode"

	"multirag/internal/entity"
)

var embeddingVectorField = regexp.MustCompile(`^q_\p{Nd}+_vec$`)

// LogDefinition returns a detached history view. Old rows may still
// carry a worker's inputs and debug outputs in both components and the graph.
// Only remove execution fields at their known locations. Parser fields and
// variable names such as "file" and "state" are valid static configuration.
func LogDefinition(dsl entity.JSONMap) map[string]any {
	if _, ok := dsl["components"]; !ok {
		if inner, ok := dsl["dsl"].(map[string]any); ok {
			dsl = inner
		}
	}
	definition := copyIngestionValue(map[string]any(dsl)).(map[string]any)
	for _, key := range []string{"answer", "history", "messages", "memory", "retrieval", "reference", "trace", "result", "text", "html", "markdown", "json"} {
		delete(definition, key)
	}
	clean := func(value any) map[string]any {
		record, _ := value.(map[string]any)
		for key := range record {
			switch key {
			case "outputs", "inputs", "debug_inputs", "custom_header", "file", "files", "blob", "state", "chunks":
				delete(record, key)
			default:
				if strings.HasPrefix(key, "sys.") {
					delete(record, key)
				}
			}
		}
		return record
	}
	clean(definition)
	clean(definition["globals"])
	components, _ := definition["components"].(map[string]any)
	for _, value := range components {
		component := clean(value)
		clean(component["params"])
		clean(clean(component["obj"])["params"])
	}
	nodes, _ := clean(definition["graph"])["nodes"].([]any)
	for _, node := range nodes {
		data := clean(clean(node)["data"])
		clean(data["form"])
	}
	return definition
}

// Match the saved workflow redaction in agent/persondata_input.py, including
// old spellings that contain spaces, underscores or hyphens.
func copyIngestionValue(value any) any {
	switch v := value.(type) {
	case entity.JSONMap:
		return copyIngestionValue(map[string]any(v))
	case map[string]any:
		out := make(map[string]any, len(v))
		kind, _ := v["type"].(string)
		kind = strings.Map(func(r rune) rune {
			if r == '_' || r == '-' || unicode.IsSpace(r) {
				return -1
			}
			return unicode.ToLower(r)
		}, kind)
		for k, item := range v {
			if embeddingVectorField.MatchString(k) {
				continue
			}
			if k == "value" && kind == "persondata" {
				out[k] = "[PERSON_DATA_DECRYPTED]"
			} else {
				out[k] = copyIngestionValue(item)
			}
		}
		return out
	case []any:
		out := make([]any, len(v))
		for i, item := range v {
			out[i] = copyIngestionValue(item)
		}
		return out
	default:
		return value
	}
}
