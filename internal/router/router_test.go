//go:build integration

package router

import (
	"context"
	"database/sql"
	"encoding/json"
	"github.com/gin-gonic/gin"
	"github.com/google/uuid"
	"gorm.io/driver/postgres"
	"gorm.io/gorm"
	"gorm.io/gorm/logger"
	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/engine"
	redisengine "multirag/internal/engine/redis"
	"multirag/internal/entity"
	"multirag/internal/handler"
	"multirag/internal/server"
	"multirag/internal/server/local"
	"multirag/internal/service"
	"multirag/internal/storage"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"strconv"
	"strings"
	"testing"
)

type datasetHTTPTest struct {
	db        *gorm.DB
	reader    *sql.DB
	http      *httptest.Server
	owner, kb string
}

func newDatasetHTTPTest(t *testing.T, stores ...engine.DocEngine) *datasetHTTPTest {
	t.Helper()
	raw := os.Getenv("MULTIRAG_DATASET_TEST_DSN")
	if raw == "" {
		if os.Getenv("REQUIRE_SERVICES") == "1" {
			t.Fatal("dataset scratch database required")
		}
		t.Skip("requires dataset scratch PostgreSQL")
	}
	uri, err := url.Parse(raw)
	if err != nil || uri.Hostname() != "127.0.0.1" || !strings.Contains(uri.Path, "scratch") {
		t.Fatal("loopback scratch database required")
	}
	appDB, err := gorm.Open(postgres.Open(raw), &gorm.Config{Logger: logger.Default.LogMode(logger.Silent)})
	if err != nil {
		t.Fatal(err)
	}
	pool, err := appDB.DB()
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { pool.Close() })
	old := dao.DB
	dao.DB = appDB
	t.Cleanup(func() { dao.DB = old })
	if err := appDB.AutoMigrate(&entity.User{}, &entity.UserTenant{}, &entity.Tenant{}, &entity.APIToken{}, &entity.Knowledgebase{}, &entity.Document{}, &entity.Task{}, &entity.Connector{}, &entity.Connector2Kb{}, &entity.SyncLogs{}, &entity.File{}, &entity.File2Document{}, &entity.TenantLLM{}, &entity.TenantModel{}, &entity.TenantModelProvider{}, &entity.TenantModelInstance{}); err != nil {
		t.Fatal(err)
	}
	reader, err := sql.Open("pgx", raw)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { reader.Close() })
	if err := common.Init("error"); err != nil {
		t.Fatal(err)
	}
	state := local.GetAdminStatus()
	local.SetAdminStatus(0, "scratch")
	t.Cleanup(func() { local.SetAdminStatus(state.Status, state.Reason) })
	gin.SetMode(gin.ReleaseMode)
	app := gin.New()
	(&Router{authHandler: handler.NewAuthHandler(), datasetsHandler: handler.NewDatasetsHandler(service.NewDatasetsService(), stores...), chunkHandler: handler.NewChunkHandler(service.NewChunkService(stores...), service.NewUserService())}).Setup(app)
	live := httptest.NewServer(app)
	t.Cleanup(live.Close)
	owner := strings.ReplaceAll(uuid.NewString(), "-", "")
	kb := strings.ReplaceAll(uuid.NewString(), "-", "")
	f := &datasetHTTPTest{appDB, reader, live, owner, kb}
	active := "1"
	f.add(t, &entity.User{ID: owner, Email: owner + "@example.invalid", AccessToken: &owner, Status: &active}, &entity.Tenant{ID: owner, Status: &active}, &entity.UserTenant{ID: owner, UserID: owner, TenantID: owner, Role: "owner", Status: &active}, &entity.APIToken{TenantID: owner, Token: owner}, &entity.Knowledgebase{ID: kb, TenantID: owner, CreatedBy: owner, Name: "original", ParserConfig: entity.JSONMap{"chunk_token_num": 91}, Status: &active})
	return f
}
func (f *datasetHTTPTest) add(t *testing.T, rows ...any) {
	t.Helper()
	for _, row := range rows {
		if err := f.db.Create(row).Error; err != nil {
			t.Fatal(err)
		}
	}
}
func (f *datasetHTTPTest) request(t *testing.T, method, path, body, token string, status int, success bool) map[string]any {
	t.Helper()
	req, err := http.NewRequest(method, f.http.URL+"/api/v1/datasets/"+path, strings.NewReader(body))
	if err != nil {
		t.Fatal(err)
	}
	if token != "" {
		req.Header.Set("Authorization", "Bearer "+token)
	}
	req.Header.Set("Content-Type", "application/json")
	res, err := f.http.Client().Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer res.Body.Close()
	var response map[string]any
	if err := json.NewDecoder(res.Body).Decode(&response); err != nil {
		t.Fatal(err)
	}
	if res.StatusCode != status || (response["code"] == float64(0)) != success {
		t.Fatalf("%s %s: http %d response %v", method, path, res.StatusCode, response)
	}
	return response
}
func TestUpdateDatasetHTTPAndSQL(t *testing.T) {
	f := newDatasetHTTPTest(t)
	active := "1"
	other := strings.ReplaceAll(uuid.NewString(), "-", "")
	link := strings.ReplaceAll(uuid.NewString(), "-", "")
	f.add(t, &entity.Knowledgebase{ID: other, TenantID: f.owner, CreatedBy: f.owner, Name: "Taken", Status: &active}, &entity.Connector{ID: link, TenantID: f.owner, Name: "feed", Config: entity.JSONMap{"sync_deleted_files": true}})
	f.request(t, "PUT", f.kb, "{}", "", 401, false)
	f.request(t, "PUT", f.kb, `{"name":"taken"}`, f.owner, 200, false)
	f.request(t, "PUT", f.kb, `{"name":"bad","connectors":[{"id":"other"}]}`, f.owner, 200, false)
	f.request(t, "PUT", f.kb, `{"ext":{"tenant_id":"other"}}`, f.owner, 200, false)
	f.request(t, "PUT", f.kb, `{"chunk_method":"bogus"}`, f.owner, 200, false)
	f.request(t, "PUT", f.kb, `{"embedding_model":"unregistered@instance@OpenAI"}`, f.owner, 200, false)
	var before string
	if err := f.reader.QueryRow("select name from t_ai_knowledgebases where id=$1", f.kb).Scan(&before); err != nil || before != "original" {
		t.Fatal(before, err)
	}
	f.add(t, &entity.TenantModelProvider{ID: link, TenantID: f.owner, ProviderName: "OpenAI"}, &entity.TenantModelInstance{ID: link, ProviderID: link, InstanceName: "scratch", APIKey: "unused", Status: "active"})
	data := f.request(t, "PUT", f.kb, `{"name":"  Renamed  ","permission":"team","language":"","description":"","pagerank":0,"chunk_method":"book","embedding_model":"text-embedding-3-small@scratch@OpenAI","parser_config":{"parent_child":{"use_parent_child":true},"ext":{"delimiter":"abc"}},"ext":{"vector_similarity_weight":0},"connectors":[{"id":"`+link+`","auto_parse":"0"}]}`, f.owner, 200, true)["data"].(map[string]any)
	if data["name"] != "Renamed" || data["chunk_method"] != "book" || data["embedding_model"] != "text-embedding-3-small@scratch@OpenAI" || data["vector_similarity_weight"] != float64(0) || len(data["connectors"].([]any)) != 1 {
		t.Fatal(data)
	}
	var name, auto string
	var cfg map[string]any
	var raw []byte
	var scheduled int
	err := f.reader.QueryRow("select k.name,k.parser_config,l.auto_parse,(select count(*) from t_ai_sync_logs where kb_id=k.id) from t_ai_knowledgebases k join t_ai_connector2kb l on k.id=l.kb_id where k.id=$1", f.kb).Scan(&name, &raw, &auto, &scheduled)
	if err != nil || json.Unmarshal(raw, &cfg) != nil || cfg["chunk_token_num"] != float64(91) || cfg["enable_children"] != true || cfg["delimiter"] != "abc" || auto != "0" || name != "Renamed" || scheduled != 2 {
		t.Fatal(name, cfg, auto, scheduled, err)
	}
	f.request(t, "PUT", f.kb, `{"connectors":[]}`, f.owner, 200, true)
	if err = f.reader.QueryRow("select count(*) from t_ai_sync_logs where kb_id=$1 and status='2'", f.kb).Scan(&scheduled); err != nil || scheduled != 2 {
		t.Fatal(scheduled, err)
	}
	foreign := newDatasetHTTPTest(t)
	foreign.request(t, "PUT", f.kb, `{"name":"foreign"}`, foreign.owner, 200, false)
}

