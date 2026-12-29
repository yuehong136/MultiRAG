package knowledgecompile

import (
	"context"
	"errors"
	"fmt"
	"slices"

	"multirag/internal/engine/types"
	"multirag/internal/entity"
	kc "multirag/internal/ingestion/component/knowledge_compiler/common"
)

// The engine supplies candidate IDs only. Recheck cosine against the committed
// vectors: engines expose different score ranges and may have a lagging view.
func (w writer) neighbours(ctx context.Context, kb *entity.Knowledgebase, p kc.Product, ids []string, byID map[string]kc.Product) ([]kc.Hit, error) {
	const limit = 8
	vector := make([]float64, len(p.Vector))
	for i, v := range p.Vector {
		vector[i] = float64(v)
	}
	matches := kc.NewMemStore()
	for chunk := range slices.Chunk(ids, 4096) {
		filter := map[string]any{"id": chunk, "doc_id": kb.ID, "scope_kwd": "dataset", "compile_kwd": text(p.Meta, "compile_kwd"), "available_int": 1}
		result, err := w.store.Search(ctx, &types.SearchRequest{
			IndexNames: []string{w.base(kb)}, KbIDs: []string{kb.ID}, SelectFields: []string{"id"}, Limit: limit, Filter: filter,
			MatchExprs: []any{&types.MatchDenseExpr{VectorColumnName: fmt.Sprintf("q_%d_vec", len(vector)), EmbeddingData: vector, EmbeddingDataType: "float", DistanceType: "cosine", TopN: limit}},
		})
		if err != nil {
			return nil, err
		}
		if result == nil || len(result.Chunks) > limit {
			return nil, errInvalidProduct
		}
		seen := map[string]bool{}
		for _, hit := range result.Chunks {
			id := text(hit, "id")
			if !slices.Contains(chunk, id) || seen[id] {
				return nil, errInvalidProduct
			}
			seen[id] = true
			matches.Add(byID[id])
		}
	}
	return matches.TopK(p.Vector, limit, kc.Param{}.Defaults().SimilarityThreshold), nil
}

// A previously merged product cannot be split by subtracting vectors. When
// an owner changes or disappears, rebuild its connected sources from their
// original contributions. Other products keep their published IDs and vectors.
type publication struct {
	rows    []map[string]any
	owners  map[string][]string
	byID    map[string]kc.Product
	byDoc   map[string][]string
	touched map[string]bool
	changed map[string]bool
}

func (v *publication) touch(doc string) {
	if v.changed[doc] {
		return
	}
	v.changed[doc] = true
	queue := []string{doc}
	for len(queue) > 0 {
		next := queue[0]
		queue = queue[1:]
		for _, id := range v.byDoc[next] {
			if v.touched[id] {
				continue
			}
			v.touched[id] = true
			for _, owner := range v.owners[id] {
				if !v.changed[owner] {
					v.changed[owner] = true
					queue = append(queue, owner)
				}
			}
		}
	}
}

func priorPublication(key scope, raw string) (*publication, error) {
	rows, err := manifest(key, raw)
	if err != nil {
		return nil, err
	}
	v := &publication{rows: rows, owners: map[string][]string{}, byID: map[string]kc.Product{}, byDoc: map[string][]string{}, touched: map[string]bool{}, changed: map[string]bool{}}
	for _, row := range rows {
		p, err := product(key, key.DatasetID, row)
		if err != nil {
			return nil, err
		}
		v.owners[p.ID] = list(p.Meta["source_doc_ids"])
		v.byID[p.ID] = p
		for _, doc := range v.owners[p.ID] {
			v.byDoc[doc] = append(v.byDoc[doc], p.ID)
		}
	}
	return v, nil
}

