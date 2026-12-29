package handler_test

import (
	serverconfig "multirag/internal/server/config"
	docsvc "multirag/internal/service/document"
	"time"

	"bytes"
	"context"
	"database/sql"
	"encoding/json"
	"fmt"
	"mime/multipart"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"strconv"
	"strings"
	"sync"
	"testing"

	"github.com/gin-gonic/gin"
	"github.com/google/uuid"
	"github.com/redis/go-redis/v9"
	"gorm.io/driver/postgres"
	"gorm.io/gorm"
	"gorm.io/gorm/logger"
	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/engine/elasticsearch"
	"multirag/internal/engine/types"
	"multirag/internal/entity"
	"multirag/internal/handler"
	"multirag/internal/router"

	"multirag/internal/server/local"
	"multirag/internal/service"
	"multirag/internal/storage"
	"multirag/internal/testsupport"
	"multirag/internal/testsupport/scratch"
	"multirag/internal/tokenizer"
)

func patchTestID() string { return strings.ReplaceAll(uuid.NewString(), "-", "") }

type datasetAPIFixture struct {
	db                               *gorm.DB
	read                             *sql.DB
	owner, other, ownerKey, otherKey string
	api                              *httptest.Server
	journal                          *testsupport.CaseJournal
}

func newDatasetAPIFixture(t *testing.T) *datasetAPIFixture {
	t.Helper()
	target := os.Getenv("MULTIRAG_GO_PATCH_TEST_POSTGRES")
	if target == "" {
		if os.Getenv("REQUIRE_SERVICES") == "1" {
			t.Fatal("owned API test database required")
		}
		t.Skip("requires owned PostgreSQL database")
	}
	endpoint, err := url.Parse(target)
	if err != nil || endpoint.Hostname() != "127.0.0.1" || (endpoint.Path == "" || endpoint.Path == "/" || endpoint.Path == "/postgres") {
		t.Fatal("invalid scratch SQL address")
	}
	admin, err := sql.Open("pgx", target)
	if err != nil {
		t.Fatal("open scratch database")
	}
	t.Cleanup(func() { admin.Close() })
	schema := "patch_" + patchTestID()
	j := testsupport.NewCase(t)
	j.Event("reserve-sql", map[string]any{"database": endpoint.Path, "schema": schema})
	if _, err := admin.Exec("CREATE SCHEMA " + schema); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		if _, err := admin.Exec("DROP SCHEMA " + schema + " CASCADE"); err != nil {
			t.Error(err)
		}
		var remaining int
		if admin.QueryRow("SELECT count(*) FROM information_schema.schemata WHERE schema_name=$1", schema).Scan(&remaining) != nil || remaining != 0 {
			t.Error("SQL cleanup unconfirmed")
		}
		j.Event("sql-cleanup", map[string]any{"remaining_schemas": remaining})
	})
	params := endpoint.Query()
	params.Set("search_path", schema)
	endpoint.RawQuery = params.Encode()
	db, err := gorm.Open(postgres.Open(endpoint.String()), &gorm.Config{Logger: logger.Discard})
	if err != nil {
		t.Fatal("scratch connection failed")
	}
	pool, err := db.DB()
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { pool.Close() })
	read, err := sql.Open("pgx", endpoint.String())
	if err != nil {
		t.Fatal("independent connection failed")
	}
	t.Cleanup(func() { read.Close() })
	old := dao.DB
	dao.DB = db
	t.Cleanup(func() { dao.DB = old })
	if err := db.AutoMigrate(&entity.User{}, &entity.Tenant{}, &entity.UserTenant{}, &entity.APIToken{}, &entity.Knowledgebase{}, &entity.Document{}, &entity.File{}, &entity.File2Document{}, &entity.Task{}, &entity.MCPServer{}); err != nil {
		t.Fatal(err)
	}
	f := &datasetAPIFixture{db: db, read: read, owner: patchTestID(), other: patchTestID(), ownerKey: patchTestID(), otherKey: patchTestID(), journal: j}
	active := "1"
	for id, key := range map[string]string{f.owner: f.ownerKey, f.other: f.otherKey} {
		for _, row := range []any{&entity.User{ID: id, Nickname: id, Email: id + "@test.invalid", AccessToken: &key, Status: &active, IsActive: true, IsAuthenticated: true}, &entity.Tenant{ID: id, Status: &active}, &entity.UserTenant{ID: patchTestID(), UserID: id, TenantID: id, Role: "owner", Status: &active}, &entity.APIToken{TenantID: id, Token: key}} {
			if err := db.Create(row).Error; err != nil {
				t.Fatal("scratch identity setup failed")
			}
		}
	}
	oldAdmin := local.GetAdminStatus()
	local.SetAdminStatus(0, "isolated API test")
	t.Cleanup(func() { local.SetAdminStatus(oldAdmin.Status, oldAdmin.Reason) })
	return f
}
func (f *datasetAPIFixture) serve(t *testing.T, documents *docsvc.DocumentService) {
	t.Helper()
	app := gin.New()
	router.NewRouter(handler.NewAuthHandler(), nil, nil, handler.NewDocumentHandler(documents), nil, handler.NewSystemHandler(service.NewSystemService()), nil, nil, nil, nil, nil, nil, nil, nil, nil, nil, nil, nil, nil, nil, nil, nil).Setup(app)
	f.api = httptest.NewServer(app)
	t.Cleanup(f.api.Close)
}
func (f *datasetAPIFixture) request(t *testing.T, method, path, key, body string, status int, code common.ErrorCode) map[string]any {
	t.Helper()
	req, err := http.NewRequestWithContext(t.Context(), method, f.api.URL+path, strings.NewReader(body))
	if err != nil {
		t.Fatal(err)
	}
	if key != "" {
		req.Header.Set("Authorization", "Bearer "+key)
	}
	req.Header.Set("Content-Type", "application/json")
	res, err := f.api.Client().Do(req)
	if err != nil {
		t.Fatal("HTTP request failed")
	}
	defer res.Body.Close()
	var response map[string]any
	if json.NewDecoder(res.Body).Decode(&response) != nil || res.StatusCode != status || response["code"] != float64(code) {
		t.Fatalf("unexpected HTTP/business status %d/%v (want %d/%d)", res.StatusCode, response["code"], status, code)
	}
	return response
}

