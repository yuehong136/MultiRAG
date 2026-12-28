package knowledgecompile

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"slices"
	"strings"

	"gorm.io/gorm"

	"multirag/internal/entity"
	kc "multirag/internal/ingestion/component/knowledge_compiler/common"
)

func text(m map[string]any, k string) string {
	v, _ := m[k].(string)
	return v
}

func list(v any) []string {
	switch ids := v.(type) {
	case []string:
		return slices.Clone(ids)
	case []any:
		out := make([]string, 0, len(ids))
		for _, item := range ids {
			s, ok := item.(string)
			if !ok || strings.TrimSpace(s) == "" {
				return nil
			}
			out = append(out, s)
		}
		return out
	}
	return nil
}

var errInvalidProduct = errors.New("invalid or out-of-scope compilation product")

// product reads only an authenticated snapshot. The physical engine may not
// retain all kc_* fields and is never used as a source of document ownership.
func product(key scope, doc string, row map[string]any) (kc.Product, error) {
	p := kc.Product{ID: text(row, "id"), TenantID: key.TenantID, DocID: doc, ParentID: text(row, "parent_kwd"), Variant: kc.Variant(text(row, "compilation_template_kind_kwd")), Content: text(row, "content_with_weight"), Meta: map[string]any{}}
	if p.ID == "" || strings.TrimSpace(p.Content) == "" || text(row, "compile_kwd") == "" || row["tenant_id"] != key.TenantID || row["kb_id"] != key.DatasetID || row["doc_id"] != doc {
		return kc.Product{}, errInvalidProduct
	}
	switch p.Variant {
	case kc.VariantStructure, kc.VariantRaptor, kc.VariantMindmap, kc.VariantDatasetnav, kc.VariantWiki:
	default:
		return kc.Product{}, errInvalidProduct
	}
	for k, value := range row {
		if field, ok := strings.CutPrefix(k, "kc_"); ok {
			p.Meta[field] = value
		}
		if !strings.HasPrefix(k, "q_") || !strings.HasSuffix(k, "_vec") {
			continue
		}
		v, ok := value.([]any)
		if !ok || len(v) == 0 || len(p.Vector) > 0 || k != fmt.Sprintf("q_%d_vec", len(v)) {
			return kc.Product{}, errInvalidProduct
		}
		for _, part := range v {
			n, ok := part.(float64)
			if !ok || math.IsNaN(n) || math.Abs(n) > math.MaxFloat32 {
				return kc.Product{}, errInvalidProduct
			}
			p.Vector = append(p.Vector, float32(n))
		}
	}
	if len(p.Vector) == 0 {
		return kc.Product{}, errInvalidProduct
	}
	p.Meta["compile_kwd"] = row["compile_kwd"]
	for _, k := range []string{"source_chunk_ids", "source_doc_ids", "compilation_template_ids"} {
		if ids := list(row[k]); len(ids) > 0 {
			p.Meta[k] = ids
		} else if _, ok := row[k]; ok {
			return kc.Product{}, errInvalidProduct
		}
	}
	return p, nil
}

func readProducts(ctx context.Context, db *gorm.DB, key scope) ([]kc.Product, error) {
	rows, err := db.WithContext(ctx).Table("knowledge_compile_docs AS c").
		Select("c.doc_id, c.products").
		Joins("JOIN t_ai_documents AS d ON d.id = c.doc_id AND d.kb_id = c.dataset_id").
		Where("c.tenant_id=? AND c.dataset_id=? AND d.status=?", key.TenantID, key.DatasetID, "1").
		Order("c.revision,c.doc_id").Rows()
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	var out []kc.Product
	guard := kc.Param{}.Defaults().Guardrails
	seen := make(map[string]bool)
	var bytes int64
	for rows.Next() {
		var doc, raw string
		if err := rows.Scan(&doc, &raw); err != nil {
			return nil, err
		}
		bytes += int64(len(raw))
		if bytes > guard.MaxOutputBytes {
			return nil, kc.ErrCapacityExceeded
		}
		var snapshot []map[string]any
		if json.Unmarshal([]byte(raw), &snapshot) != nil || len(snapshot) == 0 {
			return nil, errInvalidProduct
		}
		for _, row := range snapshot {
			if err := ctx.Err(); err != nil {
				return nil, err
			}
			if len(out) >= guard.MaxItems {
				return nil, kc.ErrCapacityExceeded
			}
			p, err := product(key, doc, row)
			if err != nil || row["scope_kwd"] != "doc" || row["available_int"] != float64(0) || seen[p.ID] || !slices.Equal(list(p.Meta["source_doc_ids"]), []string{doc}) {
				return nil, errInvalidProduct
			}
			seen[p.ID] = true
			if len(out) > 0 && len(out[0].Vector) != len(p.Vector) {
				return nil, errors.New("inconsistent compilation dimensions")
			}
			out = append(out, p)
		}
	}
	return out, rows.Err()
}

