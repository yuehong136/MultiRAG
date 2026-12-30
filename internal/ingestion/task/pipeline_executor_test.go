package task

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"maps"
	"reflect"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/glebarez/sqlite"
	"gorm.io/gorm"
	"gorm.io/gorm/logger"

	"multirag/internal/dao"
	"multirag/internal/entity"
	"multirag/internal/entity/models"
	pipelinepkg "multirag/internal/ingestion/pipeline"
	"multirag/internal/ingestion/task/indexdoc"
	docsvc "multirag/internal/service/document"
)

// =============================================================================
// Test helpers
// =============================================================================

func strPtr(s string) *string { return &s }

func makeTaskCtx() *TaskContext {
	return &TaskContext{
		IngestionTask: &entity.IngestionTask{
			ID:         "task-1",
			DocumentID: "doc-1",
		},
		TaskType: "dataflow",
		Doc: entity.Document{
			ID:     "doc-1",
			KbID:   "kb-1",
			Name:   strPtr("test-doc.pdf"),
			Suffix: ".pdf",
			Type:   "pdf",
		},
		KB: entity.Knowledgebase{
			ID:       "kb-1",
			TenantID: "tenant-1",
			EmbdID:   "embd-1",
		},
		Tenant: entity.Tenant{
			ID: "tenant-1",
		},
		ProgressFunc: func(prog float64, msg string) {},
	}
}

func setupPipelineExecutorTestDB(t *testing.T) func() {
	t.Helper()
	db, err := gorm.Open(sqlite.Open(":memory:"), &gorm.Config{Logger: logger.Default.LogMode(logger.Silent)})
	if err != nil {
		t.Fatalf("open sqlite: %v", err)
	}
	if err := db.AutoMigrate(&entity.UserCanvas{}, &entity.PipelineOperationLog{}); err != nil {
		t.Fatalf("auto-migrate sqlite: %v", err)
	}
	origDB := dao.DB
	dao.DB = db
	return func() { dao.DB = origDB }
}

func mustNewPipelineExecutor(t *testing.T, taskCtx *TaskContext, dataflowID string, embeddingBatchSize int, docBulkSize int) *PipelineExecutor {
	t.Helper()
	svc, err := NewPipelineExecutor(taskCtx, dataflowID, embeddingBatchSize, docBulkSize)
	if err != nil {
		t.Fatalf("NewPipelineExecutor: %v", err)
	}
	return svc
}

func TestPipelineExecutor_DefaultLoadDSL_UsesUserCanvas(t *testing.T) {
	cleanup := setupPipelineExecutorTestDB(t)
	defer cleanup()

	dslMap := entity.JSONMap{"dsl": map[string]any{"graph": map[string]any{"nodes": []any{}, "edges": []any{}}}}
	if err := dao.NewUserCanvasDAO().Create(t.Context(), dao.DB, &entity.UserCanvas{ID: "canvas-1", UserID: "tenant-1", Permission: "me", CanvasCategory: "dataflow_canvas", DSL: dslMap}); err != nil {
		t.Fatalf("create user canvas: %v", err)
	}

	ctx := makeTaskCtx()
	svc := mustNewPipelineExecutor(t, ctx, "canvas-1", 0, 0)
	gotDSL, correctedID, err := svc.loadDSLFunc(context.Background(), "canvas-1")
	if err != nil {
		t.Fatalf("loadDSLFunc: %v", err)
	}
	if correctedID != "canvas-1" {
		t.Fatalf("correctedID = %q, want canvas-1", correctedID)
	}
	var decoded map[string]any
	if err := json.Unmarshal([]byte(gotDSL), &decoded); err != nil {
		t.Fatalf("unmarshal dsl: %v", err)
	}
	if _, ok := decoded["dsl"].(map[string]any); !ok {
		t.Fatalf("decoded dsl = %v, want top-level dsl map", decoded)
	}
}

func TestPipelineExecutor_DefaultLoadDSL_UsesPipelineOperationLog(t *testing.T) {
	cleanup := setupPipelineExecutorTestDB(t)
	defer cleanup()

	pipelineID := "canvas-2"
	if err := dao.NewPipelineOperationLogDAO().Create(t.Context(), dao.DB, &entity.PipelineOperationLog{
		ID:              "log-1",
		DocumentID:      "doc-1",
		TenantID:        "tenant-1",
		KbID:            "kb-1",
		PipelineID:      &pipelineID,
		ParserID:        "naive",
		DocumentName:    "sample.pdf",
		DocumentSuffix:  ".pdf",
		DocumentType:    "pdf",
		SourceFrom:      "local",
		TaskType:        "parse",
		OperationStatus: "done",
		DSL:             entity.JSONMap{"dsl": map[string]any{"graph": map[string]any{"nodes": []any{}, "edges": []any{}}}},
	}); err != nil {
		t.Fatalf("create pipeline log: %v", err)
	}

	ctx := makeTaskCtx()
	ctx.TaskType = "replay" // Not starting with "dataflow" to use PipelineOperationLog
	svc := mustNewPipelineExecutor(t, ctx, "log-1", 0, 0)
	gotDSL, correctedID, err := svc.loadDSLFunc(context.Background(), "log-1")
	if err != nil {
		t.Fatalf("loadDSLFunc: %v", err)
	}
	if correctedID != pipelineID {
		t.Fatalf("correctedID = %q, want %q", correctedID, pipelineID)
	}
	var decoded map[string]any
	if err := json.Unmarshal([]byte(gotDSL), &decoded); err != nil {
		t.Fatalf("unmarshal dsl: %v", err)
	}
	if _, ok := decoded["dsl"].(map[string]any); !ok {
		t.Fatalf("decoded dsl = %v, want top-level dsl map", decoded)
	}
}

// =============================================================================
// NewPipelineExecutor — constructor
// =============================================================================

func TestNewPipelineExecutor_Basic(t *testing.T) {
	svc, err := NewPipelineExecutor(makeTaskCtx(), "flow-1", 0, 0)
	if err != nil {
		t.Fatalf("NewPipelineExecutor: %v", err)
	}
	if svc == nil {
		t.Fatal("NewPipelineExecutor returned nil")
	}
	if svc.taskCtx == nil {
		t.Error("taskCtx should not be nil")
	}
	if svc.docSvc == nil || svc.chunkCounter == nil || svc.indexWriter == nil || svc.logCreateFunc == nil || svc.getEmbeddingModelFunc == nil || svc.loadDSLFunc == nil || svc.runPipelineFunc == nil {
		t.Fatal("expected production dependencies to be fully initialized")
	}
}