func (v *publication) adjacent(ctx context.Context, w writer, kb *entity.Knowledgebase, updated []kc.Product) error {
	exact := map[string][]string{}
	groups := map[string][]string{}
	size := 0
	for _, row := range v.rows {
		id := text(row, "id")
		if v.touched[id] {
			continue
		}
		p := v.byID[id]
		size = len(p.Vector)
		identity, _ := mergeIdentity(p)
		exact[identity] = append(exact[identity], id)
		if p.Variant == kc.VariantStructure {
			key := partition(p)
			groups[key] = append(groups[key], id)
		}
	}
	for _, p := range updated {
		if err := ctx.Err(); err != nil {
			return err
		}
		if size != 0 && len(p.Vector) != size {
			return errors.New("inconsistent compilation dimensions")
		}
		identity, _ := mergeIdentity(p)
		if ids := exact[identity]; len(ids) > 0 {
			for _, id := range ids {
				v.touch(v.owners[id][0])
			}
			continue
		}
		ids := groups[partition(p)]
		if len(ids) == 0 {
			continue
		}
		hits, err := w.neighbours(ctx, kb, p, ids, v.byID)
		if err != nil {
			return err
		}
		for _, hit := range hits {
			v.touch(v.owners[hit.ID][0])
		}
	}
	return nil
}

func (w consumer) readChanges(ctx context.Context, kb *entity.Knowledgebase, c claim) ([]kc.Product, []map[string]any, error) {
	db := w.db.WithContext(ctx)
	var job entity.KnowledgeCompileJob
	if err := c.owned(db).Select("applied,published").Take(&job).Error; err != nil {
		return nil, nil, err
	}
	view, err := priorPublication(c.scope, job.Published)
	if err != nil {
		return nil, nil, err
	}
	var sources []struct {
		DocID    string
		Revision int64
	}
	if err := activeContributions(ctx, db, c.scope).Select("c.doc_id,c.revision").Scan(&sources).Error; err != nil {
		return nil, nil, err
	}
	active := make(map[string]bool, len(sources))
	var updated []string
	for _, source := range sources {
		if source.Revision > c.revision {
			return nil, nil, errInvalidProduct
		}
		active[source.DocID] = true
		if source.Revision > job.Applied || len(view.byDoc[source.DocID]) == 0 {
			view.touch(source.DocID)
			updated = append(updated, source.DocID)
		}
	}
	for id := range view.byDoc {
		if !active[id] {
			view.touch(id)
		}
	}
	// Only newly contributed products need an index lookup. Replaying owners
	// of a revoked product must never query the index with withdrawn content.
	contributions := map[string][]kc.Product{}
	read := func(ids []string) ([]kc.Product, error) {
		var loaded []kc.Product
		for batch := range slices.Chunk(ids, 512) {
			products, err := readContributions(ctx, db, c.scope, batch)
			if err != nil {
				return nil, err
			}
			for _, p := range products {
				contributions[p.DocID] = append(contributions[p.DocID], p)
			}
			loaded = append(loaded, products...)
		}
		return loaded, nil
	}
	delta, err := read(updated)
	if err != nil {
		return nil, nil, err
	}
	if err := view.adjacent(ctx, w.writer, kb, delta); err != nil {
		return nil, nil, err
	}
	var connected []string
	for _, source := range sources {
		if view.changed[source.DocID] && len(contributions[source.DocID]) == 0 {
			connected = append(connected, source.DocID)
		}
	}
	if _, err := read(connected); err != nil {
		return nil, nil, err
	}
	var products []kc.Product
	seen := map[string]bool{}
	for _, source := range sources {
		if !view.changed[source.DocID] {
			continue
		}
		rows := contributions[source.DocID]
		if len(rows) == 0 {
			return nil, nil, errInvalidProduct
		}
		for _, p := range rows {
			if seen[p.ID] || (len(products) > 0 && len(products[0].Vector) != len(p.Vector)) {
				return nil, nil, errInvalidProduct
			}
			seen[p.ID] = true
			products = append(products, p)
		}
	}
	var retained []map[string]any
	for _, row := range view.rows {
		if !view.touched[text(row, "id")] {
			retained = append(retained, row)
		}
	}
	return products, retained, nil
}
