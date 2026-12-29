package knowledgecompile

import (
	"context"
	"errors"
	"testing"
	"time"

	"gorm.io/gorm"

	"multirag/internal/entity"
	"multirag/internal/service/nav"
	"multirag/internal/testsupport/scratch"
)

type testProjection struct {
	nav.NavService
	prepare func([]nav.UpsertDocInput)
	writes  int
	fail    error
}

func (p *testProjection) PrepareNavigation(ctx context.Context, tenant, dataset string, revision int64, docs []nav.UpsertDocInput) (func(context.Context) error, error) {
	if tenant != "t" || dataset != "kb" || revision < 1 {
		return nil, errors.New("wrong navigation job")
	}
	if p.prepare != nil {
		p.prepare(docs)
	}
	return func(ctx context.Context) error { p.writes++; return errors.Join(p.fail, ctx.Err()) }, ctx.Err()
}

func TestNavigationRecoveryScratch(t *testing.T) {
	services := scratch.New(t)
	db := services.DB
	k := scope{"t", "kb"}
	exec := func(query string) {
		t.Helper()
		if err := db.Exec(query).Error; err != nil {
			t.Fatal(err)
		}
	}
	migrate := func() {
		if err := db.AutoMigrate(&entity.KnowledgeCompileDoc{}, &entity.KnowledgeCompileJob{}); err != nil {
			t.Fatal(err)
		}
	}
	migrate()
	exec("CREATE TABLE t_ai_documents (id TEXT PRIMARY KEY, kb_id TEXT NOT NULL, status TEXT NOT NULL)")
	exec("INSERT INTO t_ai_documents VALUES ('first','kb','1')")
	exec("CREATE TABLE t_ai_knowledgebases (id TEXT PRIMARY KEY,tenant_id TEXT,status TEXT,name TEXT,embd_id TEXT,tenant_embd_id TEXT)")
	exec("INSERT INTO t_ai_knowledgebases VALUES ('kb','t','1','paper','embed',NULL)")
	exec("CREATE TABLE t_ai_tenants (id TEXT PRIMARY KEY,status TEXT,llm_id TEXT,tenant_llm_id TEXT,embd_id TEXT,tenant_embd_id TEXT)")
	exec("INSERT INTO t_ai_tenants VALUES ('t','1','chat',NULL,'embed',NULL)")
	stageRows(t, db, k, "first", "v1", navigationRow(k, "tree", "root", "paper", "r"))
	exec("UPDATE knowledge_compile_jobs SET applied=revision")
	exec("ALTER TABLE knowledge_compile_jobs DROP COLUMN nav_applied")
	migrate()
	check := func(version, applied, projected int64, delayed bool) {
		t.Helper()
		var v, a, n, retry int64
		var token string
		if err := services.Read.QueryRow("SELECT revision,applied,nav_applied,claim_token,retry_at FROM knowledge_compile_jobs WHERE tenant_id='t' AND dataset_id='kb'").Scan(&v, &a, &n, &token, &retry); err != nil || v != version || a != applied || n != projected || token != "" || delayed != (retry > time.Now().UnixMilli()) {
			t.Fatal("readback", v, a, n, token, retry, err)
		}
	}
	check(1, 1, 0, false)
	saved := nav.GetNavService()
	t.Cleanup(func() { nav.SetNavService(saved) })
	nav.SetNavService(nil)
	sweep := func() error { return ReconcilePendingNavigation(t.Context(), db, 32) }
	if err := sweep(); !errors.Is(err, nav.ErrUnavailable) {
		t.Fatal(err)
	}
	check(1, 1, 0, true)
	p := &testProjection{fail: errors.New("readback interrupted")}
	nav.SetNavService(p)
	p.prepare = func(docs []nav.UpsertDocInput) {
		if len(docs) != 1 || docs[0].Summary != "paper" {
			t.Fatal(docs)
		}
		if err := sweep(); err != nil {
			t.Fatal(err)
		}
	}
	if err := sweep(); err != nil || p.writes != 0 {
		t.Fatal("bypassed retry", err)
	}
	exec("UPDATE knowledge_compile_jobs SET retry_at=0")
	if err := sweep(); !errors.Is(err, p.fail) || p.writes != 1 {
		t.Fatal("missing write failure", err, p.writes)
	}
	check(1, 1, 0, true)
	exec("UPDATE knowledge_compile_jobs SET retry_at=0,claim_until=1,claim_token='abandoned'")
	p.fail = nil
	if err := sweep(); err != nil || p.writes != 2 {
		t.Fatal("recovery", err)
	}
	check(1, 1, 1, false)
	if err := sweep(); err != nil || p.writes != 2 {
		t.Fatal("republished", err)
	}
	stageRows(t, db, k, "first", "v2", navigationRow(k, "tree", "root", "new", "r"))
	exec("UPDATE knowledge_compile_jobs SET applied=revision")
	p.prepare = func(docs []nav.UpsertDocInput) {
		if len(docs) != 1 || docs[0].Summary != "new" {
			t.Fatal(docs)
		}
		if err := db.Transaction(func(tx *gorm.DB) error { _, err := Withdraw(tx, "t", "kb", []string{"first"}); return err }); err != nil {
			t.Fatal(err)
		}
	}
	if err := sweep(); !errors.Is(err, errClaimLost) || p.writes != 2 {
		t.Fatal("stale owner wrote", err)
	}
	check(3, 2, 1, false)
	exec("UPDATE knowledge_compile_jobs SET applied=revision,pending_revision=revision")
	if err := sweep(); err != nil || p.writes != 2 {
		t.Fatal("pending revision wrote", err)
	}
	exec("UPDATE knowledge_compile_jobs SET pending_revision=0")
	p.prepare = func(docs []nav.UpsertDocInput) {
		if len(docs) > 0 {
			t.Fatal("withdrawn documents", docs)
		}
	}
	if err := sweep(); err != nil || p.writes != 3 {
		t.Fatal("withdrawal", err)
	}
	check(3, 3, 3, false)
}

