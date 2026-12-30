package knowledgecompile

import (
	"context"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"time"

	"gorm.io/gorm"
	"gorm.io/gorm/clause"

	"multirag/internal/engine"
	"multirag/internal/engine/types"
	"multirag/internal/entity"
	"multirag/internal/ingestion/component/knowledge_compiler"
	kc "multirag/internal/ingestion/component/knowledge_compiler/common"
)

type chunkStore interface {
	Search(context.Context, *types.SearchRequest) (*types.SearchResult, error)
	InsertChunks(context.Context, []map[string]any, string, string) ([]string, error)
	DeleteChunks(context.Context, map[string]any, string, string) (int64, error)
}

func manifest(key scope, data string) ([]map[string]any, error) {
	var rows []map[string]any
	if json.Unmarshal([]byte(data), &rows) != nil || rows == nil {
		return nil, errInvalidProduct
	}
	seen := make(map[string]bool)
	for _, row := range rows {
		id := text(row, "id")
		if decoded, err := hex.DecodeString(id); err != nil || len(decoded) != 32 || seen[id] {
			return nil, errInvalidProduct
		}
		seen[id] = true
		if row["tenant_id"] != key.TenantID || row["kb_id"] != key.DatasetID || row["doc_id"] != key.DatasetID || row["scope_kwd"] != "dataset" || row["available_int"] != float64(1) || len(list(row["source_doc_ids"])) == 0 {
			return nil, errInvalidProduct
		}
	}
	return rows, nil
}

func datasetRows(key scope, products []kc.Product, retained []map[string]any) (string, error) {
	if err := datasetIDs(key, products); err != nil {
		return "", err
	}
	rows, err := knowledgecompiler.ProductRows(products)
	if err != nil {
		return "", err
	}
	if len(rows) == 0 && len(retained) == 0 {
		return "[]", nil
	}
	for i, row := range rows {
		p := products[i]
		if row["id"] != p.ID || row["tenant_id"] != key.TenantID || text(row, "content_with_weight") == "" {
			return "", errInvalidProduct
		}
		row["doc_id"], row["kb_id"] = key.DatasetID, key.DatasetID
		row["doc_ids_kwd"] = list(p.Meta["source_doc_ids"])
		row["available_int"], row["scope_kwd"], row["kc_merged"] = 1, "dataset", 1
		delete(row, "text")
	}
	data, err := json.Marshal(append(retained, rows...))
	if err != nil {
		return "", err
	}
	return string(data), nil
}

type writer struct {
	store      chunkStore
	engineType engine.EngineType
}

func (w writer) base(kb *entity.Knowledgebase) string {
	name := "multirag_" + kb.TenantID
	if w.engineType == engine.EngineInfinity {
		name += "_" + kb.Name
	}
	return name
}

func (w writer) put(ctx context.Context, kb *entity.Knowledgebase, rows []map[string]any) error {
	for len(rows) > 0 {
		end := min(128, len(rows))
		if err := ctx.Err(); err != nil {
			return err
		}
		failed, err := w.store.InsertChunks(ctx, rows[:end], w.base(kb), kb.ID)
		if err != nil {
			return err
		}
		if len(failed) > 0 {
			return fmt.Errorf("%d dataset rows failed to index", len(failed))
		}
		rows = rows[end:]
	}
	return nil
}

func (w writer) remove(ctx context.Context, kb *entity.Knowledgebase, rows []map[string]any) error {
	for len(rows) > 0 {
		end := min(256, len(rows))
		ids := make([]string, 0, end)
		for _, row := range rows[:end] {
			ids = append(ids, text(row, "id"))
		}
		if err := ctx.Err(); err != nil {
			return err
		}
		// Never delete a whole dataset or a document by provenance. Mixed
		// products still needed by other documents have new physical IDs.
		if _, err := w.store.DeleteChunks(ctx, map[string]any{"doc_id": kb.ID, "id": ids}, w.base(kb), kb.ID); err != nil {
			return err
		}
		rows = rows[end:]
	}
	return nil
}

func difference(left, right []map[string]any) []map[string]any {
	index := make(map[string]bool, len(right))
	for _, row := range right {
		index[text(row, "id")] = true
	}
	var delta []map[string]any
	for _, row := range left {
		if !index[text(row, "id")] {
			delta = append(delta, row)
		}
	}
	return delta
}

