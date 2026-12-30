//go:build integration

package service

import (
	"context"
	"database/sql"
	"os"
	"strings"
	"testing"

	"github.com/google/uuid"

	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/engine"
	"multirag/internal/entity"
	"multirag/internal/entity/models"
	taskpkg "multirag/internal/ingestion/task"
	"multirag/internal/server/config"
	"multirag/internal/storage"
	"multirag/internal/testsupport/scratch"
	"multirag/internal/tokenizer"
)

// Only the model is controlled; use the real task claim, object reader, pipeline,
// chunk writer, counter and acknowledgement path.
func TestSereneDBIngestDocument(t *testing.T) {
	dsn := os.Getenv("SERENEDB_TEST_DSN")
	if dsn == "" {
		if os.Getenv("REQUIRE_SERVICES") == "1" {
			t.Fatal("requires a dedicated SERENEDB_TEST_DSN")
		}
		t.Skip("requires a dedicated SERENEDB_TEST_DSN")
	}
	t.Setenv("SERENEDB_DSN", dsn)
	must := func(e error) {
		t.Helper()
		if e != nil {
			t.Fatal(e)
		}
	}
	if !tokenizer.IsInitialized() {
		must(tokenizer.Init(&tokenizer.PoolConfig{MinSize: 1, MaxSize: 2}))
		t.Cleanup(tokenizer.Close)
	}
	f := scratch.New(t)
	db := f.DB
	prev := dao.DB
	dao.DB = db
	defer func() { dao.DB = prev }()
	objects := storage.GetStorageFactory()
	defer objects.SetStorage(objects.GetStorage())
	objects.SetStorage(f.Store)
	must(db.AutoMigrate(&entity.IngestionTask{}, &entity.IngestionTaskLog{}, &entity.Document{}, &entity.File2Document{}, &entity.Knowledgebase{}, &entity.Tenant{}, &entity.UserTenant{}, &entity.PipelineOperationLog{}, &entity.KnowledgeCompileJob{}, &entity.KnowledgeCompileDoc{}))
	tenant := strings.ReplaceAll(uuid.NewString(), "-", "")
	table := "multirag_" + tenant
	reader, err := sql.Open("postgres", dsn)
	must(err)
	defer reader.Close()
	defer func() {
		if _, err := reader.Exec("DROP TABLE IF EXISTS " + table); err != nil {
			t.Error(err)
		}
	}()
	must(engine.InitWithConfig(config.DocEngineConfig{Type: config.EngineSereneDB, SereneDB: &config.SereneDBConfig{}}))
	defer engine.Close()
	ctx := t.Context()
	name, location, status := "report.txt", "saved", "1"
	must(db.Create(&entity.Knowledgebase{ID: "kb", TenantID: tenant, CreatedBy: tenant, Name: "papers", Status: &status, EmbdID: "fixture", ParserConfig: entity.JSONMap{}}).Error)
	must(db.Create(&entity.Tenant{ID: tenant, Status: &status}).Error)
	must(db.Create(&entity.UserTenant{ID: "owner", UserID: tenant, TenantID: tenant, Role: "owner", InvitedBy: tenant, Status: &status}).Error)
	must(db.Create(&entity.Document{ID: "doc", KbID: "kb", Name: &name, Location: &location, Status: &status, Run: &status, CreatedBy: tenant, ParserConfig: entity.JSONMap{}}).Error)
	must(f.Store.Put(ctx, "kb", location, []byte("authorized orange chapter")))
	ing := NewIngestor("test-serenedb", 1)
	defer ing.cancel()
	ing.runDocumentTask = func(ctx context.Context, record *entity.IngestionTask) error {
		tc, err := taskpkg.LoadFromIngestionTask(ctx, record)
		if err != nil {
			return err
		}
		tc.Ctx = ctx
		worker, err := taskpkg.NewPipelineExecutor(tc, tc.PipelineID, 0, 0)
		if err != nil {
			return err
		}
		return worker.WithGetEmbeddingModelFunc(func(string, string) (*models.EmbeddingModel, error) {
			return &models.EmbeddingModel{ModelDriver: fixtureEmbedder{}}, nil
		}).WithProgressSink(newProgressSink(ing.ingestionTaskService, record.AttemptID)).Execute(ctx)
	}
	const dsl = `{"components":{"file":{"obj":{"component_name":"File","params":{}},"downstream":["parse"]},"parse":{"obj":{"component_name":"Parser","params":{}},"upstream":["file"]}},"path":["file","parse"]}`
	job := entity.IngestionTask{ID: "job", UserID: tenant, DatasetID: "kb", DocumentID: "doc", Schema: entity.JSONMap{"dsl": dsl}, Status: common.IngestionTaskCreated}
	must(db.Create(&job).Error)
	msg := common.TaskMessage{TaskID: job.ID}
	claim, err := ing.ingestionTaskService.StartRunning(ctx, msg)
	must(err)
	if claim == nil || claim.Status != common.IngestionTaskRunning {
		t.Fatal("missing claim", claim)
	}
	handle := &stubTaskHandle{taskID: job.ID}
	ing.executeTask(&taskpkg.TaskContext{Ctx: ctx, IngestionTask: claim, TaskHandle: handle})
	var saved entity.IngestionTask
	must(db.First(&saved, "id=?", job.ID).Error)
	if handle.acked != 1 || handle.nacked != 0 || saved.Status != common.IngestionTaskCompleted {
		var logs []entity.IngestionTaskLog
		must(db.Find(&logs, "task_id=?", job.ID).Error)
		t.Fatalf("status=%s ack=%d nack=%d logs=%v", saved.Status, handle.acked, handle.nacked, logs)
	}
	retry, err := ing.ingestionTaskService.StartRunning(ctx, msg)
	must(err)
	if retry != nil && retry.Status == common.IngestionTaskRunning {
		t.Fatal("completed task claimed twice")
	}
	var n, kbCount, docCount int
	must(reader.QueryRow("SELECT count(*) FROM " + table + " WHERE kb_id='kb' AND doc_id='doc' AND q_2_vec IS NOT NULL AND content_with_weight LIKE '%orange%'").Scan(&n))
	must(f.Read.QueryRow("SELECT k.chunk_num,d.chunk_num FROM usr_ai.t_ai_documents d JOIN usr_ai.t_ai_knowledgebases k ON d.kb_id=k.id WHERE d.id='doc'").Scan(&kbCount, &docCount))
	if n != 1 || kbCount != 1 || docCount != 1 {
		t.Fatal(n, kbCount, docCount)
	}
}
