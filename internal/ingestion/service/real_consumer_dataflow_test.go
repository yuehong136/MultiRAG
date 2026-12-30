//go:build (integration || e2e) && cgo && pdf_native

package service

import (
	serverconfig "multirag/internal/server/config"
	docsvc "multirag/internal/service/document"

	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"gorm.io/driver/postgres"
	"gorm.io/gorm"

	"multirag/agent/templates"
	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/engine"
	redisengine "multirag/internal/engine/redis"
	"multirag/internal/engine/types"
	"multirag/internal/entity"
	"multirag/internal/parser/testpdf"
	"multirag/internal/server"
	app "multirag/internal/service"
	"multirag/internal/storage"
	"multirag/internal/testsupport"
	"multirag/internal/testsupport/modelhttp"
	"multirag/internal/tokenizer"
	"multirag/internal/utility"
)

// TestIngestorJetStreamDocument uses exclusive, disposable SQL, JetStream,
// MinIO and Elasticsearch services. The TEI HTTP endpoint is controlled.
func TestIngestorJetStreamDocument(t *testing.T) {
	// Compiler and embedding calls in this test must stay on its owned servers.
	restoreHTTP := modelhttp.RouteFixtures()
	defer restoreHTTP()
	cfgFile, endpoint := os.Getenv("MULTIRAG_GO_INGESTOR_CONFIG"), os.Getenv("MULTIRAG_GO_INGESTOR_ES")
	if cfgFile == "" || endpoint == "" {
		t.Fatal("owned PostgreSQL, JetStream, MinIO and Elasticsearch fixtures required")
	}
	t.Chdir(filepath.Join("..", "..", ".."))
	if err := server.Init(cfgFile); err != nil {
		t.Fatal(err)
	}
	cfg := server.GetConfig()
	if cfg.NATS().Host != "127.0.0.1" || cfg.Database().Host != "127.0.0.1" || !strings.HasPrefix(cfg.Database().Database, "multirag_batch_g_") || !strings.HasPrefix(endpoint, "http://127.0.0.1:") {
		t.Fatal("unowned fixture")
	}
	useResume := os.Getenv("MULTIRAG_GO_INGESTOR_REDIS") == "1"
	if useResume {
		if cfg.Redis().Host != "127.0.0.1" || cfg.Redis().Port < 1024 || cfg.Redis().Port == 6379 {
			t.Fatal("owned Redis required")
		}
		if err := redisengine.Init(t.Context()); err != nil {
			t.Fatal(err)
		}
		defer redisengine.Close()
	}
	dsn, err := dao.PostgresDSN(cfg.Database())
	if err != nil {
		t.Fatal(err)
	}
	db, err := gorm.Open(postgres.Open(dsn))
	if err != nil {
		t.Fatal(err)
	}
	sqlDB, err := db.DB()
	if err != nil {
		t.Fatal(err)
	}
	defer sqlDB.Close()
	if db.Migrator().HasTable(&entity.Document{}) {
		t.Fatal("requires a fresh, disposable database")
	}
	saved := dao.DB
	dao.DB = db
	defer func() { dao.DB = saved }()
	if err := db.AutoMigrate(&entity.CompilationTemplateGroup{}, &entity.KnowledgeCompileDoc{}, &entity.KnowledgeCompileJob{}, &entity.File{}, &entity.User{}, &entity.Tenant{}, &entity.UserTenant{}, &entity.Knowledgebase{}, &entity.Document{}, &entity.Task{}, &entity.IngestionTask{}, &entity.IngestionTaskLog{}, &entity.File2Document{}, &entity.PipelineOperationLog{}, &entity.UserCanvas{}, &entity.TenantLLM{}, &entity.TenantModelProvider{}, &entity.TenantModelInstance{}, &entity.TenantModel{}); err != nil {
		t.Fatal(err)
	}
	engineConfig := serverconfig.DocEngineConfig{Type: serverconfig.EngineElasticsearch, ES: &serverconfig.ElasticsearchConfig{Hosts: endpoint}}
	if err := engine.InitWithConfig(engineConfig); err != nil {
		t.Fatal(err)
	}
	defer engine.Close()
	if err := engine.InitMessageQueueEngine(); err != nil {
		t.Fatal(err)
	}
	queue := engine.GetMessageQueueEngine()
	defer queue.Close()
	old := storage.GetStorageFactory().GetStorage()
	minioCfg := cfg.StorageEngine().Minio
	if minioCfg == nil || !strings.HasPrefix(minioCfg.Host, "127.0.0.1:") || minioCfg.Bucket != "" || minioCfg.PrefixPath != "" {
		t.Fatal("owned MinIO required")
	}
	store, err := storage.NewMinioStorage(*minioCfg)
	if err != nil {
		t.Fatal(err)
	}
	storage.GetStorageFactory().SetStorage(store)
	t.Setenv("DEEPDOC_URL", "")
	t.Setenv("OSSDEEPDOC_URL", "")
	defer storage.GetStorageFactory().SetStorage(old)
	active, owner, kb, id, canvas := "1", utility.GenerateUUID(), utility.GenerateUUID(), utility.GenerateUUID(), utility.GenerateUUID()
	pdfName, pdfLoc := "report.pdf", "uploaded"
	const tableName, tableLoc, rowText = "table.tsv", "sheet-source", "- title: shared"
	name, loc, text := "report.txt", "saved", "authorized document content"
	if err := tokenizer.Init(&tokenizer.PoolConfig{DictPath: filepath.Join(utility.GetProjectRoot(), "resource")}); err != nil {
		t.Fatal(err)
	}
	defer tokenizer.Close()
	tokens := int64(tokenizer.NumTokensFromString(text))
	embedding, model := "embedding", "owned-tei"
	tei := testsupport.NewHTTP(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var body struct {
			Inputs []string `json:"inputs"`
		}
		if r.Method != "POST" || r.URL.Path != "/embed" || r.Header.Get("Authorization") != "" || json.NewDecoder(r.Body).Decode(&body) != nil || len(body.Inputs) == 0 {
			t.Error("invalid embedding envelope")
			w.WriteHeader(http.StatusBadRequest)
			return
		}
		if body.Inputs[0] == rowText {
			vectors := make([][]int, len(body.Inputs))
			for i, input := range body.Inputs {
				if input != rowText {
					t.Error("metadata column entered the embedding request", input)
				}
				vectors[i] = []int{0, 1}
			}
			if err := json.NewEncoder(w).Encode(vectors); err != nil {
				t.Error(err)
			}
			return
		}
		if len(body.Inputs) != 1 || body.Inputs[0] != text && body.Inputs[0] != compileSummary && body.Inputs[0] != name && body.Inputs[0] != pdfName && body.Inputs[0] != tableName {
			t.Error("bad embedding request", r.URL.Path, body.Inputs)
			w.WriteHeader(http.StatusBadRequest)
			return
		}
		if body.Inputs[0] == name || body.Inputs[0] == pdfName || body.Inputs[0] == tableName {
			_, _ = w.Write([]byte("[[1,0]]"))
			return
		}
		_, _ = w.Write([]byte("[[0,1]]"))
	}))

	t.Setenv("COMPOSE_PROFILES", "postgres,tei-cpu")
	t.Setenv("TEI_MODEL", model)
	t.Setenv("TEI_BASE_URL", tei.URL)
	journal := testsupport.NewCase(t)
	if store.BucketExists(t.Context(), kb) {
		t.Fatal("bucket collision")
	}

	journal.Event("reserve-ingestion", map[string]any{"owner": owner, "bucket": kb, "keys": []string{loc, pdfLoc, tableLoc}, "db": cfg.Database().Database, "es": endpoint})
	defer func() {
		if err := store.RemoveBucket(t.Context(), kb); err != nil || store.BucketExists(t.Context(), kb) {
			t.Error("bucket cleanup", err)
		}
		journal.Event("cleanup-ingestion-bucket", map[string]any{"bucket": kb, "absent": !store.BucketExists(t.Context(), kb)})
	}()
	if err := store.Put(t.Context(), kb, pdfLoc, testpdf.Build(text)); err != nil {
		t.Fatal(err)
	}
	if err := store.Put(t.Context(), kb, loc, []byte(text)); err != nil {
		t.Fatal(err)
	}
	const raw = `{"components":{"file":{"obj":{"component_name":"File","params":{}},"downstream":["parse"]},"parse":{"obj":{"component_name":"Parser","params":{}},"upstream":["file"]}},"path":["file","parse"]}`
	var dsl entity.JSONMap
	if err := json.Unmarshal([]byte(raw), &dsl); err != nil {
		t.Fatal(err)
	}
	for _, row := range []any{
		&entity.User{ID: owner, Email: "user@example.org", Nickname: "fixture", Status: &active, IsActive: true},
		&entity.Tenant{ID: owner, Status: &active, EmbdID: model + "@Builtin"},
		&entity.TenantLLM{TenantID: owner, LLMFactory: "Builtin", LLMName: &model, ModelType: &embedding, Status: active},
		&entity.UserTenant{ID: utility.GenerateUUID(), TenantID: owner, UserID: owner, Role: "owner", Status: &active},
		&entity.Knowledgebase{ID: kb, TenantID: owner, CreatedBy: owner, Name: "fixture", PipelineID: &canvas, EmbdID: model + "@Builtin", Status: &active, ParserConfig: entity.JSONMap{}},
		&entity.Document{ID: id, KbID: kb, Name: &name, Location: &loc, Type: "doc", ParserID: "naive", Status: &active, ParserConfig: entity.JSONMap{"enable_metadata": true, "built_in_metadata": []any{map[string]any{"key": "file_name"}, map[string]any{"key": "update_time"}}}},
		&entity.UserCanvas{ID: canvas, UserID: owner, DSL: dsl, Permission: "me", CanvasCategory: "dataflow_canvas"},
	} {
		if err := db.Create(row).Error; err != nil {
			t.Fatal(err)
		}
	}
	worker := NewIngestor("fixture", 1)
	done := make(chan error, 1)
	go func() { done <- worker.Start() }()
	defer func() {
		stop, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		if err := worker.Stop(stop); err != nil {
			t.Error(err)
		}
		if err := <-done; err != nil {
			t.Error(err)
		}
	}()
	docs := docsvc.NewDocumentService()
	request := &docsvc.IngestDocumentRequest{DocIDs: []string{id}, Run: "1"}
	if _, err := docs.Ingest(t.Context(), "another", request); err == nil {
		t.Fatal("unauthorized dispatch accepted")
	}
	if code, err := docs.Ingest(t.Context(), owner, request); err != nil || code != 0 {
		t.Fatal(code, err)
	}
	var task entity.IngestionTask
	if err := db.Where("document_id=?", id).Take(&task).Error; err != nil {
		t.Fatal(err)
	}
	if signature, ok := task.Schema["binding_digest"].(string); !ok || len(signature) != 64 || task.Schema["parser_config"] != nil {
		t.Fatal("missing document binding or exposed unredacted settings")
	}
	wait := func() {
		t.Helper()
		deadline := time.Now().Add(30 * time.Second)
		for time.Now().Before(deadline) {
			current, err := queue.ShowMessageQueue()
			if err == nil && current["ack_pending_count"] == "0" && current["pending_count"] == "0" {
				return
			}
			time.Sleep(50 * time.Millisecond)
		}
		t.Fatal("deliveries still pending")
	}
	wait()
	var logs []entity.IngestionTaskLog
	if err := db.Where("task_id=?", task.ID).Find(&logs).Error; err != nil {
		t.Fatal(err)
	}
	if err := db.Where("id=?", task.ID).Take(&task).Error; err != nil || task.Status != common.IngestionTaskCompleted {
		t.Fatalf("status=%s err=%v logs=%v", task.Status, err, logs)
	}
	if task.Schema["pipeline_id"] != canvas {
		t.Fatalf("dataset pipeline not inherited: %v", task.Schema)
	}
	progress, err := dao.NewIngestionTaskLogDAO().AggregateProgress(t.Context(), dao.DB, task.ID, task.AttemptID, task.ComponentTotal)
	if err != nil || task.ComponentTotal != 2 || progress.Done != 2 || progress.Running != 0 || progress.Failed != 0 || progress.Percent != 100 {
		t.Fatalf("persisted components: %+v err=%v logs=%+v", progress, err, logs)
	}
	if useResume {
		r := redisengine.Get().GetClient()
		if n, err := r.Exists(t.Context(), "agent:cp:"+task.AttemptID).Result(); err != nil || n != 0 {
			t.Fatalf("checkpoint leak: %d %v", n, err)
		}
		if state, err := r.HGetAll(t.Context(), "agent:run:"+task.AttemptID).Result(); err != nil || state["status"] != "1" || state["interrupt_id"] != "" {
			t.Fatalf("unexpected tracker state %+v %v", state, err)
		}
	}
	payload, err := json.Marshal(common.TaskMessage{TaskID: task.ID, TaskType: common.TaskTypeIngestionTask, DatasetCommitID: kb, AttemptID: task.AttemptID})
	if err != nil {
		t.Fatal(err)
	}
	if err := queue.PublishTask(common.IngestionTaskSubject, payload); err != nil {
		t.Fatal(err)
	}
	wait()
	var doc entity.Document
	if err := db.Where("id=?", id).Take(&doc).Error; err != nil || doc.Run == nil || *doc.Run != "3" || doc.ChunkNum != 1 || doc.TokenNum != tokens || doc.Progress != 1 {
		t.Fatalf("document counts %d %d err=%v", doc.ChunkNum, doc.TokenNum, err)
	}
	var dataset entity.Knowledgebase
	if err := db.Where("id=?", kb).Take(&dataset).Error; err != nil || dataset.ChunkNum != 1 || dataset.TokenNum != tokens {
		t.Fatal("dataset counts", err)
	}
	var recorded []entity.PipelineOperationLog
	if err := db.Where("document_id=?", id).Find(&recorded).Error; err != nil || len(recorded) != 1 {
		t.Fatal("pipeline log", err)
	}
	successStatus := string(entity.TaskStatusDone)
	history, total, err := dao.NewPipelineOperationLogDAO().List(t.Context(), db, kb, owner, dao.IngestionQuery{LogType: "file", Status: []string{successStatus}, OrderBy: "id"})
	if err != nil || total != 1 || len(history) != 1 || history[0].ID != recorded[0].ID || recorded[0].OperationStatus != successStatus {
		t.Fatalf("worker wrote status %q, successful logs total=%d rows=%d err=%v", recorded[0].OperationStatus, total, len(history), err)
	}
	t.Run("ingestion-log-transaction", func(t *testing.T) {
		ctx := t.Context()
		logs := dao.NewPipelineOperationLogDAO()
		row := recorded[0]
		row.ID = utility.GenerateUUID()
		rollback := errors.New("rollback uncommitted log")
		q := dao.IngestionQuery{LogType: "file", OrderBy: "id"}
		absent := func() {
			t.Helper()
			if _, err := logs.Get(ctx, db, kb, owner, row.ID); !errors.Is(err, gorm.ErrRecordNotFound) {
				t.Fatalf("uncommitted log leaked: %v", err)
			}
		}
		err := db.Transaction(func(tx *gorm.DB) error {
			if err := logs.Create(ctx, tx, &row); err != nil {
				return err
			}
			current, err := logs.Get(ctx, tx, kb, owner, row.ID)
			if err != nil || current.DocumentID != id {
				t.Fatalf("transactional log read: %v", err)
			}
			for _, pair := range [][2]string{{kb, "unrelated"}, {"unrelated", owner}} {
				if _, err := logs.Get(ctx, tx, pair[0], pair[1], row.ID); !errors.Is(err, gorm.ErrRecordNotFound) {
					t.Fatalf("wrong log scope: %v", err)
				}
			}
			rows, total, err := logs.List(ctx, tx, kb, owner, q)
			if err != nil || total != 2 || len(rows) != 2 {
				t.Fatalf("transactional log total: %d, %v", total, err)
			}
			absent()
			return rollback
		})
		if !errors.Is(err, rollback) {
			t.Fatalf("log rollback: %v", err)
		}
		absent()
		dead, cancel := context.WithCancel(ctx)
		cancel()
		if err := logs.Create(dead, db, &row); !errors.Is(err, context.Canceled) {
			t.Fatalf("log write ignored cancellation: %v", err)
		}
		if _, _, err := logs.List(dead, db, kb, owner, q); !errors.Is(err, context.Canceled) {
			t.Fatalf("log list ignored cancellation: %v", err)
		}
		absent()
	})
	metadata, err := docs.GetDocumentMetadataByID(t.Context(), id, owner)
	if err != nil || metadata["file_name"] != name || metadata["update_time"] == nil {
		t.Fatal(metadata, err)
	}
	rawChunk, err := engine.Get().GetChunk(t.Context(), "multirag_"+owner, common.ChunkID(id, text), []string{kb})
	chunk, ok := rawChunk.(map[string]any)
	if err != nil || !ok || chunk["doc_id"] != id || chunk["content_with_weight"] != text || chunk["q_2_vec"] == nil {
		t.Fatalf("chunk=%v err=%v", rawChunk, err)
	}
	t.Logf("task %s acked twice, one operation, one indexed chunk with vector, document and dataset tokens=%d, metadata=%v", task.ID, doc.TokenNum, metadata)
	// A separate manual run has a new task id. Its output replaces the same
	// indexed row. Switch to a real tokenizer terminal to check its own
	// dataset binding, token usage and vector persistence on the same data.
	const tokenized = `{"components":{"file":{"obj":{"component_name":"File","params":{}},"downstream":["parse"]},"parse":{"obj":{"component_name":"Parser","params":{}},"upstream":["file"],"downstream":["tok"]},"tok":{"obj":{"component_name":"Tokenizer","params":{"search_method":["full_text","embedding"],"setups":{"embedding_model":"unregistered@Builtin"}}},"upstream":["parse"]}},"path":["file","parse","tok"]}`
	override := utility.GenerateUUID()
	var overrideDSL entity.JSONMap
	if err := json.Unmarshal([]byte(tokenized), &overrideDSL); err != nil {
		t.Fatal(err)
	}
	if err := db.Create(&entity.UserCanvas{ID: override, UserID: owner, DSL: overrideDSL, Permission: "me", CanvasCategory: "dataflow_canvas"}).Error; err != nil {
		t.Fatal(err)
	}
	if err := db.Model(&entity.Document{}).Where("id=?", id).Update("pipeline_id", " "+override[:30]+" ").Error; err != nil {
		t.Fatal(err)
	}
	if _, err := docs.Ingest(t.Context(), owner, request); err == nil {
		t.Fatal("missing canvas was replaced by dataset pipeline")
	}
	// The stale setup is unregistered. Only the dataset binding can produce the vector.
	if err := db.Model(&entity.Document{}).Where("id=?", id).Update("pipeline_id", override).Error; err != nil {
		t.Fatal(err)
	}
	if code, err := docs.Ingest(t.Context(), owner, request); err != nil || code != 0 {
		t.Fatal(code, err)
	}
	wait()
	tokens += int64(tokenizer.NumTokensFromString(name))
	rawChunk, err = engine.Get().GetChunk(t.Context(), "multirag_"+owner, common.ChunkID(id, text), []string{kb})
	chunk, ok = rawChunk.(map[string]any)
	if err != nil || !ok {
		t.Fatal("read tokenizer output", err)
	}
	rawVector, err := json.Marshal(chunk["q_2_vec"])
	if err != nil || string(rawVector) != "[0.1,0.9]" {
		t.Fatalf("weighted title/content vector = %s, %v", rawVector, err)
	}
	if err := db.Where("id=?", id).Take(&doc).Error; err != nil || doc.Run == nil || *doc.Run != "3" || doc.ChunkNum != 1 || doc.TokenNum != tokens {
		t.Fatal("manual rerun document counters", err)
	}
	if err := db.Where("id=?", kb).Take(&dataset).Error; err != nil || dataset.ChunkNum != 1 || dataset.TokenNum != tokens {
		t.Fatal("manual rerun aggregate counters", err)
	}
	var runs int64
	if err := db.Model(&entity.PipelineOperationLog{}).Where("document_id=?", id).Count(&runs).Error; err != nil || runs != 2 {
		t.Fatal("expected two distinct runs", runs, err)
	}
	t.Log("manual reparse replaced the indexed row with a weighted title/content vector and updated token totals")
	plain := utility.GenerateUUID()
	empty := ""
	if err := db.Create(&entity.Document{ID: plain, KbID: kb, Name: &pdfName, Location: &pdfLoc, Type: "pdf", ParserID: "one", PipelineID: &empty, Status: &active, ParserConfig: entity.JSONMap{"chunk_token_num": 128}}).Error; err != nil {
		t.Fatal(err)
	}
	request.DocIDs = []string{plain}
	// Force the last SQL write to fail. The document must be retryable and
	// the counts, index and operation log must still describe only the first.
	if err := db.Exec("ALTER TABLE t_pipeline_operation_log ADD CONSTRAINT fixture_reject CHECK (FALSE) NOT VALID").Error; err != nil {
		t.Fatal(err)
	}
	var failedTaskID, failedAttemptID string
	ingest := func(expected string) {
		t.Helper()
		if code, err := docs.Ingest(t.Context(), owner, request); err != nil || code != 0 {
			t.Fatal(code, err)
		}
		wait()
		var entry entity.IngestionTask
		if err := db.Where("document_id=? AND status=?", plain, expected).Take(&entry).Error; err != nil {
			var rows []entity.IngestionTaskLog
			db.Find(&rows)
			for _, row := range rows {
				t.Log(row.Checkpoint)
			}
			t.Fatal(expected, err)
		}
		attempt := entry.AttemptID
		if attempt == "" {
			t.Fatal("missing attempt ID")
		}
		if expected == common.IngestionTaskFailed {
			failedTaskID, failedAttemptID = entry.ID, attempt
		} else if entry.ID != failedTaskID || attempt == failedAttemptID {
			t.Fatal("retry must preserve task ID and isolate delivery", entry.ID, attempt)
		}
	}
	ingest(common.IngestionTaskFailed)
	var failed entity.Document
	if err := db.Where("id=?", plain).Take(&failed).Error; err != nil || failed.Run == nil || *failed.Run != string(entity.TaskStatusFail) || failed.ChunkNum != 0 || failed.TokenNum != 0 {
		t.Fatal("failed document not rolled back", err)
	}
	if err := db.Where("id=?", kb).Take(&dataset).Error; err != nil || dataset.ChunkNum != 1 || dataset.TokenNum != tokens {
		t.Fatal("dataset counts after failure", err)
	}
	var rejection int64
	if err := db.Model(&entity.PipelineOperationLog{}).Where("document_id=?", plain).Count(&rejection).Error; err != nil || rejection != 0 {
		t.Fatalf("failed attempt left %d pipeline logs: %v", rejection, err)
	}
	if err := db.Model(&entity.IngestionTaskLog{}).Where("checkpoint::text LIKE ?", "%fixture_reject%").Count(&rejection).Error; err != nil || rejection != 1 {
		var rows []entity.IngestionTaskLog
		db.Find(&rows)
		for _, row := range rows {
			t.Log(row.Checkpoint)
		}
		t.Fatal("expected operation log constraint failure", err)
	}
	if err := db.Exec("ALTER TABLE t_pipeline_operation_log DROP CONSTRAINT fixture_reject").Error; err != nil {
		t.Fatal(err)
	}
	ingest(common.IngestionTaskCompleted)
	var retried entity.Document
	if err := db.Where("id=?", plain).Take(&retried).Error; err != nil || retried.ChunkNum != 1 || retried.TokenNum <= 0 {
		t.Fatal("template counts", retried.ChunkNum, retried.TokenNum, err)
	}
	if err := db.Where("id=?", kb).Take(&dataset).Error; err != nil || dataset.ChunkNum != 2 || dataset.TokenNum != tokens+retried.TokenNum {
		t.Fatal("dataset counts on retry", err)
	}
	rawChunk, err = engine.Get().GetChunk(t.Context(), "multirag_"+owner, common.ChunkID(plain, text), []string{kb})
	chunk, ok = rawChunk.(map[string]any)
	if err != nil || !ok || chunk["doc_id"] != plain || chunk["content_with_weight"] != text || chunk["q_2_vec"] == nil {
		t.Fatalf("template chunk=%v err=%v", rawChunk, err)
	}
	rawVector, err = json.Marshal(chunk["q_2_vec"])
	if err != nil || string(rawVector) != "[0.1,0.9]" {
		t.Fatalf("PDF weighted title/content vector = %s, %v", rawVector, err)
	}
	for _, scope := range []struct {
		id   string
		want int64
	}{{kb, 2}, {utility.GenerateUUID(), 0}} {
		page, err := engine.Get().Search(t.Context(), &types.SearchRequest{
			IndexNames: []string{"multirag_" + owner}, KbIDs: []string{scope.id},
			Filter: map[string]any{"doc_id": []string{id, plain}}, SelectFields: []string{"*"}, Limit: 10,
		})
		if err != nil || page == nil || page.Total != scope.want || len(page.Chunks) != int(scope.want) {
			t.Fatal("scoped search", scope, page, err)
		}
		for _, hit := range page.Chunks {
			if hit["kb_id"] != kb || hit["content_with_weight"] != text || hit["q_2_vec"] == nil {
				t.Fatal("retrieved invalid document", hit)
			}
		}
	}
	page, err := engine.Get().Search(t.Context(), &types.SearchRequest{
		IndexNames: []string{"multirag_" + owner}, KbIDs: []string{kb}, SelectFields: []string{"*"}, Limit: 10,
		MatchExprs: []any{&types.MatchDenseExpr{VectorColumnName: "q_2_vec", EmbeddingData: []float64{0, 1}, EmbeddingDataType: "float", DistanceType: "cosine", TopN: 5}},
	})
	if err != nil || page == nil || len(page.Chunks) != 2 {
		t.Fatal("dense retrieval", err, page)
	}
	t.Log("dense retrieval returned both documents and filtered search excluded another dataset")
	t.Logf("bundled PDF template SQL failure rolled back, retry persisted one chunk, dataset tokens=%d", dataset.TokenNum)

	// Same payload and override as the Python worker. Only matching visible
	// columns enter text; row coordinates disambiguate identical index content.
	if err := store.Put(t.Context(), kb, tableLoc, []byte("title\ttitle\ttitle_2\nshared\t001\tred\nshared\t002\tblue\n")); err != nil {
		t.Fatal(err)
	}
	tableID, tableFlow := utility.GenerateUUID(), utility.GenerateUUID()
	tableDSL, err := docsvc.BuiltinDocumentDSL(&entity.Document{ParserID: "table"})
	if err != nil {
		t.Fatal(err)
	}
	if err := db.Create(&entity.UserCanvas{ID: tableFlow, UserID: owner, Permission: "me", CanvasCategory: "dataflow_canvas", DSL: tableDSL}).Error; err != nil {
		t.Fatal(err)
	}
	parserKey := ""
	for key := range tableDSL["components"].(map[string]any) {
		if strings.HasPrefix(key, "Parser:") {
			parserKey = key
		}
	}
	if parserKey == "" {
		t.Fatal("table parser missing")
	}
	sheet := map[string]any{"output_format": "json", "column_mode": "manual", "suffix": []any{"tsv"}, "column_roles": map[string]any{"title": "indexing", "title_3": "metadata", "title_2": "metadata"}}
	flat := entity.JSONMap{"table_column_mode": "manual", "table_column_roles": sheet["column_roles"]}
	builtin := common.ExtractPipelineDefaults(tableDSL)[parserKey].(map[string]any)["spreadsheet"].(map[string]any)
	builtin["column_mode"] = "manual"
	builtin["column_roles"] = flat["table_column_roles"]
	legacyFlow := utility.GenerateUUID()
	legacy := common.DeepMergeMaps(nil, tableDSL)
	legacySheet := legacy["components"].(map[string]any)[parserKey].(map[string]any)["obj"].(map[string]any)["params"].(map[string]any)["spreadsheet"].(map[string]any)
	legacySheet["output_format"] = "html"
	if err := db.Create(&entity.UserCanvas{ID: legacyFlow, UserID: owner, Permission: "me", CanvasCategory: "dataflow_canvas", DSL: legacy}).Error; err != nil {
		t.Fatal(err)
	}
	for _, tc := range []struct {
		id, parser, flow string
		config           entity.JSONMap
		want             map[string]any
	}{
		{tableID, "naive", tableFlow, entity.JSONMap{parserKey: map[string]any{"spreadsheet": sheet}}, sheet},
		{utility.GenerateUUID(), "naive", legacyFlow, flat, builtin},
		{utility.GenerateUUID(), "table", "", flat, builtin},
	} {
		tableID := tc.id
		tableFile, tableSource := tableName, tableLoc
		if err := db.Create(&entity.Document{ID: tableID, KbID: kb, Name: &tableFile, Location: &tableSource, Type: "doc", ParserID: tc.parser, PipelineID: &tc.flow, Status: &active, ParserConfig: tc.config}).Error; err != nil {
			t.Fatal(err)
		}
		if _, code, err := docs.ParseChunks(t.Context(), owner, kb, &app.ParseFileRequest{DocumentIDs: []string{tableID}}); err != nil || code != 0 {
			t.Fatal(code, err)
		}
		wait()
		var tableDoc entity.Document
		if err := db.Where("id=?", tableID).Take(&tableDoc).Error; err != nil || tableDoc.Run == nil || *tableDoc.Run != "3" || tableDoc.ChunkNum != 2 {
			var tasks []entity.IngestionTask
			db.Where("document_id=?", tableID).Find(&tasks)
			t.Fatalf("table ingestion did not commit two rows: %v %d %+v", err, tableDoc.ChunkNum, tasks)
		}
		for _, key := range []string{"0:1", "0:2"} {
			chunkID := common.ChunkID(tableID, "\x00table:"+key+"\x00"+rowText)
			raw, err := engine.Get().GetChunk(t.Context(), "multirag_"+owner, chunkID, []string{kb})
			row, ok := raw.(map[string]any)
			if err != nil || !ok || row["doc_id"] != tableID || row["content_with_weight"] != rowText || row["__table_row_key__"] != nil || row["q_2_vec"] == nil {
				t.Fatal(key, err, row)
			}
		}
		columns, err := docs.GetDocumentMetadataByID(t.Context(), tableID, owner)
		if err != nil || !reflect.DeepEqual(columns, map[string]any{"title_3": []any{"001", "002"}, "title_2": []any{"red", "blue"}}) {
			t.Fatalf("table columns = %#v, error = %v", columns, err)
		}
		var snapshot entity.PipelineOperationLog
		if err := db.Where("document_id=?", tableID).Take(&snapshot).Error; err != nil {
			t.Fatal(err)
		}
		if got := common.ExtractPipelineDefaults(snapshot.DSL)[parserKey].(map[string]any)["spreadsheet"]; !reflect.DeepEqual(got, tc.want) {
			t.Fatal("wrong replay snapshot", got)
		}
		t.Logf("verified TSV rows, duplicate headers, vectors, metadata and replay parameters for %s, builtin=%v, flat=%v", tc.parser, tc.flow == "", tc.config["table_column_mode"] != nil)
	}

	if useResume {
		// A legacy NULL inherits the dataset canvas. New selections require
		// explicit modes, including the switch back to the dataset canvas.
		newID := utility.GenerateUUID()
		if err := db.Create(&entity.Document{ID: newID, KbID: kb, Name: &name, Location: &loc, Type: "doc", ParserID: "naive", Status: &active, ParserConfig: entity.JSONMap{}}).Error; err != nil {
			t.Fatal(err)
		}
		parser := "naive"
		checkSelection := func(parserID string, pipelineID *string, resolved string) {
			t.Helper()
			var stored entity.Document
			if err := db.Where("id=?", newID).First(&stored).Error; err != nil {
				t.Fatal(err)
			}
			if stored.ParserID != parserID || (stored.PipelineID == nil) != (pipelineID == nil) ||
				(pipelineID != nil && *stored.PipelineID != *pipelineID) || docsvc.ResolveIngestionPipelineID(&stored, &dataset) != resolved {
				t.Fatalf("unexpected document selection: parser=%q pipeline=%v resolved=%q", stored.ParserID, stored.PipelineID, docsvc.ResolveIngestionPipelineID(&stored, &dataset))
			}
		}
		checkSelection(parser, nil, canvas)
		for _, tc := range []struct {
			field string
			req   docsvc.UpdateDatasetDocumentRequest
			want  string
		}{
			{"parser_id", docsvc.UpdateDatasetDocumentRequest{ParseType: new(1), ParserID: &parser}, ""},
			{"pipeline_id", docsvc.UpdateDatasetDocumentRequest{ParseType: new(2), PipelineID: &canvas}, canvas},
		} {
			legacy := docsvc.UpdateDatasetDocumentRequest{ParserID: tc.req.ParserID}
			if _, code, err := docs.UpdateDatasetDocument(t.Context(), owner, kb, newID, &legacy, map[string]bool{tc.field: true}); code != common.CodeDataError || err == nil || err.Error() != "parse_type is required when selecting a parser" {
				t.Fatal("legacy request", tc.field, code, err)
			}
			if tc.field == "parser_id" {
				checkSelection(parser, nil, canvas)
			} else {
				checkSelection(parser, &empty, "")
			}
			if _, code, err := docs.UpdateDatasetDocument(t.Context(), owner, kb, newID, &tc.req, map[string]bool{"parse_type": true, tc.field: true}); err != nil || code != 0 {
				t.Fatal(tc.field, code, err)
			}
			if tc.field == "parser_id" {
				checkSelection(parser, &tc.want, tc.want)
			} else {
				checkSelection("", &tc.want, tc.want)
			}
		}
	}
	t.Run("dataset_compilation", func(t *testing.T) { verifyCompilerDelivery(t, db, owner, kb, name, text, wait) })
}

