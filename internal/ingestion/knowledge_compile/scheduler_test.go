package knowledgecompile

import (
	"context"
	"errors"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"gorm.io/gorm"

	"multirag/internal/entity"
	"multirag/internal/ingestion/testutil"
	"multirag/internal/testsupport/scratch"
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

func pendingJobs(s scheduler) ([]scope, error) {
	var keys []scope
	err := ready(s.db).Select("tenant_id,dataset_id").Order("retry_at, tenant_id, dataset_id").Scan(&keys).Error
	return keys, err
}

func TestCompilationClaimSkipLockedScratch(t *testing.T) {
	f := scratch.New(t)
	db := f.DB
	if err := db.AutoMigrate(&entity.KnowledgeCompileDoc{}, &entity.KnowledgeCompileJob{}); err != nil {
		t.Fatal(err)
	}
	a, b := scope{"tenant", "a"}, scope{"tenant", "b"}
	for _, k := range []scope{a, b} {
		stageRows(t, db, k, "doc", "job", sample(k, "doc", "text", "t"))
	}
	tx := db.Begin()
	defer tx.Rollback()
	if err := tx.Exec("SELECT tenant_id FROM knowledge_compile_jobs WHERE tenant_id=? AND dataset_id=? FOR UPDATE", a.TenantID, a.DatasetID).Error; err != nil {
		t.Fatal(err)
	}
	s := scheduler{db: db, ttl: time.Minute}
	ctx, stop := context.WithTimeout(t.Context(), 5*time.Second)
	defer stop()
	if c, err := s.acquire(ctx, a); err != nil || c != nil {
		t.Fatal("took a locked job or another dataset", err)
	}
	c, err := s.acquire(ctx, scope{})
	if err != nil || c == nil || c.scope != b {
		t.Fatal(c, err)
	}
	var token string
	if err := f.Read.QueryRow("SELECT claim_token FROM knowledge_compile_jobs WHERE tenant_id=$1 AND dataset_id=$2", b.TenantID, b.DatasetID).Scan(&token); err != nil || token != c.token {
		t.Fatal("uncommitted claim", err)
	}
	if err := tx.Rollback().Error; err != nil {
		t.Fatal(err)
	}
	var winners atomic.Int32
	var group sync.WaitGroup
	for range 4 {
		group.Go(func() {
			claim, err := s.acquire(ctx, scope{})
			if err != nil {
				t.Error(err)
			}
			if claim != nil {
				if claim.scope != a {
					t.Error("overlapping claim")
				}
				winners.Add(1)
			}
		})
	}
	group.Wait()
	if winners.Load() != 1 {
		t.Fatal(winners.Load())
	}
	if err := s.renew(ctx, *c); err != nil {
		t.Fatal(err)
	}
	if err := b.bind(db.Model(&entity.KnowledgeCompileJob{})).Update("claim_until", time.Now().Add(-time.Second).UnixMilli()).Error; err != nil {
		t.Fatal(err)
	}
	next, err := s.acquire(ctx, b)
	if err != nil || next == nil || next.token == token {
		t.Fatal("lease takeover", err)
	}
	if !errors.Is(s.renew(ctx, *c), errClaimLost) {
		t.Fatal("renewed a stale claim")
	}
	if err := s.release(ctx, *c); err != nil {
		t.Fatal(err)
	}
	if err := s.renew(ctx, *next); err != nil {
		t.Fatal("stale owner released newer claim", err)
	}
}

func TestCompilationLeaseExpiryAndRevision(t *testing.T) {
	db := compileDB(t)
	k := scope{"t", "kb"}
	ctx := t.Context()
	stageRows(t, db, k, "d", "first", sample(k, "d", "paper", "a"))
	s := scheduler{db: db, ttl: time.Minute}
	if keys, err := pendingJobs(s); err != nil || len(keys) != 1 || keys[0] != k {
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
	if keys, err := pendingJobs(s); err != nil || len(keys) > 0 {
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
	if keys, err := pendingJobs(s); err != nil || len(keys) != 0 {
		t.Fatal("retry without backoff", keys, err)
	}
}

func TestCompilationRefreshDocument(t *testing.T) {
	db := compileDB(t)
	for _, tx := range []*gorm.DB{nil, db} {
		if _, err := RefreshDocument(tx, "t", "kb", "d"); err == nil {
			t.Fatal("nontransactional refresh accepted")
		}
	}
	k := scope{"t", "kb"}
	stageRows(t, db, k, "d", "first", sample(k, "d", "paper", "a"))
	refresh := func(tenant, doc string, abort error) *Event {
		t.Helper()
		var event *Event
		err := db.Transaction(func(tx *gorm.DB) error {
			var err error
			event, err = RefreshDocument(tx, tenant, "kb", doc)
			if err != nil {
				return err
			}
			return abort
		})
		if !errors.Is(err, abort) {
			t.Fatal(err)
		}
		return event
	}
	if refresh("other", "d", nil) != nil || refresh("t", "ordinary", nil) != nil {
		t.Fatal("a foreign or uncompiled document advanced the version")
	}
	var original entity.KnowledgeCompileDoc
	if err := k.bind(db).Take(&original).Error; err != nil {
		t.Fatal(err)
	}
	refresh("t", "d", errors.New("abort state change"))
	for _, seq := range []int64{2, 3} {
		event := refresh("t", "d", nil)
		if event == nil || event.EventType != EventCompleted || event.Seq != seq || event.DocID != "d" {
			t.Fatal("wrong revision", event)
		}
		var row entity.KnowledgeCompileDoc
		if err := k.bind(db).Take(&row).Error; err != nil || row.Products != original.Products || row.Attempt != original.Attempt || row.Revision != seq {
			t.Fatal("lost source on status change", err, row)
		}
	}
	stageRows(t, db, k, "d", "")
	if refresh("t", "d", nil) != nil {
		t.Fatal("revived deleted document")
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
	if err := db.Transaction(func(tx *gorm.DB) error {
		event, err := RefreshDocument(tx, "t", "kb", "d")
		if event != nil {
			t.Fatal("queued a legacy document", event)
		}
		return err
	}); err != nil {
		t.Fatal(err)
	}
	if err := db.AutoMigrate(&entity.KnowledgeCompileDoc{}); err != nil {
		t.Fatal(err)
	}
	if _, err := Installed(db); err == nil {
		t.Fatal("half-installed schema accepted")
	}
}

func TestCompilationSnapshotScratch(t *testing.T) {
	f := scratch.New(t)
	db := f.DB
	if err := db.AutoMigrate(&entity.KnowledgeCompileDoc{}, &entity.KnowledgeCompileJob{}); err != nil {
		t.Fatal(err)
	}
	exec := func(sql string) {
		t.Helper()
		if err := db.Exec(sql).Error; err != nil {
			t.Fatal(err)
		}
	}
	exec("CREATE TABLE t_ai_documents (id TEXT PRIMARY KEY, kb_id TEXT NOT NULL, status TEXT NOT NULL)")
	exec("INSERT INTO t_ai_documents VALUES ('d','kb','1')")
	k := scope{"t", "kb"}
	stageRows(t, db, k, "d", "first", sample(k, "d", "paper", "a"))
	var cols int
	if err := f.Read.QueryRow("SELECT count(*) FROM information_schema.columns WHERE table_schema=current_schema() AND data_type='json' AND column_default IS NULL AND is_nullable='NO' AND ((table_name='knowledge_compile_docs' AND column_name='products') OR (table_name='knowledge_compile_jobs' AND column_name IN ('pending','published')))").Scan(&cols); err != nil || cols != 3 {
		t.Fatal("snapshot columns", cols, err)
	}
	var pending, published string
	if err := f.Read.QueryRow("SELECT pending,published FROM knowledge_compile_jobs WHERE tenant_id='t' AND dataset_id='kb'").Scan(&pending, &published); err != nil || pending != "[]" || published != "[]" {
		t.Fatal("explicit manifests", pending, published, err)
	}
	if err := db.Transaction(func(tx *gorm.DB) error {
		_, err := RefreshDocument(tx, "t", "kb", "d")
		return err
	}); err != nil {
		t.Fatal(err)
	}
	var revision int64
	if err := f.Read.QueryRow("SELECT d.revision FROM knowledge_compile_docs d JOIN knowledge_compile_jobs j USING(tenant_id,dataset_id) WHERE d.doc_id='d' AND j.revision=d.revision AND d.attempt='first'").Scan(&revision); err != nil || revision != 2 {
		t.Fatal("committed document revision", revision, err)
	}
	// A committed snapshot above the former per-run ceiling must be read whole.
	exec("UPDATE knowledge_compile_docs SET products=(SELECT json_agg((products->0)::jsonb || jsonb_build_object('id','p'||i) ORDER BY i) FROM generate_series(1,50001) AS i)")
	rows, err := readContributions(t.Context(), db, k, []string{"d"})
	if err != nil || len(rows) != 50001 || rows[0].ID != "p1" || rows[50000].ID != "p50001" {
		t.Fatal("snapshot readback", len(rows), err)
	}
	exec("UPDATE knowledge_compile_docs SET products=json_build_array(products->0, ((products->1)::jsonb - 'q_2_vec') || jsonb_build_object('q_1_vec',json_build_array(1)))")
	if rows, err = readContributions(t.Context(), db, k, []string{"d"}); err == nil || len(rows) > 0 {
		t.Fatal("mixed dimensions accepted")
	}
	stageRows(t, db, k, "d", "")
	if err := f.Read.QueryRow("SELECT count(*) FROM knowledge_compile_docs").Scan(&cols); err != nil || cols != 0 {
		t.Fatal("stale snapshot", cols, err)
	}
}