func TestUpdateDatasetDocumentHTTP(t *testing.T) {
	f := newDatasetAPIFixture(t)
	if err := f.db.AutoMigrate(&entity.UserCanvas{}); err != nil {
		t.Fatal(err)
	}
	t.Chdir("../..")
	index, err := elasticsearch.NewEngine(serverconfig.ElasticsearchConfig{Hosts: os.Getenv("MULTIRAG_GO_PATCH_TEST_ES")})
	if err != nil {
		t.Fatal("scratch Elasticsearch unavailable")
	}
	ctx := t.Context()
	objects, err := storage.NewMinioStorage(serverconfig.MinioConfig{Host: os.Getenv("MULTIRAG_GO_PATCH_TEST_MINIO"), User: os.Getenv("MULTIRAG_GO_PATCH_TEST_MINIO_USER"), Password: os.Getenv("MULTIRAG_GO_PATCH_TEST_MINIO_PASSWORD")})
	if err != nil {
		t.Fatal("scratch MinIO unavailable")
	}
	if err := tokenizer.Init(&tokenizer.PoolConfig{MinSize: 1, MaxSize: 2}); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(tokenizer.Close)
	svc := docsvc.NewDocumentService(index)
	runtime := redis.NewClient(&redis.Options{Addr: os.Getenv("MULTIRAG_GO_PATCH_TEST_REDIS")})
	t.Cleanup(func() { runtime.Close() })
	svc.SetDocumentDeleteService(docsvc.NewDocumentDeleteService(f.db, runtime, index, objects, serverconfig.EngineElasticsearch))
	f.serve(t, svc)
	kb, doc, file, sibling := patchTestID(), patchTestID(), patchTestID(), patchTestID()
	foreignKB := patchTestID()
	base := "multirag_" + f.owner
	f.journal.Event("reserve-document-stores", map[string]any{"chunk_index": base, "metadata_index": service.BuildMetadataIndexName(f.owner), "bucket": kb, "dataset": kb, "document": doc, "file": file})
	name, otherName, status, run := "old.pdf", "used.pdf", "1", "3"
	for _, row := range []any{
		&entity.UserCanvas{ID: "pipeline-one", UserID: f.owner, CanvasCategory: "dataflow_canvas", DSL: entity.JSONMap{
			"components": map[string]any{
				"File":  map[string]any{"obj": map[string]any{"component_name": "File", "params": map[string]any{}}},
				"read":  map[string]any{"obj": map[string]any{"component_name": "Parser", "params": map[string]any{"pdf": map[string]any{"parse_method": "plain_text", "remove_toc": true}}}},
				"split": map[string]any{"obj": map[string]any{"component_name": "TokenChunker", "params": map[string]any{"chunk_token_size": 256}}},
			},
		}},
		&entity.UserCanvas{ID: "pipeline-foreign", UserID: f.other, CanvasCategory: "dataflow_canvas"},
		&entity.Knowledgebase{ID: kb, TenantID: f.owner, Name: "patch", CreatedBy: f.owner, Status: &status, TokenNum: 20, ChunkNum: 8},
		&entity.Knowledgebase{ID: foreignKB, TenantID: f.other, Name: "other", CreatedBy: f.other, Status: &status},
		&entity.Document{ID: doc, KbID: kb, ParserID: "naive", Type: "doc", CreatedBy: f.owner, Name: &name, Location: &name, Suffix: "pdf", Status: &status, Run: &run, TokenNum: 10, ChunkNum: 2, Progress: 1, ProcessDuration: 3, ParserConfig: entity.JSONMap{"raptor": map[string]any{"enabled": true}, "keep": "v"}},
		&entity.Document{ID: sibling, KbID: kb, ParserID: "tag", Type: "doc", CreatedBy: f.owner, Name: &otherName, Suffix: "pdf", Status: &status, ParserConfig: entity.JSONMap{}},
		&entity.File{ID: file, ParentID: kb, TenantID: f.owner, CreatedBy: f.owner, Name: name, Location: &name, Type: "doc"},
		&entity.File2Document{ID: patchTestID(), FileID: &file, DocumentID: &doc},
	} {
		if err := f.db.Create(row).Error; err != nil {
			t.Fatal(err)
		}
	}
	if err := index.CreateChunkStore(ctx, base, kb, 4, "naive"); err != nil {
		t.Fatal(err)
	}
	// A unique tenant owns each physical test index.
	t.Cleanup(func() {
		req, _ := http.NewRequest(http.MethodDelete, os.Getenv("MULTIRAG_GO_PATCH_TEST_ES")+"/"+base, nil)
		res, err := http.DefaultClient.Do(req)
		if err != nil {
			t.Error(err)
		} else {
			res.Body.Close()
			if res.StatusCode != 200 {
				t.Error("chunk index cleanup")
			}
		}
		if err := index.DropMetadataStore(context.Background(), f.owner); err != nil {
			t.Error(err)
		}
	})
	rows := []map[string]any{{"id": "chunk-one", "kb_id": kb, "doc_id": doc, "img_id": kb + "-page-image", "available_int": 1}, {"id": "chunk-two", "kb_id": kb, "doc_id": doc, "available_int": 1}, {"id": "other", "kb_id": kb, "doc_id": sibling, "img_id": kb + "-" + name, "available_int": 1}}
	if _, err := index.InsertChunks(ctx, rows, base, kb); err != nil {
		t.Fatal(err)
	}
	for _, key := range []string{"page-image", "chunk-two", name} {
		if err := objects.Put(t.Context(), kb, key, []byte("image or source")); err != nil {
			t.Fatal(err)
		}
	}
	t.Cleanup(func() {
		cleanup, cancel := context.WithTimeout(context.WithoutCancel(t.Context()), 30*time.Second)
		defer cancel()
		for _, key := range []string{"page-image", "chunk-two", name} {
			if err := objects.Remove(cleanup, kb, key); err != nil {
				t.Error(err)
			}
		}
		if err := objects.RemoveBucket(cleanup, kb); err != nil {
			t.Error(err)
		}
	})
	path := "/api/v1/datasets/" + kb + "/documents/" + doc
	patch := func(body string, code common.ErrorCode) map[string]any {
		t.Helper()
		response := f.request(t, "PATCH", path, f.ownerKey, body, 200, code)
		if code == 0 {
			data, ok := response["data"].(map[string]any)
			if !ok || response["message"] != "success" {
				t.Fatal("missing document PATCH success envelope")
			}
			if _, ok := data["pipeline_id"]; !ok {
				t.Fatal("missing pipeline_id in document PATCH response")
			}
		}
		return response
	}
	snapshot := func() string {
		var value string
		err := f.read.QueryRow("SELECT concat((SELECT jsonb_agg(to_jsonb(d) ORDER BY id) FROM t_ai_documents d),(SELECT jsonb_agg(to_jsonb(f) ORDER BY id) FROM t_ai_files f),(SELECT jsonb_agg(to_jsonb(k) ORDER BY id) FROM t_ai_knowledgebases k))").Scan(&value)
		if err != nil {
			t.Fatal(err)
		}
		return value
	}
	before := snapshot()
	f.request(t, "PATCH", path, "", "{}", 401, 401)
	f.request(t, "PATCH", path, f.otherKey, `{"name":"wrong.pdf"}`, 200, common.CodeDataError)
	f.request(t, "PATCH", "/api/v1/datasets/"+foreignKB+"/documents/"+doc, f.otherKey, "{}", 200, common.CodeDataError)
	if got := patch(`{"progress":1.05}`, common.CodeDataError)["message"]; got != "Field: <progress> - Message: <Input should be less than or equal to 1> - Value: <1.05>" {
		t.Fatalf("unexpected progress boundary error: %v", got)
	}
	for _, body := range []string{`{"name":"bad.txt"}`, `{"name":"` + strings.Repeat("文", 84) + `.pdf"}`} {
		patch(body, common.CodeArgumentError)
	}
	if got := patch(`{"name":13}`, common.CodeDataError)["message"]; got != "Field: <name> - Message: <Input should be a valid string>" {
		t.Fatal("invalid name type not reported", got)
	}
	for _, body := range []string{
		`{"name":"used.pdf"}`, `{"name":null}`, `{"Name":"ignored.pdf"}`, `{"unknown":"ignored"}`,
		`{"chunk_method":null}`, `{"chunk_method":"missing"}`, `{"chunk_method":"book","pipeline_id":""}`,
		`{"enabled":null}`, `{"chunk_count":0}`, `{"token_count":11}`, `{"progress":0}`, `{"chunk_method":""}`,
		`{"meta_fields":null}`, `{"meta_fields":{"bad":{"nested":true}}}`, "null", "[]",
	} {
		patch(body, common.CodeDataError)
	}
	for _, body := range []string{
		`{"pipeline_id":"pipeline-one"}`,
		`{"parser_id":"qa"}`,
		`{"pipeline_id":null}`,
		`{"parse_type":null}`,
		`{"parse_type":1}`,
		`{"parse_type":2}`,
		`{"parse_type":1,"parser_id":" "}`,
		`{"parse_type":1,"parser_id":"tag"}`,
		`{"parse_type":2,"pipeline_id":""}`,
		`{"parse_type":3,"pipeline_id":"pipeline-one"}`,
		`{"parse_type":2,"pipeline_id":"pipeline-one","parser_id":"paper","chunk_method":"manual"}`,
		`{"parse_type":2,"pipeline_id":"pipeline-foreign","parser_id":"paper"}`,
		`{"parse_type":1,"parser_id":"qa","chunk_method":"book"}`,
		`{"parse_type":2,"pipeline_id":"pipeline-foreign"}`,
		`{"parse_type":2,"pipeline_id":"missing"}`,
	} {
		patch(body, common.CodeDataError)
	}
	if before != snapshot() {
		t.Fatal("denied PATCH changed SQL")
	}
	f.journal.Event("denied-requests-readback", map[string]any{"same_document_file_dataset_rows": true})
	const parserSettings = `{"parser_config":{"keep":"v"}}`
	inherited := patch(parserSettings, 0)
	if inherited["data"].(map[string]any)["pipeline_id"] != nil {
		t.Fatal("expected explicit null for inherited pipeline")
	}
	f.journal.Event("document-parser-choice", map[string]any{"selection": "inherited", "request": parserSettings, "response": inherited})
	patch(`{"name":"renamed.pdf","enabled":0,"parser_config":{"nested":{"value":9007199254740993}},"meta_fields":{"old":"first"}}`, 0)
	var fileName, docName, nested string
	if f.read.QueryRow("SELECT d.name,f.name,d.parser_config#>>'{nested,value}' FROM t_ai_documents d,t_ai_files f WHERE d.id=$1 AND f.id=$2", doc, file).Scan(&docName, &fileName, &nested) != nil || fileName != "renamed.pdf" || docName != fileName || nested != "9007199254740993" {
		t.Fatal("rename or precise parser config lost")
	}
	chunks := func(id string) []map[string]any {
		result, err := index.Search(ctx, &types.SearchRequest{IndexNames: []string{base}, KbIDs: []string{kb}, Filter: map[string]any{"doc_id": id}, IncludeUnavailable: true, Limit: 5})
		if err != nil {
			t.Fatal(err)
		}
		return result.Chunks
	}
	renamed := chunks(doc)
	if len(renamed) != 2 {
		t.Fatal("renamed chunks unavailable")
	}
	for _, row := range renamed {
		if row["docnm_kwd"] != docName || row["title_tks"] == "" || row["title_tks"] == nil || row["available_int"] != float64(0) {
			t.Fatal("chunk title/status readback mismatch")
		}
	}
	reply := patch(`{"enabled":1,"meta_fields":{"fresh":"second"}}`, 0)["data"].(map[string]any)
	meta := reply["meta_fields"].(map[string]any)
	if reply["status"] != "1" || len(meta) != 1 || meta["fresh"] != "second" {
		t.Fatal("re-enable or metadata replacement failed")
	}
	// Cause a real index rejection after the SQL and metadata writes have been staged.
	blockIndex := func(block bool) {
		t.Helper()
		r, err := http.NewRequest(http.MethodPut, os.Getenv("MULTIRAG_GO_PATCH_TEST_ES")+"/"+base+"/_settings", strings.NewReader(`{"index.blocks.write":`+strconv.FormatBool(block)+`}`))
		if err != nil {
			t.Fatal(err)
		}
		r.Header.Set("Content-Type", "application/json")
		res, err := http.DefaultClient.Do(r)
		if err != nil {
			t.Fatal(err)
		}
		defer res.Body.Close()
		if res.StatusCode != 200 {
			t.Fatal("index write block", res.StatusCode)
		}
	}
	blockIndex(true)
	before = snapshot()
	patch(`{"enabled":0,"name":"uncommitted.pdf","meta_fields":{"uncommitted":"x"}}`, common.CodeServerError)
	blockIndex(false)
	if before != snapshot() {
		t.Fatal("index failure left SQL writes behind")
	}
	preserved := patch("{}", 0)["data"].(map[string]any)["meta_fields"].(map[string]any)
	if len(preserved) != 1 || preserved["fresh"] != "second" {
		t.Fatal("index failure lost previous metadata")
	}
	f.journal.Event("index-failure-readback", map[string]any{"sql_unchanged": true, "metadata_restored": true})
	patch(`{"meta_fields":{}}`, 0)
	if rows, err := index.Search(ctx, &types.SearchRequest{IndexNames: []string{service.BuildMetadataIndexName(f.owner)}, KbIDs: []string{kb}, Filter: map[string]any{"id": doc}, IncludeUnavailable: true, Limit: 1}); err != nil || len(rows.Chunks) != 0 {
		t.Fatal("metadata clear failed")
	}
	// Force the SQL write after File rename to fail; read both rows afresh.
	if err := f.db.Exec("ALTER TABLE t_ai_documents ADD CHECK (name <> 'rollback.pdf')").Error; err != nil {
		t.Fatal(err)
	}
	before = snapshot()
	patch(`{"name":"rollback.pdf","meta_fields":{"lost":"x"}}`, common.CodeServerError)
	if before != snapshot() {
		t.Fatal("file/document rollback failed")
	}
	f.journal.Event("rename-status-metadata-readback", map[string]any{"linked_names_matched": true, "chunk_titles_and_disabled_status": true, "enabled_again": true, "replaced_then_cleared": true, "failed_write_rolled_back": true})
	blockIndex(true)
	before = snapshot()
	patch(`{"parse_type":2,"pipeline_id":"pipeline-one"}`, common.CodeServerError)
	blockIndex(false)
	bytes, readErr := objects.Get(t.Context(), kb, "page-image")
	fallback, fallbackErr := objects.Get(t.Context(), kb, "chunk-two")
	sqlPreserved := before == snapshot()
	remaining := len(chunks(doc))
	imagePreserved := readErr == nil && string(bytes) == "image or source"
	fallbackPreserved := fallbackErr == nil && string(fallback) == "image or source"
	f.journal.Event("blocked-reparse-readback", map[string]any{"sql_preserved": sqlPreserved, "remaining_chunks": remaining, "original_image_preserved": imagePreserved, "fallback_image_preserved": fallbackPreserved})
	if !sqlPreserved || remaining != 2 || !imagePreserved || !fallbackPreserved {
		t.Fatal("blocked reparse left SQL, chunks or original image inconsistent")
	}
	// Reject object deletes at the real store after ES has removed the chunks.
	// A fresh service instance must recover the image addresses on retry.
	rejected, err := storage.NewMinioStorage(serverconfig.MinioConfig{Host: os.Getenv("MULTIRAG_GO_PATCH_TEST_MINIO"), User: "unregistered", Password: patchTestID()})
	if err != nil {
		t.Fatal("object fault fixture unavailable")
	}
	svc.SetDocumentDeleteService(docsvc.NewDocumentDeleteService(f.db, runtime, index, rejected, serverconfig.EngineElasticsearch))
	patch(`{"parse_type":2,"pipeline_id":"pipeline-one"}`, common.CodeServerError)
	receipt := fmt.Sprintf("document-reparse-images:%q:%q:%q", f.owner, kb, doc)
	remainingKeys, err := runtime.SCard(ctx, receipt).Result()
	if err != nil || remainingKeys != 2 || before != snapshot() || len(chunks(doc)) != 0 || !objects.ObjExist(t.Context(), kb, "page-image") || !objects.ObjExist(t.Context(), kb, "chunk-two") {
		t.Fatal("object rejection lost retry addresses or changed SQL")
	}
	f.journal.Event("object-rejection-readback", map[string]any{"remaining_chunks": 0, "remaining_owned_images": 2, "pending_addresses": remainingKeys, "sql_preserved": true})
	svc = docsvc.NewDocumentService(index)
	svc.SetDocumentDeleteService(docsvc.NewDocumentDeleteService(f.db, runtime, index, objects, serverconfig.EngineElasticsearch))
	f.serve(t, svc)
	reply = patch(`{"parse_type":2,"pipeline_id":"pipeline-one","parser_id":"paper","parser_config":{"read":{"pdf":{"remove_toc":false,"pages":[[4,4],[2,2],[1,2]]}},"split":{"chunk_token_size":128}}}`, 0)["data"].(map[string]any)
	if reply["pipeline_id"] != "pipeline-one" || reply["parser_id"] != "" || reply["chunk_method"] != nil {
		t.Fatal("custom pipeline missing from document PATCH response")
	}
	var method, pipeline, state string
	var tokens, count, kbTokens, kbCount int
	if err := f.read.QueryRow("SELECT d.parser_id,d.pipeline_id,d.run,d.token_num,d.chunk_num,k.token_num,k.chunk_num FROM t_ai_documents d JOIN t_ai_knowledgebases k ON d.kb_id=k.id WHERE d.id=$1", doc).Scan(&method, &pipeline, &state, &tokens, &count, &kbTokens, &kbCount); err != nil || method != "" || pipeline != "pipeline-one" || state != "0" || tokens != 0 || count != 0 || kbTokens != 10 || kbCount != 6 {
		t.Fatal("reparse SQL counter/pipeline readback failed", err)
	}
	if len(chunks(doc)) != 0 || len(chunks(sibling)) != 1 || objects.ObjExist(t.Context(), kb, "page-image") || objects.ObjExist(t.Context(), kb, "chunk-two") || !objects.ObjExist(t.Context(), kb, name) {
		t.Fatal("index/object cleanup scope mismatch")
	}
	if remaining, err := runtime.Exists(ctx, receipt).Result(); err != nil || remaining != 0 {
		t.Fatal("acknowledged cleanup left a receipt")
	}
	// Check the committed snapshot independently of the PATCH response.
	checkPipeline := func(size int) {
		t.Helper()
		var matches bool
		if err := f.read.QueryRow("SELECT parser_config#>>'{read,pdf,parse_method}'='plain_text' AND parser_config#>>'{read,pdf,remove_toc}'='false' AND parser_config#>'{read,pdf,pages}'='[[1,2],[4,4]]'::jsonb AND (parser_config#>>'{split,chunk_token_size}')::int=$2 FROM t_ai_documents WHERE id=$1", doc, size).Scan(&matches); err != nil || !matches {
			t.Fatal("sparse pipeline snapshot", err)
		}
	}
	checkPipeline(128)
	before = snapshot()
	for _, body := range []string{`{"parser_config":{"read":{"pdf":{"pages":[[1,2],[4,3]]}}}}`, `{"parser_config":{"split":{"outputs":{}}}}`, `{"parser_config":{"unknown":{"chunk_token_size":3}}}`, `{"parser_config":{"File":{"name":"file"}}}`} {
		patch(body, common.CodeDataError)
	}
	if before != snapshot() {
		t.Fatal("rejected pipeline parameters changed SQL")
	}
	edited := patch(`{"parser_config":{"split":{"chunk_token_size":64},"raptor":{"do_raptor":false}}}`, 0)["data"].(map[string]any)
	if edited["pipeline_id"] != "pipeline-one" || edited["parser_config"].(map[string]any)["raptor"].(map[string]any)["do_raptor"] != false {
		t.Fatal("joint node and global edit failed")
	}
	checkPipeline(64)
	// Editing presentation and metadata must not implicitly select a parser.
	metadataOnly := patch(`{"meta_fields":{"stage":"review,final","tags":["one,two"," two|three "]}}`, 0)["data"].(map[string]any)
	fields := metadataOnly["meta_fields"].(map[string]any)
	if fields["stage"] != "review,final" || fmt.Sprint(fields["tags"]) != "[one two three]" {
		t.Fatal("patch must split and de-duplicate lists only", fields)
	}
	if metadataOnly["pipeline_id"] != "pipeline-one" ||
		f.read.QueryRow("SELECT pipeline_id FROM t_ai_documents WHERE id=$1", doc).Scan(&pipeline) != nil || pipeline != "pipeline-one" {
		t.Fatal("metadata update lost the selected pipeline")
	}
	f.journal.Event("document-parser-preserved", map[string]any{"pipeline_id": pipeline, "metadata_only": true})
	const chooseBuiltin = `{"parse_type":1,"parser_id":"qa"}`
	builtin := patch(chooseBuiltin, 0)
	f.journal.Event("document-parser-choice", map[string]any{"selection": "builtin", "request": chooseBuiltin, "response": builtin})
	reply = builtin["data"].(map[string]any)
	if reply["parser_id"] != "qa" || reply["pipeline_id"] != "" {
		t.Fatal("builtin selection did not override the custom pipeline")
	}
	reply = patch(`{"chunk_method":"book"}`, 0)["data"].(map[string]any)
	var aliasReadback bool
	if err := f.read.QueryRow("SELECT parser_id='book' AND pipeline_id='' AND chunk_num=0 AND token_num=0 FROM t_ai_documents WHERE id=$1", doc).Scan(&aliasReadback); err != nil || !aliasReadback {
		t.Fatal("document parser selection not stored", err)
	}
	if reply["parser_id"] != "book" || reply["pipeline_id"] != "" {
		t.Fatal("parser_id selection did not preserve the builtin override")
	}
	reply = patch(`{"parse_type":1,"parser_id":"manual"}`, 0)["data"].(map[string]any)
	if reply["parser_id"] != "manual" || len(reply["parser_config"].(map[string]any)) == 0 {
		t.Fatal("builtin parser defaults lost")
	}
	if err := f.read.QueryRow("SELECT token_num,chunk_num FROM t_ai_knowledgebases WHERE id=$1", kb).Scan(&kbTokens, &kbCount); err != nil || kbTokens != 10 || kbCount != 6 {
		t.Fatal("retry double-subtracted counters")
	}
	f.journal.Event("reparse-readback", map[string]any{"remaining_doc_chunks": 0, "remaining_sibling_chunks": 1, "remaining_kb_tokens": kbTokens, "remaining_kb_chunks": kbCount, "image_objects_removed": 2, "source_preserved": true})
	// Two concurrent renames to one unused name can only have one winner.
	var wg sync.WaitGroup
	codes := make(chan float64, 2)
	for _, id := range []string{doc, sibling} {
		wg.Go(func() {
			r, _ := http.NewRequestWithContext(ctx, "PATCH", f.api.URL+"/api/v1/datasets/"+kb+"/documents/"+id, strings.NewReader(`{"name":"race.pdf"}`))
			r.Header.Set("Authorization", "Bearer "+f.ownerKey)
			res, err := f.api.Client().Do(r)
			if err != nil {
				return
			}
			defer res.Body.Close()
			var resp struct{ Code float64 }
			if json.NewDecoder(res.Body).Decode(&resp) == nil {
				codes <- resp.Code
			}
		})
	}
	wg.Wait()
	close(codes)
	outcomes := map[float64]int{}
	for code := range codes {
		outcomes[code]++
	}
	if outcomes[0] != 1 || outcomes[float64(common.CodeDataError)] != 1 {
		t.Fatal("concurrent rename results", outcomes)
	}
	// Historical tag rows can be renamed, but cannot be selected for reparse again.
	siblingPath := "/api/v1/datasets/" + kb + "/documents/" + sibling
	f.request(t, "PATCH", siblingPath, f.ownerKey, `{"parse_type":1,"parser_id":"tag"}`, 200, common.CodeDataError)
	f.request(t, "PATCH", siblingPath, f.otherKey, `{"parse_type":1,"parser_id":"qa"}`, 200, common.CodeDataError)
	if err := f.read.QueryRow("SELECT parser_id FROM t_ai_documents WHERE id=$1", sibling).Scan(&method); err != nil || method != "tag" || len(chunks(sibling)) != 1 {
		t.Fatal("legacy parser or chunks changed before explicit migration", method, err)
	}
	// SQL counters may be zero even when the document index contains a row.
	f.request(t, "PATCH", "/api/v1/datasets/"+kb+"/documents/"+sibling, f.ownerKey, `{"parse_type":1,"parser_id":"qa"}`, 200, 0)
	if len(chunks(sibling)) != 0 || !objects.ObjExist(t.Context(), kb, name) {
		t.Fatal("zero-counter reparse left chunks or deleted the sibling source")
	}
	if err := f.read.QueryRow("SELECT token_num,chunk_num FROM t_ai_knowledgebases WHERE id=$1", kb).Scan(&kbTokens, &kbCount); err != nil || kbTokens != 10 || kbCount != 6 {
		t.Fatal("zero-counter reparse changed dataset totals")
	}

}

