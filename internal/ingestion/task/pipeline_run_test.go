package task

import (
	"context"
	"errors"
	"strings"
	"testing"

	"gorm.io/gorm"

	"multirag/internal/agent/runtime"
	"multirag/internal/dao"
	"multirag/internal/entity"
	"multirag/internal/entity/models"
)

func testStrPtr(s string) *string { return &s }

func makePipelineRunTestContext(taskType string) *TaskContext {
	var progressCalls []float64
	pipelineID := ""
	if strings.HasPrefix(taskType, "dataflow") {
		pipelineID = "flow-1"
	}
	return &TaskContext{
		IngestionTask: &entity.IngestionTask{
			ID:         "task-1",
			DocumentID: "doc-1",
		},
		TaskType:   taskType,
		PipelineID: pipelineID,
		Doc: entity.Document{
			ID:           "doc-1",
			KbID:         "kb-1",
			Name:         testStrPtr("test-doc.pdf"),
			ParserID:     "naive",
			ParserConfig: entity.JSONMap{},
		},
		KB: entity.Knowledgebase{
			ID:       "kb-1",
			TenantID: "tenant-1",
			EmbdID:   "embd-1",
		},
		Tenant: entity.Tenant{
			ID:    "tenant-1",
			LLMID: "gpt-4",
		},
		ProgressFunc: func(prog float64, msg string) {
			progressCalls = append(progressCalls, prog)
		},
	}
}

func newNoopPipelineExecutor(ctx *TaskContext, dataflowID string) (*PipelineExecutor, error) {

	svc, err := NewPipelineExecutor(ctx, dataflowID, 0, 0)
	if err != nil {
		return nil, err
	}
	svc = svc.
		WithLoadDSLFunc(func(ctx context.Context, dataflowID string) (string, string, error) {
			return `{"nodes":[{"id":"stub-node"}],"edges":[]}`, dataflowID, nil
		}).
		WithRunPipelineFunc(func(ctx context.Context, dsl string) (map[string]any, string, error) {
			return map[string]any{
				"chunks": []map[string]any{
					{"text": "stub dataflow chunk", "q_2_vec": []float64{0.1, 0.2}},
				},
			}, dsl, nil
		}).
		WithInsertChunksFunc(func(ctx context.Context, chunks []map[string]any, baseName, datasetID string) ([]string, error) {
			return nil, nil
		}).
		WithLogCreateFunc(func(_ context.Context, _ *gorm.DB, log *entity.PipelineOperationLog) error {
			return nil
		}).
		WithDocService(&stubDocService{}).
		WithChunkCounter(&stubChunkCounter{}).
		WithGetEmbeddingModelFunc(func(tenantID, embdID string) (*models.EmbeddingModel, error) {
			return nil, nil
		})
	return svc, nil
}

func executeFixture(ctx *TaskContext, factory func(*TaskContext, string) (*PipelineExecutor, error)) error {
	svc, err := factory(ctx, ctx.PipelineID)
	if err != nil {
		return err
	}
	return svc.Execute(ctx.Ctx)
}

func TestPipelineRun_Dispatch(t *testing.T) {
	tests := []struct {
		name      string
		taskType  string
		wantErr   bool
		wantPanic bool
	}{
		{"memory", "memory", true, false},
		{"dataflow", "dataflow", false, false},
		{"dataflow with suffix", "dataflow_test", false, false},
		{"raptor", "raptor", true, false},
		{"graphrag", "graphrag", true, false},
		{"mindmap", "mindmap", true, false},
		{"evaluation", "evaluation", true, false},
		{"reembedding", "reembedding", true, false},
		{"clone", "clone", true, false},
		{"standard (empty task_type)", "", true, false},
		{"standard (unknown task_type)", "unknown_type", true, false},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			ctx := makePipelineRunTestContext(tt.taskType)
			err := executeFixture(ctx, newNoopPipelineExecutor)

			if tt.wantErr && err == nil {
				t.Error("expected error, got nil")
			}
			if !tt.wantErr && err != nil {
				t.Errorf("unexpected error: %v", err)
			}
		})
	}
}

