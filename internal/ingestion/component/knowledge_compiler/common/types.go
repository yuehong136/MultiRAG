// Package common holds the shared, dependency-light foundation for the
// KnowledgeCompiler component: parameter/IO types,
// the in-memory product store, tokenization/batching helpers, the LLM
// chat seam, and the concurrency pool.
//
// It deliberately imports only the standard library plus a stable-hash
// dependency, so it (and the M1 unit tests) build without the CGO native
// libraries that other ingestion paths require.
package common

import (
	"errors"
	"fmt"
	"log"
	"math"
	"strings"
)

// Variant identifies which knowledge-compile strategy to run.
type Variant string

const (
	VariantStructure  Variant = "structure"
	VariantWiki       Variant = "wiki"
	VariantRaptor     Variant = "raptor"
	VariantMindmap    Variant = "mindmap"
	VariantDatasetnav Variant = "datasetnav"
)

// Sentinel errors.
var (
	ErrUnknownVariant = errors.New("knowledge_compiler: unknown variant")
	ErrNotImplemented = errors.New("knowledge_compiler: variant not yet implemented")
)

// Param is built from the DSL params map. Missing keys fall back to
// Defaults(); variant-name aliases are normalised (see ParseParam).
type Param struct {
	Variant               Variant
	LLMID                 string
	EmbeddingModel        string
	Language              string
	TemplateIDs           []string
	GroupIDs              []string
	SimilarityThreshold   float64
	MaxWorkers            int
	EnableHistoricalDedup bool
	Extra                 map[string]any
}

// Defaults returns a Param populated with safe production fallbacks.
func (p Param) Defaults() Param {
	p.SimilarityThreshold = 0.99
	p.MaxWorkers = 4
	p.Extra = map[string]any{}
	return p
}

// Candidate is a historical product vector used for cross-run dedup.
type Candidate struct {
	ID     string
	Vector []float32
}

// Chunk is one upstream chunk fed to the component.
type Chunk struct {
	// Ordinal counts all incoming rows, including those excluded from extraction.
	Ordinal int
	Atomic  bool
	Vector  []float32
	ID      string
	Text    string // "text" field from upstream
	Content string // "content_with_weight" field from upstream
	Meta    map[string]any
}

// Inputs is the resolved input set passed to a variant Run.
type Inputs struct {
	Chunks               []Chunk
	DocID                string // owning document id (defaults to DatasetID when empty)
	LLMID                string
	EmbeddingModel       string
	VariantSpecific      map[string]any
	HistoricalCandidates []Candidate // optional override path (test/offline)

}

// LogDeprecated emits a one-line deprecation notice for legacy param names.
func LogDeprecated(old, replacement string) {
	log.Printf("[knowledge_compiler] deprecated variant name %q; use %q", old, replacement)
}

// Product is one compiled output row (schema_version=1).
type Product struct {
	ID       string
	DocID    string
	TenantID string
	Variant  Variant
	Content  string
	Vector   []float32
	ParentID string
	Meta     map[string]any
}

// Outputs is the result of a variant Run.
type Outputs struct {
	RechunkedChunks   []Chunk
	Products          []Product
	DuplicatesDropped int
}

// VectorFromChunkMap validates the single model-specific vector before a
// pipeline row or a persisted product can participate in clustering.
func VectorFromChunkMap(row map[string]any, dim int) ([]float32, error) {
	var vec []float32
	for key, value := range row {
		if !strings.HasPrefix(key, "q_") || !strings.HasSuffix(key, "_vec") {
			continue
		}
		if vec != nil {
			return nil, fmt.Errorf("knowledge_compiler: multiple embedding vectors")
		}
		vec = toFloat32Slice(value)
		if len(vec) == 0 || key != fmt.Sprintf("q_%d_vec", len(vec)) || (dim > 0 && len(vec) != dim) {
			return nil, fmt.Errorf("knowledge_compiler: invalid embedding dimension")
		}
		for _, v := range vec {
			if math.IsNaN(float64(v)) || math.IsInf(float64(v), 0) {
				return nil, fmt.Errorf("knowledge_compiler: non-finite embedding")
			}
		}
	}
	return vec, nil
}

func toFloat32Slice(value any) []float32 {
	switch values := value.(type) {
	case []float32:
		return values
	case []float64:
		result := make([]float32, len(values))
		for i, x := range values {
			result[i] = float32(x)
		}
		return result
	case []any:
		result := make([]float32, len(values))
		for i, x := range values {
			n, ok := x.(float64)
			if !ok {
				return nil
			}
			result[i] = float32(n)
		}
		return result
	}
	return nil
}

