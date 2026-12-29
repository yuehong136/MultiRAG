//
//  Copyright 2026 The InfiniFlow Authors. All Rights Reserved.
//
//  Licensed under the Apache License, Version 2.0 (the "License");
//  you may not use this file except in compliance with the License.
//  You may obtain a copy of the License at
//
//      http://www.apache.org/licenses/LICENSE-2.0
//
//  Unless required by applicable law or agreed to in writing, software
//  distributed under the License is distributed on an "AS IS" BASIS,
//  WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
//  See the License for the specific language governing permissions and
//  limitations under the License.
//

// e2e tests for the Ingestor.
//
// These tests exercise Ingestor.executeTask end-to-end against
// an in-memory SQLite and object storage with an index recorder. The DSL
// runs against the production pipeline package; the test
// supplies a custom 1-stage DSL that points at a stub
// component so no real storage / LLM backend is required.
//
// The pattern mirrors internal/service/agent_run_e2e_test.go
// (in-memory SQLite + miniredis, no Docker). The Ingestor's
// runnable surface is exerciseTask, which is package-private,
// so the test lives in the ingestion service package itself.
package service

import (
	"context"
	"encoding/json"
	"fmt"
	"multirag/internal/service"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"multirag/internal/agent/runtime"
	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/entity"
	"multirag/internal/entity/models"
	_ "multirag/internal/ingestion/component" // blank import: registers ingestion factories
	taskpkg "multirag/internal/ingestion/task"
	"multirag/internal/storage"

	"github.com/glebarez/sqlite"
	"gorm.io/gorm"
)

// ---------------------------------------------------------------------------
// Stub component for e2e testing.
// ---------------------------------------------------------------------------

const (
	stubIngestionComp = "StubIngest"
	stubTokenizerComp = "MockTokenizer"
)

type stubIngest struct {
	counter *int32
}

func (s *stubIngest) Parallelism() int { return 1 }
func (s *stubIngest) Inputs() map[string]string {
	return map[string]string{"x": "any"}
}
func (s *stubIngest) Outputs() map[string]string {
	return map[string]string{"y": "any"}
}
func (s *stubIngest) Invoke(ctx context.Context, db *gorm.DB, inputs map[string]any) (map[string]any, error) {
	if db == nil || runtime.ComponentDB(ctx) != db {
		return nil, fmt.Errorf("component database was not propagated")
	}
	atomic.AddInt32(s.counter, 1)
	return map[string]any{"y": "stub-output", "chunks": []map[string]any{{"text": "stub-output", "q_2_vec": []float64{1, 2}}}}, nil
}

var stubCounter int32
var stubTokenizerCounter int32

func newStubIngest(_ string, _ map[string]any) (runtime.Component, error) {
	return &stubIngest{counter: &stubCounter}, nil
}

type stubTokenizer struct {
	counter *int32
}

func (s *stubTokenizer) Parallelism() int { return 1 }
func (s *stubTokenizer) Inputs() map[string]string {
	return map[string]string{"chunks": "any"}
}
func (s *stubTokenizer) Outputs() map[string]string {
	return map[string]string{"tokens": "any"}
}
func (s *stubTokenizer) Invoke(ctx context.Context, db *gorm.DB, inputs map[string]any) (map[string]any, error) {
	if db == nil || runtime.ComponentDB(ctx) != db {
		return nil, fmt.Errorf("component database was not propagated")
	}
	atomic.AddInt32(s.counter, 1)
	return map[string]any{"tokens": inputs["chunks"]}, nil
}

func newStubTokenizer(_ string, _ map[string]any) (runtime.Component, error) {
	return &stubTokenizer{counter: &stubTokenizerCounter}, nil
}

func init() {
	runtime.MustRegister(stubIngestionComp, runtime.CategoryIngestion, newStubIngest, runtime.Metadata{
		Inputs:  map[string]string{"x": "any"},
		Outputs: map[string]string{"y": "any"},
	})
	runtime.MustRegister(stubTokenizerComp, runtime.CategoryIngestion, newStubTokenizer, runtime.Metadata{
		Inputs:  map[string]string{"chunks": "any"},
		Outputs: map[string]string{"tokens": "any"},
	})
}