func TestNewPipelineExecutor_RejectsNilTaskContext(t *testing.T) {
	_, err := NewPipelineExecutor(nil, "flow-1", 0, 0)
	if err == nil {
		t.Fatal("expected error for nil task context")
	}
}

func TestNewPipelineExecutor_RejectsEmptyDataflowID(t *testing.T) {
	_, err := NewPipelineExecutor(makeTaskCtx(), "", 0, 0)
	if err == nil {
		t.Fatal("expected error for empty dataflow id")
	}
}

func TestNewPipelineExecutor_RejectsIncompleteTaskContext(t *testing.T) {
	tests := []struct {
		name   string
		mutate func(*TaskContext)
	}{
		{name: "missing doc id", mutate: func(ctx *TaskContext) { ctx.Doc.ID = "" }},
		{name: "preview sentinel", mutate: func(ctx *TaskContext) {
			ctx.Doc.ID = CanvasDebugDocID
			ctx.IngestionTask.DocumentID = CanvasDebugDocID
		}},
		{name: "preview task on real document", mutate: func(ctx *TaskContext) { ctx.IngestionTask.DocumentID = CanvasDebugDocID }},
		{name: "wrong task document", mutate: func(ctx *TaskContext) { ctx.IngestionTask.DocumentID = "another-doc" }},
		{name: "missing kb id", mutate: func(ctx *TaskContext) { ctx.Doc.KbID = "" }},
		{name: "missing doc name", mutate: func(ctx *TaskContext) { ctx.Doc.Name = nil }},
		{name: "missing knowledgebase id", mutate: func(ctx *TaskContext) { ctx.KB.ID = "" }},
		{name: "missing embedding model id", mutate: func(ctx *TaskContext) { ctx.KB.EmbdID = "" }},
		{name: "missing tenant id", mutate: func(ctx *TaskContext) { ctx.Tenant.ID = "" }},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			ctx := makeTaskCtx()
			tt.mutate(ctx)
			_, err := NewPipelineExecutor(ctx, "flow-1", 0, 0)
			if err == nil {
				t.Fatal("expected validation error")
			}
		})
	}
}

func TestPipelineExecutorRejectsPreviewBeforeReadingDSL(t *testing.T) {
	task := makeTaskCtx()
	svc := mustNewPipelineExecutor(t, task, "flow-1", 0, 0)
	svc.loadDSLFunc = func(context.Context, string) (string, string, error) {
		t.Fatal("preview reached the document pipeline")
		return "", "", nil
	}
	task.Doc.ID, task.IngestionTask.DocumentID = CanvasDebugDocID, CanvasDebugDocID
	if err := svc.Execute(t.Context()); err == nil {
		t.Fatal("preview reported a successful document run")
	}
}

func TestNewPipelineExecutor_CustomBatchSizes(t *testing.T) {
	svc := mustNewPipelineExecutor(t, makeTaskCtx(), "flow-1", 64, 128)
	if svc.embeddingBatchSize != 64 {
		t.Errorf("embeddingBatchSize = %d, want 64", svc.embeddingBatchSize)
	}
	if svc.docBulkSize != 128 {
		t.Errorf("docBulkSize = %d, want 128", svc.docBulkSize)
	}
}

func TestNewPipelineExecutor_WithProgressFunc(t *testing.T) {
	svc := mustNewPipelineExecutor(t, makeTaskCtx(), "flow-1", 0, 0).WithProgressFunc(func(prog float64, msg string) {})
	if svc.progressFunc == nil {
		t.Error("progressFunc should be set via WithProgressFunc")
	}
}

func TestNewPipelineExecutor_DataflowID(t *testing.T) {
	svc := mustNewPipelineExecutor(t, makeTaskCtx(), "my-flow-id", 0, 0)
	if svc.dataflowID != "my-flow-id" {
		t.Errorf("dataflowID = %q, want %q", svc.dataflowID, "my-flow-id")
	}
}

func TestKB_Doc_Tenant_Accessors(t *testing.T) {
	svc := mustNewPipelineExecutor(t, makeTaskCtx(), "flow-1", 0, 0)
	if svc.KB().ID != "kb-1" {
		t.Errorf("KB().ID = %q, want \"kb-1\"", svc.KB().ID)
	}
	if svc.Doc().ID != "doc-1" {
		t.Errorf("Doc().ID = %q, want \"doc-1\"", svc.Doc().ID)
	}
	if svc.Tenant().ID != "tenant-1" {
		t.Errorf("Tenant().ID = %q, want \"tenant-1\"", svc.Tenant().ID)
	}
}

// =============================================================================
// processChunks
// =============================================================================

func TestPipelineExecutor_ProcessChunks_WrapsProcessChunksForPipeline(t *testing.T) {
	svc := mustNewPipelineExecutor(t, makeTaskCtx(), "flow-1", 0, 0)
	chunks := []map[string]any{{"text": "hello world"}}
	meta, err := svc.processChunks(chunks)
	if err != nil {
		t.Fatal(err)
	}

	// Verify the wrapper method works correctly and chunks are processed
	if chunks[0]["doc_id"] != "doc-1" {
		t.Errorf("doc_id = %q, want \"doc-1\"", chunks[0]["doc_id"])
	}
	if meta != nil {
		// No need to verify the detailed content of meta as indexdoc.ProcessChunksForPipeline already has comprehensive tests
	}
}

// =============================================================================
// embedChunks — Python: _embed_chunks (line 247)
// =============================================================================

func TestEmbedChunks_Success(t *testing.T) {
	stub := &stubDriver{}
	svc := mustNewPipelineExecutor(t, makeTaskCtx(), "flow-1", 0, 0).WithGetEmbeddingModelFunc(
		func(tenantID, embdID string) (*models.EmbeddingModel, error) {
			return makeTestEmbeddingModel(stub, 100), nil
		},
	)
	chunks := []map[string]any{
		{"text": "hello"},
		{"text": "world"},
	}
	result, tc, err := svc.embedChunks(context.Background(), chunks, 5)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if len(result) != 2 {
		t.Fatalf("len = %d, want 2", len(result))
	}
	// vectors should be attached (q_*_vec keys)
	if result[0]["q_2_vec"] == nil {
		t.Errorf("expected q_2_vec in chunk[0], got keys: %v", slices.Sorted(maps.Keys(result[0])))
	}
	// token consumption should include initial + new tokens
	if tc < 5 {
		t.Errorf("token consumption should be at least the initial 5, got %d", tc)
	}
}

