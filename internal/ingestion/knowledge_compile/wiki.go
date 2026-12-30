package knowledgecompile

import (
	"context"
	"encoding/json"
	"errors"
	"time"

	"gorm.io/gorm"
	"gorm.io/gorm/clause"

	"multirag/internal/engine"
	"multirag/internal/entity"
	"multirag/internal/utility"
)

var (
	ErrWikiBusy      = errors.New("A compilation task is already running")
	ErrWikiAccess    = errors.New("Wiki write permission required")
	ErrWikiSelection = errors.New("Select eligible parsed documents with a single Wiki mode")
)

// Wiki tasks are dataset-wide. The virtual document is never used as proof
// of ownership: both independent bindings must identify this exact task.
const wikiTaskDocument = "graph_raptor_x"

func wikiTask(db *gorm.DB, key scope, id string, lock bool) (*entity.Task, error) {
	var task entity.Task
	query := db.Model(&entity.Task{}).Joins("JOIN knowledge_compile_jobs j ON j.wiki_task_id=t_ai_tasks.id").
		Joins("JOIN t_ai_knowledgebases k ON k.id=j.dataset_id AND k.tenant_id=j.tenant_id AND k.wiki_task_id=j.wiki_task_id").
		Where("j.tenant_id=? AND j.dataset_id=? AND k.status=? AND t_ai_tasks.id=? AND t_ai_tasks.task_type=? AND t_ai_tasks.doc_id=?", key.TenantID, key.DatasetID, "1", id, "wiki", wikiTaskDocument)
	if lock {
		query = query.Clauses(clause.Locking{Strength: "UPDATE", Table: clause.Table{Name: clause.CurrentTable}})
	}
	if err := query.Take(&task).Error; err != nil {
		if errors.Is(err, gorm.ErrRecordNotFound) {
			return nil, ErrPublicationChanged
		}
		return nil, err
	}
	return &task, nil
}

// TraceWiki runs only after the caller has authorized dataset reads.
func TraceWiki(db *gorm.DB, kb *entity.Knowledgebase) (*entity.Task, error) {
	if kb.WikiTaskID == nil || *kb.WikiTaskID == "" {
		return nil, nil
	}
	return wikiTask(db, scope{kb.TenantID, kb.ID}, *kb.WikiTaskID, false)
}

func wikiWriter(db *gorm.DB, key scope, user string, lock bool) error {
	if user == "" {
		return ErrWikiAccess
	}
	if user == key.TenantID {
		return nil
	}
	var members []entity.UserTenant
	if err := sourceQuery(db, lock).Select("id").Where("tenant_id=? AND user_id=? AND status=? AND role IN ?", key.TenantID, user, "1", []string{"owner", "admin"}).Find(&members).Error; err != nil {
		return err
	}
	if len(members) != 1 {
		return ErrWikiAccess
	}
	return nil
}

// QueueWiki runs under the caller's dataset lock and transaction. No model
// calls or external queue writes are made before the intent is committed.
func QueueWiki(ctx context.Context, tx *gorm.DB, kb *entity.Knowledgebase, user string) (string, *Event, error) {
	if _, ok := tx.Statement.ConnPool.(gorm.TxCommitter); !ok {
		return "", nil, errors.New("Wiki compilation requires a transaction")
	}
	key := scope{kb.TenantID, kb.ID}
	if err := wikiWriter(tx, key, user, true); err != nil {
		return "", nil, err
	}
	if kb.WikiTaskID != nil && *kb.WikiTaskID != "" {
		task, err := wikiTask(tx, key, *kb.WikiTaskID, true)
		if err != nil {
			return "", nil, err
		}
		if task.Progress >= 0 && task.Progress < 1 {
			return "", nil, ErrWikiBusy
		}
	}
	docs, digest, err := WikiBindings(ctx, tx, kb, user, true)
	if err != nil || len(docs) == 0 {
		if ctx.Err() != nil {
			return "", nil, ctx.Err()
		}
		return "", nil, ErrWikiSelection
	}
	now := time.Now()
	event, err := bump(tx, key, Event{TenantID: kb.TenantID, DatasetID: kb.ID, DocID: docs[0].DocID, EventType: EventCompleted, Timestamp: now.UnixMilli()})
	if err != nil {
		return "", nil, err
	}
	msg := "Wiki compilation queued"
	task := entity.Task{ID: utility.GenerateUUID(), DocID: wikiTaskDocument, TaskType: "wiki", BeginAt: &now, ProgressMsg: &msg, Digest: &digest}
	result := key.bind(tx.Model(&entity.KnowledgeCompileJob{})).Where("claim_until<=?", now.UnixMilli()).Updates(map[string]any{"wiki_actor": user, "wiki_task_id": task.ID})
	if result.Error != nil {
		return "", nil, result.Error
	}
	if result.RowsAffected != 1 {
		return "", nil, ErrWikiBusy
	}
	if err := tx.Create(&task).Error; err != nil {
		return "", nil, err
	}
	if err := updated(tx.Model(&entity.Knowledgebase{}).Where("id=? AND tenant_id=?", kb.ID, kb.TenantID).Updates(map[string]any{"wiki_task_id": task.ID, "wiki_task_finish_at": nil})); err != nil {
		return "", nil, err
	}
	return task.ID, event, nil
}

