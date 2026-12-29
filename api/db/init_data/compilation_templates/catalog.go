// Package compilationtemplates embeds the same operator-owned definitions
// served by the Python compilation catalog. Presets in wiki/ are not compilers.
package compilationtemplates

import (
	"embed"
	"encoding/json"
	"errors"
	"strings"

	"gopkg.in/yaml.v3"
)

//go:embed *.yaml
var definitions embed.FS

// Lookup returns a fresh configuration for each invocation. Only embedded
// filenames are opened, never a path supplied by a canvas.
func Lookup(id string) (map[string]any, error) {
	entries, err := definitions.ReadDir(".")
	if err != nil {
		return nil, err
	}
	for _, entry := range entries {
		if strings.TrimSuffix(entry.Name(), ".yaml") != id {
			continue
		}
		raw, err := definitions.ReadFile(entry.Name())
		if err != nil {
			return nil, err
		}
		var fields map[string]any
		if err := yaml.Unmarshal(raw, &fields); err != nil {
			return nil, err
		}
		// Match JSONB numeric types and isolate mutable nested values.
		data, err := json.Marshal(fields)
		if err != nil {
			return nil, err
		}
		var template map[string]any
		if err := json.Unmarshal(data, &template); err != nil {
			return nil, err
		}
		if template == nil || template["kind"] != id {
			return nil, errors.New("invalid built-in compiler")
		}
		template["id"] = id
		return template, nil
	}
	return nil, errors.New("unknown built-in compiler")
}