// History exposes only committed pages to the wiki variant. Bind the tenant,
// dataset and template selection when resolving the pipeline dependencies.
type History struct {
	db        *gorm.DB
	scope     scope
	doc       string
	templates []string
}

func NewHistory(db *gorm.DB, s kc.Scope) *History {
	return &History{db: db, scope: scope{s.TenantID, s.DatasetID}, doc: s.DocID, templates: slices.Clone(s.TemplateIDs)}
}

func (h *History) pages(ctx context.Context, tenant, dataset string) ([]kc.Product, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	if tenant == "" || dataset == "" || h.db == nil || (scope{tenant, dataset}) != h.scope {
		return nil, errInvalidProduct
	}
	var job entity.KnowledgeCompileJob
	result := h.scope.bind(h.db.WithContext(ctx)).Select("published").Limit(1).Find(&job)
	if result.Error != nil || result.RowsAffected == 0 {
		return nil, result.Error
	}
	rows, err := manifest(h.scope, job.Published)
	if err != nil {
		return nil, err
	}
	var pages []kc.Product
	for _, row := range rows {
		if row["compile_kwd"] != "artifact_page" || row["kc_kind"] != "page" || !slices.Equal(list(row["compilation_template_ids"]), h.templates) {
			continue
		}
		p, err := product(h.scope, dataset, row)
		if err != nil {
			return nil, err
		}
		pages = append(pages, p)
	}
	return pages, nil
}

func page(p kc.Product, score float64) kc.WikiPageCandidate {
	m := p.Meta
	return kc.WikiPageCandidate{ID: p.ID, Slug: text(m, "slug"), Title: text(m, "title"), PageType: text(m, "page_type"),
		Topic: text(m, "topic"), Summary: text(m, "summary"), ContentMD: p.Content, ContentMDRaw: text(m, "content_md_raw"),
		EntityNames: list(m["entity_names"]), RelatedKBPages: list(m["related_kb_pages"]), Outlinks: list(m["outlinks"]), Score: score}
}

func (h *History) GetPageBySlug(ctx context.Context, tenant, dataset, slug string) (*kc.WikiPageCandidate, error) {
	pages, err := h.pages(ctx, tenant, dataset)
	if err != nil {
		return nil, err
	}
	var match *kc.WikiPageCandidate
	for _, p := range pages {
		if slug != "" && text(p.Meta, "slug") == slug {
			if match != nil {
				return nil, errors.New("ambiguous published wiki page")
			}
			candidate := page(p, 1)
			match = &candidate
		}
	}
	return match, nil
}

func (h *History) similar(ctx context.Context, tenant, dataset string, vec []float32, k int, threshold float64, dedup bool) ([]kc.WikiPageCandidate, error) {
	pages, err := h.pages(ctx, tenant, dataset)
	if err != nil {
		return nil, err
	}
	if k <= 0 || len(vec) == 0 {
		return nil, nil
	}
	store := kc.NewMemStore()
	index := make(map[string]kc.Product)
	for _, p := range pages {
		if dedup && slices.Contains(list(p.Meta["source_doc_ids"]), h.doc) {
			continue
		}
		index[p.ID] = p
		store.Add(p)
	}
	var matches []kc.WikiPageCandidate
	for _, hit := range store.TopK(vec, k, threshold) {
		matches = append(matches, page(index[hit.ID], hit.Score))
	}
	return matches, ctx.Err()
}

func (h *History) FindSimilarPages(ctx context.Context, tenant, dataset string, vec []float32, k int) ([]kc.WikiPageCandidate, error) {
	return h.similar(ctx, tenant, dataset, vec, k, 0, false)
}

func (h *History) TopKHistory(ctx context.Context, tenant, dataset, variant string, vec []float32, k int, threshold float64) ([]kc.HistoricalHit, error) {
	if variant != string(kc.VariantWiki) {
		return nil, errors.New("wiki history requires a wiki query")
	}
	candidates, err := h.similar(ctx, tenant, dataset, vec, k, threshold, true)
	if err != nil {
		return nil, err
	}
	hits := make([]kc.HistoricalHit, 0, len(candidates))
	for _, c := range candidates {
		hits = append(hits, kc.HistoricalHit{ID: c.ID, Score: c.Score})
	}
	return hits, nil
}