func initDatasetQueue(t *testing.T) *redisengine.RedisClient {
	t.Helper()
	port, err := strconv.Atoi(os.Getenv("MULTIRAG_DATASET_REDIS_PORT"))
	if err != nil {
		t.Fatal("isolated dataset Redis port required")
	}
	db, err := strconv.Atoi(os.Getenv("MULTIRAG_DATASET_REDIS_DB"))
	if err != nil {
		t.Fatal("isolated dataset Redis database required")
	}
	if err := redisengine.Init(&server.RedisConfig{Host: "127.0.0.1", Port: port, DB: db}); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { redisengine.Close() })
	return redisengine.Get()
}

func TestDatasetIndexHTTPQueue(t *testing.T) {
	f := newDatasetHTTPTest(t)
	redis := initDatasetQueue(t).GetClient()
	ctx := t.Context()
	path := f.kb + "/index?type="
	if data := f.request(t, "GET", path+"graph", "", f.owner, 200, true)["data"].(map[string]any); len(data) != 0 {
		t.Fatal(data)
	}
	f.request(t, "POST", path+"other", "", f.owner, 200, false)
	f.request(t, "POST", path+"graph", "", f.owner, 200, false)
	active := "1"
	a := int64(21)
	b := int64(19)
	late := strings.ReplaceAll(uuid.NewString(), "-", "")
	early := strings.ReplaceAll(uuid.NewString(), "-", "")
	f.add(t, &entity.Document{ID: late, KbID: f.kb, CreatedBy: f.owner, ParserID: "naive", ParserConfig: entity.JSONMap{}, Status: &active, BaseModel: entity.BaseModel{CreateTime: &a}},
		&entity.Document{ID: early, KbID: f.kb, CreatedBy: f.owner, ParserID: "book", ParserConfig: entity.JSONMap{"pages": []any{1, 2}}, Status: &active, BaseModel: entity.BaseModel{CreateTime: &b}})
	// Reserve only an empty scratch key for the wrong-type publication test.
	ok, err := redis.SetNX(ctx, "te.0.common", "unavailable", 0).Result()
	if err != nil || !ok {
		t.Fatal("requires fresh isolated redis database", err)
	}
	f.request(t, "POST", path+"raptor", "", f.owner, 200, false)
	var count int
	var pointer sql.NullString
	if err := f.reader.QueryRow("select raptor_task_id,(select count(*) from t_ai_tasks where doc_id=$2) from t_ai_knowledgebases where id=$1", f.kb, early).Scan(&pointer, &count); err != nil || count != 0 || pointer.Valid {
		t.Fatal(count, pointer, err)
	}
	if err := redis.Del(ctx, "te.0.common").Err(); err != nil {
		t.Fatal(err)
	}
	for _, kind := range []string{"raptor", "graph", "mindmap"} {
		id := f.request(t, "POST", path+kind, "", f.owner, 200, true)["data"].(map[string]any)["task_id"].(string)
		data := f.request(t, "GET", path+kind, "", f.owner, 200, true)["data"].(map[string]any)
		if data["id"] != id || data["doc_id"] != early || data["from_page"] != float64(100000000) {
			t.Fatal(data)
		}
		f.request(t, "POST", path+kind, "", f.owner, 200, false)
		var digest string
		if err := f.reader.QueryRow("select digest from t_ai_tasks where id=$1 and doc_id=$2", id, early).Scan(&digest); err != nil || len(digest) != 16 {
			t.Fatal(digest, err)
		}
		entries, err := redis.XRevRangeN(ctx, "te.0.common", "+", "-", 1).Result()
		if err != nil || len(entries) != 1 {
			t.Fatal(entries, err)
		}
		var msg map[string]any
		if err = json.Unmarshal([]byte(entries[0].Values["message"].(string)), &msg); err != nil {
			t.Fatal(err)
		}
		ids := msg["doc_ids"].([]any)
		if msg["id"] != id || msg["doc_id"] != "graph_raptor_x" || msg["digest"] != digest || len(ids) != 2 || ids[0] != early || ids[1] != late {
			t.Fatal(msg)
		}
		t.Logf("queue task=%s type=%s dataset=%s document=%s digest=%s", id, kind, f.kb, early, digest)
	}
}