func TestPipelineRun_DefaultPipelineExecutorInjectsProgress(t *testing.T) {
	ctx := makePipelineRunTestContext("dataflow")
	err := executeFixture(ctx, func(ctx *TaskContext, dataflowID string) (*PipelineExecutor, error) {
		svc, err := NewPipelineExecutor(ctx, dataflowID, 0, 0)
		if err != nil {
			t.Fatalf("NewPipelineExecutor: %v", err)
		}
		if svc.progressFunc == nil {
			t.Fatal("expected default progress func to be injected")
		}
		return newNoopPipelineExecutor(ctx, dataflowID)
	})
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
}

func TestPipelineRun_Dataflow_ShowsProgressAndPipelineLog(t *testing.T) {
	ctx := makePipelineRunTestContext("dataflow")
	ctx.Doc.PipelineID = testStrPtr("flow-1")
	ctx.Doc.Name = testStrPtr("verify-dataflow.pdf")

	var pipelineCalled bool
	var insertCalled bool
	var logCreateCalls int
	var insertedChunkCount int
	var progressProgs []float64
	var progressMsgs []string

	ctx.ProgressFunc = func(prog float64, msg string) {
		progressProgs = append(progressProgs, prog)
		progressMsgs = append(progressMsgs, msg)
		t.Logf("progress: prog=%.2f msg=%q", prog, msg)
	}

	err := executeFixture(ctx, func(ctx *TaskContext, dataflowID string) (*PipelineExecutor, error) {
		svc := mustNewPipelineExecutor(t, ctx, dataflowID, 0, 0).
			WithLoadDSLFunc(func(ctx context.Context, dataflowID string) (string, string, error) {
				return `{"nodes":[{"id":"stub-node"}],"edges":[]}`, dataflowID, nil
			}).
			WithRunPipelineFunc(func(ctx context.Context, dsl string) (map[string]any, string, error) {
				pipelineCalled = true
				t.Log("mock pipeline.run called")
				return map[string]any{
					"chunks": []map[string]any{
						{"text": "stub dataflow chunk", "q_2_vec": []float64{0.1, 0.2}},
					},
				}, dsl, nil
			}).
			WithInsertChunksFunc(func(ctx context.Context, chunks []map[string]any, baseName, datasetID string) ([]string, error) {
				insertCalled = true
				insertedChunkCount = len(chunks)
				t.Logf("mock insertChunks called: %d chunks", len(chunks))
				return nil, nil
			}).
			WithLogCreateFunc(func(_ context.Context, _ *gorm.DB, log *entity.PipelineOperationLog) error {
				logCreateCalls++
				if log.PipelineID != nil {
					t.Logf("mock pipeline log created: pipeline_id=%s", *log.PipelineID)
				}
				return nil
			}).
			WithDocService(&stubDocService{}).
			WithChunkCounter(&stubChunkCounter{}).
			WithGetEmbeddingModelFunc(func(tenantID, embdID string) (*models.EmbeddingModel, error) {
				return nil, nil
			})
		return svc, nil
	})

	if err != nil {
		t.Fatalf("handler.Handle() error: %v", err)
	}

	if !pipelineCalled {
		t.Fatal("expected mock pipeline.run to be called")
	}
	if !insertCalled {
		t.Fatal("expected insertChunks to be called")
	}
	if insertedChunkCount != 1 {
		t.Fatalf("insertedChunkCount = %d, want 1", insertedChunkCount)
	}
	if len(progressProgs) == 0 {
		t.Fatal("expected progress callbacks, got none")
	}

	foundStartIndex := false
	for _, msg := range progressMsgs {
		if strings.Contains(msg, "Start to index") {
			foundStartIndex = true
			break
		}
	}
	if !foundStartIndex {
		t.Fatalf("expected progress message containing %q, got %v", "Start to index", progressMsgs)
	}

	if got := progressProgs[len(progressProgs)-1]; got != 1.0 {
		t.Fatalf("final progress = %v, want 1.0", got)
	}

	lastMsg := progressMsgs[len(progressMsgs)-1]
	if !strings.Contains(lastMsg, "Indexing done") {
		t.Fatalf("final progress msg = %q, want substring %q", lastMsg, "Indexing done")
	}

	if logCreateCalls != 1 {
		t.Fatalf("logCreateCalls = %d, want 1", logCreateCalls)
	}
}

