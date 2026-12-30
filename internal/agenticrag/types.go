// Package agenticrag coordinates bounded reading of authorized source passages.
// Planning and routing consume a request-local model. Neither can grant access.
package agenticrag

import (
	"context"
	"errors"
	"slices"
	"strings"

	"gorm.io/gorm"
	"multirag/internal/dao"
	"multirag/internal/entity"
)

const (
	Hybrid   = "hybrid_search"
	Dense    = "vector_search"
	Sparse   = "bm25_search"
	Tree     = "dataset_navigation_by_tree"
	Ontology = "ontology_navigate"
	Mindmap  = "mindmap_navigate"
	Wiki     = "wiki_query"
)

var ErrAccess = errors.New("research source unavailable")

type Scope struct {
	KB        *entity.Knowledgebase
	Documents []string
}

// Intersect retains nil (unrestricted) versus [] (no readable candidates).
func Intersect(scope, requested []string) []string {
	if requested == nil {
		return slices.Clone(scope)
	}
	out := make([]string, 0, len(requested))
	seen := map[string]bool{}
	for _, v := range requested {
		if v != "" && !seen[v] && (scope == nil || slices.Contains(scope, v)) {
			out = append(out, v)
			seen[v] = true
		}
	}
	return out
}

// Authorize checks the complete selection before any external lookup. Binding
// a separate tenant per KB avoids searching the cartesian product of indices.
func Authorize(ctx context.Context, db *gorm.DB, actor string, datasets, docIDs []string) ([]Scope, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	if db == nil || strings.TrimSpace(actor) == "" || len(datasets) == 0 || len(datasets) > 100 {
		return nil, ErrAccess
	}
	selected := make([]Scope, 0, len(datasets))
	seen := map[string]bool{}
	for _, id := range datasets {
		if seen[id] {
			continue
		}
		kb, err := dao.NewKnowledgebaseDAO().GetReadableByID(ctx, db, id, actor)
		if err != nil || kb == nil || kb.TenantID == "" {
			return nil, errors.Join(ErrAccess, ctx.Err())
		}
		seen[id] = true
		scope := Scope{KB: kb}
		if docIDs != nil {
			available := []string{}
			if len(docIDs) > 0 {
				err = db.WithContext(ctx).Model(&entity.Document{}).Where("kb_id = ? AND status = ? AND id IN ?", kb.ID, "1", docIDs).Pluck("id", &available).Error
				if err != nil {
					return nil, err
				}
			}
			scope.Documents = Intersect(available, docIDs)
		}
		selected = append(selected, scope)
	}
	return selected, nil
}

// Recheck fences delivery after navigation, model and engine calls. A revoked
// document invalidates that result, including its previously computed preview.
func (s Scope) Recheck(ctx context.Context, db *gorm.DB, actor string, ids []string) error {
	requested := Intersect(nil, ids)
	current, err := Authorize(ctx, db, actor, []string{s.KB.ID}, requested)
	if err != nil {
		return err
	}
	if current[0].KB.TenantID != s.KB.TenantID || !slices.Equal(current[0].Documents, requested) ||
		!slices.Equal(Intersect(s.Documents, requested), requested) {
		return ErrAccess
	}
	return nil
}