// swap upserts new IDs before retiring old ones. If an index acknowledges
// only part of a bulk request, restore the committed view under the same lock.
func (w writer) swap(ctx context.Context, kb *entity.Knowledgebase, old, next []map[string]any, commit func() error) error {
	add, remove := difference(next, old), difference(old, next)
	err := w.put(ctx, kb, add)
	deleting := err == nil
	if err == nil {
		err = w.remove(ctx, kb, remove)
	}
	if err == nil {
		err = ctx.Err()
	}
	if err == nil {
		err = commit()
	}
	if err == nil {
		return nil
	}
	restore, cancel := context.WithTimeout(context.WithoutCancel(ctx), 20*time.Second)
	defer cancel()
	if deleting {
		if repair := w.put(restore, kb, remove); repair != nil {
			return errors.Join(err, repair)
		}
	}
	return errors.Join(err, w.remove(restore, kb, add))
}

// fenced locks in the same order as ingestion (KB before queue). No model or
// embedding request runs in this transaction. The token and revision are both
// rechecked before any index mutation.
func (c claim) fenced(ctx context.Context, db *gorm.DB, fn func(*gorm.DB, *entity.Knowledgebase, entity.KnowledgeCompileJob) error) error {
	return db.WithContext(ctx).Transaction(func(tx *gorm.DB) error {
		kb, _, err := authorize(tx, c.scope, true)
		if err != nil {
			return err
		}
		var job entity.KnowledgeCompileJob
		if err := c.owned(tx).Clauses(clause.Locking{Strength: "UPDATE"}).Take(&job).Error; err != nil {
			if errors.Is(err, gorm.ErrRecordNotFound) {
				return errClaimLost
			}
			return err
		}
		return fn(tx, kb, job)
	})
}

func (w writer) restorePending(ctx context.Context, kb *entity.Knowledgebase, key scope, job entity.KnowledgeCompileJob) error {
	old, err := manifest(key, job.Published)
	if err != nil {
		return err
	}
	pending, err := manifest(key, job.Pending)
	if err != nil {
		return err
	}
	if err := w.put(ctx, kb, difference(old, pending)); err != nil {
		return err
	}
	if err := w.remove(ctx, kb, difference(pending, old)); err != nil {
		return err
	}
	return nil
}

func (w writer) recover(ctx context.Context, db *gorm.DB, c claim) error {
	return c.fenced(ctx, db, func(tx *gorm.DB, kb *entity.Knowledgebase, job entity.KnowledgeCompileJob) error {
		if job.PendingRevision == 0 {
			return nil
		}
		if err := w.restorePending(ctx, kb, c.scope, job); err != nil {
			return err
		}
		return updated(c.owned(tx).Updates(map[string]any{"pending": "[]", "pending_revision": 0}))
	})
}

func (w writer) publish(ctx context.Context, db *gorm.DB, c claim, plan preparedPublication) error {
	data := plan.data
	next, err := manifest(c.scope, data)
	if err != nil {
		return err
	}
	// Persist the write set *outside* the transaction that finalizes it.
	// A killed worker leaves enough information to restore the previous view.
	if err := updated(c.owned(db.WithContext(ctx)).Where("pending_revision=0").Updates(map[string]any{"pending": data, "pending_revision": c.revision})); err != nil {
		return err
	}
	return w.finish(ctx, db, c, plan, next, WikiEdit{}, nil)
}

func (w writer) finish(ctx context.Context, db *gorm.DB, c claim, plan preparedPublication, next []map[string]any, edit WikiEdit, verify func(*gorm.DB) error) error {
	return c.fenced(ctx, db, func(tx *gorm.DB, kb *entity.Knowledgebase, job entity.KnowledgeCompileJob) error {
		if job.PendingRevision != c.revision {
			return errClaimLost
		}
		old, err := manifest(c.scope, job.Published)
		if err != nil {
			return err
		}
		if verify != nil {
			if err := verify(tx); err != nil {
				return err
			}
		}
		var task *entity.Task
		if plan.wiki != nil {
			task, err = plan.wiki.verify(ctx, tx, c.scope, kb, job)
			if err != nil {
				return err
			}
		}
		return w.swap(ctx, kb, old, next, func() error {
			if err := recordWikiVersions(tx, c.scope, old, next, edit); err != nil {
				return err
			}
			fields := map[string]any{
				"applied": c.revision, "published": plan.data, "pending": "[]", "pending_revision": 0,
				"claim_token": "", "claim_until": 0, "retry_at": 0,
			}
			if plan.wiki != nil {
				if err := plan.wiki.complete(tx, c.scope, task); err != nil {
					return err
				}
				fields["wiki_state"] = plan.wiki.state
			}
			return updated(c.owned(tx).Updates(fields))
		})
	})
}
