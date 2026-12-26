package pipeline

import (
	"bytes"
	"encoding/json"
	"fmt"
	"io/fs"
	"path/filepath"
	"regexp"
	"slices"
	"strings"
	"sync"

	"multirag/agent/templates"
	"multirag/internal/common"
)

const templatePrefix = "ingestion_pipeline_"

type BuiltinPipelineMeta struct {
	ParserID    string `json:"id"`
	Title       string `json:"title"`
	Description string `json:"description,omitempty"`
	Filename    string `json:"filename"`
	Enabled     bool   `json:"enabled"`
}

type BuiltinPipeline struct {
	BuiltinPipelineMeta
	DSL json.RawMessage `json:"-"`
}

type BuiltinPipelineListResponse struct {
	BuiltinPipelines []BuiltinPipelineMeta `json:"canvas"`
	Total            int                   `json:"total"`
}

// The registry keeps immutable bytes. Each dispatch decodes its own copy
// before applying document-specific chunker parameters.
type Registry struct {
	templates map[string]BuiltinPipeline
	refs      []string
}

var defaultRegistry = sync.OnceValues(func() (*Registry, error) { return newRegistry(templates.Ingestion) })
var parserName = regexp.MustCompile("^[a-z][a-z0-9_]*$")

func DefaultRegistry() (*Registry, error) { return defaultRegistry() }

func newRegistry(files fs.FS) (*Registry, error) {
	names, err := fs.Glob(files, templatePrefix+"*.json")
	if err != nil {
		return nil, err
	}
	r := &Registry{templates: map[string]BuiltinPipeline{}}
	for _, name := range names {
		id := strings.TrimSuffix(strings.TrimPrefix(name, templatePrefix), ".json")
		if !parserName.MatchString(id) || id != common.CanonicalParserID(id) {
			return nil, fmt.Errorf("invalid builtin pipeline filename %q", name)
		}
		raw, err := fs.ReadFile(files, name)
		if err != nil {
			return nil, err
		}
		var data struct {
			Title       any             `json:"title"`
			Description any             `json:"description"`
			DSL         json.RawMessage `json:"dsl"`
		}
		if err := json.Unmarshal(raw, &data); err != nil {
			return nil, fmt.Errorf("invalid builtin pipeline %s: %w", id, err)
		}
		if _, err := NewPipelineFromDSL(data.DSL, id); err != nil {
			return nil, fmt.Errorf("invalid builtin DSL %s: %w", id, err)
		}
		terminals, err := TerminalComponentIDs(data.DSL)
		if err != nil || len(terminals) != 1 {
			return nil, fmt.Errorf("invalid builtin pipeline terminal for %s", id)
		}
		r.templates[id] = BuiltinPipeline{
			BuiltinPipelineMeta: BuiltinPipelineMeta{
				ParserID: id, Title: englishText(data.Title, id),
				Description: englishText(data.Description, ""), Filename: name, Enabled: true,
			},
			DSL: data.DSL,
		}
		r.refs = append(r.refs, id)
	}
	if !r.IsValid("general") {
		return nil, fmt.Errorf("missing default builtin pipeline")
	}
	return r, nil
}

func englishText(value any, fallback string) string {
	if str, ok := value.(string); ok && strings.TrimSpace(str) != "" {
		return strings.TrimSpace(str)
	}
	if text, ok := value.(map[string]any); ok {
		if str, ok := text["en"].(string); ok && strings.TrimSpace(str) != "" {
			return strings.TrimSpace(str)
		}
		keys := make([]string, 0, len(text))
		for key := range text {
			keys = append(keys, key)
		}
		slices.Sort(keys)
		for _, key := range keys {
			if str, ok := text[key].(string); ok && strings.TrimSpace(str) != "" {
				return strings.TrimSpace(str)
			}
		}
	}
	return fallback
}

func (r *Registry) List() BuiltinPipelineListResponse {
	items := make([]BuiltinPipelineMeta, 0, len(r.refs))
	for _, id := range r.refs {
		items = append(items, r.templates[id].BuiltinPipelineMeta)
	}
	return BuiltinPipelineListResponse{BuiltinPipelines: items, Total: len(items)}
}

// Get returns an isolated definition so a caller cannot mutate a later run.
func (r *Registry) Get(id string) (*BuiltinPipeline, bool) {
	item, ok := r.templates[common.CanonicalParserID(strings.TrimSpace(id))]
	if !ok {
		return nil, false
	}
	item.DSL = bytes.Clone(item.DSL)
	return &item, true
}

func (r *Registry) Refs() []string { return slices.Clone(r.refs) }

func (r *Registry) IsValid(id string) bool {
	_, ok := r.templates[common.CanonicalParserID(id)]
	return ok
}

// DefaultParserID uses media type before file extension. An installation
// without the specialized template keeps the selected dataset parser.
func (r *Registry) DefaultParserID(fileType, filename, fallback string) string {
	var id string
	switch strings.ToLower(fileType) {
	case "visual":
		id = "picture"
	case "aural":
		id = "audio"
	default:
		switch strings.ToLower(filepath.Ext(strings.TrimSpace(filename))) {
		case ".ppt", ".pptx", ".pages":
			id = "presentation"
		case ".msg", ".eml":
			id = "email"
		}
	}
	if id != "" && r.IsValid(id) {
		return id
	}
	return fallback
}

func LoadBuiltinDSL(id string) (map[string]any, error) {
	r, err := DefaultRegistry()
	if err != nil {
		return nil, err
	}
	item, ok := r.templates[common.CanonicalParserID(id)]
	if !ok {
		return nil, fmt.Errorf("unknown builtin parser_id %q", id)
	}
	var dsl map[string]any
	if err := json.Unmarshal(item.DSL, &dsl); err != nil {
		return nil, err
	}
	return dsl, nil
}