// Verify the same checked-in graph a user can save from Web, with an actual
// tenant registration and HTTP model, not a replacement component or worker.
func verifyCompilerDelivery(t *testing.T, db *gorm.DB, owner, kb, name, source string, wait func()) {
	t.Helper()
	ctx := t.Context()
	store := storage.GetStorageFactory().GetStorage()
	const active = "1"
	status := active
	group, template, canvas, doc := utility.GenerateUUID(), utility.GenerateUUID(), utility.GenerateUUID(), utility.GenerateUUID()
	provider, instance, model, key := utility.GenerateUUID(), utility.GenerateUUID(), utility.GenerateUUID(), utility.GenerateUUID()
	var calls atomic.Int32
	modelHTTP := testsupport.NewHTTP(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var body struct {
			Model     string
			MaxTokens int `json:"max_tokens"`
			Messages  []struct{ Role, Content string }
		}
		if r.Method != "POST" || r.URL.Path != "/v1/chat/completions" || r.Header.Get("Authorization") != "Bearer "+key || json.NewDecoder(r.Body).Decode(&body) != nil || body.Model != "gpt-4o-mini" || len(body.Messages) != 2 {
			t.Error("compiler issued the wrong model request")
			w.WriteHeader(http.StatusBadRequest)
			return
		}
		expected := source
		if calls.Add(1) > 1 {
			expected = compileSummary
		}
		// The model's registered output budget is independent of the tree
		// node target. Source text must stay out of the trusted instruction.
		system, user := body.Messages[0], body.Messages[1]
		if system.Role != "system" || system.Content != "Write a title on the first line, then summarize in the source language in at most 512 tokens." {
			t.Errorf("unexpected tree instruction %q %q", system.Role, system.Content)
		}
		if body.MaxTokens != 1024 {
			t.Errorf("tree request max_tokens = %d, want the registered limit 1024", body.MaxTokens)
		}
		prompt, paragraphs, ok := strings.Cut(user.Content, "\nParagraphs:\n")
		if user.Role != "user" || !ok || !strings.Contains(prompt, "First line: a concise title only.") || strings.Contains(user.Content, "{cluster_content}") || strings.TrimSpace(paragraphs) != expected {
			t.Errorf("wrong tree template or source in %q message %q, want source %q", user.Role, user.Content, expected)
		}
		w.Header().Set("Content-Type", "application/json")
		if err := json.NewEncoder(w).Encode(map[string]any{"id": "test", "model": "gpt-4o-mini", "object": "chat.completion", "choices": []any{map[string]any{"index": 0, "message": map[string]any{"role": "assistant", "content": "\n  " + compileSummary + "  \n"}, "finish_reason": "stop"}}, "usage": map[string]int{"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}}); err != nil {
			t.Error(err)
		}
	}))
	var example struct{ DSL entity.JSONMap }
	if err := json.Unmarshal(templates.Compiler, &example); err != nil {
		t.Fatal(err)
	}
	components := example.DSL["components"].(map[string]any)
	node := components["Compiler:KnownSwiftLions"].(map[string]any)
	delete(components, "Compiler:KnownSwiftLions")
	components["Compiler:Saved"] = node
	node["obj"] = map[string]any{"component_name": "Compiler", "params": map[string]any{"compilation_template_group_id": group}}
	components["TokenChunker:SixApplesFall"].(map[string]any)["downstream"] = []string{"Compiler:Saved"}
	delete(example.DSL, "graph")
	location := "source-" + doc
	journal := testsupport.NewCase(t)
	journal.Event("reserve-compiler", map[string]any{"bucket": kb, "key": location, "tenant": owner, "dataset": kb, "doc": doc})
	if err := store.Put(t.Context(), kb, location, []byte(source)); err != nil {
		t.Fatal(err)
	}
	for _, row := range []any{
		&entity.TenantModelProvider{ID: provider, TenantID: owner, ProviderName: "OpenAI"},
		&entity.TenantModelInstance{ID: instance, ProviderID: provider, InstanceName: "scoped", APIKey: key, Status: "active", Extra: fmt.Sprintf(`{"region":"default","base_url":"%s/v1/"}`, modelHTTP.URL)},
		&entity.TenantModel{ID: model, ProviderID: provider, InstanceID: instance, ModelName: "gpt-4o-mini", ModelType: int(entity.ModelTypeChat), Status: "active", Extra: `{"max_tokens":1024,"model_types":["chat"]}`},
		&entity.CompilationTemplateGroup{ID: group, TenantID: owner, Name: "scoped", Scope: "private", Templates: entity.JSONSlice{map[string]any{"id": template, "name": "outline", "kind": "tree", "config": map[string]any{"kind": "tree", "llm_id": model, "raptor": map[string]any{"clustering_threshold": 0.3, "clustering_ratio": 0.5}}}}},
		&entity.UserCanvas{ID: canvas, UserID: owner, DSL: example.DSL, Permission: "me", CanvasCategory: "dataflow_canvas"},
		&entity.Document{ID: doc, KbID: kb, Name: &name, Location: &location, Type: "doc", PipelineID: &canvas, Status: &status, ParserConfig: entity.JSONMap{}},
	} {
		if err := db.Create(row).Error; err != nil {
			t.Fatal(err)
		}
	}
	if err := db.Model(&entity.Knowledgebase{}).Where("id=?", kb).Update("doc_num", gorm.Expr("doc_num+1")).Error; err != nil {
		t.Fatal(err)
	}
	docs := docsvc.NewDocumentService()
	if code, err := docs.Ingest(ctx, owner, &docsvc.IngestDocumentRequest{DocIDs: []string{doc}, Run: "1"}); code != 0 || err != nil {
		t.Fatal("compile ingestion", code, err)
	}
	wait()
	var task entity.IngestionTask
	if err := db.Where("document_id=?", doc).Take(&task).Error; err != nil || task.Status != common.IngestionTaskCompleted || calls.Load() != 2 {
		var logs []entity.IngestionTaskLog
		if err := db.Where("task_id=?", task.ID).Find(&logs).Error; err != nil {
			t.Error(err)
		}
		for _, row := range logs {
			t.Log(row.Component, row.Message)
		}
		t.Fatal("compiler task not committed", err, task.Status, calls.Load())
	}

	read := func(revision int64) []map[string]any {
		t.Helper()
		var job entity.KnowledgeCompileJob
		for deadline := time.Now().Add(20 * time.Second); time.Now().Before(deadline); {
			if err := db.Where("tenant_id=? AND dataset_id=?", owner, kb).Take(&job).Error; err != nil {
				t.Fatal(err)
			}
			if job.Applied == revision && job.Revision == revision && job.PendingRevision == 0 && job.ClaimToken == "" {
				var rows []map[string]any
				if err := json.Unmarshal([]byte(job.Published), &rows); err != nil {
					t.Fatal(err)
				}
				return rows
			}
			time.Sleep(50 * time.Millisecond)
		}
		t.Fatalf("pending compilation %d applied=%d revision=%d prepared=%d", revision, job.Applied, job.Revision, job.PendingRevision)
		return nil
	}
	rows := read(1)
	if len(rows) == 0 {
		t.Fatal("no dataset products")
	}
	base := "multirag_" + owner
	index := engine.Get()
	manager := index.(engine.ManagementChunkReader)
	var snapshot entity.KnowledgeCompileDoc
	if err := db.Where("tenant_id=? AND dataset_id=? AND doc_id=?", owner, kb, doc).Take(&snapshot).Error; err != nil {
		t.Fatal(err)
	}
	var products []map[string]any
	if err := json.Unmarshal([]byte(snapshot.Products), &products); err != nil || len(products) != len(rows) {
		t.Fatal("document products", len(products), len(rows), err)
	}
	readChunk := func(id string, managed bool) map[string]any {
		t.Helper()
		var raw any
		var err error
		if managed {
			raw, err = manager.GetChunkForManagement(ctx, base, id, []string{kb})
		} else {
			raw, err = index.GetChunk(ctx, base, id, []string{kb})
		}
		if err != nil {
			t.Fatal(err)
		}
		if raw == nil {
			return nil
		}
		return raw.(map[string]any)
	}
	for _, r := range products {
		id := r["id"].(string)
		hidden := readChunk(id, true)
		if r["kc_title"] != compileTitle || hidden["title_kwd"] != compileTitle || hidden["content_with_weight"] != compileSummary {
			t.Fatal("wrong document title or summary", r, hidden)
		}
		if hidden["doc_id"] != doc || hidden["compile_kwd"] != "tree" || readChunk(id, false) != nil {
			t.Fatal("prematurely public document product", id)
		}
	}
	for _, r := range rows {
		item := readChunk(r["id"].(string), false)
		if r["kc_title"] != compileTitle || item["title_kwd"] != compileTitle {
			t.Fatal("missing published title", r, item)
		}
		if item["doc_id"] != kb || item["compile_kwd"] != "tree" || item["q_2_vec"] == nil || item["content_with_weight"] != compileSummary || !reflect.DeepEqual(item["source_doc_ids"], []any{doc}) || !reflect.DeepEqual(item["compilation_template_ids"], []any{template}) {
			t.Fatal("missing indexed result", item)
		}
	}
	search := func(dataset string, expected []map[string]any) {
		t.Helper()
		page, err := index.Search(ctx, &types.SearchRequest{
			IndexNames: []string{base}, KbIDs: []string{dataset}, SelectFields: []string{"*"}, Limit: 10,
			Filter:     map[string]any{"compile_kwd": "tree"},
			MatchExprs: []any{&types.MatchDenseExpr{VectorColumnName: "q_2_vec", EmbeddingData: []float64{0, 1}, EmbeddingDataType: "float", DistanceType: "cosine", TopN: 5}},
		})
		if err != nil || page == nil || len(page.Chunks) != len(expected) {
			t.Fatalf("compiled dense search in %s, want %d, got %v, err %v", dataset, len(expected), page, err)
		}
		ids := make(map[string]bool, len(expected))
		for _, r := range expected {
			ids[r["id"].(string)] = true
		}
		for _, hit := range page.Chunks {
			id, _ := hit["id"].(string)
			if !ids[id] || hit["kb_id"] != kb || hit["doc_id"] != kb || hit["compile_kwd"] != "tree" || !reflect.DeepEqual(hit["compilation_template_ids"], []any{template}) || !reflect.DeepEqual(hit["source_doc_ids"], []any{doc}) {
				t.Fatal("unexpected compiled search hit", hit)
			}
			delete(ids, id)
		}
	}
	search(kb, rows)
	search(utility.GenerateUUID(), nil)
	sourceID := common.ChunkID(doc, source)
	if readChunk(sourceID, false)["doc_id"] != doc {
		t.Fatal("source hidden")
	}
	// A duplicate terminal delivery cannot enqueue a second compilation.
	if err := queueCompletedTask(task); err != nil {
		t.Fatal(err)
	}
	wait()
	if !reflect.DeepEqual(read(1), rows) {
		t.Fatal("duplicate delivery changed the compilation")
	}
	if redisengine.Get() != nil {
		retire := docsvc.NewDocumentDeleteService(db, redisengine.Get().GetClient(), index, store, serverconfig.EngineElasticsearch)
		if n, err := retire.DeleteDocuments(ctx, kb, owner, []string{doc}, false); err != nil || n != 1 {
			t.Fatal("delete compiled document", n, err, errors.Unwrap(err))
		}
		if len(read(2)) != 0 || readChunk(sourceID, true) != nil {
			t.Fatal("deleted document still published")
		}
		search(kb, nil)
		for _, r := range append(rows, products...) {
			if readChunk(r["id"].(string), true) != nil {
				t.Fatal("orphaned compiled product", r["id"])
			}
		}
		var count int64
		if err := db.Model(&entity.KnowledgeCompileDoc{}).Where("doc_id=?", doc).Count(&count).Error; err != nil || count != 0 {
			t.Fatal("dangling contribution", err, count)
		}
	}
	t.Log("verified compiler, scoped HTTP models, duplicate delivery, hidden source products and visible dataset rows")
}

const compileTitle = "Compiled summary"
const compileSummary = compileTitle + "\nSummary from the registered tenant model"

func queueCompletedTask(task entity.IngestionTask) error {
	data, err := json.Marshal(common.TaskMessage{TaskID: task.ID, TaskType: common.TaskTypeIngestionTask, DatasetCommitID: task.DatasetID, AttemptID: task.AttemptID})
	if err != nil {
		return err
	}
	return engine.GetMessageQueueEngine().PublishTask(common.IngestionTaskSubject, data)
}