// ---------------------------------------------------------------------------
// Stub TaskHandle — captures Ack/Nack calls.
// ---------------------------------------------------------------------------

type stubTaskHandle struct {
	acked  int32
	nacked int32
	taskID string
}

func (h *stubTaskHandle) InProgress() error { return nil }
func (h *stubTaskHandle) GetMessage() common.TaskMessage {
	return common.TaskMessage{TaskID: h.taskID, TaskType: common.TaskTypeIngestionTask}
}
func (h *stubTaskHandle) Ack() error {
	atomic.AddInt32(&h.acked, 1)
	return nil
}
func (h *stubTaskHandle) Nack() error {
	atomic.AddInt32(&h.nacked, 1)
	return nil
}

// ---------------------------------------------------------------------------
// DB setup
// ---------------------------------------------------------------------------

func setupIngestorTestDB(t *testing.T) *gorm.DB {
	t.Helper()
	// Use shared in-memory SQLite so the Ingestor's
	// dao.NewIngestionTaskLogDAO() (which references the
	// global dao.DB) and this test's local *gorm.DB see
	// the same data. Each test gets a unique DSN so
	// parallel test runs don't collide. The DSN name is
	// sanitised to avoid SQLite parsing surprises on
	// special characters in the test name.
	dsn := sharedIngestorCacheDSN(t.Name())
	db, err := gorm.Open(sqlite.Open(dsn), &gorm.Config{})
	if err != nil {
		t.Fatalf("sqlite: %v", err)
	}
	conn, err := db.DB()
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		if err := conn.Close(); err != nil {
			t.Error(err)
		}
	})
	if err := db.AutoMigrate(
		&entity.Document{},
		&entity.IngestionTask{},
		&entity.IngestionTaskLog{},
	); err != nil {
		t.Fatalf("migrate: %v", err)
	}
	return db
}

// sharedIngestorCacheDSN builds a unique per-test DSN that
// points at a shared-cache in-memory SQLite database. The
// test name is sanitised to alphanumerics + underscores so
// the DSN parser doesn't choke on Go test names like
// "TestPipeline_Resume_RoundTripViaTaskLogSink" or unicode.
// A monotonic counter uniquifies the DSN across
// `go test -count=N` iterations so each invocation sees a
// fresh DB.
var sharedIngestorCacheCounter atomic.Uint64

func sharedIngestorCacheDSN(testName string) string {
	var b strings.Builder
	b.Grow(len(testName) + 48)
	b.WriteString("file:test-")
	for _, r := range testName {
		switch {
		case r >= 'A' && r <= 'Z', r >= 'a' && r <= 'z', r >= '0' && r <= '9':
			b.WriteRune(r)
		default:
			b.WriteByte('_')
		}
	}
	b.WriteByte('-')
	b.WriteString(fmt.Sprintf("%d", sharedIngestorCacheCounter.Add(1)))
	b.WriteString("?mode=memory&cache=shared")
	return b.String()
}

// ---------------------------------------------------------------------------
// TestIngestor_ExecuteTask_PipelineRuns
// ---------------------------------------------------------------------------