func TestPipelineDSLUsesCallerTransaction(t *testing.T) {
	defer setupPipelineExecutorTestDB(t)()
	task := makeTaskCtx()
	s := mustNewPipelineExecutor(t, task, "scoped", 0, 0)
	db := dao.DB
	tx := db.Begin()
	if tx.Error != nil {
		t.Fatal(tx.Error)
	}
	defer tx.Rollback()
	ctx := runtime.WithComponentDB(t.Context(), tx)
	dsl := entity.JSONMap{"title": "private"}
	for _, row := range []entity.UserCanvas{
		{ID: "scoped", UserID: task.Tenant.ID, CanvasCategory: "dataflow_canvas", DSL: dsl},
		{ID: "wrong-owner", UserID: "other", CanvasCategory: "dataflow_canvas", DSL: dsl},
		{ID: "wrong-kind", UserID: task.Tenant.ID, CanvasCategory: "agent_canvas", DSL: dsl},
	} {
		if err := tx.Create(&row).Error; err != nil {
			t.Fatal(err)
		}
	}
	if err := tx.Create(&entity.PipelineOperationLog{ID: "log", DocumentID: task.Doc.ID, KbID: task.KB.ID, TenantID: task.Tenant.ID, PipelineID: testStrPtr("scoped"), DSL: dsl, ParserID: "naive", DocumentName: "file.pdf"}).Error; err != nil {
		t.Fatal(err)
	}
	for _, id := range []string{"wrong-owner", "wrong-kind"} {
		if _, _, err := s.loadDSLFunc(ctx, id); !errors.Is(err, gorm.ErrRecordNotFound) {
			t.Errorf("%s must be hidden: %v", id, err)
		}
	}
	for _, tc := range []struct{ kind, id string }{{"dataflow", "scoped"}, {"replay", "log"}, {"dataflow_rerun", "log"}} {
		task.TaskType = tc.kind
		if got, id, err := s.loadDSLFunc(ctx, tc.id); err != nil || id != "scoped" || got != `{"title":"private"}` {
			t.Errorf("read scoped %s: %s %s %v", tc.kind, id, got, err)
		}
		cancelled, cancel := context.WithCancel(ctx)
		cancel()
		if _, _, err := s.loadDSLFunc(cancelled, tc.id); !errors.Is(err, context.Canceled) {
			t.Errorf("cancelled %s: %v", tc.kind, err)
		}
		if tc.kind != "dataflow" {
			task.Doc.ID = "other"
			if _, _, err := s.loadDSLFunc(ctx, tc.id); !errors.Is(err, gorm.ErrRecordNotFound) {
				t.Errorf("wrong document: %v", err)
			}
			task.Doc.ID = "doc-1"
		}
	}
	if err := tx.Rollback().Error; err != nil {
		t.Fatal(err)
	}
	for _, tc := range []struct{ kind, id string }{{"dataflow", "scoped"}, {"replay", "log"}} {
		task.TaskType = tc.kind
		if _, _, err := s.loadDSLFunc(t.Context(), tc.id); !errors.Is(err, gorm.ErrRecordNotFound) {
			t.Errorf("rollback leaked %s: %v", tc.id, err)
		}
	}
}