type documentRoutes struct {
	*docsvc.DocumentService
	actor string
	docs  []string
}

func (r *documentRoutes) BatchUpdateDocumentMetadatas(_ context.Context, actor, dataset string, selector *docsvc.MetadataSelector, updates []docsvc.MetadataUpdate, deletes []docsvc.MetadataDelete) (*docsvc.BatchUpdateMetadatasResponse, common.ErrorCode, error) {
	if dataset != "dataset" || len(updates) != 1 || updates[0].ValueType != "number" || len(deletes) != 1 {
		return nil, common.CodeDataError, fmt.Errorf("invalid route")
	}
	r.actor, r.docs = actor, selector.DocumentIDs
	return &docsvc.BatchUpdateMetadatasResponse{Updated: 1, MatchedDocs: 2}, 0, nil
}
func (r *documentRoutes) UploadDocumentInfos(_ context.Context, actor string, files []*multipart.FileHeader) ([]service.AgentUploadDescriptor, common.ErrorCode, error) {
	r.actor = actor
	descriptors := make([]service.AgentUploadDescriptor, len(files))
	for i, file := range files {
		descriptors[i] = service.AgentUploadDescriptor{Name: file.Filename, CreatedBy: actor}
	}
	return descriptors, 0, nil
}
func (r *documentRoutes) UploadDocumentInfoByURL(_ context.Context, actor, rawURL string) (*service.AgentUploadDescriptor, common.ErrorCode, error) {
	r.actor = actor
	return &service.AgentUploadDescriptor{Name: rawURL, CreatedBy: actor}, 0, nil
}
func TestDocumentMetadataBatchAndUploadHTTP(t *testing.T) {
	svc := &documentRoutes{}
	h := handler.NewDocumentHandler(svc)
	app := gin.New()
	app.Use(func(c *gin.Context) {
		if c.GetHeader("X-Actor") != "" {
			c.Set("user", &entity.User{ID: "actor"})
		}
	})
	app.POST("/:dataset_id/metadata/update", h.MetadataBatchUpdate)
	app.PATCH("/:dataset_id/documents/metadatas", h.UpdateDocumentMetadatas)
	app.POST("/documents/upload", h.UploadInfo)
	send := func(req *http.Request, code common.ErrorCode) any {
		t.Helper()
		svc.actor = ""
		recorder := httptest.NewRecorder()
		app.ServeHTTP(recorder, req)
		var response map[string]any
		if err := json.Unmarshal(recorder.Body.Bytes(), &response); err != nil || response["code"] != float64(code) || recorder.Code != 200 {
			t.Fatal(recorder.Code, recorder.Body.String())
		}
		if (svc.actor == "actor") != (code == 0) {
			t.Fatal("wrong user binding", svc.actor)
		}
		return response["data"]
	}
	for method, route := range map[string]string{"POST": "/dataset/metadata/update", "PATCH": "/dataset/documents/metadatas"} {
		send(httptest.NewRequest(method, route, nil), common.CodeUnauthorized)
		for _, invalid := range []string{
			`"document_ids":["a"]`,
			`"selecter":{"document_ids":["a"]}`,
			`"selector":{"doc_ids":["a"]}`,
			`"selector":{"document_ids":null}`,
			`"selector":{"document_ids":["a",null]}`,
			`"selector":{"document_ids":["a"," "]}`,
			`"selector":{"document_ids":["a",3]}`,
			`"selector":{"document_ids":["a"],"document_ids":["a","b"]}`,
			`"selector":{"document_ids":["a"],"metadata_condition":null}`,
			`"selector":{"metadata_condition":{"conditions":null}}`,
			`"selector":{"metadata_condition":{"conditions":[],"logic":"invalid"}}`,
		} {
			body := `{` + invalid + `,"updates":[{"key":"score","value":"1","valueType":"number"}],"deletes":[{"key":"extra"}]}`
			req := httptest.NewRequest(method, route, strings.NewReader(body))
			req.Header.Set("X-Actor", "1")
			send(req, common.CodeDataError)
		}
		req := httptest.NewRequest(method, route, strings.NewReader(`{"selector":{"document_ids":["a","b"]},"updates":[{"key":"score","value":"1","valueType":"number"}],"deletes":[{"key":"extra"}]}`))
		req.Header.Set("X-Actor", "1")
		data := send(req, 0).(map[string]any)
		if data["matched_docs"] != float64(2) || data["updated"] != float64(1) || strings.Join(svc.docs, ",") != "a,b" {
			t.Fatal(data, svc.docs)
		}
	}
	for _, test := range []struct {
		count  int
		suffix string
		code   common.ErrorCode
	}{{0, "", common.CodeArgumentError}, {1, "?url=", common.CodeArgumentError}, {1, "?url=https://example.org", common.CodeArgumentError}, {0, "?url=https://example.org", 0}, {1, "", 0}, {2, "", 0}} {
		var body bytes.Buffer
		writer := multipart.NewWriter(&body)
		for i := 0; i < test.count; i++ {
			part, err := writer.CreateFormFile("file", fmt.Sprintf("%d.txt", i))
			if err != nil {
				t.Fatal(err)
			}
			if _, err := part.Write([]byte("body")); err != nil {
				t.Fatal(err)
			}
		}
		if err := writer.Close(); err != nil {
			t.Fatal(err)
		}
		req := httptest.NewRequest("POST", "/documents/upload"+test.suffix, &body)
		if test.count > 0 {
			req.Header.Set("Content-Type", writer.FormDataContentType())
		}
		req.Header.Set("X-Actor", "1")
		data := send(req, test.code)
		if test.code == 0 {
			if test.count == 2 {
				if len(data.([]any)) != 2 {
					t.Fatal(data)
				}
			} else if data.(map[string]any)["created_by"] != "actor" {
				t.Fatal(data)
			}
		}
	}
}