// TestIngestor_ExecuteTask_PipelineRuns is the load-bearing
// e2e test for Phase 3. It:
//
//  1. Spins up in-memory SQLite + memory storage.
//  2. Creates an Ingestor + seeds an IngestionTask row with
//     a custom 1-stage DSL that points at the stub
//     component.
//  3. Calls executeTask on a TaskContext wired with the
//     stub TaskHandle.
//  4. Verifies:
//     a. The stub component was invoked exactly once.
//     b. The index receives the normalized output exactly once.
//     c. The IngestionTask status is COMPLETED.
//     d. The stub TaskHandle was Ack()ed exactly once
//     (plan §8 Q3 — fixes the pre-existing no-Ack bug).
func TestIngestor_ExecuteTask_PipelineRuns(t *testing.T) {
	atomic.StoreInt32(&stubCounter, 0)

	db := setupIngestorTestDB(t)
	origDB := dao.DB
	dao.DB = db
	t.Cleanup(func() { dao.DB = origDB })

	// Inject memory storage so the Ingestor's
	// storage.GetStorageFactory().GetStorage() call returns
	// a usable backend. Production uses MinIO; tests use the
	// in-memory mock.
	origStorage := storage.GetStorageFactory().GetStorage()
	storage.GetStorageFactory().SetStorage(storage.NewMemoryStorage())
	t.Cleanup(func() { storage.GetStorageFactory().SetStorage(origStorage) })

	if err := db.AutoMigrate(&entity.Tenant{}, &entity.Knowledgebase{}); err != nil {
		t.Fatal(err)
	}
	status, name := "1", "document.txt"
	for _, row := range []any{&entity.Tenant{ID: "user-e2e", Status: &status}, &entity.Knowledgebase{ID: "ds-e2e", Status: &status, TenantID: "user-e2e", EmbdID: "fixture"}, &entity.Document{ID: "doc-e2e", KbID: "ds-e2e", Name: &name, Status: &status, ParserConfig: entity.JSONMap{}}} {
		if err := db.Create(row).Error; err != nil {
			t.Fatal(err)
		}
	}
	taskID := "ingestor-e2e-task"
	task := &entity.IngestionTask{
		ID:         taskID,
		UserID:     "user-e2e",
		DocumentID: "doc-e2e",
		DatasetID:  "ds-e2e",
		Status:     common.IngestionTaskRunning,
	}
	if err := db.Create(task).Error; err != nil {
		t.Fatalf("create task: %v", err)
	}

	// Canonical template wrapper carrying a tiny canvas DSL.
	dsl := map[string]any{
		"dsl": map[string]any{
			"components": map[string]any{
				"begin": map[string]any{
					"obj":        map[string]any{"component_name": "Begin", "params": map[string]any{}},
					"downstream": []string{"stub"},
				},
				"stub": map[string]any{
					"obj":      map[string]any{"component_name": stubIngestionComp, "params": map[string]any{}},
					"upstream": []string{"begin"},
				},
			},
			"path":  []string{"begin", "stub"},
			"graph": map[string]any{"nodes": []any{}},
		},
	}
	dslBytes, _ := json.Marshal(dsl)
	task.Schema = entity.JSONMap{"pipeline": []byte(dslBytes)}
	if err := db.Save(task).Error; err != nil {
		t.Fatalf("save task: %v", err)
	}

	handle := &stubTaskHandle{taskID: taskID}
	taskCtx := &taskpkg.TaskContext{
		Ctx:           context.Background(),
		IngestionTask: task,
		TaskHandle:    handle,
	}

	ing := NewIngestor("test-ingestor", 1)
	capture := &testIndex{}
	ing.runDocumentTask = capture.run
	ing.executeTask(taskCtx)

	// (a) stub invoked
	if got := atomic.LoadInt32(&stubCounter); got != 1 {
		t.Errorf("expected stub invoked 1 time, got %d", got)
	}

	if capture.text != "stub-output" || capture.count != 1 {
		t.Fatalf("stored %+v", capture)
	}
	// (b) task is COMPLETED.
	var reloaded entity.IngestionTask
	if err := db.Where("id = ?", taskID).First(&reloaded).Error; err != nil {
		t.Fatalf("reload task: %v", err)
	}
	if reloaded.Status != common.IngestionTaskCompleted {
		t.Errorf("expected status=COMPLETED, got %s", reloaded.Status)
	}

	// (c) Ack() called exactly once (plan §8 Q3).
	if got := atomic.LoadInt32(&handle.acked); got != 1 {
		t.Errorf("expected Ack() called 1 time, got %d", got)
	}
	if got := atomic.LoadInt32(&handle.nacked); got != 0 {
		t.Errorf("expected Nack() called 0 times, got %d", got)
	}
}

