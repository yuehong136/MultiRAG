package knowledgecompile

import (
	"context"
	"errors"
	"slices"
	"sync"
	"time"

	"gorm.io/gorm"
	"gorm.io/gorm/clause"

	"multirag/internal/common"
	"multirag/internal/entity"
	"multirag/internal/entity/models"
	kc "multirag/internal/ingestion/component/knowledge_compiler/common"
)

// authorize re-resolves owners and models from the database. Nothing in the
// broker payload selects an endpoint, a physical index, or a model instance.
func authorize(db *gorm.DB, key scope, lock bool) (*entity.Knowledgebase, *entity.Tenant, error) {
	var kb entity.Knowledgebase
	var tenant entity.Tenant
	query := func() *gorm.DB {
		if lock {
			return db.Clauses(clause.Locking{Strength: "SHARE"})
		}
		return db
	}
	if err := query().Select("id", "name", "tenant_id", "embd_id", "tenant_embd_id").Where("id=? AND tenant_id=? AND status=?", key.DatasetID, key.TenantID, "1").Take(&kb).Error; err != nil {
		return nil, nil, err
	}
	if err := query().Select("id", "llm_id", "tenant_llm_id", "embd_id", "tenant_embd_id").Where("id=? AND status=?", key.TenantID, "1").Take(&tenant).Error; err != nil {
		return nil, nil, err
	}
	return &kb, &tenant, nil
}

// ModelScope keeps the document and dataset passes on the same binding rules.
func ModelScope(kb *entity.Knowledgebase, t *entity.Tenant) kc.Scope {
	model := t.LLMID
	if id := t.TenantLLMID; id != nil && models.IsRegisteredModelID(*id) {
		model = *id
	}
	embed := kb.EmbdID
	if kb.TenantEmbdID != nil {
		embed = *kb.TenantEmbdID
	}
	if embed == "" {
		embed = t.EmbdID
		if t.TenantEmbdID != nil {
			embed = *t.TenantEmbdID
		}
	}
	return kc.Scope{TenantID: t.ID, DatasetID: kb.ID, LLMID: model, EmbeddingModel: embed}
}

type consumer struct {
	scheduler
	writer
	resolve kc.DepsResolver
}

func (w consumer) prepare(ctx context.Context, c claim) (preparedPublication, error) {
	kb, tenant, err := authorize(w.db.WithContext(ctx), c.scope, false)
	if err != nil {
		return preparedPublication{}, err
	}
	binding := ModelScope(kb, tenant)
	binding.Variant = kc.VariantStructure
	var job entity.KnowledgeCompileJob
	if err := c.owned(w.db.WithContext(ctx)).Select("applied", "published", "wiki_task_id", "wiki_actor", "wiki_state").Take(&job).Error; err != nil {
		return preparedPublication{}, err
	}
	rows, err := manifest(c.scope, job.Published)
	if err != nil {
		return preparedPublication{}, err
	}
	managed := job.WikiTaskID != "" || job.WikiState != ""
	var pages []map[string]any
	if managed {
		rows, pages = splitWiki(rows)
	}
	products, retained, err := w.readChanges(ctx, kb, c, job.Applied, rows)
	if err != nil {
		return preparedPublication{}, err
	}
	// A document can select a model explicitly even when the tenant has
	// no chat default. Only a cross-document semantic judgment needs one.
	resolve := sync.OnceValues(func() (kc.Deps, error) {
		if w.resolve == nil {
			return kc.Deps{}, errors.New("missing compilation model resolver")
		}
		deps, err := w.resolve(kc.WithScope(ctx, binding), w.db, c.TenantID, binding.LLMID, binding.EmbeddingModel)
		if err != nil {
			return kc.Deps{}, err
		}
		if deps.TenantID != c.TenantID || deps.DatasetID != c.DatasetID {
			return kc.Deps{}, errors.New("compiler resolved an unrelated scope")
		}
		if deps.Chat == nil || deps.Embed == nil || binding.LLMID == "" {
			return kc.Deps{}, errors.New("missing dataset compiler dependencies")
		}
		return deps, nil
	})
	if managed {
		products = slices.DeleteFunc(products, func(p kc.Product) bool { return p.Variant == kc.VariantWiki })
	}
	merged, err := deduplicate(ctx, products, resolve, binding.LLMID)
	if err != nil {
		return preparedPublication{}, err
	}
	delta, update, err := w.prepareWiki(ctx, c, kb, tenant, job, pages)
	if err != nil {
		return preparedPublication{}, err
	}
	data, err := datasetRows(c.scope, append(merged, delta.Products...), append(retained, delta.Retained...))
	return preparedPublication{data: data, wiki: update}, err
}

