// Package compilationtemplates embeds the same operator-owned definitions
// served by the Python compilation catalog. Presets in wiki/ are not compilers.
package compilationtemplates

import (
	"embed"
	"encoding/json"
	"errors"
	"fmt"
	"io/fs"
	"sort"
	"strings"

	"gopkg.in/yaml.v3"
)

//go:embed *.yaml wiki/*.yaml
var definitions embed.FS

// Lookup returns a fresh configuration for each invocation. Only embedded
// filenames are opened, never a path supplied by a canvas.
func Lookup(id string) (map[string]any, error) { return lookup(definitions, id) }
func lookup(files fs.FS, id string) (map[string]any, error) {
	entries, err := fs.ReadDir(files, ".")
	if err != nil {
		return nil, err
	}
	for _, entry := range entries {
		if entry.IsDir() || !strings.HasSuffix(entry.Name(), ".yaml") || strings.TrimSuffix(entry.Name(), ".yaml") != id {
			continue
		}
		raw, err := fs.ReadFile(files, entry.Name())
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

// Builtins returns fresh configs in the same order as the public catalog.
func Builtins() ([]map[string]any, error) { return builtins(definitions) }
func builtins(files fs.FS) ([]map[string]any, error) {
	entries, err := fs.ReadDir(files, ".")
	if err != nil {
		return nil, err
	}
	templates := make([]map[string]any, 0, len(entries))
	names := map[string]bool{}
	for _, entry := range entries {
		if entry.IsDir() || !strings.HasSuffix(entry.Name(), ".yaml") {
			continue
		}
		id := strings.TrimSuffix(entry.Name(), ".yaml")
		item, err := lookup(files, id)
		if err != nil {
			return nil, fmt.Errorf("load compiler %s: %w", entry.Name(), err)
		}
		name, _ := item["display_name"].(string)
		if strings.TrimSpace(name) == "" || names[name] {
			return nil, fmt.Errorf("invalid or duplicate compiler display name in %s", entry.Name())
		}
		names[name] = true
		if _, ok := item["config"].(map[string]any); !ok {
			return nil, fmt.Errorf("invalid compiler config in %s", entry.Name())
		}
		if _, ok := item["description"]; !ok {
			item["description"] = ""
		}
		templates = append(templates, item)
	}
	sort.Slice(templates, func(i, j int) bool {
		return templates[i]["display_name"].(string) < templates[j]["display_name"].(string)
	})
	return templates, nil
}

// WikiPresets reads only the three public fields of embedded writing guides.
func WikiPresets() ([]map[string]string, error) { return wikiPresets(definitions) }
func wikiPresets(files fs.FS) ([]map[string]string, error) {
	entries, err := fs.ReadDir(files, "wiki")
	if err != nil {
		return nil, err
	}
	presets := make([]map[string]string, 0, len(entries))
	for _, entry := range entries {
		name := "wiki/" + entry.Name()
		raw, err := fs.ReadFile(files, name)
		if err != nil {
			return nil, fmt.Errorf("load preset %s: %w", name, err)
		}
		var preset map[string]string
		if err := yaml.Unmarshal(raw, &preset); err != nil {
			return nil, fmt.Errorf("load preset %s: %w", name, err)
		}
		if preset == nil || strings.TrimSpace(preset["topic"]) == "" {
			return nil, fmt.Errorf("invalid wiki preset in %s", name)
		}
		presets = append(presets, map[string]string{"id": strings.TrimSuffix(entry.Name(), ".yaml"), "topic": strings.TrimSpace(preset["topic"]), "instruction": preset["instruction"], "example": preset["example"]})
	}
	return presets, nil
}