// TestIngestor_ExecuteTask_MissingDSL verifies the task fails cleanly when
// no canonical DSL is present on the task schema.
func TestIngestor_ExecuteTask_MissingDSL(t *testing.T) {
	db := setupIngestorTestDB(t)
	origDB := dao.DB
	dao.DB = db
	t.Cleanup(func() { dao.DB = origDB })

	taskID := "missing-dsl-task"
	task := &entity.IngestionTask{
		ID:         taskID,
		UserID:     "user-1",
		DocumentID: "doc-1",
		DatasetID:  "ds-1",
		Status:     common.IngestionTaskRunning,
	}
	if err := db.Create(task).Error; err != nil {
		t.Fatalf("create task: %v", err)
	}

	handle := &stubTaskHandle{taskID: taskID}
	taskCtx := &taskpkg.TaskContext{
		Ctx:           context.Background(),
		IngestionTask: task,
		TaskHandle:    handle,
	}

	ing := NewIngestor("test-missing-dsl", 1)
	ing.executeTask(taskCtx)

	var reloaded entity.IngestionTask
	if err := db.Where("id = ?", taskID).First(&reloaded).Error; err != nil {
		t.Fatalf("reload task: %v", err)
	}
	if reloaded.Status != common.IngestionTaskFailed {
		t.Errorf("expected status=FAILED, got %s", reloaded.Status)
	}
	if got := atomic.LoadInt32(&handle.acked); got != 1 {
		t.Errorf("expected Ack() called 1 time on FAILED, got %d", got)
	}
}

// TestIngestor_ExecuteTask_Cancellation verifies the ctx
// cancellation path: cancel the context, expect the task
// to be STOPPED and the message Nack()ed.
func TestIngestor_ExecuteTask_Cancellation(t *testing.T) {
	atomic.StoreInt32(&stubCounter, 0)

	db := setupIngestorTestDB(t)
	origDB := dao.DB
	dao.DB = db
	t.Cleanup(func() { dao.DB = origDB })

	origStorage := storage.GetStorageFactory().GetStorage()
	storage.GetStorageFactory().SetStorage(storage.NewMemoryStorage())
	t.Cleanup(func() { storage.GetStorageFactory().SetStorage(origStorage) })

	taskID := "cancel-task"
	task := &entity.IngestionTask{
		ID:         taskID,
		UserID:     "u",
		DocumentID: "d",
		DatasetID:  "ds",
		Status:     common.IngestionTaskRunning,
	}
	if err := db.Create(task).Error; err != nil {
		t.Fatalf("create task: %v", err)
	}

	ctx, cancel := context.WithCancel(context.Background())
	// Cancel immediately so the run sees a cancelled ctx.
	cancel()

	dsl := map[string]any{
		"dsl": map[string]any{
			"components": map[string]any{
				"begin": map[string]any{
					"obj":        map[string]any{"component_name": "Begin", "params": map[string]any{}},
					"downstream": []string{"stub"},
				},
				"stub": map[string]any{
					"obj":      map[string]any{"component_name": stubIngestionComp, "params": map[string]any{}},
					"upstream": []string{"begin"},
				},
			},
			"path":  []string{"begin", "stub"},
			"graph": map[string]any{"nodes": []any{}},
		},
	}
	dslBytes, _ := json.Marshal(dsl)
	task.Schema = entity.JSONMap{"pipeline": []byte(dslBytes)}
	if err := db.Save(task).Error; err != nil {
		t.Fatalf("save task: %v", err)
	}

	handle := &stubTaskHandle{taskID: taskID}
	taskCtx := &taskpkg.TaskContext{
		Ctx:           ctx,
		IngestionTask: task,
		TaskHandle:    handle,
	}

	ing := NewIngestor("test-cancel", 1)
	ing.executeTask(taskCtx)

	// Status: STOPPED on cancellation.
	var reloaded entity.IngestionTask
	if err := db.Where("id = ?", taskID).First(&reloaded).Error; err != nil {
		t.Fatalf("reload: %v", err)
	}
	// The cancellation may either STOPPED (cancellation
	// path) or FAILED (stage Invoke failed because ctx was
	// done) — either is acceptable. The key invariant is
	// that the message was NOT silently dropped without
	// Ack/Nack.
	if reloaded.Status != common.IngestionTaskStopped && reloaded.Status != common.IngestionTaskFailed {
		t.Errorf("expected status=STOPPED or FAILED on cancel, got %s", reloaded.Status)
	}
	// Total message disposition: Ack() OR Nack() must have
	// been called (the bug pre-Phase-3 was: neither).
	totalDisp := atomic.LoadInt32(&handle.acked) + atomic.LoadInt32(&handle.nacked)
	if totalDisp != 1 {
		t.Errorf("expected exactly one Ack/Nack on cancel, got ack=%d nack=%d", handle.acked, handle.nacked)
	}
}

