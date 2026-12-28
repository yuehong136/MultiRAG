package knowledgecompile

import (
	"errors"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"gorm.io/gorm"

	"multirag/internal/entity"
	"multirag/internal/ingestion/testutil"
)

func compileDB(t *testing.T) *gorm.DB {
	t.Helper()
	db := testutil.SetupTestDB(t, &entity.KnowledgeCompileDoc{}, &entity.KnowledgeCompileJob{}, &entity.Knowledgebase{}, &entity.Tenant{}, &entity.Document{})
	pool, err := db.DB()
	if err != nil {
		t.Fatal(err)
	}
	pool.SetMaxOpenConns(1)
	t.Cleanup(func() {
		if err := pool.Close(); err != nil {
			t.Error(err)
		}
	})
	return db
}

func sample(key scope, doc, text, template string) map[string]any {
	return map[string]any{
		"id": "id-" + doc + "-" + template, "tenant_id": key.TenantID, "kb_id": []string{key.DatasetID}, "scope_kwd": "doc", "doc_id": doc, "available_int": 0,
		"content_with_weight": text, "q_2_vec": []float64{.5, .5}, "compile_kwd": "list", "compilation_template_ids": []string{template}, "compilation_template_kind_kwd": "structure",
		"source_chunk_ids": []string{"chunk-" + doc}, "source_doc_ids": []string{doc}, "doc_ids_kwd": []string{doc},
	}
}

func stageRows(t *testing.T, db *gorm.DB, k scope, doc, attempt string, rows ...map[string]any) *Event {
	t.Helper()
	var e *Event
	if err := db.Transaction(func(tx *gorm.DB) error {
		var err error
		e, err = Stage(tx, k.TenantID, k.DatasetID, doc, attempt, rows)
		return err
	}); err != nil {
		t.Fatal(err)
	}
	return e
}

func TestCompilationSnapshotTransaction(t *testing.T) {
	db := compileDB(t)
	k := scope{"t", "kb"}
	row := sample(k, "d", "paper", "a")
	if _, err := Stage(db, "t", "kb", "d", "first", []map[string]any{row}); err == nil {
		t.Fatal("nontransactional stage")
	}
	aborted := errors.New("index failed")
	if err := db.Transaction(func(tx *gorm.DB) error {
		if _, err := Stage(tx, "t", "kb", "d", "first", []map[string]any{row}); err != nil {
			return err
		}
		return aborted
	}); !errors.Is(err, aborted) {
		t.Fatal(err)
	}
	for _, model := range []any{&entity.KnowledgeCompileDoc{}, &entity.KnowledgeCompileJob{}} {
		var count int64
		if err := db.Model(model).Count(&count).Error; err != nil || count != 0 {
			t.Fatal("leaked aborted event", err, count)
		}
	}
	if err := db.Transaction(func(tx *gorm.DB) error {
		_, err := Stage(tx, "foreign", "kb", "d", "first", []map[string]any{row})
		return err
	}); err == nil {
		t.Fatal("foreign payload")
	}
	e := stageRows(t, db, k, "d", "first", row)
	if e == nil || e.Seq != 1 || e.EventType != EventCompleted {
		t.Fatal(e)
	}
	if stageRows(t, db, k, "d", "first", row) != nil {
		t.Fatal("duplicate completion")
	}
	if stageRows(t, db, scope{"other", "kb"}, "d", "") != nil {
		t.Fatal("foreign retirement")
	}
	if stageRows(t, db, k, "new", "", map[string]any{"text": "ordinary"}) != nil {
		t.Fatal("unexpected compilation")
	}
	e = stageRows(t, db, k, "d", "")
	if e == nil || e.Seq != 2 || e.EventType != EventDeleted || stageRows(t, db, k, "d", "") != nil {
		t.Fatal("withdrawal was not idempotent", e)
	}
}

func TestCompilationLeaseExpiryAndRevision(t *testing.T) {
	db := compileDB(t)
	k := scope{"t", "kb"}
	ctx := t.Context()
	stageRows(t, db, k, "d", "first", sample(k, "d", "paper", "a"))
	s := scheduler{db: db, ttl: time.Minute}
	if keys, err := s.pending(ctx); err != nil || len(keys) != 1 || keys[0] != k {
		t.Fatal(keys, err)
	}
	var claimed atomic.Int32
	var winner atomic.Pointer[claim]
	var wg sync.WaitGroup
	for range 8 {
		wg.Go(func() {
			c, err := s.acquire(ctx, k)
			if err != nil {
				t.Error(err)
			}
			if c != nil {
				winner.Store(c)
				claimed.Add(1)
			}
		})
	}
	wg.Wait()
	if claimed.Load() != 1 {
		t.Fatal("overlapping claims", claimed.Load())
	}
	c := winner.Load()
	if err := s.renew(ctx, *c); err != nil {
		t.Fatal(err)
	}
	if keys, err := s.pending(ctx); err != nil || len(keys) > 0 {
		t.Fatal("renewed lease ready", keys, err)
	}
	if err := k.bind(db).Model(&entity.KnowledgeCompileJob{}).Update("claim_until", 1).Error; err != nil {
		t.Fatal(err)
	}
	c2, err := s.acquire(ctx, k)
	if err != nil || c2 == nil || c2.token == c.token {
		t.Fatal("worker crash recovery", err)
	}
	if !errors.Is(s.renew(ctx, *c), errClaimLost) {
		t.Fatal("expired worker renewed")
	}
	if err := s.release(ctx, *c); err != nil {
		t.Fatal(err)
	}
	if err := s.renew(ctx, *c2); err != nil {
		t.Fatal("stale release stole ownership", err)
	}
	stageRows(t, db, k, "d", "second", sample(k, "d", "new", "a"))
	if !errors.Is(s.renew(ctx, *c2), errClaimLost) {
		t.Fatal("obsolete revision renewed")
	}
	if err := s.release(ctx, *c2); err != nil {
		t.Fatal(err)
	}
	c3, err := s.acquire(ctx, k)
	if err != nil || c3 == nil || c3.revision != 2 {
		t.Fatal("new revision lost", err, c3)
	}
	if err := s.release(ctx, *c3); err != nil {
		t.Fatal(err)
	}
	if keys, err := s.pending(ctx); err != nil || len(keys) != 0 {
		t.Fatal("retry without backoff", keys, err)
	}
}

func TestCompilationLegacySchema(t *testing.T) {
	db := testutil.SetupTestDB(t, &entity.Document{})
	pool, err := db.DB()
	if err != nil {
		t.Fatal(err)
	}
	defer pool.Close()
	if stageRows(t, db, scope{"t", "kb"}, "d", "") != nil {
		t.Fatal("ordinary document queued")
	}
	if err := db.AutoMigrate(&entity.KnowledgeCompileDoc{}); err != nil {
		t.Fatal(err)
	}
	if _, err := Installed(db); err == nil {
		t.Fatal("half-installed schema accepted")
	}
}