type parseEmptyIndex struct{ engine.DocEngine }

func (parseEmptyIndex) ChunkStoreExists(context.Context, string, string) (bool, error) {
	return false, nil
}

type parseSources struct {
	storage.Storage
	objects map[string][]byte
}

func (s parseSources) Get(bucket, key string, _ ...string) ([]byte, error) {
	blob, ok := s.objects[bucket+"/"+key]
	if !ok {
		return nil, storage.ErrNotFound
	}
	return blob, nil
}
func TestDocumentParseHTTPQueue(t *testing.T) {
	f := newDatasetHTTPTest(t, parseEmptyIndex{})
	redis := initDatasetQueue(t).GetClient()
	ctx := t.Context()
	makeID := func() string { return strings.ReplaceAll(uuid.NewString(), "-", "") }
	active := "1"
	finished := "3"
	fixture := func(kb, parser, typ, name string) string {
		id := makeID()
		f.add(t, &entity.Document{ID: id, KbID: kb, CreatedBy: f.owner, ParserID: parser, Type: typ, Name: &name, Location: &name, Run: &finished, Status: &active, ParserConfig: entity.JSONMap{"task_page_size": 2}})
		return id
	}
	pdf := fixture(f.kb, "naive", "pdf", "brief.pdf")
	table := fixture(f.kb, "table", "txt", "table.csv")
	resume := fixture(f.kb, "resume", "txt", "cv.txt")
	otherKB := makeID()
	f.add(t, &entity.Knowledgebase{ID: otherKB, TenantID: f.owner, CreatedBy: f.owner, Name: "other", Status: &active})
	foreign := fixture(otherKB, "naive", "txt", "other.txt")
	oldTask := makeID()
	indexTask := makeID()
	f.add(t, &entity.Task{ID: oldTask, DocID: pdf, Progress: 1}, &entity.Task{ID: indexTask, DocID: pdf, TaskType: "raptor", Progress: 1})
	store := storage.GetStorageFactory()
	prev := store.GetStorage()
	objects := map[string][]byte{f.kb + "/brief.pdf": []byte(strings.Repeat("/Type /Page ", 3)), f.kb + "/table.csv": []byte(strings.Repeat("a,b\n", 3001))}
	store.SetStorage(parseSources{objects: objects})
	t.Cleanup(func() { store.SetStorage(prev) })
	body := func(ids ...string) string {
		b, err := json.Marshal(map[string]any{"document_ids": ids})
		if err != nil {
			t.Fatal(err)
		}
		return string(b)
	}
	path := f.kb + "/chunks"
	f.request(t, "POST", path, body(pdf), "", 401, false)
	f.request(t, "POST", path, "{}", f.owner, 200, false)
	f.request(t, "POST", path, `{"document_ids":7}`, f.owner, 400, false)
	f.request(t, "POST", path, body(pdf, foreign), f.owner, 200, false)
	f.request(t, "POST", path, body(""), f.owner, 200, false)
	f.request(t, "POST", path, body(makeID()), f.owner, 200, false)
	f.request(t, "POST", makeID()+"/chunks", body(pdf), f.owner, 200, false)
	if err := f.db.Model(&entity.Document{}).Where("id=?", pdf).Update("token_num", 7).Error; err != nil {
		t.Fatal(err)
	}
	if err := f.db.Model(&entity.Knowledgebase{}).Where("id=?", f.kb).Update("token_num", 11).Error; err != nil {
		t.Fatal(err)
	}
	ok, err := redis.SetNX(ctx, "te.0.resume", "fail publication", 0).Result()
	if err != nil || !ok {
		t.Fatal("fresh Redis database required", err)
	}
	f.request(t, "POST", path, body(pdf, table, resume), f.owner, 200, false)
	var count, docTokens, kbTokens, okIndexCount int
	var run string
	if err := f.reader.QueryRow("select d.run,d.token_num,k.token_num,(select count(*) from t_ai_tasks where id=$2) from t_ai_documents d join t_ai_knowledgebases k on k.id=d.kb_id where d.id=$1", pdf, oldTask).Scan(&run, &docTokens, &kbTokens, &count); err != nil || run != finished || count != 1 || docTokens != 7 || kbTokens != 11 {
		t.Fatal(run, docTokens, kbTokens, count, err)
	}
	if n, err := redis.XLen(ctx, "te.0.common").Result(); err != nil || n != 0 {
		t.Fatal(n, err)
	}
	if err := redis.Del(ctx, "te.0.resume").Err(); err != nil {
		t.Fatal(err)
	}
	data := f.request(t, "POST", path, body(pdf, table, resume, pdf), f.owner, 200, true)["data"].(map[string]any)
	if data["success_count"] != float64(3) || len(data["errors"].([]any)) != 1 {
		t.Fatal(data)
	}
	f.request(t, "POST", path, body(pdf), f.owner, 200, false)
	if err := f.reader.QueryRow("select d.run,d.token_num,k.token_num,(select count(*) from t_ai_tasks where id=$2),(select count(*) from t_ai_tasks where id=$3) from t_ai_documents d join t_ai_knowledgebases k on k.id=d.kb_id where d.id=$1", pdf, oldTask, indexTask).Scan(&run, &docTokens, &kbTokens, &count, &okIndexCount); err != nil || run != string(entity.TaskStatusRunning) || count != 0 || okIndexCount != 1 || docTokens != 0 || kbTokens != 4 {
		t.Fatal(run, docTokens, kbTokens, count, okIndexCount, err)
	}
	want := map[string][][2]int64{pdf: {{0, 2}, {2, 3}}, table: {{0, 3000}, {3000, 3001}}, resume: {{0, 100000000}}}
	for id, ranges := range want {
		rows, err := dao.NewTaskDAO().GetByDocID(ctx, id)
		if err != nil {
			t.Fatal(err)
		}
		var got [][2]int64
		for _, row := range rows {
			if row.TaskType != "" {
				continue
			}
			if row.Digest == nil || len(*row.Digest) != 16 {
				t.Fatal(row)
			}
			got = append(got, [2]int64{row.FromPage, row.ToPage})
		}
		if len(got) != len(ranges) {
			t.Fatal(id, got, ranges)
		}
		for i, pages := range ranges {
			if got[i] != pages {
				t.Fatal(id, got, ranges)
			}
		}
		t.Logf("dataset %s doc %s parse ranges %v", f.kb, id, got)
	}
	for stream, n := range map[string]int64{"te.0.common": 4, "te.0.resume": 1} {
		got, err := redis.XLen(ctx, stream).Result()
		if err != nil || got != n {
			t.Fatal(stream, got, err)
		}
	}
}