// A Wiki-only source has no document-level compilation product. Its
// visibility and deletion still invalidate an existing dataset publication.
func refreshWiki(tx *gorm.DB, key scope, event Event) (*Event, error) {
	var job entity.KnowledgeCompileJob
	err := key.bind(tx).Select("wiki_task_id").Where("wiki_task_id<>?", "").Take(&job).Error
	if errors.Is(err, gorm.ErrRecordNotFound) {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	return bump(tx, key, event)
}

func splitWiki(rows []map[string]any) (other, pages []map[string]any) {
	for _, row := range rows {
		if row["compile_kwd"] == "wiki_page" {
			pages = append(pages, row)
		} else {
			other = append(other, row)
		}
	}
	return
}

// CancelWiki pauses a bound task without disturbing published content.
// A wipe also journals the intended manifest before deleting index rows.
func CancelWiki(ctx context.Context, db *gorm.DB, store engine.DocEngine, kb *entity.Knowledgebase, user, expected string, wipe bool) error {
	key := scope{kb.TenantID, kb.ID}
	var w writer
	if store != nil {
		w = writer{store: store, engineType: engine.Type(store)}
	}
	var c claim
	var id, data string
	var old, next []map[string]any
	err := db.WithContext(ctx).Transaction(func(tx *gorm.DB) error {
		var current entity.Knowledgebase
		if err := tx.Clauses(clause.Locking{Strength: "UPDATE"}).Select("id", "wiki_task_id").Where("id=? AND tenant_id=? AND status=?", key.DatasetID, key.TenantID, "1").Take(&current).Error; err != nil {
			return err
		}
		if err := wikiWriter(tx, key, user, true); err != nil {
			return err
		}
		if current.WikiTaskID != nil {
			id = *current.WikiTaskID
		}
		if expected != "" && expected != id {
			return ErrPublicationChanged
		}
		if id == "" {
			return nil
		}
		var job entity.KnowledgeCompileJob
		if err := key.bind(tx).Clauses(clause.Locking{Strength: "UPDATE"}).Take(&job).Error; err != nil {
			return err
		}
		if _, err := wikiTask(tx, key, id, true); err != nil {
			return err
		}
		if err := updated(tx.Model(&entity.Task{}).Where("id=?", id).Updates(map[string]any{"progress": -1, "progress_msg": "Wiki compilation paused"})); err != nil {
			return err
		}
		fields := map[string]any{"revision": job.Revision + 1, "retry_at": 0}
		if wipe {
			if job.PendingRevision != 0 {
				if store == nil {
					return errors.New("Wiki store unavailable")
				}
				if err := w.restorePending(ctx, kb, key, job); err != nil {
					return err
				}
			}
			var err error
			old, err = manifest(key, job.Published)
			if err != nil {
				return err
			}
			var pages []map[string]any
			next, pages = splitWiki(old)
			if len(pages) > 0 && store == nil {
				return errors.New("Wiki store unavailable")
			}
			if len(next) == 0 {
				data = "[]"
			} else {
				raw, err := json.Marshal(next)
				if err != nil {
					return err
				}
				data = string(raw)
			}
			c = claim{scope: key, token: utility.GenerateUUID(), revision: job.Revision + 1}
			fields["pending"], fields["pending_revision"] = data, c.revision
			fields["claim_token"], fields["claim_until"] = c.token, time.Now().Add(time.Minute).UnixMilli()
		}
		return updated(key.bind(tx.Model(&entity.KnowledgeCompileJob{})).Updates(fields))
	})
	if err != nil || !wipe || id == "" {
		return err
	}
	err = c.fenced(ctx, db, func(tx *gorm.DB, locked *entity.Knowledgebase, job entity.KnowledgeCompileJob) error {
		if job.PendingRevision != c.revision || job.WikiTaskID != id {
			return errClaimLost
		}
		if err := wikiWriter(tx, key, user, true); err != nil {
			return err
		}
		if _, err := wikiTask(tx, key, id, true); err != nil {
			return err
		}
		return w.swap(ctx, locked, old, next, func() error {
			if err := updated(tx.Where("id=? AND task_type=? AND doc_id=?", id, "wiki", wikiTaskDocument).Delete(&entity.Task{})); err != nil {
				return err
			}
			if err := updated(tx.Model(&entity.Knowledgebase{}).Where("id=? AND tenant_id=? AND wiki_task_id=?", key.DatasetID, key.TenantID, id).Updates(map[string]any{"wiki_task_id": "", "wiki_task_finish_at": nil})); err != nil {
				return err
			}
			fields := map[string]any{"wiki_state": "{}", "wiki_task_id": "", "wiki_actor": "", "published": data, "pending": "[]", "pending_revision": 0, "claim_token": "", "claim_until": 0}
			// Never acknowledge an unrelated document revision during a wipe.
			if job.Applied == c.revision-1 {
				fields["applied"] = c.revision
			}
			return updated(c.owned(tx).Updates(fields))
		})
	})
	if err == nil {
		return nil
	}
	cleanup, cancel := context.WithTimeout(context.WithoutCancel(ctx), 5*time.Second)
	defer cancel()
	return errors.Join(err, (scheduler{db: db}).release(cleanup, c))
}
