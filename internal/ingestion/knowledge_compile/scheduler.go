package knowledgecompile

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"maps"
	"time"

	"gorm.io/gorm"
	"gorm.io/gorm/clause"

	"multirag/internal/engine/types"
	"multirag/internal/entity"
	"multirag/internal/utility"
)

type scope struct{ TenantID, DatasetID string }

func (s scope) bind(db *gorm.DB) *gorm.DB {
	return db.Where("tenant_id = ? AND dataset_id = ?", s.TenantID, s.DatasetID)
}

var errClaimLost = errors.New("compilation claim expired or superseded")

// Installed distinguishes an old, pre-compiler Go store from a failed schema
// query. An unavailable store must not silently discard a pending withdrawal.
func Installed(db *gorm.DB) (bool, error) {
	if db == nil {
		return false, errors.New("compilation database missing")
	}
	var query string
	switch db.Dialector.Name() {
	case "postgres":
		query = "SELECT COUNT(*) FROM (VALUES (to_regclass('knowledge_compile_docs')), (to_regclass('knowledge_compile_jobs'))) t(rel) WHERE rel IS NOT NULL"
	case "sqlite":
		query = "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name IN ('knowledge_compile_docs','knowledge_compile_jobs')"
	case "mysql":
		query = "SELECT COUNT(*) FROM information_schema.tables WHERE table_schema=DATABASE() AND table_name IN ('knowledge_compile_docs','knowledge_compile_jobs')"
	default:
		return false, errors.New("unsupported compilation database")
	}
	var count int64
	if err := db.Raw(query).Scan(&count).Error; err != nil {
		return false, err
	}
	if count == 1 {
		return false, errors.New("partial compilation schema")
	}
	return count == 2, nil
}

// Stage is called inside the transaction that has locked and checked the
// current attempt and its document. It never sends a message before commit.
func Stage(tx *gorm.DB, tenant, dataset, doc, attempt string, chunks []map[string]any) (*Event, error) {
	if tx == nil {
		return nil, errors.New("nil compilation transaction")
	}
	if _, ok := tx.Statement.ConnPool.(gorm.TxCommitter); !ok {
		return nil, errors.New("compilation requires a transaction")
	}
	key := scope{tenant, dataset}
	e := Event{TenantID: tenant, DatasetID: dataset, DocID: doc, EventType: EventCompleted, Timestamp: time.Now().UnixMilli(), Seq: 1}
	if !e.valid() {
		return nil, errors.New("invalid compilation scope")
	}
	products := make([]map[string]any, 0)
	for _, chunk := range chunks {
		if kind, ok := chunk["compile_kwd"].(string); ok && kind != "" {
			datasets, _, err := types.ConditionValues(chunk["kb_id"])
			if err != nil || len(datasets) != 1 || datasets[0] != dataset || chunk["tenant_id"] != tenant || chunk["doc_id"] != doc || chunk["scope_kwd"] != "doc" || chunk["available_int"] != 0 {
				return nil, errors.New("invalid document compilation scope")
			}
			copy := maps.Clone(chunk)
			copy["kb_id"] = dataset
			products = append(products, copy)
		}
	}
	if len(products) == 0 {
		return Withdraw(tx, tenant, dataset, []string{doc})
	}
	if attempt == "" {
		return nil, errors.New("missing compilation attempt")
	}
	data, err := json.Marshal(products)
	if err != nil {
		return nil, err
	}
	row := entity.KnowledgeCompileDoc{TenantID: tenant, DatasetID: dataset, DocID: doc, Attempt: attempt, Products: string(data)}
	var prev entity.KnowledgeCompileDoc
	err = key.bind(tx).Select("attempt").Where("doc_id=?", doc).Take(&prev).Error
	if err != nil && !errors.Is(err, gorm.ErrRecordNotFound) {
		return nil, fmt.Errorf("read compilation snapshot: %w", err)
	}
	if err == nil && prev.Attempt == attempt {
		return nil, nil
	}
	if err := tx.Clauses(clause.OnConflict{Columns: []clause.Column{{Name: "tenant_id"}, {Name: "dataset_id"}, {Name: "doc_id"}}, DoUpdates: clause.AssignmentColumns([]string{"attempt", "products"})}).Create(&row).Error; err != nil {
		return nil, err
	}
	event, err := bump(tx, key, e)
	if err != nil {
		return nil, err
	}
	if err := updated(key.bind(tx.Model(&entity.KnowledgeCompileDoc{})).Where("doc_id=?", doc).Update("revision", event.Seq)); err != nil {
		return nil, err
	}
	return event, nil
}

