//go:build integration

package router

import (
	serverconfig "multirag/internal/server/config"
	datasetsvc "multirag/internal/service/dataset"

	"context"
	"database/sql"
	"encoding/json"
	"fmt"
	"github.com/gin-gonic/gin"
	"github.com/google/uuid"
	"gorm.io/driver/postgres"
	"gorm.io/gorm"
	"gorm.io/gorm/logger"
	"io"
	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/engine"
	"multirag/internal/engine/elasticsearch"
	redisengine "multirag/internal/engine/redis"
	"multirag/internal/entity"
	"multirag/internal/handler"
	"multirag/internal/server"
	"multirag/internal/server/local"
	"multirag/internal/service"
	"multirag/internal/service/chunk"
	"multirag/internal/storage"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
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
	if err := appDB.AutoMigrate(&entity.User{}, &entity.UserTenant{}, &entity.Tenant{}, &entity.APIToken{}, &entity.Knowledgebase{}, &entity.Document{}, &entity.Task{}, &entity.Connector{}, &entity.Connector2Kb{}, &entity.SyncLogs{}, &entity.File{}, &entity.File2Document{}, &entity.TenantLLM{}, &entity.TenantModel{}, &entity.TenantModelProvider{}, &entity.TenantModelInstance{}, &entity.UserCanvas{}); err != nil {
		t.Fatal(err)
	}
	reader, err := sql.Open("pgx", raw)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { reader.Close() })
	if err := common.InitLogger("error", common.FileOutput{}, ""); err != nil {
		t.Fatal(err)
	}
	state := local.GetAdminStatus()
	local.SetAdminStatus(0, "scratch")
	t.Cleanup(func() { local.SetAdminStatus(state.Status, state.Reason) })
	gin.SetMode(gin.ReleaseMode)
	app := gin.New()
	(&Router{authHandler: handler.NewAuthHandler(), datasetsHandler: handler.NewDatasetsHandler(datasetsvc.NewDatasetService(), stores...), chunkHandler: handler.NewChunkHandler(chunk.NewChunkService(stores...), service.NewUserService())}).Setup(app)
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
	// A partial edit of the same parser must preserve the saved chunk size.
	if err := f.db.Model(&entity.Knowledgebase{}).Where("id=?", f.kb).Update("parser_id", "book").Error; err != nil {
		t.Fatal(err)
	}
	other := strings.ReplaceAll(uuid.NewString(), "-", "")
	link := strings.ReplaceAll(uuid.NewString(), "-", "")
	f.add(t, &entity.Knowledgebase{ID: other, TenantID: f.owner, CreatedBy: f.owner, Name: "Taken", Status: &active}, &entity.Connector{ID: link, TenantID: f.owner, Name: "feed", PruneFreq: 60, Config: entity.JSONMap{"sync_deleted_files": true}})
	f.request(t, "PUT", f.kb, "{}", "", 401, false)
	f.request(t, "PUT", f.kb, `{"name":"taken"}`, f.owner, 200, false)
	f.request(t, "PUT", f.kb, `{"name":"bad","connectors":[{"id":"other"}]}`, f.owner, 200, false)
	f.request(t, "PUT", f.kb, `{"ext":{"tenant_id":"other"}}`, f.owner, 200, false)
	f.request(t, "PUT", f.kb, `{"chunk_method":"book"}`, f.owner, 200, false)
	f.request(t, "PUT", f.kb, `{"parser_id":"bogus"}`, f.owner, 200, false)
	f.request(t, "PUT", f.kb, `{"embedding_model":"unregistered@instance@OpenAI"}`, f.owner, 200, false)
	var before string
	if err := f.reader.QueryRow("select name from t_ai_knowledgebases where id=$1", f.kb).Scan(&before); err != nil || before != "original" {
		t.Fatal(before, err)
	}
	f.add(t, &entity.TenantModelProvider{ID: link, TenantID: f.owner, ProviderName: "OpenAI"}, &entity.TenantModelInstance{ID: link, ProviderID: link, InstanceName: "scratch", APIKey: "unused", Status: "active"})
	data := f.request(t, "PUT", f.kb, `{"name":"  Renamed  ","permission":"team","language":"","description":"","pagerank":0,"parser_id":"book","embedding_model":"text-embedding-3-small@scratch@OpenAI","parser_config":{"parent_child":{"use_parent_child":true},"ext":{"delimiter":"abc"}},"ext":{"vector_similarity_weight":0},"connectors":[{"id":"`+link+`","auto_parse":"0"}]}`, f.owner, 200, true)["data"].(map[string]any)
	if data["name"] != "Renamed" || data["parser_id"] != "book" || data["chunk_method"] != nil || data["embedding_model"] != "text-embedding-3-small@scratch@OpenAI" || data["vector_similarity_weight"] != float64(0) || len(data["connectors"].([]any)) != 1 {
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
	var kinds int
	if err = f.reader.QueryRow("select count(distinct task_type) from t_ai_sync_logs where kb_id=$1 and connector_id=$2 and task_type in ('sync','prune')", f.kb, link).Scan(&kinds); err != nil || kinds != 2 {
		t.Fatal(kinds, err)
	}
	f.request(t, "PUT", f.kb, `{"connectors":[]}`, f.owner, 200, true)
	if err = f.reader.QueryRow("select count(*) from t_ai_sync_logs where kb_id=$1 and status='2'", f.kb).Scan(&scheduled); err != nil || scheduled != 2 {
		t.Fatal(scheduled, err)
	}
	foreign := newDatasetHTTPTest(t)
	foreign.request(t, "PUT", f.kb, `{"name":"foreign"}`, foreign.owner, 200, false)
}