func TestNavigationLeaseInvalidation(t *testing.T) {
	w, k, _ := fixture(t)
	stageRows(t, w.db, k, "first", "v1", navigationRow(k, "tree", "root", "current", "r"))
	exec := func(query string) {
		t.Helper()
		if err := w.db.Exec(query).Error; err != nil {
			t.Fatal(err)
		}
	}
	exec("UPDATE knowledge_compile_jobs SET applied=revision")
	p := &testProjection{}
	saved := nav.GetNavService()
	t.Cleanup(func() { nav.SetNavService(saved) })
	nav.SetNavService(p)
	reconcile := func(ctx context.Context) error { return ReconcileNavigation(ctx, w.db, "t", "kb", 1) }
	ctx, cancel := context.WithCancel(t.Context())
	defer cancel()
	p.prepare = func([]nav.UpsertDocInput) { cancel() }
	if err := reconcile(ctx); !errors.Is(err, context.Canceled) || p.writes != 0 {
		t.Fatal("canceled", err)
	}
	exec("UPDATE knowledge_compile_jobs SET retry_at=0")
	p.prepare = func([]nav.UpsertDocInput) { exec("UPDATE t_ai_documents SET status='0'") }
	if err := reconcile(t.Context()); !errors.Is(err, errClaimLost) || p.writes != 0 {
		t.Fatal("document changed", err)
	}
	exec("UPDATE knowledge_compile_jobs SET retry_at=0")
	p.prepare = func([]nav.UpsertDocInput) { exec("UPDATE knowledge_compile_jobs SET claim_token='replacement'") }
	if err := reconcile(t.Context()); !errors.Is(err, errClaimLost) || p.writes != 0 {
		t.Fatal("lost token", err)
	}
	var job entity.KnowledgeCompileJob
	if err := w.db.Take(&job).Error; err != nil || job.ClaimToken != "replacement" || job.RetryAt != 0 {
		t.Fatal("released wrong worker", job, err)
	}
}