// RefreshDocument schedules an existing snapshot after its source was enabled
// or disabled. The caller owns the document lock and notifies only on commit.
// Keep the original attempt and products so re-enabling requires no reparse.
func RefreshDocument(tx *gorm.DB, tenant, dataset, doc string) (*Event, error) {
	if tx == nil {
		return nil, errors.New("missing document refresh transaction")
	}
	if _, ok := tx.Statement.ConnPool.(gorm.TxCommitter); !ok {
		return nil, errors.New("document refresh requires a transaction")
	}
	e := Event{TenantID: tenant, DatasetID: dataset, DocID: doc, EventType: EventCompleted, Timestamp: time.Now().UnixMilli(), Seq: 1}
	if !e.valid() {
		return nil, errors.New("invalid document refresh scope")
	}
	installed, err := Installed(tx)
	if err != nil || !installed {
		return nil, err
	}
	key := scope{tenant, dataset}
	var snapshot entity.KnowledgeCompileDoc
	err = key.bind(tx).Select("revision").Where("doc_id = ?", doc).Clauses(clause.Locking{Strength: "UPDATE"}).Take(&snapshot).Error
	if errors.Is(err, gorm.ErrRecordNotFound) {
		return refreshWiki(tx, key, e)
	}
	if err != nil {
		return nil, fmt.Errorf("read compilation snapshot for refresh: %w", err)
	}
	event, err := bump(tx, key, e)
	if err != nil {
		return nil, err
	}
	changed := key.bind(tx.Model(&entity.KnowledgeCompileDoc{})).Where("doc_id = ? AND revision = ?", doc, snapshot.Revision)
	if err := updated(changed.Update("revision", event.Seq)); err != nil {
		return nil, err
	}
	return event, nil
}

// Withdraw removes contributions as part of the final document transaction.
// One wake-up covers the entire retired set, even for a large delete.
func Withdraw(tx *gorm.DB, tenant, dataset string, docs []string) (*Event, error) {
	if len(docs) == 0 {
		return nil, nil
	}
	if tx == nil {
		return nil, errors.New("missing withdrawal transaction")
	}
	if _, ok := tx.Statement.ConnPool.(gorm.TxCommitter); !ok {
		return nil, errors.New("withdrawal requires a transaction")
	}
	installed, err := Installed(tx)
	if err != nil || !installed {
		return nil, err
	}
	key := scope{tenant, dataset}
	e := Event{TenantID: tenant, DatasetID: dataset, DocID: docs[0], EventType: EventDeleted, Timestamp: time.Now().UnixMilli(), Seq: 1}
	if !e.valid() {
		return nil, errors.New("invalid withdrawal scope")
	}
	var retired int64
	for start := 0; start < len(docs); start += 256 {
		result := key.bind(tx).Where("doc_id IN ?", docs[start:min(start+256, len(docs))]).Delete(&entity.KnowledgeCompileDoc{})
		if result.Error != nil {
			return nil, result.Error
		}
		retired += result.RowsAffected
	}
	if retired == 0 {
		return refreshWiki(tx, key, e)
	}
	return bump(tx, key, e)
}