func (r *documentRoutes) ListDocumentsByDatasetIDWithOptions(_ context.Context, actor string, opts dao.DocumentListOptions, page, size int) (*docsvc.DatasetDocuments, common.ErrorCode, error) {
	r.actor = actor
	return nil, common.CodeForbidden, service.ErrDatasetAccessDenied
}

func TestDatasetDocumentListDenied(t *testing.T) {
	svc := &documentRoutes{}
	app := gin.New()
	app.Use(func(c *gin.Context) { c.Set("user", &entity.User{ID: "actor"}) })
	app.GET("/:dataset_id/documents", handler.NewDocumentHandler(svc).ListDatasetDocuments)
	w := httptest.NewRecorder()
	app.ServeHTTP(w, httptest.NewRequest("GET", "/other/documents", nil))
	var data map[string]any
	if err := json.Unmarshal(w.Body.Bytes(), &data); err != nil || w.Code != 200 || data["code"] != float64(common.CodeAuthenticationError) || data["message"] != "No authorization to access the dataset." || svc.actor != "actor" {
		t.Fatal(w.Code, w.Body.String(), svc.actor)
	}
}

func (r *documentRoutes) Ingest(_ context.Context, actor string, req *docsvc.IngestDocumentRequest) (common.ErrorCode, error) {
	r.actor, r.docs = actor, req.DocIDs
	if !req.ApplyKB || !req.Delete || fmt.Sprint(req.Run) != "1" {
		return common.CodeDataError, fmt.Errorf("ingest rejected")
	}
	return 0, nil
}
func TestDocumentIngestHTTP(t *testing.T) {
	svc := &documentRoutes{}
	app := gin.New()
	app.Use(func(c *gin.Context) {
		if c.GetHeader("X-Actor") != "" {
			c.Set("user", &entity.User{ID: "actor"})
		}
	})
	app.POST("/documents/ingest", handler.NewDocumentHandler(svc).Ingest)
	for _, test := range []struct {
		body string
		code common.ErrorCode
	}{
		{"", common.CodeUnauthorized},
		{`{"doc_ids":1,"run":"1"}`, common.CodeBadRequest},
		{`{"doc_ids":["a"],"run":true}`, common.CodeDataError},
		{`{"doc_ids":["a"],"run":"1","run":"2"}`, common.CodeBadRequest},
		{`{"doc_ids":["a","b"],"run":1,"apply_kb":true,"delete":true}`, 0},
		{`{"doc_ids":["a","b"],"run":"1","apply_kb":true,"delete":true}`, 0},
	} {
		req := httptest.NewRequest("POST", "/documents/ingest", strings.NewReader(test.body))
		if test.body != "" {
			req.Header.Set("X-Actor", "1")
		}
		w := httptest.NewRecorder()
		app.ServeHTTP(w, req)
		var result map[string]any
		if err := json.Unmarshal(w.Body.Bytes(), &result); err != nil || w.Code != 200 || result["code"] != float64(test.code) {
			t.Fatal(test.body, w.Code, w.Body.String())
		}
		if test.code == 0 && (result["data"] != true || result["message"] != "success" || svc.actor != "actor" || strings.Join(svc.docs, ",") != "a,b") {
			t.Fatal(result, svc.actor, svc.docs)
		}
	}
}

