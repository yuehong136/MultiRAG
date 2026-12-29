package knowledgecompile

import (
	"context"
	"errors"
	"time"

	"gorm.io/gorm"

	"multirag/internal/entity"
	"multirag/internal/ingestion/component/knowledge_compiler/wiki"
)

type preparedPublication struct {
	data string
	wiki *wikiUpdate
}

// The cache describes exactly the rows being published. Keep it private to
// this attempt until the index swap and the SQL transaction both succeed.
type wikiUpdate struct {
	actor, taskID, digest, state string
	explicit                     bool
}

func (w consumer) prepareWiki(ctx context.Context, c claim, kb *entity.Knowledgebase, tenant *entity.Tenant, job entity.KnowledgeCompileJob, previous []map[string]any) (wiki.Result, *wikiUpdate, error) {
	if job.WikiTaskID == "" {
		return wiki.Result{}, nil, nil
	}
	db := w.db.WithContext(ctx)
	task, err := wikiTask(db, c.scope, job.WikiTaskID, false)
	if err != nil {
		return wiki.Result{}, nil, err
	}
	if task.Progress < 0 {
		// An unrelated document or graph revision may finish after a pause.
		return wiki.Result{Retained: previous}, nil, nil
	}
	if err := wikiWriter(db, c.scope, job.WikiActor, false); err != nil {
		return wiki.Result{}, nil, err
	}
	bindings, digest, err := WikiBindings(ctx, db, kb, job.WikiActor, false)
	if err != nil {
		return wiki.Result{}, nil, err
	}
	explicit := task.Progress < 1
	if explicit && (task.Digest == nil || *task.Digest != digest) {
		return wiki.Result{}, nil, ErrPublicationChanged
	}
	if explicit {
		// Condition this advisory update on both the current claim and the
		// task. It cannot revive a cancelled or reassigned request.
		owner := c.owned(db).Select("wiki_task_id")
		if err := updated(db.Model(&entity.Task{}).Where("id=? AND id IN (?) AND progress>=0 AND progress<1", task.ID, owner).
			Updates(map[string]any{"progress": 0.1, "progress_msg": "Compiling Wiki sources"})); err != nil {
			return wiki.Result{}, nil, err
		}
	}
	sources, err := w.wikiSources(ctx, kb, tenant, bindings)
	if err != nil {
		return wiki.Result{}, nil, err
	}
	result, err := wiki.RunIncremental(ctx, sources, job.WikiState, previous)
	if err != nil {
		return wiki.Result{}, nil, err
	}
	return result, &wikiUpdate{actor: job.WikiActor, taskID: task.ID, digest: digest, state: result.State, explicit: explicit}, nil
}

// Re-read account, task and source configuration after the slow model phase.
// These locks remain held through index publication and SQL commit.
func (v *wikiUpdate) verify(ctx context.Context, tx *gorm.DB, key scope, kb *entity.Knowledgebase, job entity.KnowledgeCompileJob) (*entity.Task, error) {
	if v.actor != job.WikiActor || v.taskID != job.WikiTaskID {
		return nil, ErrPublicationChanged
	}
	if err := wikiWriter(tx, key, v.actor, true); err != nil {
		return nil, err
	}
	task, err := wikiTask(tx, key, v.taskID, true)
	if err != nil {
		return nil, err
	}
	if task.Progress < 0 || (task.Progress < 1) != v.explicit || v.explicit && (task.Digest == nil || *task.Digest != v.digest) {
		return nil, ErrPublicationChanged
	}
	_, digest, err := WikiBindings(ctx, tx, kb, v.actor, true)
	if err != nil {
		return nil, err
	}
	if digest != v.digest {
		return nil, ErrPublicationChanged
	}
	return task, nil
}

func (v *wikiUpdate) complete(tx *gorm.DB, key scope, task *entity.Task) error {
	if !v.explicit {
		return nil
	}
	now := time.Now()
	fields := map[string]any{"progress": 1, "progress_msg": "Wiki compilation complete"}
	if task.BeginAt != nil {
		fields["process_duration"] = max(0, now.Sub(*task.BeginAt).Seconds())
	}
	if err := updated(tx.Model(&entity.Task{}).Where("id=? AND progress>=0 AND progress<1", v.taskID).Updates(fields)); err != nil {
		return err
	}
	return updated(tx.Model(&entity.Knowledgebase{}).Where("id=? AND tenant_id=? AND wiki_task_id=?", key.DatasetID, key.TenantID, v.taskID).Update("wiki_task_finish_at", now))
}

// Only a current, still-running explicit request can be marked failed. A
// worker that lost its lease or revision must not overwrite a newer attempt.
func (c claim) failWiki(ctx context.Context, db *gorm.DB) error {
	return db.WithContext(ctx).Transaction(func(tx *gorm.DB) error {
		var job entity.KnowledgeCompileJob
		err := c.owned(tx).Select("wiki_task_id").Take(&job).Error
		if errors.Is(err, gorm.ErrRecordNotFound) || err == nil && job.WikiTaskID == "" {
			return nil
		}
		if err != nil {
			return err
		}
		task, err := wikiTask(tx, c.scope, job.WikiTaskID, true)
		if err != nil {
			return err
		}
		if task.Progress < 0 || task.Progress >= 1 {
			return nil
		}
		owner := c.owned(tx).Select("wiki_task_id")
		return tx.Model(&entity.Task{}).Where("id=? AND id IN (?) AND progress>=0 AND progress<1", task.ID, owner).
			Updates(map[string]any{"progress": -1, "progress_msg": "Wiki compilation failed"}).Error
	})
}