func TestEmbedChunks_EmptyChunks(t *testing.T) {
	svc := mustNewPipelineExecutor(t, makeTaskCtx(), "flow-1", 0, 0)
	result, _, err := svc.embedChunks(context.Background(), nil, 0)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if result != nil {
		t.Errorf("expected nil for empty chunks, got %v", result)
	}
}

func TestEmbedChunks_ModelError(t *testing.T) {
	svc := mustNewPipelineExecutor(t, makeTaskCtx(), "flow-1", 0, 0).WithGetEmbeddingModelFunc(
		func(tenantID, embdID string) (*models.EmbeddingModel, error) {
			return nil, errors.New("model not found")
		},
	)
	chunks := []map[string]any{{"text": "hello"}}
	result, tc, err := svc.embedChunks(context.Background(), chunks, 10)
	if err == nil {
		t.Fatal("expected error on model error")
	}
	if !strings.Contains(err.Error(), "model not found") {
		t.Errorf("expected error containing 'model not found', got %v", err)
	}
	if result != nil {
		t.Errorf("expected nil result on model error, got %v", result)
	}
	if tc != 10 {
		t.Errorf("token consumption should be preserved on error, got %d", tc)
	}
}

// =============================================================================
// progress
// =============================================================================

func TestProgress_CallsCallback(t *testing.T) {
	var called bool
	var lastProg float64
	var lastMsg string

	svc := mustNewPipelineExecutor(t, makeTaskCtx(), "flow-1", 0, 0)
	svc.WithProgressFunc(func(prog float64, msg string) {
		called = true
		lastProg = prog
		lastMsg = msg
	})
	svc.progress(0.82, "Start to embedding...")

	if !called {
		t.Error("progress callback was not called")
	}
	if lastProg != 0.82 {
		t.Errorf("prog = %f, want 0.82", lastProg)
	}
	if lastMsg != "Start to embedding..." {
		t.Errorf("msg = %q, want \"Start to embedding...\"", lastMsg)
	}
}

func TestProgress_NilCallbackDoesNotPanic(t *testing.T) {
	svc := mustNewPipelineExecutor(t, makeTaskCtx(), "flow-1", 0, 0)
	svc.progress(0.5, "test")
}

// =============================================================================
// insertChunks
// =============================================================================

func TestInsertChunks_EmptyChunks(t *testing.T) {
	svc := mustNewPipelineExecutor(t, makeTaskCtx(), "flow-1", 0, 0).WithInsertChunksFunc(
		func(ctx context.Context, chunks []map[string]any, baseName, datasetID string) ([]string, error) {
			return nil, nil
		},
	)
	err := svc.insertChunks(context.Background(), nil)
	if err != nil {
		t.Errorf("expected no error for nil chunks, got %v", err)
	}
}

func TestInsertChunks_BaseNameAndDatasetID(t *testing.T) {
	var capturedBaseName, capturedDatasetID string
	svc := mustNewPipelineExecutor(t, makeTaskCtx(), "flow-1", 0, 0).WithInsertChunksFunc(
		func(ctx context.Context, chunks []map[string]any, baseName, datasetID string) ([]string, error) {
			capturedBaseName = baseName
			capturedDatasetID = datasetID
			return nil, nil
		},
	)
	chunks := []map[string]any{{"text": "hello"}}
	err := svc.insertChunks(context.Background(), chunks)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if capturedBaseName != "multirag_tenant-1" {
		t.Errorf("baseName = %q, want \"multirag_tenant-1\"", capturedBaseName)
	}
	if capturedDatasetID != "kb-1" {
		t.Errorf("datasetID = %q, want \"kb-1\"", capturedDatasetID)
	}
}

// =============================================================================
// updateDocumentMetadata
// =============================================================================

func TestUpdateDocumentMetadata_EmptyMetadata(t *testing.T) {
	svc := mustNewPipelineExecutor(t, makeTaskCtx(), "flow-1", 0, 0).WithDocService(&stubDocService{})
	err := svc.updateDocumentMetadata("doc-1", nil)
	if err != nil {
		t.Errorf("empty metadata should not error, got %v", err)
	}
}

func TestUpdateDocumentMetadata_MergesNewKeys(t *testing.T) {
	mds := &stubDocService{metaData: map[string]any{"existing": "old"}}
	svc := mustNewPipelineExecutor(t, makeTaskCtx(), "flow-1", 0, 0).WithDocService(mds)
	err := svc.updateDocumentMetadata("doc-1", map[string]any{"new_key": "value"})
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if mds.metaData["existing"] != "old" {
		t.Errorf("existing key should be preserved: got %q", mds.metaData["existing"])
	}
	if mds.metaData["new_key"] != "value" {
		t.Errorf("new_key = %q, want \"value\"", mds.metaData["new_key"])
	}
}

func TestUpdateDocumentMetadata_PreservesExistingKey(t *testing.T) {
	mds := &stubDocService{metaData: map[string]any{"author": "Alice"}}
	svc := mustNewPipelineExecutor(t, makeTaskCtx(), "flow-1", 0, 0).WithDocService(mds)
	err := svc.updateDocumentMetadata("doc-1", map[string]any{"author": "Bob"})
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if mds.metaData["author"] != "Alice" {
		t.Errorf("existing key should NOT be overwritten: got %q", mds.metaData["author"])
	}
}

// =============================================================================
// recordPipelineLog
// =============================================================================

func TestRecordPipelineLog(t *testing.T) {
	ctx, tx := t.Context(), &gorm.DB{}
	failed := errors.New("log not written")
	calls := 0
	svc := mustNewPipelineExecutor(t, makeTaskCtx(), "flow-1", 0, 0).WithLogCreateFunc(
		func(bound context.Context, db *gorm.DB, log *entity.PipelineOperationLog) error {
			calls++
			if bound != ctx || db != tx || log.DocumentID != "doc-1" || log.TenantID != "tenant-1" || log.OperationStatus != "done" {
				t.Fatal("log scope or payload changed")
			}
			expected := entity.JSONMap{"components": map[string]any{}, "fields": []any{map[string]any{"q_2_vector": "keep", "vector": "static"}}}
			if !reflect.DeepEqual(log.DSL, expected) {
				t.Fatalf("execution-only data reached the log: %#v", log.DSL)
			}
			return failed
		},
	)
	if err := svc.recordPipelineLog(ctx, tx, "doc-1", `{"components": {}, "state": "removed", "fields": [{"q_2_vec": [1,2], "q_2_vector":"keep","vector":"static"}]}`, "done"); !errors.Is(err, failed) || calls != 1 {
		t.Fatalf("log failure: %v attempts=%d", err, calls)
	}
	if err := svc.recordPipelineLog(ctx, tx, "doc-1", "invalid", "done"); err == nil || calls != 1 {
		t.Fatal("invalid DSL reached storage")
	}
}