func TestListIngestionTasksHTTP(t *testing.T) {
	f := scratch.New(t)
	old := dao.DB
	dao.DB = f.DB
	t.Cleanup(func() { dao.DB = old })
	if err := f.DB.AutoMigrate(&entity.IngestionTask{}, &entity.UserTenant{}, &entity.User{}, &entity.Tenant{}, &entity.Knowledgebase{}); err != nil {
		t.Fatal(err)
	}
	active := "1"
	for _, row := range []any{
		&entity.User{ID: "actor", Email: "actor@example.invalid", Nickname: "actor", Status: &active, IsActive: true},
		&entity.Tenant{ID: "actor", Status: &active},
		&entity.UserTenant{ID: "m", TenantID: "actor", UserID: "actor", Role: "owner", Status: &active},
		&entity.Knowledgebase{ID: "kb", TenantID: "actor", CreatedBy: "actor", Name: "kb", Status: &active, ParserConfig: entity.JSONMap{}},
		&entity.IngestionTask{ID: "own", UserID: "actor", DocumentID: "a", DatasetID: "kb"},
		&entity.IngestionTask{ID: "other", UserID: "actor", DocumentID: "b", DatasetID: "other"},
		&entity.IngestionTask{ID: "private", UserID: "other", DocumentID: "c", DatasetID: "kb"},
	} {
		if err := f.DB.Create(row).Error; err != nil {
			t.Fatal(err)
		}
	}
	app := gin.New()
	app.Use(func(c *gin.Context) {
		if c.GetHeader("X-Actor") != "" {
			c.Set("user", &entity.User{ID: "actor"})
		}
	})
	app.GET("/datasets/ingestion/tasks", handler.NewDocumentHandler(docsvc.NewDocumentService()).ListIngestionTasks)
	for _, test := range []struct {
		body  string
		code  common.ErrorCode
		count int
	}{
		{"", common.CodeUnauthorized, 0},
		{`{"dataset_id":null}`, 0, 2},
		{`{"dataset_id":"kb"}`, 0, 1},
		{`{"dataset_id":"other"}`, common.CodeAuthenticationError, 0},
		{`{"dataset_id":""}`, common.CodeAuthenticationError, 0},
		{`{"user_id":"other"}`, common.CodeBadRequest, 0},
	} {
		req := httptest.NewRequest("GET", "/datasets/ingestion/tasks", strings.NewReader(test.body))
		if test.body != "" {
			req.Header.Set("X-Actor", "1")
		}
		w := httptest.NewRecorder()
		app.ServeHTTP(w, req)
		var result struct {
			Code    common.ErrorCode
			Data    []entity.IngestionTask
			Message string
		}
		if err := json.Unmarshal(w.Body.Bytes(), &result); err != nil || w.Code != 200 || result.Code != test.code || len(result.Data) != test.count {
			t.Fatal(test.body, w.Code, w.Body.String())
		}
		for _, task := range result.Data {
			if task.UserID != "actor" || (test.count == 1 && task.DatasetID != "kb") {
				t.Fatal(task)
			}
		}
	}
}

