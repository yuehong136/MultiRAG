package agenticrag

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"slices"
	"strings"

	"gorm.io/gorm"

	"multirag/internal/engine"
	"multirag/internal/engine/types"
	"multirag/internal/entity"
)

// A label is a hint for selecting a published product. Its text must never
// leave this reader in place of an original passage.
type product struct {
	ID        string   `json:"id"`
	Tenant    string   `json:"tenant_id"`
	Dataset   string   `json:"kb_id"`
	Document  string   `json:"doc_id"`
	Scope     string   `json:"scope_kwd"`
	Merged    int      `json:"kc_merged"`
	Available int      `json:"available_int"`
	Kind      string   `json:"compilation_template_kind_kwd"`
	Variant   string   `json:"compile_kwd"`
	Templates []string `json:"compilation_template_ids"`
	Sources   []string `json:"source_doc_ids"`
	Chunks    []string `json:"source_chunk_ids"`
	Name      string   `json:"kc_name"`
	From      string   `json:"kc_from"`
	To        string   `json:"kc_to"`
	Text      string   `json:"content_with_weight"`
}

func (p product) label() string {
	text := []rune(strings.Join(strings.Fields(p.Name+" "+p.From+" "+p.To+" "+p.Text), " "))
	return string(text[:min(len(text), 384)])
}
func (p product) accepts(method string, scope Scope) bool {
	if p.ID == "" || p.Tenant != scope.KB.TenantID || p.Dataset != scope.KB.ID || p.Document != p.Dataset || p.Scope != "dataset" || p.Available != 1 || p.Merged != 1 || p.Variant == "" || p.label() == "" {
		return false
	}
	for _, ids := range [][]string{p.Templates, p.Sources, p.Chunks} {
		if len(ids) == 0 || slices.Contains(ids, "") {
			return false
		}
	}
	if len(Intersect(scope.Documents, p.Sources)) != len(p.Sources) {
		return false
	}
	switch method {
	case Ontology:
		return slices.Contains([]string{"tree", "page_index", "timeline", "knowledge_graph", "hypergraph", "structure", "list", "set"}, p.Kind)
	case Mindmap:
		return p.Kind == "mind_map" || p.Kind == "mindmap"
	}
	return false
}
func (p product) linked(q product) bool {
	if p.Kind != q.Kind || p.Variant != q.Variant || !slices.Equal(p.Templates, q.Templates) || !slices.Equal(p.Sources, q.Sources) {
		return false
	}
	for _, name := range []string{p.Name, p.From, p.To} {
		if name != "" && (name == q.Name || name == q.From || name == q.To) {
			return true
		}
	}
	return false
}
func candidates(rows []product, query string) []product {
	var hits, rest []product
	words := strings.Fields(normalize(query))
	for _, r := range rows {
		label := normalize(r.label())
		found := false
		for _, word := range words {
			if strings.Contains(label, word) {
				found = true
				break
			}
		}
		if found {
			hits = append(hits, r)
		} else {
			rest = append(rest, r)
		}
	}
	if len(hits) == 0 {
		return nil
	}
	// One hop in either direction. Do not recursively follow cyclic outlines.
	original := slices.Clone(hits[:min(len(hits), 32)])
	for _, r := range rest {
		if len(hits) >= 32 {
			break
		}
		for _, other := range original {
			if r.linked(other) {
				hits = append(hits, r)
				break
			}
		}
	}
	return hits[:min(len(hits), 32)]
}

func publication(ctx context.Context, db *gorm.DB, scope Scope) *gorm.DB {
	return db.WithContext(ctx).Model(&entity.KnowledgeCompileJob{}).Where("tenant_id=? AND dataset_id=? AND applied>0 AND revision=applied AND pending_revision=0", scope.KB.TenantID, scope.KB.ID)
}

func CheckPublication(ctx context.Context, db *gorm.DB, scope Scope, revision int64) error {
	var count int64
	if err := publication(ctx, db, scope).Where("applied=?", revision).Count(&count).Error; err != nil {
		return err
	}
	if count != 1 {
		return ErrAccess
	}
	return ctx.Err()
}

func readOutline(ctx context.Context, db *gorm.DB, scope Scope, method, query string) (int64, []product, error) {
	var job entity.KnowledgeCompileJob
	err := publication(ctx, db, scope).Select("published,applied").Take(&job).Error
	if errors.Is(err, gorm.ErrRecordNotFound) {
		return 0, nil, nil
	}
	if err != nil {
		return 0, nil, err
	}
	// The manifest also contains large vectors. Decode only the provenance and
	// label fields one row at a time, with a fixed cap on model candidates.
	dec := json.NewDecoder(strings.NewReader(job.Published))
	if start, err := dec.Token(); err != nil || start != json.Delim('[') {
		return 0, nil, errors.New("invalid published outline")
	}
	var rows []product
	for dec.More() {
		if err := ctx.Err(); err != nil {
			return 0, nil, err
		}
		var row product
		if err := dec.Decode(&row); err != nil {
			return 0, nil, err
		}
		if row.accepts(method, scope) {
			rows = append(rows, row)
		}
	}
	if _, err := dec.Token(); err != nil {
		return 0, nil, err
	}
	return job.Applied, candidates(rows, query), nil
}