// =============================================================================
// updateDocumentMetadata
// =============================================================================

// incrementChunkNum
// =============================================================================

func TestIncrementChunkNum(t *testing.T) {
	counter := &stubChunkCounter{}
	svc := mustNewPipelineExecutor(t, makeTaskCtx(), "flow-1", 0, 0).
		WithChunkCounter(counter)
	err := svc.incrementChunkNum(t.Context(), "doc-1", "kb-1", 10, 100, 0)
	if err != nil {
		t.Errorf("unexpected error: %v", err)
	}
	if counter.lastDocID != "doc-1" {
		t.Errorf("docID = %q, want \"doc-1\"", counter.lastDocID)
	}
	if counter.lastKbID != "kb-1" {
		t.Errorf("kbID = %q, want \"kb-1\"", counter.lastKbID)
	}
	if counter.lastChunkNum != 10 {
		t.Errorf("chunkNum = %d, want 10", counter.lastChunkNum)
	}
	if counter.lastTokenNum != 100 {
		t.Errorf("tokenNum = %d, want 100", counter.lastTokenNum)
	}
}

func TestIncrementChunkNum_ProcessDuration(t *testing.T) {
	counter := &stubChunkCounter{}
	svc := mustNewPipelineExecutor(t, makeTaskCtx(), "flow-1", 0, 0).
		WithChunkCounter(counter)
	err := svc.incrementChunkNum(t.Context(), "doc-1", "kb-1", 5, 50, 12.5)
	if err != nil {
		t.Errorf("unexpected error: %v", err)
	}
	if counter.lastDuration != 12.5 {
		t.Errorf("duration = %f, want 12.5", counter.lastDuration)
	}
	if counter.lastChunkNum != 5 {
		t.Errorf("chunkNum = %d, want 5", counter.lastChunkNum)
	}
	if counter.lastTokenNum != 50 {
		t.Errorf("tokenNum = %d, want 50", counter.lastTokenNum)
	}
}

// =============================================================================
// RunDataflow — Python: run_dataflow (line 94)
// =============================================================================

func TestRunDataflow_NilOutput(t *testing.T) {
	svc := mustNewPipelineExecutor(t, makeTaskCtx(), "flow-1", 0, 0)
	err := svc.processOutput(context.Background(), time.Now(), nil)
	if err == nil {
		t.Error("nil output is not a successful parse")
	}
}

func TestRunDataflow_EmptyOutput(t *testing.T) {
	svc := mustNewPipelineExecutor(t, makeTaskCtx(), "flow-1", 0, 0).WithLogCreateFunc(
		func(_ context.Context, _ *gorm.DB, log *entity.PipelineOperationLog) error { return nil },
	)
	err := svc.processOutput(context.Background(), time.Now(), map[string]any{})
	if err == nil {
		t.Error("missing output is not a successful parse")
	}
}

func TestRunDataflow_NormalizedEmpty(t *testing.T) {
	svc := mustNewPipelineExecutor(t, makeTaskCtx(), "flow-1", 0, 0).WithChunkCounter(&stubChunkCounter{}).WithLogCreateFunc(
		func(_ context.Context, _ *gorm.DB, log *entity.PipelineOperationLog) error { return nil },
	)
	err := svc.processOutput(context.Background(), time.Now(), map[string]any{"markdown": ""})
	if err != nil {
		t.Errorf("expected nil error for empty normalized output, got %v", err)
	}
}

func TestRunDataflow_FullFlow(t *testing.T) {
	stub := &stubDriver{}
	var progressCalls []float64
	var progressMsgs []string
	svc := mustNewPipelineExecutor(t, makeTaskCtx(), "flow-1", 0, 0).
		WithGetEmbeddingModelFunc(func(tenantID, embdID string) (*models.EmbeddingModel, error) {
			return makeTestEmbeddingModel(stub, 100), nil
		}).
		WithInsertChunksFunc(func(ctx context.Context, chunks []map[string]any, baseName, datasetID string) ([]string, error) {
			return nil, nil
		}).
		WithDocService(&stubDocService{}).
		WithLogCreateFunc(func(_ context.Context, _ *gorm.DB, log *entity.PipelineOperationLog) error { return nil }).
		WithChunkCounter(&stubChunkCounter{}).
		WithProgressFunc(func(prog float64, msg string) {
			progressCalls = append(progressCalls, prog)
			progressMsgs = append(progressMsgs, msg)
		})

	output := map[string]any{
		"chunks": []map[string]any{
			{"text": "hello"},
			{"text": "world"},
		},
	}
	err := svc.processOutput(context.Background(), time.Now(), output)
	if err != nil {
		t.Errorf("unexpected error: %v", err)
	}
	if len(progressCalls) < 2 {
		t.Fatalf("expected multiple progress calls, got %v", progressCalls)
	}
	if progressCalls[len(progressCalls)-1] != 1.0 {
		t.Fatalf("final progress = %v, want 1.0", progressCalls[len(progressCalls)-1])
	}
	lastMsg := progressMsgs[len(progressMsgs)-1]
	if !strings.Contains(lastMsg, "Indexing done (") || !strings.Contains(lastMsg, "Task done (") {
		t.Fatalf("final progress msg = %q, want indexing/task timing message", lastMsg)
	}
}

func TestRunDataflow_AlreadyHasVectors(t *testing.T) {
	svc := mustNewPipelineExecutor(t, makeTaskCtx(), "flow-1", 0, 0).
		WithInsertChunksFunc(func(ctx context.Context, chunks []map[string]any, baseName, datasetID string) ([]string, error) {
			return nil, nil
		}).
		WithDocService(&stubDocService{}).
		WithLogCreateFunc(func(_ context.Context, _ *gorm.DB, log *entity.PipelineOperationLog) error { return nil }).
		WithChunkCounter(&stubChunkCounter{}).
		WithProgressFunc(func(prog float64, msg string) {})

	output := map[string]any{
		"chunks": []map[string]any{
			{"text": "hello", "q_2_vec": []float64{0.1, 0.2}},
		},
	}
	err := svc.processOutput(context.Background(), time.Now(), output)
	if err != nil {
		t.Errorf("unexpected error: %v", err)
	}
}