func TestUploadDocumentsHandlerScratch(t *testing.T) {
	f := scratch.New(t)
	oldDB := dao.DB
	dao.DB = f.DB
	factory := storage.GetStorageFactory()
	prev := factory.GetStorage()
	factory.SetStorage(f.Store)
	t.Cleanup(func() { dao.DB = oldDB; factory.SetStorage(prev) })
	if err := f.DB.AutoMigrate(&entity.User{}, &entity.Tenant{}, &entity.UserTenant{}, &entity.Knowledgebase{}, &entity.Document{}, &entity.File{}, &entity.File2Document{}); err != nil {
		t.Fatal(err)
	}
	owner, actor, active, kb := f.Prefix, "actor", "1", patchTestID()
	for _, row := range []any{&entity.User{ID: actor, Email: "actor@example.invalid", IsActive: true, Status: &active}, &entity.Tenant{ID: owner, Status: &active}, &entity.UserTenant{ID: patchTestID(), UserID: actor, TenantID: owner, Role: "invite", Status: &active}, &entity.Knowledgebase{ID: kb, TenantID: owner, CreatedBy: owner, Permission: "team", Status: &active, Name: "reports", ParserID: "manual", ParserConfig: entity.JSONMap{"keep": true}}} {
		if err := f.DB.Create(row).Error; err != nil {
			t.Fatal(err)
		}
	}
	app := gin.New()
	app.Use(func(c *gin.Context) { c.Set("user", &entity.User{ID: actor}) })
	app.POST("/:dataset_id/documents", handler.NewDocumentHandler(docsvc.NewDocumentService()).UploadDocuments)
	override := "{broken"
	payload := "abc"
	send := func(raw bool, want common.ErrorCode, names ...string) map[string]any {
		t.Helper()
		var buf bytes.Buffer
		form := multipart.NewWriter(&buf)
		for _, name := range names {
			part, err := form.CreateFormFile("file", name)
			if err != nil {
				t.Fatal(err)
			}
			if _, err = part.Write([]byte(payload)); err != nil {
				t.Fatal(err)
			}
		}
		if err := form.WriteField("parser_config", override); err != nil {
			t.Fatal(err)
		}
		if err := form.Close(); err != nil {
			t.Fatal(err)
		}
		rec := httptest.NewRecorder()
		req := httptest.NewRequest("POST", "/"+kb+"/documents?return_raw_files="+strconv.FormatBool(raw), &buf)
		req.Header.Set("Content-Type", form.FormDataContentType())
		app.ServeHTTP(rec, req)
		var response map[string]any
		if err := json.Unmarshal(rec.Body.Bytes(), &response); err != nil || rec.Code != http.StatusOK || response["code"] != float64(want) {
			t.Fatal(rec.Code, rec.Body.String())
		}
		return response
	}
	send(false, common.CodeAuthenticationError, "doc.txt", "bad.not_supported")
	if len(f.ObjectKeys(t)) != 0 {
		t.Fatal("unauthorized upload persisted bytes")
	}
	if err := f.DB.Model(&entity.UserTenant{}).Where("user_id=?", actor).Update("role", "normal").Error; err != nil {
		t.Fatal(err)
	}
	for _, raw := range []bool{true, false} {
		response := send(raw, common.CodeServerError, "doc.txt", "bad.not_supported", "again.not_supported")
		rows, ok := response["data"].([]any)
		message, _ := response["message"].(string)
		failures := strings.Split(message, "\n")
		if !ok || len(rows) != 1 || len(failures) != 2 || !strings.Contains(failures[0], "bad.not_supported") || !strings.Contains(failures[1], "again.not_supported") {
			t.Fatal(response)
		}
		doc := rows[0].(map[string]any)
		if raw && (doc["kb_id"] != kb || doc["parser_id"] != "manual") || !raw && (doc["dataset_id"] != kb || doc["run"] != "UNSTART" || doc["parser_id"] != "manual" || doc["chunk_method"] != nil) || doc["created_by"] != actor || doc["parser_config"].(map[string]any)["keep"] != true {
			t.Fatal(doc)
		}
		var name string
		if err := f.Read.QueryRow("SELECT name FROM t_ai_documents WHERE id=$1 AND kb_id=$2", doc["id"], kb).Scan(&name); err != nil || name == "" || doc["name"] != name {
			t.Fatalf("successful document not readable by returned ID and name: %v, %v", doc, err)
		}
	}
	if response := send(false, common.CodeServerError, "bad.not_supported"); response["data"] != nil || !strings.Contains(response["message"].(string), "bad.not_supported") {
		t.Fatal(response)
	}
	if response := send(false, common.CodeSuccess, "success.txt"); len(response["data"].([]any)) != 1 || response["message"] != nil {
		t.Fatal(response)
	}
	if keys := f.ObjectKeys(t); len(keys) != 3 {
		t.Fatalf("stored objects do not match successful uploads: %v", keys)
	}

	override = `{"table_column_mode":"manual","table_column_roles":{"title":"indexing","title_3":"metadata","title_2":"metadata"}}`
	payload = "title\ttitle\ttitle_2\nshared\t001\tred\nshared\t002\tblue\n"
	send(false, common.CodeServerError, "rows.TSV")
	if len(f.ObjectKeys(t)) != 3 {
		t.Fatal("unbound TSV persisted bytes")
	}
	flowID := patchTestID()
	if err := f.DB.Model(&entity.Knowledgebase{}).Where("id=?", kb).Update("pipeline_id", flowID).Error; err != nil {
		t.Fatal(err)
	}
	response := send(false, common.CodeSuccess, "rows.TSV")
	rows := response["data"].([]any)
	if len(rows) != 1 {
		t.Fatal(response)
	}
	uploaded := rows[0].(map[string]any)
	if uploaded["parser_id"] != "" || uploaded["pipeline_id"] != flowID || uploaded["parser_config"].(map[string]any)["table_column_mode"] != "manual" {
		t.Fatal(uploaded)
	}
	var matched bool
	err := f.Read.QueryRow("SELECT pipeline_id=$1 AND type='doc' AND parser_config#>>'{table_column_roles,title_3}'='metadata' AND parser_config#>>'{table_column_roles,title}'='indexing' AND size=$2 FROM t_ai_documents WHERE id=$3 AND kb_id=$4", flowID, len(payload), uploaded["id"], kb).Scan(&matched)
	if err != nil || !matched || len(f.ObjectKeys(t)) != 4 {
		t.Fatalf("TSV storage or role mismatch: %v, %v", matched, err)
	}
}