func initDatasetQueue(t *testing.T) *redisengine.Client {
	t.Helper()
	port, err := strconv.Atoi(os.Getenv("MULTIRAG_DATASET_REDIS_PORT"))
	if err != nil {
		t.Fatal("isolated dataset Redis port required")
	}
	db, err := strconv.Atoi(os.Getenv("MULTIRAG_DATASET_REDIS_DB"))
	if err != nil {
		t.Fatal("isolated dataset Redis database required")
	}
	if err := redisengine.InitWithConfig(t.Context(), serverconfig.RedisConfig{Host: "127.0.0.1", Port: port, DB: db}); err != nil {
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

func (s parseSources) Get(ctx context.Context, bucket, key string, _ ...string) ([]byte, error) {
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
		rows, err := dao.NewTaskDAO().GetByDocID(ctx, dao.DB, id)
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
			if _, err := strconv.ParseUint(*row.Digest, 16, 64); err != nil {
				t.Fatal(row.Digest, err)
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

func TestDatasetUpdateAccessAndModelBindings(t *testing.T) {
	f := newDatasetHTTPTest(t)
	foreign := newDatasetHTTPTest(t)
	foreign.add(t, &entity.Connector{ID: foreign.kb, TenantID: foreign.owner, Name: "Other feed", Config: entity.JSONMap{}})
	f.request(t, "PUT", f.kb, `{"name":"bad","connectors":[{"id":"`+foreign.kb+`"}]}`, f.owner, 200, false)
	for _, bad := range []string{"{}", `{"name":"  "}`, `{"connectors":[{"id":" "}]}`, `{"pagerank":101}`} {
		f.request(t, "PUT", f.kb, bad, f.owner, 200, false)
	}
	f.request(t, "PUT", "missing", `{"name":"missing"}`, f.owner, 200, false)
	f.request(t, "PUT", foreign.kb, `{"name":"foreign"}`, f.owner, 200, false)
	kind, name, key := "embedding", "text-embedding-3-small", "scratch"
	binding := &entity.TenantLLM{TenantID: f.owner, LLMName: &name, LLMFactory: "OpenAI", Status: "1", APIKey: &key, ModelType: &kind}
	selector := name + "@OpenAI"
	canvasID := strings.ReplaceAll(uuid.NewString(), "-", "")
	f.add(t, binding, &entity.UserCanvas{ID: canvasID, UserID: f.owner, CanvasCategory: "dataflow_canvas", DSL: entity.JSONMap{"components": map[string]any{
		"File":     map[string]any{"obj": map[string]any{"component_name": "File", "params": map[string]any{}}, "downstream": []string{"Parser:1"}},
		"Parser:1": map[string]any{"obj": map[string]any{"component_name": "Parser", "params": map[string]any{"pdf": map[string]any{"output_format": "html"}}}},
	}}})
	if err := f.db.Model(&entity.Knowledgebase{}).Where("id=?", f.kb).Updates(map[string]any{"embd_id": selector, "tenant_embd_id": fmt.Sprint(binding.ID)}).Error; err != nil {
		t.Fatal(err)
	}
	data := f.request(t, "PUT", f.kb, `{"embedding_model":"`+selector+`","pipeline_id":"`+strings.ToUpper(canvasID)+`"}`, f.owner, 200, true)["data"].(map[string]any)
	if data["embedding_model"] != selector || data["pipeline_id"] != canvasID || len(data["connectors"].([]any)) != 0 || data["name"] != "original" || data["tenant_id"] != f.owner {
		t.Fatal(data)
	}
	var id sql.NullInt64
	var current string
	read := func() {
		t.Helper()
		if err := f.reader.QueryRow("select tenant_embd_id,embd_id from t_ai_knowledgebases where id=$1", f.kb).Scan(&id, &current); err != nil {
			t.Fatal(err)
		}
	}
	read()
	if !id.Valid || id.Int64 != binding.ID || current != selector {
		t.Fatal(id, current)
	}
	f.add(t, &entity.TenantModelProvider{ID: f.kb, TenantID: f.owner, ProviderName: "OpenAI"}, &entity.TenantModelInstance{ID: f.kb, ProviderID: f.kb, InstanceName: "scratch", APIKey: "unused", Status: "active"})
	next := name + "@scratch@OpenAI"
	f.request(t, "PUT", f.kb, `{"embedding_model":"`+next+`"}`, f.owner, 200, true)
	read()
	if id.Valid || current != next {
		t.Fatal(id, current)
	}
}

type datasetESFixture struct {
	*datasetHTTPTest
	base   string
	client *http.Client
}

func newDatasetESFixture(t *testing.T) *datasetESFixture {
	t.Helper()
	endpoint := os.Getenv("MULTIRAG_DATASET_TEST_ES")
	if endpoint == "" && os.Getenv("REQUIRE_SERVICES") != "1" {
		t.Skip("requires scratch Elasticsearch")
	}
	u, err := url.Parse(endpoint)
	if err != nil || u.Scheme != "http" || u.Hostname() != "127.0.0.1" {
		t.Fatal("requires loopback scratch Elasticsearch")
	}
	conf := filepath.Join(t.TempDir(), "engine.yaml")
	if err := os.WriteFile(conf, []byte("doc_engine:\n  type: elasticsearch\n"), 0600); err != nil {
		t.Fatal(err)
	}
	if err := server.Init(conf); err != nil {
		t.Fatal(err)
	}
	store, err := elasticsearch.NewEngine(serverconfig.ElasticsearchConfig{Hosts: endpoint})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { store.Close() })
	f := newDatasetHTTPTest(t, store)
	es := &datasetESFixture{f, endpoint + "/multirag_" + f.owner, f.http.Client()}
	es.call(t, "PUT", "", `{"settings":{"number_of_replicas":0},"mappings":{"properties":{"id":{"type":"keyword"},"doc_id":{"type":"keyword"},"kb_id":{"type":"keyword"},"available_int":{"type":"integer"},"pagerank_fea":{"type":"rank_feature"},"q_2_vec":{"type":"dense_vector","dims":2}}}}`, 200)
	t.Cleanup(func() { es.call(t, "DELETE", "", "", 200) })
	return es
}
func (f *datasetESFixture) call(t *testing.T, method, path, body string, status int) map[string]any {
	t.Helper()
	req, err := http.NewRequest(method, f.base+path, strings.NewReader(body))
	if err != nil {
		t.Fatal(err)
	}
	req.Header.Set("Content-Type", "application/json")
	res, err := f.client.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer res.Body.Close()
	raw, err := io.ReadAll(res.Body)
	if err != nil || res.StatusCode != status {
		t.Fatalf("%s %s: %d %s %v", method, path, res.StatusCode, raw, err)
	}
	var result map[string]any
	if err := json.Unmarshal(raw, &result); err != nil {
		t.Fatal(err)
	}
	return result
}

// Fail at PostgreSQL COMMIT, after the external write, for this fixture alone.
func (f *datasetHTTPTest) failDatasetCommit(t *testing.T) func() {
	t.Helper()
	fn := "k_fail_" + f.kb
	ddl := "CREATE FUNCTION " + fn + "() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'isolated commit failure'; END $$"
	if err := f.db.Exec(ddl).Error; err != nil {
		t.Fatal(err)
	}
	if err := f.db.Exec("CREATE CONSTRAINT TRIGGER " + fn + " AFTER UPDATE ON t_ai_knowledgebases DEFERRABLE INITIALLY DEFERRED FOR EACH ROW WHEN (NEW.id = '" + f.kb + "') EXECUTE FUNCTION " + fn + "()").Error; err != nil {
		t.Fatal(err)
	}
	return func() {
		if err := f.db.Exec("DROP TRIGGER IF EXISTS " + fn + " ON t_ai_knowledgebases").Error; err != nil {
			t.Error(err)
		}
		if err := f.db.Exec("DROP FUNCTION IF EXISTS " + fn + "()").Error; err != nil {
			t.Error(err)
		}
	}
}
func TestUpdateDatasetPagerankElasticsearch(t *testing.T) {
	f := newDatasetESFixture(t)
	f.call(t, "PUT", "/_doc/selected?refresh=true", `{"id":"x","kb_id":"`+f.kb+`"}`, 201)
	f.call(t, "PUT", "/_doc/sibling?refresh=true", `{"id":"y","kb_id":"sibling","pagerank_fea":9}`, 201)
	verify := func(want int) {
		t.Helper()
		var rank int
		if err := f.reader.QueryRow("select pagerank from t_ai_knowledgebases where id=$1", f.kb).Scan(&rank); err != nil || rank != want {
			t.Fatal(rank, err)
		}
		source := f.call(t, "GET", "/_source/selected", "", 200)
		v, ok := source["pagerank_fea"]
		if (want == 0 && ok) || (want != 0 && v != float64(want)) {
			t.Fatal(source, want)
		}
		if sibling := f.call(t, "GET", "/_source/sibling", "", 200)["pagerank_fea"]; sibling != float64(9) {
			t.Fatal(sibling)
		}
		t.Logf("dataset %s: independent SQL + ES rank=%d, sibling=9", f.kb, want)
	}
	f.request(t, "PUT", f.kb, `{"pagerank":5}`, f.owner, 200, true)
	verify(5)
	func() {
		undo := f.failDatasetCommit(t)
		defer undo()
		f.request(t, "PUT", f.kb, `{"pagerank":17}`, f.owner, 200, false)
		verify(5)
	}()
	f.request(t, "PUT", f.kb, `{"pagerank":0}`, f.owner, 200, true)
	verify(0)
}

func TestDatasetIndexMarkerAndTraceScope(t *testing.T) {
	f := newDatasetHTTPTest(t)
	q := initDatasetQueue(t).GetClient()
	ctx := t.Context()
	active := "1"
	old := "previous progress"
	marker := "graph_raptor_x"
	f.add(t, &entity.Document{ID: marker, KbID: f.kb, CreatedBy: f.owner, ParserID: "naive", Status: &active, ParserConfig: entity.JSONMap{}, ProgressMsg: &old})
	t.Cleanup(func() {
		if err := f.db.Where("id=? AND kb_id=?", marker, f.kb).Delete(&entity.Document{}).Error; err != nil {
			t.Error(err)
		}
	})
	readMarker := func(want string, started bool) {
		var msg string
		var begin sql.NullTime
		if err := f.reader.QueryRow("select progress_msg,process_begin_at from t_ai_documents where id=$1 and kb_id=$2", marker, f.kb).Scan(&msg, &begin); err != nil || msg != want || begin.Valid != started {
			t.Fatal(msg, begin, err)
		}
	}
	ok, err := q.SetNX(ctx, "te.0.common", "unavailable", 0).Result()
	if err != nil || !ok {
		t.Fatal("requires a fresh scratch redis database", err)
	}
	path := f.kb + "/index?type=graph"
	f.request(t, "POST", path, "", f.owner, 200, false)
	readMarker(old, false)
	if err := q.Del(ctx, "te.0.common").Err(); err != nil {
		t.Fatal(err)
	}
	id := f.request(t, "POST", path, "", f.owner, 200, true)["data"].(map[string]any)["task_id"].(string)
	readMarker("Task is queued...", true)
	foreign := newDatasetHTTPTest(t)
	if err := f.db.Model(&entity.Knowledgebase{}).Where("id=?", foreign.kb).Update("graphrag_task_id", id).Error; err != nil {
		t.Fatal(err)
	}
	data := foreign.request(t, "GET", foreign.kb+"/index?type=graph", "", foreign.owner, 200, true)["data"].(map[string]any)
	if len(data) != 0 {
		t.Fatal("foreign task returned", data)
	}
	orphan := strings.ReplaceAll(uuid.NewString(), "-", "")
	foreign.add(t, &entity.Task{ID: orphan, DocID: "missing-sample", TaskType: "raptor", Progress: 1})
	if err := foreign.db.Model(&entity.Knowledgebase{}).Where("id=?", foreign.kb).Update("raptor_task_id", orphan).Error; err != nil {
		t.Fatal(err)
	}
	foreign.request(t, "DELETE", "", `{"ids":["`+foreign.kb+`"]}`, foreign.owner, 200, true)
	var owned, missing int
	if err := f.reader.QueryRow("select (select count(*) from t_ai_tasks where id=$1),(select count(*) from t_ai_tasks where id=$2)", id, orphan).Scan(&owned, &missing); err != nil || owned != 1 || missing != 0 {
		t.Fatal(owned, missing, err)
	}
}