func TestRunDataflow_ContextCanceled(t *testing.T) {
	svc := mustNewPipelineExecutor(t, makeTaskCtx(), "flow-1", 0, 0)
	ctx, cancel := context.WithCancel(context.Background())
	cancel()

	err := svc.processOutput(ctx, time.Now(), map[string]any{
		"chunks": []map[string]any{{"text": "hello"}},
	})
	if err == nil {
		t.Error("expected context canceled error")
	}
}

func TestExtractDataflowPipelinePayload_UnwrapsSingleTerminalOutput(t *testing.T) {
	dsl := `{"dsl":{"components":{"Parser:A":{"downstream":["Tokenizer:B"]},"Tokenizer:B":{"downstream":[]}}}}`
	out := map[string]any{
		"Tokenizer:B": map[string]any{
			"output_format": "chunks",
			"chunks":        []map[string]any{{"text": "hello world"}},
		},
		"state": map[string]any{"Tokenizer:B": map[string]any{"output_format": "chunks"}},
	}

	payload, err := pipelinepkg.ExtractPayload(dsl, out)
	if err != nil {
		t.Fatalf("pipelinepkg.ExtractPayload: %v", err)
	}
	if got := payload["output_format"]; got != "chunks" {
		t.Fatalf("output_format = %v, want chunks", got)
	}
	chunks, ok := payload["chunks"].([]map[string]any)
	if !ok {
		t.Fatalf("chunks = %T, want []map[string]any", payload["chunks"])
	}
	if len(chunks) != 1 || chunks[0]["text"] != "hello world" {
		t.Fatalf("chunks = %v, want single hello world chunk", chunks)
	}
}

func TestExtractDataflowPipelinePayload_ErrorsOnMultipleTerminals(t *testing.T) {
	dsl := `{"dsl":{"components":{"Tokenizer:A":{"downstream":[]},"Tokenizer:B":{"downstream":[]}}}}`
	_, err := pipelinepkg.ExtractPayload(dsl, map[string]any{
		"Tokenizer:A": map[string]any{"output_format": "chunks"},
		"Tokenizer:B": map[string]any{"output_format": "chunks"},
	})
	if err == nil {
		t.Fatal("expected error for multiple terminals")
	}
	if !strings.Contains(err.Error(), "exactly 1 terminal") {
		t.Fatalf("err = %v, want exactly 1 terminal", err)
	}
}

func TestPipelineExecutor_Run_MainFlowWithStubs(t *testing.T) {
	counter := &stubChunkCounter{}
	var runDuration time.Duration
	stub := &stubDriver{}
	logged := false
	inserted := false
	var progressCalls []float64
	var progressMsgs []string

	svc := mustNewPipelineExecutor(t, makeTaskCtx(), "flow-1", 0, 0).
		WithLoadDSLFunc(func(ctx context.Context, dataflowID string) (string, string, error) {
			return `{"nodes":[{"id":"n1"}],"edges":[]}`, "flow-corrected", nil
		}).
		WithRunPipelineFunc(func(ctx context.Context, dsl string) (map[string]any, string, error) {
			started := time.Now()
			time.Sleep(10 * time.Millisecond)
			runDuration = time.Since(started)
			return map[string]any{
				"chunks": []map[string]any{
					{"text": "hello world"},
				},
			}, dsl, nil
		}).
		WithGetEmbeddingModelFunc(func(tenantID, embdID string) (*models.EmbeddingModel, error) {
			return makeTestEmbeddingModel(stub, 100), nil
		}).
		WithInsertChunksFunc(func(ctx context.Context, chunks []map[string]any, baseName, datasetID string) ([]string, error) {
			inserted = true
			return nil, nil
		}).
		WithDocService(&stubDocService{}).
		WithChunkCounter(counter).
		WithProgressFunc(func(prog float64, msg string) {
			progressCalls = append(progressCalls, prog)
			progressMsgs = append(progressMsgs, msg)
		}).
		WithLogCreateFunc(func(_ context.Context, _ *gorm.DB, log *entity.PipelineOperationLog) error {
			logged = true
			if log.PipelineID == nil || *log.PipelineID != "flow-corrected" {
				t.Fatalf("PipelineID = %v, want flow-corrected", log.PipelineID)
			}
			return nil
		})

	err := svc.Execute(context.Background())
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if runDuration <= 0 || counter.lastDuration < runDuration.Seconds() {
		t.Fatalf("process_duration %gs excludes pipeline execution %s", counter.lastDuration, runDuration)
	}
	if !inserted {
		t.Fatal("expected insertChunks to be called")
	}
	if !logged {
		t.Fatal("expected pipeline log to be created")
	}
	if len(progressCalls) == 0 || progressCalls[len(progressCalls)-1] != 1.0 {
		t.Fatalf("expected final progress 1.0, got %v", progressCalls)
	}
	lastMsg := progressMsgs[len(progressMsgs)-1]
	if !strings.Contains(lastMsg, "Indexing done (") || !strings.Contains(lastMsg, "Task done (") {
		t.Fatalf("final progress msg = %q, want indexing/task timing message", lastMsg)
	}
}

func TestEmbedChunks_ReportsIntermediateProgress(t *testing.T) {
	stub := &stubDriver{}
	var progressCalls []float64
	svc := mustNewPipelineExecutor(t, makeTaskCtx(), "flow-1", 1, 0).
		WithGetEmbeddingModelFunc(func(tenantID, embdID string) (*models.EmbeddingModel, error) {
			return makeTestEmbeddingModel(stub, 100), nil
		}).
		WithProgressFunc(func(prog float64, msg string) {
			progressCalls = append(progressCalls, prog)
		})

	chunks := []map[string]any{
		{"text": "hello"},
		{"text": "world"},
	}
	_, _, err := svc.embedChunks(context.Background(), chunks, 0)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if len(progressCalls) < 2 {
		t.Fatalf("expected start and intermediate progress calls, got %v", progressCalls)
	}
}

func TestInsertChunks_ReportsBatchProgress(t *testing.T) {
	var progressCalls []float64
	svc := mustNewPipelineExecutor(t, makeTaskCtx(), "flow-1", 0, 1).
		WithInsertChunksFunc(func(ctx context.Context, chunks []map[string]any, baseName, datasetID string) ([]string, error) {
			time.Sleep(5 * time.Millisecond)
			return nil, nil
		}).
		WithProgressFunc(func(prog float64, msg string) {
			progressCalls = append(progressCalls, prog)
		})

	chunks := []map[string]any{
		{"text": "a"},
		{"text": "b"},
	}
	if err := svc.insertChunks(context.Background(), chunks); err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if len(progressCalls) == 0 {
		t.Fatal("expected indexing progress callbacks")
	}
}