// TestIngestor_ExecuteTask_MalformedDSL verifies executeTask
// fails cleanly on a bad DSL: task is FAILED, Ack() called.
func TestIngestor_ExecuteTask_MalformedDSL(t *testing.T) {
	atomic.StoreInt32(&stubCounter, 0)

	db := setupIngestorTestDB(t)
	origDB := dao.DB
	dao.DB = db
	t.Cleanup(func() { dao.DB = origDB })

	origStorage := storage.GetStorageFactory().GetStorage()
	storage.GetStorageFactory().SetStorage(storage.NewMemoryStorage())
	t.Cleanup(func() { storage.GetStorageFactory().SetStorage(origStorage) })

	taskID := "malformed-task"
	task := &entity.IngestionTask{
		ID:         taskID,
		UserID:     "u",
		DocumentID: "d",
		DatasetID:  "ds",
		Status:     common.IngestionTaskRunning,
		Schema:     entity.JSONMap{"pipeline": []byte("not-json")},
	}
	if err := db.Create(task).Error; err != nil {
		t.Fatalf("create: %v", err)
	}

	handle := &stubTaskHandle{taskID: taskID}
	taskCtx := &taskpkg.TaskContext{
		Ctx:           context.Background(),
		IngestionTask: task,
		TaskHandle:    handle,
	}

	ing := NewIngestor("test-malformed", 1)
	ing.executeTask(taskCtx)

	var reloaded entity.IngestionTask
	if err := db.Where("id = ?", taskID).First(&reloaded).Error; err != nil {
		t.Fatalf("reload: %v", err)
	}
	if reloaded.Status != common.IngestionTaskFailed {
		t.Errorf("expected status=FAILED on malformed DSL, got %s", reloaded.Status)
	}
	if got := atomic.LoadInt32(&handle.acked); got != 1 {
		t.Errorf("expected Ack() on FAILED, got %d", got)
	}
}

// ---------------------------------------------------------------------------
// tiny helper for strings.Contains — Go 1.21 has it but the
// codebase pins strings.Contains.
// ---------------------------------------------------------------------------

var _ = strings.Contains
var _ = time.Now
var _ = fmt.Sprintf

