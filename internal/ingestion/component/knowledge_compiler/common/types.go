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
	"math"
	"strings"
)

// Variant identifies which knowledge-compile strategy to run.
type Variant string

const (
	VariantStructure  Variant = "structure"
	VariantWiki       Variant = "wiki"
	VariantTree       Variant = "tree"
	VariantMindmap    Variant = "mindmap"
	VariantDatasetnav Variant = "datasetnav"
)

// Sentinel errors.
var (
	ErrUnknownVariant = errors.New("knowledge_compiler: unknown variant")
	ErrNotImplemented = errors.New("knowledge_compiler: variant not yet implemented")
)

// Param holds the canvas selection and the execution variant inferred after lookup.
type Param struct {
	Variant        Variant
	LLMID          string
	EmbeddingModel string
	Language       string
	Selector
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

// Product is one compiled output row (schema_version=1).
type Product struct {
	TemplateKind string
	ID           string
	DocID        string
	TenantID     string
	Variant      Variant
	Content      string
	Vector       []float32
	ParentID     string
	Meta         map[string]any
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

// ParseParam requires a single saved source before a compiler can run.
func ParseParam(m map[string]any) (Param, error) {
	p := Param{}.Defaults()
	selector, err := ParseSelector(m, true)
	if err != nil {
		return p, err
	}
	p.Selector = selector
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
	if raw, ok := m["extra"].(map[string]any); ok {
		p.Extra = copyValue(raw).(map[string]any)
	}
	return p, nil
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