func TestEmbedChunks_ErrorReportsNegativeProgressAndReturnsError(t *testing.T) {
	var progressCalls []float64
	svc := mustNewPipelineExecutor(t, makeTaskCtx(), "flow-1", 1, 0).
		WithGetEmbeddingModelFunc(func(tenantID, embdID string) (*models.EmbeddingModel, error) {
			return nil, errors.New("model unavailable")
		}).
		WithProgressFunc(func(prog float64, msg string) {
			progressCalls = append(progressCalls, prog)
		})

	chunks := []map[string]any{{"text": "hello"}}
	_, _, err := svc.embedChunks(context.Background(), chunks, 0)
	if err == nil {
		t.Fatal("expected error")
	}
	if len(progressCalls) == 0 || progressCalls[len(progressCalls)-1] != -1 {
		t.Fatalf("expected final error progress -1, got %v", progressCalls)
	}
}

// =============================================================================
// Stub implementations for testing
// =============================================================================

type stubDocService struct {
	err       error
	metaData  map[string]any
	lastReq   *docsvc.UpdateDocumentRequest
	lastDocID string
}

type stubChunkCounter struct {
	err          error
	lastDocID    string
	lastKbID     string
	lastChunkNum int
	lastTokenNum int
	lastDuration float64
	callCount    int
}

func (s *stubDocService) UpdateDocument(id string, req *docsvc.UpdateDocumentRequest) error {
	s.lastDocID = id
	s.lastReq = req
	return s.err
}

func (s *stubDocService) GetDocumentMetadataByID(docID string) (map[string]any, error) {
	if s.err != nil {
		return nil, s.err
	}
	if s.metaData == nil {
		return make(map[string]any), nil
	}
	return s.metaData, nil
}

func (s *stubDocService) SetDocumentMetadata(docID string, meta map[string]any) error {
	if s.metaData == nil {
		s.metaData = make(map[string]any)
	}
	for k, v := range meta {
		s.metaData[k] = v
	}
	return s.err
}

func (s *stubChunkCounter) IncrementChunkNum(ctx context.Context, docID, kbID string, chunkNum, tokenConsumption int, duration float64) error {
	s.lastDocID = docID
	s.lastKbID = kbID
	s.lastChunkNum = chunkNum
	s.lastTokenNum = tokenConsumption
	s.lastDuration = duration
	s.callCount++
	return s.err
}

// Compile-time checks
var (
	_ docService   = (*stubDocService)(nil)
	_ chunkCounter = (*stubChunkCounter)(nil)
)

func TestPipelineCanvasOwnershipAndSnapshot(t *testing.T) {
	defer setupPipelineExecutorTestDB(t)()
	task := makeTaskCtx()
	svc := mustNewPipelineExecutor(t, task, "wrong", 0, 0)
	for _, c := range []entity.UserCanvas{
		{ID: "wrong", UserID: task.Tenant.ID, CanvasCategory: "agent_canvas", DSL: entity.JSONMap{}},
		{ID: "foreign", UserID: "other", CanvasCategory: "dataflow_canvas", DSL: entity.JSONMap{}},
	} {
		if err := dao.NewUserCanvasDAO().Create(t.Context(), dao.DB, &c); err != nil {
			t.Fatal(err)
		}
		if _, _, err := svc.loadDSLFunc(t.Context(), c.ID); err == nil {
			t.Fatal("accepted", c.ID)
		}
	}
	task.IngestionTask.Schema = entity.JSONMap{"dsl": `{"components":{}}`}
	if got, id, err := svc.loadDSLFunc(t.Context(), "task-1"); err != nil || id != "task-1" || got != `{"components":{}}` {
		t.Fatal(got, id, err)
	}
	task.IngestionTask.Schema["dsl"] = "bad"
	if _, _, err := svc.loadDSLFunc(t.Context(), "task-1"); err == nil {
		t.Fatal("invalid task snapshot accepted")
	}
}

func TestPipelineTableRowsKeepDistinctIdentityAndMetadataPrecedence(t *testing.T) {
	counter := &stubChunkCounter{}
	documents := &stubDocService{metaData: map[string]any{"owner": "manual"}}
	task := makeTaskCtx()
	task.Doc.Name = strPtr("records.csv")
	var indexed []map[string]any
	svc := mustNewPipelineExecutor(t, task, "flow-1", 0, 0).
		WithDocService(documents).WithChunkCounter(counter).
		WithInsertChunksFunc(func(_ context.Context, chunks []map[string]any, _ string, _ string) ([]string, error) {
			indexed = append(indexed, chunks...)
			return nil, nil
		})
	svc.spreadsheet = map[string]any{"column_mode": "auto", "column_roles": map[string]any{"internal": "indexing"}}
	rows := []map[string]any{}
	for _, key := range []string{"0:1", "0:2", "1:1"} {
		rows = append(rows, map[string]any{"text": "same", "id": "client-choice", "q_2_vec": []float64{0.1, 0.2}, "__table_row_key__": key, "chunk_data": map[string]any{"internal": "skip", "visible": key, "owner": "row", "summary": "row", "zero": 0, "boolean": false}, "metadata": map[string]any{"summary": "extracted"}})
	}
	if err := svc.processOutput(t.Context(), time.Now(), map[string]any{"chunks": rows}); err != nil {
		t.Fatal(err)
	}
	if counter.lastChunkNum != 3 || len(indexed) != 3 {
		t.Fatal(counter.lastChunkNum, indexed)
	}
	seen := map[any]bool{}
	for _, row := range indexed {
		if seen[row["id"]] || row["id"] == "client-choice" || row["__table_row_key__"] != nil || row["chunk_data"] == nil {
			t.Fatal(row)
		}
		seen[row["id"]] = true
	}
	got := documents.metaData
	if got["owner"] != "manual" || got["internal"] != nil || !reflect.DeepEqual(got["visible"], []any{"0:1", "0:2", "1:1"}) || !reflect.DeepEqual(got["zero"], []any{0}) || !reflect.DeepEqual(got["boolean"], []any{false}) || !strings.Contains(fmt.Sprint(got["summary"]), "extracted") {
		t.Fatal(got)
	}
}