func (w consumer) heartbeat(ctx context.Context, c claim, message common.CompilationMessage, cancel context.CancelFunc) error {
	ticker := time.NewTicker(min(w.ttl/4, 15*time.Second))
	defer ticker.Stop()
	for {
		select {
		case <-ctx.Done():
			return nil
		case <-ticker.C:
			err := w.renew(ctx, c)
			if err == nil && message != nil {
				err = message.InProgress()
			}
			if err != nil && ctx.Err() == nil {
				cancel()
				return err
			}
		}
	}
}

// process serializes one dataset across all ingestors. The slow model phase
// holds only a renewable claim. The bounded index phase also owns the SQL row.
func (w consumer) process(ctx context.Context, key scope, message common.CompilationMessage) (result error) {
	c, err := w.acquire(ctx, key)
	if err != nil || c == nil {
		return err
	}
	return w.execute(ctx, c, message)
}

func (w consumer) execute(ctx context.Context, c *claim, message common.CompilationMessage) (result error) {
	defer func() {
		if result != nil {
			release, stop := context.WithTimeout(context.WithoutCancel(ctx), 5*time.Second)
			defer stop()
			if ctx.Err() == nil && !errors.Is(result, errClaimLost) {
				result = errors.Join(result, c.failWiki(release, w.db))
			}
			result = errors.Join(result, w.release(release, *c))
		}
	}()
	if w.store == nil {
		return errors.New("compilation store unavailable")
	}
	if err := w.recover(ctx, w.db, *c); err != nil {
		return err
	}
	work, cancel := context.WithCancel(ctx)
	defer cancel()
	done := make(chan error, 1)
	go func() { done <- w.heartbeat(work, *c, message, cancel) }()
	data, err := w.prepare(work, *c)
	cancel()
	if pulse := <-done; pulse != nil {
		return errors.Join(err, pulse)
	}
	if err != nil {
		return err
	}
	if err := w.renew(ctx, *c); err != nil {
		return err
	}
	if message != nil {
		if err := message.InProgress(); err != nil {
			return err
		}
	}
	bounded, stop := context.WithTimeout(ctx, min(45*time.Second, w.ttl/2))
	defer stop()
	if err := w.publish(bounded, w.db, *c, data); err != nil {
		return err
	}
	// SQL has published and released this revision. Failure of this secondary
	// projection is recoverable via nav_applied and must not undo publication.
	if err := ReconcileNavigation(ctx, w.db, c.TenantID, c.DatasetID, c.revision); err != nil && ctx.Err() == nil {
		common.Warn("Published compilation awaiting navigation refresh")
	}
	return nil
}

func (w consumer) receive(ctx context.Context, m common.CompilationMessage) error {
	event, err := ParseEvent(m.Subject(), m.Data())
	if err != nil {
		return m.Term()
	}
	key := scope{event.TenantID, event.DatasetID}
	var job entity.KnowledgeCompileJob
	read := func() error { return key.bind(w.db.WithContext(ctx)).Select("applied,revision").Take(&job).Error }
	if err := read(); errors.Is(err, gorm.ErrRecordNotFound) || err == nil && event.Seq > job.Revision {
		return m.Term()
	} else if err != nil {
		return errors.Join(err, m.Nack())
	}
	if job.Applied < event.Seq {
		if err := w.process(ctx, key, m); err != nil {
			return errors.Join(err, m.Nack())
		}
		// A zero-row claim may mean another worker still owns the revision.
		if err := read(); err != nil {
			return errors.Join(err, m.Nack())
		}
		if job.Applied < event.Seq {
			return m.Nack()
		}
	}
	return m.Ack()
}