func TestListDatasetDocumentsFiltersAndMetadata(t *testing.T) {
	f := scratch.New(t)
	prev := dao.DB
	dao.DB = f.DB
	t.Cleanup(func() { dao.DB = prev })
	t.Chdir("../..")
	if err := f.DB.AutoMigrate(&entity.User{}, &entity.UserTenant{}, &entity.Tenant{}, &entity.UserCanvas{}, &entity.Knowledgebase{}, &entity.Document{}); err != nil {
		t.Fatal(err)
	}
	actor, kb, active := f.Prefix+"owner", patchTestID(), "1"
	for _, row := range []any{
		&entity.User{ID: actor, Email: actor + "@fixture.invalid", Status: &active},
		&entity.Tenant{ID: actor, Status: &active},
		&entity.UserTenant{ID: actor, UserID: actor, TenantID: actor, Role: "owner", Status: &active},
		&entity.Knowledgebase{ID: kb, TenantID: actor, Name: "reports", CreatedBy: actor, Status: &active},
	} {
		if err := f.DB.Create(row).Error; err != nil {
			t.Fatal(err)
		}
	}
	endpoint, err := url.Parse(f.Config.Elasticsearch.Hosts)
	if err != nil || endpoint.Hostname() != "127.0.0.1" || endpoint.Scheme != "http" {
		t.Fatal("scratch elasticsearch required")
	}
	store, err := elasticsearch.NewEngine(f.Config.Elasticsearch)
	if err != nil {
		t.Fatal(err)
	}
	defer store.Close()
	if exists, err := store.MetadataStoreExists(t.Context(), actor); err != nil || exists {
		t.Fatal("metadata index precondition", err)
	}
	index := service.BuildMetadataIndexName(actor)
	f.Journal.Event("reserve-metadata-index", map[string]any{"index": index})
	defer func() {
		ctx := context.Background()
		if err := store.DropMetadataStore(ctx, actor); err != nil {
			t.Error(err)
		}
		exists, err := store.MetadataStoreExists(ctx, actor)
		f.Journal.Event("cleanup-metadata-index", map[string]any{"index": index, "absent": !exists && err == nil})
		if err != nil || exists {
			t.Error("metadata cleanup", err)
		}
	}()
	if err := store.CreateMetadataStore(t.Context(), actor); err != nil {
		t.Fatal(err)
	}
	pdf, txt, empty := patchTestID(), patchTestID(), patchTestID()
	foreignID, hiddenID := patchTestID(), patchTestID()
	for i, doc := range []struct {
		id, dataset, name, kind, suffix, status, run string
		fields                                       entity.JSONMap
	}{
		{pdf, kb, "Report.pdf", "pdf", "pdf", active, "3", entity.JSONMap{"author": []any{"Ada", "Ada"}, "score": 0, "flag": false}},
		{txt, kb, "report.txt", "doc", "txt", active, "0", entity.JSONMap{"author": "Bob"}},
		{empty, kb, "plain.md", "doc", "md", active, "0", nil},
		{hiddenID, kb, "report.pdf", "pdf", "pdf", "0", "3", entity.JSONMap{"author": "Ada"}},
		{foreignID, patchTestID(), "report.pdf", "pdf", "pdf", active, "3", entity.JSONMap{"author": "Ada"}},
	} {
		row := &entity.Document{ID: doc.id, KbID: doc.dataset, Name: &doc.name, CreatedBy: actor, ParserID: "naive", ParserConfig: entity.JSONMap{}, Type: doc.kind, Suffix: doc.suffix, Run: &doc.run, Status: &doc.status}
		if doc.fields != nil {
			row.MetaFields = &doc.fields
		}
		if err := f.DB.Create(row).Error; err != nil {
			t.Fatal(err)
		}
		if err := f.DB.Model(row).UpdateColumn("create_time", (i+1)*100).Error; err != nil {
			t.Fatal(err)
		}
		if doc.fields != nil {
			if err := store.UpdateMetadata(t.Context(), doc.id, doc.dataset, doc.fields, actor); err != nil {
				t.Fatal(err)
			}
		}
	}
	snapshot := func() string {
		t.Helper()
		var value string
		if err := f.Read.QueryRow("SELECT jsonb_agg(to_jsonb(d) ORDER BY id)::text FROM t_ai_documents d").Scan(&value); err != nil {
			t.Fatal(err)
		}
		return value
	}
	before := snapshot()
	for _, tc := range []struct {
		name string
		svc  *docsvc.DocumentService
	}{{"index", docsvc.NewDocumentService(store)}, {"row", docsvc.NewDocumentService(nil)}} {
		t.Run(tc.name, func(t *testing.T) {
			app := gin.New()
			app.Use(func(c *gin.Context) { c.Set("user", &entity.User{ID: c.GetHeader("X-Actor")}) })
			app.GET("/datasets/:dataset_id/documents", handler.NewDocumentHandler(tc.svc).ListDatasetDocuments)
			request := func(user, query string, wantCode common.ErrorCode) map[string]any {
				t.Helper()
				w := httptest.NewRecorder()
				req := httptest.NewRequest(http.MethodGet, "/datasets/"+kb+"/documents?"+query, nil)
				req.Header.Set("X-Actor", user)
				app.ServeHTTP(w, req)
				var envelope struct {
					Code *common.ErrorCode `json:"code"`
					Data map[string]any    `json:"data"`
				}
				if err := json.Unmarshal(w.Body.Bytes(), &envelope); err != nil || w.Code != 200 || envelope.Code == nil || *envelope.Code != wantCode {
					t.Fatalf("%s: %d %s (%v)", query, w.Code, w.Body, err)
				}
				return envelope.Data
			}
			request("other", "type=filter", common.CodeAuthenticationError)
			for _, query := range []string{"orderby=size", "orderby=id", "orderby=unknown", "page=1&page=2", "page_size=30&page_size=2", "page_size=0", "page_size=101"} {
				request(actor, query, common.CodeArgumentError)
			}
			for _, query := range []string{"page=-2&page_size=-1", "page=invalid&page_size=nan", "page=0", "page_size=30&page=9223372036854775807"} {
				request(actor, query, common.CodeArgumentError)
			}
			data := request(actor, "", common.CodeSuccess)
			if data["page"] != float64(1) || data["page_size"] != float64(30) || data["total"] != float64(3) {
				t.Fatal("unexpected default page", data)
			}
			for _, query := range []string{"id=" + foreignID, "id=" + hiddenID, "id=missing", "name=report.pdf", "id=" + pdf + "&name=missing", "name=plain.md&id=missing"} {
				data := request(actor, query, common.CodeDataError)
				docs, ok := data["docs"].([]any)
				if data["total"] != float64(0) || !ok || len(docs) != 0 {
					t.Fatalf("missing document selection %s: %#v", query, data)
				}
			}
			for _, query := range []string{
				"id=" + pdf + "&id=" + txt, "ids=" + txt + "&ids=", "metadata_condition=%7B", "metadata_condition=null", "metadata_condition=[]",
				"metadata_condition=" + url.QueryEscape(`{"conditions":true}`),
				"metadata_condition=" + url.QueryEscape(`{"conditions":[{},{"name":"author","comparison_operator":"is","value":"Ada"}]}`),
				"metadata_condition=" + url.QueryEscape(`{"logic":"xor","conditions":[]}`),
			} {
				request(actor, query, common.CodeDataError)
			}
			condition := "metadata_condition=" + url.QueryEscape(`{"conditions":[{"name":"author","comparison_operator":"is","value":"Ada"}]}`)
			for _, query := range []string{"id=" + pdf + "&ids[]=" + txt, "ids=", "create_time_from=x", "run=done&run=unknown", "metadata=bad", "metadata=" + url.QueryEscape(`{"key":[{}]}`), "metadata[author][x]=Ada", "types=unknown"} {
				request(actor, query, common.CodeDataError)
			}
			for _, test := range []struct {
				query string
				total int
				want  []string
			}{
				{"page_size=1", 3, []string{empty}},
				{"id=" + pdf + "&name=report.txt", 0, nil},
				{"id=" + pdf + "&run_status=UNSTART", 0, nil},
				{"ids=" + foreignID + "&ids=" + txt, 1, []string{txt}},
				{"ids=" + foreignID, 0, nil},
				{condition + "&ids=" + txt, 0, nil},
				{condition + "&run=DONE&metadata[score]=0", 1, []string{pdf}},
				{"orderby=name&desc=false&page_size=1", 3, []string{pdf}},
				{"keywords=RepOrt&desc=false&run[]=Done&run_status=0&suffix[]=txt&suffix=pdf&types[]=doc&types=pdf", 2, []string{pdf, txt}},
				{"ids[]=" + pdf + "&ids=" + txt + "&name=report.txt", 1, []string{txt}},
				{"create_time_from=100&create_time_to=200&page_size=1&page=2", 2, []string{pdf}},
				{"metadata[author][]=Ann&metadata[author][]=Ada&page_size=1", 1, []string{pdf}},
				{"metadata=" + url.QueryEscape(`{"score":0,"flag":false,"author":["Ada","Bob"]}`), 1, []string{pdf}},
				{"id=" + txt + "&metadata[author]=Ada", 0, nil},
				{"metadata[empty_metadata]=true", 1, []string{empty}},
				{"return_empty_metadata=true", 1, []string{empty}},
			} {
				data := request(actor, test.query, common.CodeSuccess)
				docs, ok := data["docs"].([]any)
				if !ok || len(docs) != len(test.want) || data["total"] != float64(test.total) {
					t.Fatalf("%s: %#v", test.query, data)
				}
				for i, id := range test.want {
					row := docs[i].(map[string]any)
					if row["id"] != id || row["meta_fields"] == nil || row["parser_id"] != "naive" || row["chunk_method"] != row["parser_id"] {
						t.Fatalf("%s: %#v", test.query, row)
					}
				}
			}
			filter := request(actor, "type=filter&page_size=1&keywords=report&metadata[author][]=Ada", common.CodeSuccess)
			buckets := filter["filter"].(map[string]any)
			meta := buckets["metadata"].(map[string]any)
			if filter["docs"] != nil || filter["total"] != float64(1) || buckets["suffix"].(map[string]any)["pdf"] != float64(1) || buckets["run_status"].(map[string]any)["3"] != float64(1) || meta["author"].(map[string]any)["Ada"] != float64(1) {
				t.Fatal(filter)
			}
			all := request(actor, "type=filter&page_size=1", common.CodeSuccess)
			meta = all["filter"].(map[string]any)["metadata"].(map[string]any)
			if all["total"] != float64(3) || meta["empty_metadata"].(map[string]any)["true"] != float64(1) {
				t.Fatal(all)
			}
		})
	}
	if snapshot() != before {
		t.Fatal("read-only requests changed document rows")
	}
}