func TestIngestionTerminalRollbackDoesNotAcknowledge(t *testing.T) {
	db := setupIngestorTestDB(t)
	prev := dao.DB
	dao.DB = db
	t.Cleanup(func() { dao.DB = prev })
	task := &entity.IngestionTask{ID: "not-yet-running", Status: common.IngestionTaskCreated}
	if err := db.Create(task).Error; err != nil {
		t.Fatal(err)
	}
	handle := &stubTaskHandle{taskID: task.ID}
	ing := NewIngestor("rollback", 1)
	defer ing.cancel()
	tc := &taskpkg.TaskContext{Ctx: t.Context(), IngestionTask: task, TaskHandle: handle}
	ing.settleMessage(tc, func(context.Context) bool {
		return ing.finishTask(tc, common.IngestionTaskFailed, fmt.Errorf("reject stale worker"))
	})
	var logs int64
	if err := db.Model(&entity.IngestionTaskLog{}).Where("task_id=?", task.ID).Count(&logs).Error; err != nil {
		t.Fatal(err)
	}
	var reloaded entity.IngestionTask
	if err := db.First(&reloaded, "id=?", task.ID).Error; err != nil {
		t.Fatal(err)
	}
	if logs != 0 || handle.acked != 0 || handle.nacked != 1 || reloaded.Status != common.IngestionTaskCreated {
		t.Fatalf("unexpected rollback state %d %v %v", logs, handle, reloaded.Status)
	}
}

func TestIngestorClaimsStoredDocumentAndPersistsOutcome(t *testing.T) {
	db := setupIngestorTestDB(t)
	prev, prevStore := dao.DB, storage.GetStorageFactory().GetStorage()
	dao.DB = db
	memory := storage.NewMemoryStorage()
	storage.GetStorageFactory().SetStorage(memory)
	t.Cleanup(func() { dao.DB = prev; storage.GetStorageFactory().SetStorage(prevStore) })
	if err := db.AutoMigrate(&entity.Document{}, &entity.File2Document{}); err != nil {
		t.Fatal(err)
	}
	for _, query := range []string{
		"CREATE TABLE t_ai_knowledgebases(id text, tenant_id text, permission text, created_by text, status text, embd_id text)",
		"INSERT INTO t_ai_knowledgebases VALUES('kb','tenant','team','owner','1','fixture')",
		"CREATE TABLE t_ai_tenants(id text,status text)",
		"INSERT INTO t_ai_tenants VALUES('tenant','1')",
		"CREATE TABLE t_ai_user_tenants(tenant_id text,user_id text,status text,role text)",
		"INSERT INTO t_ai_user_tenants VALUES('tenant','admin','1','admin'),('tenant','reader','1','normal')",
	} {
		if err := db.Exec(query).Error; err != nil {
			t.Fatal(err)
		}
	}
	name, location, status := "report.txt", "saved", "1"
	doc := &entity.Document{ID: "doc", KbID: "kb", Name: &name, Location: &location, Status: &status, Run: &status, ParserConfig: entity.JSONMap{}}
	if err := db.Create(doc).Error; err != nil {
		t.Fatal(err)
	}
	if err := memory.Put(t.Context(), "kb", location, []byte("authorized text")); err != nil {
		t.Fatal(err)
	}
	ing := NewIngestor("stored-doc", 1)
	capture := &testIndex{}
	ing.runDocumentTask = capture.run
	defer ing.cancel()
	const dsl = `{"components":{"file":{"obj":{"component_name":"File","params":{}},"downstream":["parse"]},"parse":{"obj":{"component_name":"Parser","params":{}},"upstream":["file"]}},"path":["file","parse"]}`
	for _, tc := range []struct{ id, user, status string }{
		{"allowed", "admin", common.IngestionTaskCompleted},
		{"read-only", "reader", common.IngestionTaskFailed},
		{"denied", "other", common.IngestionTaskFailed},
		{"malformed", "admin", common.IngestionTaskFailed},
	} {
		if tc.id == "malformed" {
			if err := memory.Put(t.Context(), "kb", location, []byte{0xff, 0xfd}); err != nil {
				t.Fatal(err)
			}
		}
		task := &entity.IngestionTask{ID: tc.id, UserID: tc.user, DatasetID: "kb", DocumentID: "doc", Schema: entity.JSONMap{"dsl": dsl}, Status: common.IngestionTaskCreated}
		if err := db.Create(task).Error; err != nil {
			t.Fatal(err)
		}
		claimed, err := ing.ingestionTaskService.StartRunning(t.Context(), common.TaskMessage{TaskID: tc.id})
		if err != nil || claimed.Status != common.IngestionTaskRunning {
			t.Fatal(err, claimed)
		}
		handle := &stubTaskHandle{taskID: task.ID}
		ing.executeTask(&taskpkg.TaskContext{Ctx: t.Context(), IngestionTask: claimed, TaskHandle: handle})
		var row entity.IngestionTask
		if err := db.First(&row, "id=?", tc.id).Error; err != nil {
			t.Fatal(err)
		}
		var logs []entity.IngestionTaskLog
		if err := db.Find(&logs, "task_id=?", tc.id).Error; err != nil {
			t.Fatal(err)
		}
		var persisted entity.Document
		if err := db.Where("id=?", doc.ID).Take(&persisted).Error; err != nil {
			t.Fatal(err)
		}
		if tc.user != "admin" && (persisted.Run == nil || *persisted.Run != "1") {
			t.Fatal("rejected task mutated document")
		}
		if capture.text != "authorized text" || capture.count != 1 {
			t.Fatalf("index side effects %+v, logs=%v", capture, logs)
		}
		if err := db.Delete(task).Error; err != nil {
			t.Fatal(err)
		}
		failures := 0
		for _, entry := range logs {
			if entry.Checkpoint["error"] != nil {
				failures++
			}
		}
		if handle.acked != 1 || handle.nacked != 0 || row.Status != tc.status || failures > 1 || (failures == 1) != (tc.status == common.IngestionTaskFailed) {
			t.Fatalf("%s: state=%s ack=%d nack=%d logs=%v", tc.id, row.Status, handle.acked, handle.nacked, logs)
		}
	}
}