func TestPipelineQueuedRunRejectsChangedParametersAndDefinition(t *testing.T) {
	defer setupPipelineExecutorTestDB(t)()
	task := makeTaskCtx()
	task.Doc.ParserConfig = entity.JSONMap{"Parser": map[string]any{"pdf": map[string]any{"remove_toc": false}}}
	dsl := entity.JSONMap{"components": map[string]any{"saved": true}}
	if err := dao.NewUserCanvasDAO().Create(t.Context(), dao.DB, &entity.UserCanvas{ID: "owned", UserID: task.Tenant.ID, CanvasCategory: "dataflow_canvas", DSL: dsl}); err != nil {
		t.Fatal(err)
	}
	svc := mustNewPipelineExecutor(t, task, "owned", 0, 0)
	load := func(id string, valid bool) {
		t.Helper()
		_, _, err := svc.loadDSLFunc(t.Context(), id)
		if valid != (err == nil) {
			t.Fatalf("load %s want valid=%v err=%v", id, valid, err)
		}
	}
	digest, err := docsvc.IngestionBindingDigest(&task.Doc, "owned", dsl)
	if err != nil {
		t.Fatal(err)
	}
	task.IngestionTask.Schema = entity.JSONMap{"pipeline_id": "owned", "binding_digest": digest}
	load("owned", true)
	original := task.Doc.ParserConfig
	task.Doc.ParserConfig = entity.JSONMap{"Parser": map[string]any{"pdf": map[string]any{"remove_toc": true}}}
	load("owned", false)
	task.Doc.ParserConfig = original
	task.Doc.Name = strPtr("replacement.pdf")
	load("owned", false)
	task.Doc.Name = strPtr("test-doc.pdf")
	if err := dao.DB.Model(&entity.UserCanvas{}).Where("id=?", "owned").Update("dsl", entity.JSONMap{"components": map[string]any{}}).Error; err != nil {
		t.Fatal(err)
	}
	load("owned", false)
	digest, err = docsvc.IngestionBindingDigest(&task.Doc, "", nil)
	if err != nil {
		t.Fatal(err)
	}
	task.IngestionTask.Schema = entity.JSONMap{"parser_id": "naive", "dsl": dsl, "binding_digest": digest}
	load("task-1", true)
	task.Doc.ParserConfig = entity.JSONMap{}
	load("task-1", false)
	delete(task.IngestionTask.Schema, "binding_digest")
	load("task-1", true)
}

func TestPipelineTagObjectAndItemFailure(t *testing.T) {
	for _, failed := range []bool{false, true} {
		var indexed bool
		svc := mustNewPipelineExecutor(t, makeTaskCtx(), "flow-1", 0, 0).
			WithInsertChunksFunc(func(ctx context.Context, chunks []map[string]any, baseName, datasetID string) ([]string, error) {
				indexed = true
				tags, err := json.Marshal(chunks[0]["tag_feas"])
				if err != nil || string(tags) != `{"fruit":2}` || chunks[0]["content_with_weight"] != "apple" {
					t.Fatal(chunks, err)
				}
				if failed {
					return []string{"rejected"}, nil
				}
				return nil, nil
			}).
			WithDocService(&stubDocService{}).
			WithLogCreateFunc(func(_ context.Context, _ *gorm.DB, log *entity.PipelineOperationLog) error { return nil }).
			WithChunkCounter(&stubChunkCounter{}).
			WithProgressFunc(func(prog float64, msg string) {})
		output := map[string]any{"chunks": []map[string]any{{"text": "apple", "tag_feas": map[string]int{"fruit": 2}, "q_2_vec": []float64{.1, .2}}}}
		err := svc.processOutput(t.Context(), time.Now(), output)
		if !indexed || (err != nil) != failed || (failed && !strings.Contains(err.Error(), "failed to index 1 chunks")) {
			t.Fatal(indexed, failed, err)
		}
	}
}

func TestRunDataflowCountsDistinctStoredIDs(t *testing.T) {
	counter := &stubChunkCounter{}
	var stored []string
	completed := 0
	svc := mustNewPipelineExecutor(t, makeTaskCtx(), "flow-1", 2, 2).
		WithInsertChunksFunc(func(ctx context.Context, chunks []map[string]any, baseName, datasetID string) ([]string, error) {
			for _, chunk := range chunks {
				if chunk["id"] == "untrusted" || chunk["id"] == "" {
					t.Fatal("untrusted ID persisted")
				}
				stored = append(stored, chunk["content_with_weight"].(string))
			}
			return nil, nil
		}).
		WithDocService(&stubDocService{}).
		WithChunkCounter(counter).
		WithProgressFunc(func(progress float64, _ string) {
			if progress == 1 {
				completed++
				if len(stored) != 3 || counter.callCount != 1 || counter.lastChunkNum != len(stored) || counter.lastTokenNum != 17 {
					t.Fatal("completion before accounting and indexing")
				}
			}
		})
	var input []map[string]any
	for _, text := range []string{"x", "y", "x", "z", "y"} {
		input = append(input, map[string]any{"id": "untrusted", "text": text, "q_2_vec": []float64{1, 2}})
	}
	if err := svc.processOutput(t.Context(), time.Now(), map[string]any{"chunks": input, indexdoc.EmbeddingTokenConsumptionKey: 17}); err != nil {
		t.Fatal(err)
	}
	if completed != 1 || !reflect.DeepEqual(stored, []string{"x", "y", "z"}) || counter.callCount != 1 || counter.lastChunkNum != len(stored) || counter.lastTokenNum != 17 || counter.lastDocID != svc.Doc().ID || counter.lastKbID != svc.KB().ID {
		t.Fatalf("stored=%v, counters=%+v", stored, counter)
	}
}

func TestRunDataflowFailuresDoNotPublishCompletion(t *testing.T) {
	for _, stage := range []string{"count", "index", "cancel"} {
		t.Run(stage, func(t *testing.T) {
			ctx, cancel := context.WithCancel(t.Context())
			defer cancel()
			counter := &stubChunkCounter{}
			failed := errors.New("controlled " + stage)
			if stage == "count" {
				counter.err = failed
			}
			indexed := false
			svc := mustNewPipelineExecutor(t, makeTaskCtx(), "flow-1", 2, 2).
				WithChunkCounter(counter).
				WithDocService(&stubDocService{}).
				WithInsertChunksFunc(func(context.Context, []map[string]any, string, string) ([]string, error) {
					indexed = true
					if stage == "cancel" {
						cancel()
						return nil, nil
					}
					return nil, failed
				}).
				WithProgressFunc(func(progress float64, _ string) {
					if progress >= 1 {
						t.Fatal("premature completion")
					}
				})
			output := map[string]any{"chunks": []map[string]any{{"text": "x", "q_2_vec": []float64{1, 2}}}, indexdoc.EmbeddingTokenConsumptionKey: 17}
			err := svc.processOutput(ctx, time.Now(), output)
			if stage == "cancel" {
				failed = context.Canceled
			}
			if !errors.Is(err, failed) || counter.callCount != 1 || indexed != (stage != "count") {
				t.Fatalf("stage %s: err=%v indexed=%v counts=%d", stage, err, indexed, counter.callCount)
			}
		})
	}
}