func scalar(v any) string {
	switch x := v.(type) {
	case string:
		return x
	case []string:
		if len(x) == 1 {
			return x[0]
		}
	case []any:
		if len(x) == 1 {
			s, _ := x[0].(string)
			return s
		}
	}
	return ""
}

// Navigate resolves the selected products back to exact, currently visible
// chunks. Unavailable chunks and generated summaries cannot become citations.
func Navigate(ctx context.Context, db *gorm.DB, store engine.DocEngine, actor string, scope Scope, method, query string, limit int, complete Complete) ([]Passage, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	if store == nil || scope.KB == nil || limit < 1 || limit > 8 || strings.TrimSpace(query) == "" || method != Ontology && method != Mindmap {
		return nil, errors.New("invalid structured navigation request")
	}
	if scope.Documents != nil && len(scope.Documents) == 0 {
		return []Passage{}, nil
	}
	if err := scope.Recheck(ctx, db, actor, scope.Documents); err != nil {
		return nil, err
	}
	revision, rows, err := readOutline(ctx, db, scope, method, query)
	if err != nil || len(rows) == 0 {
		return nil, err
	}
	var docs, labels []string
	for _, row := range rows {
		docs = append(docs, row.Sources...)
		labels = append(labels, row.label())
	}
	if err := scope.Recheck(ctx, db, actor, docs); err != nil {
		return nil, err
	}
	selected, err := SelectIndices(ctx, complete, query, labels, limit)
	if err != nil {
		return nil, err
	}
	refs := make([]SourceReference, 0, len(selected))
	for _, i := range selected {
		refs = append(refs, SourceReference{Documents: rows[i].Sources, Chunks: rows[i].Chunks})
	}
	return ReadPublishedSources(ctx, db, store, actor, scope, revision, refs, limit)
}

// SourceReference names original passages. It never carries generated text.
type SourceReference struct {
	Documents []string
	Chunks    []string
}

// ReadPublishedSources fences both sides of the engine read by membership and
// publication revision. Never turn an empty allowlist into an unfiltered query.
func ReadPublishedSources(ctx context.Context, db *gorm.DB, store engine.DocEngine, actor string, scope Scope, revision int64, refs []SourceReference, limit int) ([]Passage, error) {
	if len(refs) == 0 {
		return nil, ctx.Err()
	}
	if scope.KB == nil || store == nil || revision <= 0 || limit < 1 || limit > 8 {
		return nil, ErrAccess
	}
	var docs []string
	for _, ref := range refs {
		if len(ref.Documents) == 0 || len(ref.Chunks) == 0 || slices.Contains(ref.Documents, "") || slices.Contains(ref.Chunks, "") {
			return nil, ErrAccess
		}
		docs = append(docs, ref.Documents...)
	}
	if err := CheckPublication(ctx, db, scope, revision); err != nil {
		return nil, err
	}
	if err := scope.Recheck(ctx, db, actor, docs); err != nil {
		return nil, err
	}
	base := "multirag_" + scope.KB.TenantID
	if engine.Type(store) == engine.EngineInfinity {
		base += "_" + scope.KB.Name
	}
	var out []Passage
	seen := map[sourceKey]bool{}
	for _, row := range refs {
		ids := row.Chunks[:min(64, len(row.Chunks))]
		result, err := store.Search(ctx, &types.SearchRequest{IndexNames: []string{base}, KbIDs: []string{scope.KB.ID}, Limit: len(ids), SelectFields: []string{"id", "kb_id", "doc_id", "docnm_kwd", "position_int", "content_with_weight", "img_id", "available_int", "compile_kwd", "knowledge_graph_kwd", "raptor_kwd"}, Filter: map[string]any{"id": ids, "doc_id": row.Documents, "available_int": 1, "must_not": map[string]any{"exists": "compile_kwd"}}})
		if err != nil {
			return nil, err
		}
		if result == nil {
			return nil, errors.New("missing source response")
		}
		for _, chunk := range result.Chunks {
			id, doc := scalar(chunk["id"]), scalar(chunk["doc_id"])
			if id == "" {
				id = scalar(chunk["chunk_id"])
			}
			if !slices.Contains(ids, id) || !slices.Contains(row.Documents, doc) || scalar(chunk["kb_id"]) != scope.KB.ID {
				return nil, ErrAccess
			}
			text := scalar(chunk["content_with_weight"])
			if strings.TrimSpace(text) == "" || fmt.Sprint(chunk["available_int"]) != "1" || scalar(chunk["compile_kwd"]) != "" || scalar(chunk["knowledge_graph_kwd"]) != "" || scalar(chunk["raptor_kwd"]) != "" {
				continue
			}
			key := sourceKey{scope.KB.TenantID, scope.KB.ID, doc, id}
			if seen[key] {
				continue
			}
			seen[key] = true
			chunk["chunk_id"], chunk["kb_id"], chunk["doc_id"] = id, scope.KB.ID, doc
			out = append(out, Passage{Tenant: scope.KB.TenantID, Dataset: scope.KB.ID, Document: doc, ID: id, Text: text, Data: chunk, Revision: revision})
			if len(out) >= limit {
				break
			}
		}
		if len(out) >= limit {
			break
		}
	}
	if err := scope.Recheck(ctx, db, actor, docs); err != nil {
		return nil, err
	}
	return out, CheckPublication(ctx, db, scope, revision)
}