// ParseParam builds a Param from the DSL params map, applying variant-name
// aliases (mind_map=>mindmap, dataset_nav=>datasetnav) and deprecation logs.
func ParseParam(m map[string]any) (Param, error) {
	p := Param{}.Defaults()
	if m == nil {
		return p, fmt.Errorf("knowledge_compiler: params required (variant missing)")
	}
	if v, ok := m["variant"].(string); ok && v != "" {
		p.Variant = normalizeVariant(v)
	}
	if v, ok := m["llm_id"].(string); ok {
		p.LLMID = v
	}
	if v, ok := m["embedding_model"].(string); ok {
		p.EmbeddingModel = v
	}
	if v, ok := m["language"].(string); ok {
		p.Language = v
	}
	if v, ok := m["similarity_threshold"].(float64); ok {
		p.SimilarityThreshold = v
	}
	if v, ok := m["enable_historical_dedup"].(bool); ok {
		p.EnableHistoricalDedup = v
	}
	// compilation_template_ids / compilation_template_group_ids mirror the
	// Python parser_config keys (see api/utils/validation_utils.py). Template
	// ids are stamped onto every compiled row so the document-structure
	// endpoint can group rows by template and the UI renders one tab per
	// template. Group ids are resolved to concrete template ids by the caller
	// (production wiring resolves them via the compilation-template-group
	// service); when passed through raw they are carried as-is on GroupIDs.
	p.TemplateIDs = parseStringList(m, "compilation_template_ids", "template_ids")
	p.GroupIDs = parseStringList(m, "compilation_template_group_ids", "template_group_ids", "group_ids")
	for _, id := range append(append([]string{}, p.TemplateIDs...), p.GroupIDs...) {
		if strings.TrimSpace(id) == "" {
			return p, fmt.Errorf("knowledge_compiler: template IDs must not be blank")
		}
	}
	if raw, present := m["compilation_template_group_ids"]; present {
		if groups, ok := raw.([]any); ok {
			for _, id := range groups {
				s, ok := id.(string)
				if !ok || strings.TrimSpace(s) == "" {
					return p, fmt.Errorf("knowledge_compiler: invalid template group IDs")
				}
			}
		}
	}
	if raw, ok := m["extra"].(map[string]any); ok {
		p.Extra = copyValue(raw).(map[string]any)
	}
	if p.Variant == "" && len(p.GroupIDs) == 0 {
		return p, fmt.Errorf("knowledge_compiler: 'variant' is required")
	}
	return p, nil
}

// normalizeVariant maps a DSL variant name to the canonical Variant,
// logging a deprecation note for the legacy underscore forms.
func normalizeVariant(s string) Variant {
	switch strings.ToLower(strings.TrimSpace(s)) {
	case "structure":
		return VariantStructure
	case "wiki":
		return VariantWiki
	case "raptor":
		return VariantRaptor
	case "mindmap", "mind_map":
		if strings.Contains(s, "_") {
			LogDeprecated("mind_map", "mindmap")
		}
		return VariantMindmap
	case "datasetnav", "dataset_nav":
		if strings.Contains(s, "_") {
			LogDeprecated("dataset_nav", "datasetnav")
		}
		return VariantDatasetnav
	default:
		return Variant(s)
	}
}

// FirstNonEmpty returns the first string that is non-empty after trimming.
func FirstNonEmpty(vals ...string) string {
	for _, v := range vals {
		if strings.TrimSpace(v) != "" {
			return v
		}
	}
	return ""
}

// parseStringList reads a []string from the params map under any of the given
// keys (first hit wins). Accepts []string, []any (of strings), or a single
// whitespace/comma-separated string. Returns nil when no key is present.
func parseStringList(m map[string]any, keys ...string) []string {
	for _, k := range keys {
		raw, ok := m[k]
		if !ok {
			continue
		}
		switch v := raw.(type) {
		case []string:
			if len(v) > 0 {
				return v
			}
		case []any:
			out := make([]string, 0, len(v))
			for _, e := range v {
				if s, ok := e.(string); ok {
					s = strings.TrimSpace(s)
					if s != "" {
						out = append(out, s)
					}
				}
			}
			if len(out) > 0 {
				return out
			}
		case string:
			s := strings.TrimSpace(v)
			if s == "" {
				continue
			}
			// Tolerate comma- or whitespace-separated lists.
			parts := strings.FieldsFunc(s, func(r rune) bool { return r == ',' || r == ' ' || r == '\t' || r == '\n' })
			var out []string
			for _, p := range parts {
				p = strings.TrimSpace(p)
				if p != "" {
					out = append(out, p)
				}
			}
			if len(out) > 0 {
				return out
			}
		}
	}
	return nil
}