func TestInsertChunksBoundariesAndCancellation(t *testing.T) {
	for _, tc := range []struct {
		name        string
		bulk, total int
		batches     []int
		cancelAt    int
	}{
		{"defaults", 0, 65, []int{32, 32, 1}, 0},
		{"negative default", -3, 64, []int{32, 32}, 0},
		{"explicit", 20, 65, []int{20, 20, 20, 5}, 0},
		{"single", 100, 1, []int{1}, 0},
		{"empty", 0, 0, []int{0}, 0},
		{"cancel between", 0, 65, []int{32}, 1},
		{"cancel last", 0, 33, []int{32, 1}, 2},
	} {
		t.Run(tc.name, func(t *testing.T) {
			ctx, cancel := context.WithCancel(t.Context())
			defer cancel()
			chunks := make([]map[string]any, tc.total)
			for i := range chunks {
				chunks[i] = map[string]any{"position": i}
				if i%2 == 0 {
					chunks[i]["available_int"] = 0
				}
			}
			var batches []int
			seen, updates := 0, 0
			var previous float64
			svc := mustNewPipelineExecutor(t, makeTaskCtx(), "flow", 0, tc.bulk).
				WithInsertChunksFunc(func(call context.Context, batch []map[string]any, base, dataset string) ([]string, error) {
					if call != ctx || base != "multirag_tenant-1" || dataset != "kb-1" {
						t.Fatal("scope or cancellation context changed")
					}
					batches = append(batches, len(batch))
					for _, row := range batch {
						if row["position"] != seen || row["kb_id"] != dataset || row["available_int"] != seen%2 {
							t.Fatalf("invalid chunk %d: %+v", seen, row)
						}
						seen++
					}
					return nil, nil
				}).WithProgressFunc(func(progress float64, msg string) {
				updates++
				if progress <= previous || progress >= 1 || msg != "" || updates != len(batches) {
					t.Fatalf("indexing progress %f after %f, batch %v message %q", progress, previous, batches, msg)
				}
				previous = progress
				if updates == tc.cancelAt {
					cancel()
				}
			})
			err := svc.insertChunks(ctx, chunks)
			if tc.cancelAt > 0 && !errors.Is(err, context.Canceled) || tc.cancelAt == 0 && err != nil {
				t.Fatalf("unexpected cancellation result %v", err)
			}
			if !reflect.DeepEqual(batches, tc.batches) || tc.total > 0 && updates != len(tc.batches) || tc.total == 0 && updates != 0 {
				t.Fatalf("batches=%v, updates=%d", batches, updates)
			}
		})
	}
}

func TestInsertChunksRefreshBeforeCompensation(t *testing.T) {
	rejected := errors.New("shard rejected")
	refreshFailed := errors.New("refresh failed")
	cleanupFailed := errors.New("cleanup failed")
	for _, tc := range []struct {
		name                         string
		failBatch                    bool
		failedIDs                    bool
		cancelBatch                  bool
		failRefresh                  bool
		failCleanup                  bool
		wantErr                      error
		batches, progress, refreshes int
	}{
		{name: "success", batches: 3, progress: 3, refreshes: 1},
		{name: "partially applied", failBatch: true, wantErr: rejected, batches: 2, progress: 1, refreshes: 1},
		{name: "item rejection", failedIDs: true, batches: 2, progress: 1, refreshes: 1},
		{name: "cancelled", cancelBatch: true, wantErr: context.Canceled, batches: 1, refreshes: 1},
		{name: "refresh rejected", failRefresh: true, wantErr: refreshFailed, batches: 3, progress: 3, refreshes: 2},
		{name: "both failures", failBatch: true, failCleanup: true, wantErr: rejected, batches: 2, progress: 1, refreshes: 1},
	} {
		t.Run(tc.name, func(t *testing.T) {
			ctx, cancel := context.WithCancel(t.Context())
			defer cancel()
			writes, progress, refreshes := 0, 0, 0
			svc := mustNewPipelineExecutor(t, makeTaskCtx(), "flow", 0, 0)
			svc.WithProgressFunc(func(value float64, _ string) {
				progress++
				if value <= indexingStart || value > indexingEnd {
					t.Errorf("premature completion %f", value)
				}
			})
			svc.indexWriter = func() (chunkIndexWriter, error) {
				return chunkIndexWriter{
					insert: func(call context.Context, rows []map[string]any, base, dataset string) ([]string, error) {
						if call != ctx || refreshes != 0 {
							t.Fatal("wrong context or write after refresh")
						}
						writes++
						if tc.cancelBatch {
							cancel()
						}
						if writes == 2 && tc.failBatch {
							return []string{"failed"}, rejected
						}
						if writes == 2 && tc.failedIDs {
							return []string{"failed"}, nil
						}
						return nil, nil
					},
					refresh: func(call context.Context, base string) error {
						refreshes++
						if writes != tc.batches || base != "multirag_tenant-1" || call.Err() != nil {
							t.Fatalf("invalid refresh %d %s %v", writes, base, call.Err())
						}
						if call == ctx {
							if tc.failRefresh {
								return refreshFailed
							}
							if tc.failBatch || tc.failedIDs {
								t.Fatal("cleanup refresh used request context")
							}
						} else {
							if _, ok := call.Deadline(); !ok {
								t.Fatal("unbounded cleanup refresh")
							}
							if tc.failCleanup {
								return cleanupFailed
							}
						}
						return nil
					},
				}, nil
			}
			chunks := make([]map[string]any, 65)
			for i := range chunks {
				chunks[i] = map[string]any{}
			}
			err := svc.insertChunks(ctx, chunks)
			if tc.failedIDs {
				if err == nil || !strings.Contains(err.Error(), "failed to index 1 chunks") {
					t.Fatal(err)
				}
			} else if !errors.Is(err, tc.wantErr) {
				t.Fatalf("got %v want %v", err, tc.wantErr)
			}
			if tc.failCleanup && !errors.Is(err, cleanupFailed) {
				t.Error("cleanup failure lost", err)
			}
			if writes != tc.batches || progress != tc.progress || refreshes != tc.refreshes {
				t.Fatalf("calls writes=%d progress=%d refresh=%d", writes, progress, refreshes)
			}
		})
	}
}