func bump(tx *gorm.DB, key scope, e Event) (*Event, error) {
	// Concurrent documents share this counter. Leave an outstanding token
	// intact: its owner must observe the revision change before publishing.
	job := entity.KnowledgeCompileJob{TenantID: key.TenantID, DatasetID: key.DatasetID, Published: "[]", Pending: "[]"}
	if err := tx.Clauses(clause.OnConflict{DoNothing: true}).Create(&job).Error; err != nil {
		return nil, err
	}
	if err := key.bind(tx).Model(&entity.KnowledgeCompileJob{}).Updates(map[string]any{"revision": gorm.Expr("revision+1"), "retry_at": 0}).Error; err != nil {
		return nil, err
	}
	if err := key.bind(tx).Select("revision").Take(&job).Error; err != nil {
		return nil, err
	}
	e.Seq = job.Revision
	return &e, nil
}

type claim struct {
	scope
	token    string
	revision int64
}

type scheduler struct {
	db  *gorm.DB
	ttl time.Duration
}

func ready(db *gorm.DB) *gorm.DB {
	now := time.Now().UnixMilli()
	return db.Model(&entity.KnowledgeCompileJob{}).Where("applied < revision AND claim_until <= ? AND retry_at <= ?", now, now)
}

// acquire locks and assigns one job in a single transaction. Polling supplies
// no key, while a broker wakeup can only claim its own tenant and dataset.
// Never pre-claim a batch: queued jobs have no heartbeat until work starts.
func (s scheduler) acquire(ctx context.Context, key scope) (*claim, error) {
	var claimed *claim
	err := s.db.WithContext(ctx).Transaction(func(tx *gorm.DB) error {
		selection := ready(tx).Select("tenant_id,dataset_id,revision").Order("retry_at, tenant_id, dataset_id")
		if key != (scope{}) {
			selection = key.bind(selection)
		}
		if tx.Dialector.Name() != "sqlite" {
			selection = selection.Clauses(clause.Locking{Strength: "UPDATE", Options: "SKIP LOCKED"})
		}
		var selected entity.KnowledgeCompileJob
		err := selection.Take(&selected).Error
		if errors.Is(err, gorm.ErrRecordNotFound) {
			return nil
		}
		if err != nil {
			return err
		}
		c := &claim{scope: scope{selected.TenantID, selected.DatasetID}, token: utility.GenerateUUID(), revision: selected.Revision}
		result := c.bind(ready(tx)).Where("revision=?", c.revision).Updates(map[string]any{
			"claim_token": c.token, "claim_until": time.Now().Add(s.ttl).UnixMilli(),
		})
		if result.Error != nil || result.RowsAffected == 0 {
			return result.Error
		}
		claimed = c
		return nil
	})
	if err != nil {
		return nil, err
	}
	return claimed, nil
}

func (c claim) owned(db *gorm.DB) *gorm.DB {
	return c.bind(db.Model(&entity.KnowledgeCompileJob{})).Where("claim_token = ? AND revision = ? AND claim_until > ?", c.token, c.revision, time.Now().UnixMilli())
}

func updated(result *gorm.DB) error {
	if result.Error != nil {
		return result.Error
	}
	if result.RowsAffected != 1 {
		return errClaimLost
	}
	return nil
}

func (s scheduler) renew(ctx context.Context, c claim) error {
	return updated(c.owned(s.db.WithContext(ctx)).Update("claim_until", time.Now().Add(s.ttl).UnixMilli()))
}

func (s scheduler) release(ctx context.Context, c claim) error {
	// Never delay a newer revision or release a replacement worker's lease.
	return c.bind(s.db.WithContext(ctx).Model(&entity.KnowledgeCompileJob{})).Where("claim_token=?", c.token).Updates(map[string]any{
		"claim_token": "", "claim_until": 0, "retry_at": gorm.Expr("CASE WHEN revision = ? THEN ? ELSE CAST(0 AS BIGINT) END", c.revision, time.Now().Add(5*time.Second).UnixMilli()),
	}).Error
}