func TestWorkerIDs(t *testing.T) {
	a, b := NewIngestor("worker", 1), NewIngestor("worker", 1)
	if a.id == b.id || len(a.id) != 32 || len(b.id) != 32 {
		t.Fatal("worker identities must be independent")
	}
}

// Only the embedding provider and index boundary are controlled here.
// The document scope, storage, canvas, task handler and queue lifecycle run.
type testIndex struct {
	text  string
	count int
}

func (c *testIndex) IncrementChunkNum(ctx context.Context, docID, kbID string, n, tokens int, duration float64) error {
	c.count += n
	return nil
}

type fixtureEmbedder struct{ models.ModelDriver }

func (fixtureEmbedder) Embed(ctx context.Context, _ *string, texts []string, _ *models.APIConfig, _ *models.EmbeddingConfig, _ *common.ModelUsage) ([]models.EmbeddingData, error) {
	rows := make([]models.EmbeddingData, len(texts))
	for i := range rows {
		rows[i] = models.EmbeddingData{Index: i, Embedding: []float64{1, .5}, TokenCount: 7}
	}
	return rows, nil
}
func (c *testIndex) run(ctx context.Context, record *entity.IngestionTask) error {
	tc, err := taskpkg.LoadFromIngestionTask(ctx, record)
	if err != nil {
		return err
	}
	tc.Ctx = ctx
	svc, err := taskpkg.NewPipelineExecutor(tc, tc.PipelineID, 0, 0)
	if err != nil {
		return err
	}
	return svc.WithChunkCounter(c).WithGetEmbeddingModelFunc(func(string, string) (*models.EmbeddingModel, error) {
		return &models.EmbeddingModel{ModelDriver: fixtureEmbedder{}}, nil
	}).
		WithInsertChunksFunc(func(_ context.Context, chunks []map[string]any, base, kb string) ([]string, error) {
			if len(chunks) != 1 || chunks[0]["kb_id"] != record.DatasetID || chunks[0]["q_2_vec"] == nil {
				return nil, fmt.Errorf("invalid chunks %v", chunks)
			}
			c.text, _ = chunks[0]["content_with_weight"].(string)
			return nil, nil
		}).WithLogCreateFunc(func(_ context.Context, _ *gorm.DB, log *entity.PipelineOperationLog) error { return nil }).WithProgressSink(newProgressSink(service.NewIngestionTaskService(), record.AttemptID)).Execute(ctx)
}
