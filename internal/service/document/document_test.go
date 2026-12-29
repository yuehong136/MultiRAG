package document

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"mime/multipart"
	"net/http"
	"net/http/httptest"
	"net/url"
	"reflect"
	"strings"
	"testing"

	"github.com/redis/go-redis/v9"

	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/engine"
	"multirag/internal/engine/elasticsearch"
	redisengine "multirag/internal/engine/redis"
	"multirag/internal/engine/types"
	"multirag/internal/entity"
	serverconfig "multirag/internal/server/config"
	coresvc "multirag/internal/service"
	"multirag/internal/storage"
	"multirag/internal/testsupport/scratch"
	"multirag/internal/utility"
)

func TestDocumentChunkMethodSelection(t *testing.T) {
	service := DocumentService{}
	for _, tc := range []struct {
		kind, name, method string
		valid              bool
	}{
		{"visual", "photo.png", "naive", false}, {"visual", "photo.png", "picture", true},
		{"doc", "slides.pptx", "naive", false}, {"doc", "slides.pptx", "presentation", true},
		{"doc", "book.pdf", "book", true}, {"doc", "book.pdf", "unknown", false}, {"doc", "book.pdf", "", false},
	} {
		req := &UpdateDatasetDocumentRequest{ChunkMethod: &tc.method}
		code, err := service.validateDatasetDocumentUpdate(t.Context(), nil, &entity.Document{Name: &tc.name, Type: tc.kind}, req, map[string]bool{"chunk_method": true})
		if (err == nil) != tc.valid || tc.valid && (code != common.CodeSuccess || req.ParseType == nil || *req.ParseType != 1 || req.ParserID == nil || *req.ParserID != tc.method) {
			t.Fatal(tc, code, err)
		}
	}
}

func TestUpdateDatasetDocumentParserValidation(t *testing.T) {
	service := DocumentService{}
	for _, c := range []struct {
		typ, name, parser string
		valid             bool
	}{
		{"visual", "photo.png", "naive", false}, {"visual", "photo.png", "picture", true},
		{"doc", "slides.PPTX", "manual", false}, {"doc", "slides.PPTX", "presentation", true},
	} {
		doc := entity.Document{Type: c.typ, Name: &c.name}
		code, err := service.validateDatasetDocumentUpdate(t.Context(), nil, &doc, &UpdateDatasetDocumentRequest{ParseType: new(1), ParserID: &c.parser}, map[string]bool{"parser_id": true})
		if (err == nil) != c.valid || (code == common.CodeSuccess) != c.valid {
			t.Fatalf("unexpected parser validation for %s/%s", c.typ, c.parser)
		}
	}
}

func TestChunkImageStorageKey(t *testing.T) {
	for _, c := range []struct {
		kb  string
		row map[string]any
		key string
	}{
		{"dataset-abc", map[string]any{"id": "chunk", "img_id": "dataset-abc-page-1-img"}, "page-1-img"},
		{"kb", map[string]any{"id": "chunk", "img_id": "unprefixed"}, "unprefixed"},
		{"kb", map[string]any{"_id": "chunk"}, "chunk"},
		{"kb", map[string]any{}, ""},
	} {
		got, ok := chunkImageStorageKey(c.kb, c.row)
		if got != c.key || ok != (c.key != "") {
			t.Fatal("unexpected chunk image key", got, ok)
		}
	}
}

func TestBatchUpdateDocumentMetadatasScratch(t *testing.T) {
	f := scratch.New(t)
	t.Chdir("../../..")
	original := dao.DB
	dao.DB = f.DB
	t.Cleanup(func() { dao.DB = original })
	if err := f.DB.AutoMigrate(&entity.Knowledgebase{}, &entity.Document{}, &entity.User{}, &entity.Tenant{}, &entity.UserTenant{}); err != nil {
		t.Fatal(err)
	}
	owner, kb, active := f.Prefix+"owner", f.Prefix+"kb", "1"
	for _, row := range []any{&entity.Tenant{ID: owner, Status: &active}, &entity.User{ID: owner, Email: owner + "@example.invalid", Nickname: owner, Status: &active, IsActive: true}, &entity.UserTenant{ID: f.Prefix + "m", TenantID: owner, UserID: owner, Role: "owner", Status: &active}, &entity.Knowledgebase{ID: kb, TenantID: owner, CreatedBy: owner, Status: &active, Name: kb, ParserConfig: entity.JSONMap{}}} {
		if err := f.DB.Create(row).Error; err != nil {
			t.Fatal(err)
		}
	}
	for _, id := range []string{"a", "b", "c"} {
		if err := f.DB.Create(&entity.Document{ID: id, KbID: kb, CreatedBy: owner, Status: &active, ParserConfig: entity.JSONMap{}}).Error; err != nil {
			t.Fatal(err)
		}
	}
	store, err := elasticsearch.NewEngine(f.Config.Elasticsearch)
	if err != nil {
		t.Fatal(err)
	}
	defer store.Close()
	ctx := t.Context()
	if exists, err := store.MetadataStoreExists(ctx, owner); err != nil || exists {
		t.Fatal("scratch index collision", err)
	}
	f.Journal.Event("reserve-metadata-index", map[string]any{"index": coresvc.BuildMetadataIndexName(owner)})
	defer func() {
		ctx := context.Background()
		if err := store.DropMetadataStore(ctx, owner); err != nil {
			t.Error(err)
		}
		exists, err := store.MetadataStoreExists(ctx, owner)
		f.Journal.Event("cleanup-metadata-index", map[string]any{"index": coresvc.BuildMetadataIndexName(owner), "absent": !exists && err == nil})
		if exists || err != nil {
			t.Error("metadata cleanup failed", err)
		}
	}()
	svc := NewDocumentService(store)
	update := []DocumentMetadataUpdate{{Key: "tags", Value: []any{"new", "new", "keep"}, ValueType: "list", Match: "old"}, {Key: "score", Value: "42", ValueType: "number"}}
	for _, bad := range []struct {
		actor   string
		ids     []string
		updates []DocumentMetadataUpdate
	}{{"other", []string{"a"}, update}, {owner, []string{"a", " "}, update}, {owner, []string{"a", "foreign"}, update}, {owner, []string{"a"}, []DocumentMetadataUpdate{{Key: "bad"}}}} {
		if _, code, err := svc.BatchUpdateDocumentMetadatas(ctx, bad.actor, kb, &DocumentMetadataSelector{DocumentIDs: bad.ids}, bad.updates, nil); err == nil || code != common.CodeDataError {
			t.Fatal(code, err)
		}
	}
	for _, invalid := range []map[string]any{
		{"logic": "bad", "conditions": []any{}},
		{"condition": []any{}},
		{"conditions": nil},
	} {
		if _, code, err := svc.BatchUpdateDocumentMetadatas(ctx, owner, kb, &DocumentMetadataSelector{MetadataCondition: invalid}, update, nil); err == nil || code != common.CodeDataError {
			t.Fatal("invalid selector reached index", code, err)
		}
	}
	if exists, err := store.MetadataStoreExists(ctx, owner); err != nil || exists {
		t.Fatal("rejection created index", err)
	}
	if err := svc.SetDocumentMetadata(ctx, "a", owner, map[string]any{"owner": "Ada,Bob", "tags": []string{" 张辽、赵云 ", "赵云|刘备"}}); err != nil {
		t.Fatal("first write to absent metadata index", err)
	}
	got, err := svc.GetDocumentMetadataByID(ctx, "a", owner)
	if err != nil || got["owner"] != "Ada,Bob" || !reflect.DeepEqual(got["tags"], []any{"张辽", "赵云", "刘备"}) {
		t.Fatal("first write should normalize arrays only", got, err)
	}
	index := coresvc.BuildMetadataIndexName(owner)
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, f.Config.Elasticsearch.Hosts+"/"+index+"/_mapping", nil)
	if err != nil {
		t.Fatal(err)
	}
	res, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	var mappings map[string]struct {
		Mappings struct {
			Dynamic    string
			Properties map[string]struct {
				Type       string
				Store      bool
				Properties map[string]struct{ Type string }
			}
		}
	}
	err = json.NewDecoder(res.Body).Decode(&mappings)
	res.Body.Close()
	// ES omits the implicit object type when returning populated properties.
	m := mappings[index].Mappings
	if err != nil || res.StatusCode != http.StatusOK || m.Dynamic != "runtime" || m.Properties["id"].Type != "keyword" || !m.Properties["id"].Store || m.Properties["kb_id"].Type != "keyword" || !m.Properties["kb_id"].Store || m.Properties["meta_fields"].Properties["tags"].Type != "text" || m.Properties["meta_fields"].Properties["owner"].Type != "text" {
		t.Fatal("first write did not install document metadata mapping", m, err)
	}
	if err := svc.SetDocumentMetadata(ctx, "a", owner, map[string]any{"other": "concurrent"}); err != nil {
		t.Fatal(err)
	}
	if got, err := svc.GetDocumentMetadataByID(ctx, "a", owner); err != nil || len(got) != 1 || got["other"] != "concurrent" {
		t.Fatal("complete replacement kept stale fields", got, err)
	}
	if err := svc.patchDocumentMetadata(ctx, &entity.Knowledgebase{ID: kb, TenantID: owner}, "a", map[string]any{"owner": "first"}, map[string]any{"changed": "new"}); err != nil {
		t.Fatal(err)
	}
	if fields, err := svc.GetDocumentMetadataByID(ctx, "a", owner); err != nil || fields["other"] != "concurrent" || fields["changed"] != "new" || fields["owner"] != nil {
		t.Fatal("lost unrelated metadata", fields, err)
	}
	if failed, err := store.InsertMetadata(ctx, []map[string]any{{"id": "a", "kb_id": kb, "meta_fields": map[string]any{"tags": []any{"old", "keep"}, "owner": "Ada"}}, {"id": "b", "kb_id": kb, "meta_fields": map[string]any{"owner": "Bob"}}}, owner); len(failed) != 0 || err != nil {
		t.Fatal(failed, err)
	}
	condition := map[string]any{"conditions": []any{map[string]any{"name": "owner", "comparison_operator": "is", "value": "Ada"}}}
	apply := func(ids []string, cond map[string]any, updates []DocumentMetadataUpdate, deletes []DocumentMetadataDelete, want BatchUpdateDocumentMetadatasResponse) {
		t.Helper()
		got, code, err := svc.BatchUpdateDocumentMetadatas(ctx, owner, kb, &DocumentMetadataSelector{DocumentIDs: ids, MetadataCondition: cond}, updates, deletes)
		if err != nil || code != 0 || *got != want {
			t.Fatal(got, code, err, "want", want)
		}
	}
	apply([]string{}, nil, update, nil, BatchUpdateDocumentMetadatasResponse{})
	apply([]string{"b"}, condition, update, nil, BatchUpdateDocumentMetadatasResponse{})
	apply([]string{"a", "a", "b"}, condition, update, []DocumentMetadataDelete{{Key: "owner", Value: "Ada"}}, BatchUpdateDocumentMetadatasResponse{1, 1})
	apply(nil, nil, []DocumentMetadataUpdate{{Key: "tags", Match: "missing", Value: "x"}}, nil, BatchUpdateDocumentMetadatasResponse{0, 3})
	apply([]string{"b"}, nil, nil, []DocumentMetadataDelete{{Key: "owner"}}, BatchUpdateDocumentMetadatasResponse{1, 1})
	apply([]string{"c"}, nil, update, nil, BatchUpdateDocumentMetadatasResponse{1, 1})
	rows, err := store.Search(ctx, &types.SearchRequest{IndexNames: []string{coresvc.BuildMetadataIndexName(owner)}, KbIDs: []string{kb}, Limit: 5, SelectFields: []string{"id", "meta_fields"}, IncludeUnavailable: true})
	if err != nil || rows.Total != 2 {
		t.Fatal(rows, err)
	}
	for _, row := range rows.Chunks {
		fields, err := coresvc.DecodeDocumentMetadata(row["meta_fields"])
		if err != nil || fmt.Sprint(fields["score"]) != "42" || fields["owner"] != nil {
			t.Fatal(row, err)
		}
		if row["id"] == "a" && fmt.Sprint(fields["tags"]) != "[new keep]" || row["id"] == "c" && fields["tags"] != nil {
			t.Fatal(row)
		}
	}
	f.Journal.Event("metadata-readback", map[string]any{"rows": rows.Chunks})
}

func TestAggregateMetadataIgnoresNestedEmptyLists(t *testing.T) {
	summary := aggregateMetadata([]map[string]interface{}{
		{
			"id":    "doc-1",
			"kb_id": "kb-1",
			"meta_fields": map[string]interface{}{
				"score": []interface{}{[]interface{}{}, 7.0},
				"name":  "alice",
			},
		},
	})

	scoreField, ok := summary["score"].(map[string]interface{})
	if !ok {
		t.Fatalf("score summary missing: %#v", summary)
	}
	values, ok := scoreField["values"].([][2]interface{})
	if !ok {
		t.Fatalf("score values type = %T", scoreField["values"])
	}
	if len(values) != 1 || values[0][0] != "7" || values[0][1] != 1 {
		t.Fatalf("score values = %#v, want [[\"7\",1]]", values)
	}
}

func TestMergeFieldValuesKeepsNumericValues(t *testing.T) {
	got := coresvc.MergeFieldValues(1.0, 2.0)
	if len(got) != 2 || got[0] != 1.0 || got[1] != 2.0 {
		t.Fatalf("mergeFieldValues = %#v, want [1 2]", got)
	}
}

// Namespace Redis keys only. Real Lua scripts, streams, producer and independent
// reader run against scratch Redis without claiming the worker's shared queue.
type documentQueuePrefix string

func (p documentQueuePrefix) DialHook(next redis.DialHook) redis.DialHook { return next }

func (p documentQueuePrefix) ProcessPipelineHook(next redis.ProcessPipelineHook) redis.ProcessPipelineHook {
	return next
}

func (p documentQueuePrefix) ProcessHook(next redis.ProcessHook) redis.ProcessHook {
	return func(ctx context.Context, cmd redis.Cmder) error {
		args := cmd.Args()
		start, count := 1, 1
		switch cmd.Name() {
		case "eval":
			start, count = 3, args[2].(int)
		case "get", "set":
		default:
			return fmt.Errorf("unexpected Redis command %s", cmd.Name())
		}
		for i := start; i < start+count; i++ {
			args[i] = string(p) + args[i].(string)
		}
		return next(ctx, cmd)
	}
}

type deleteHistoryFailure struct {
	engine.DocEngine
	fail bool
}

func (s *deleteHistoryFailure) DeleteChunks(ctx context.Context, condition map[string]any, base, kb string) (int64, error) {
	n, err := s.DocEngine.DeleteChunks(ctx, condition, base, kb)
	if err == nil && s.fail {
		return n, errors.New("lost delete acknowledgement")
	}
	return n, err
}

func (s *deleteHistoryFailure) RestoreChunkHistory(ctx context.Context, rows []map[string]any, base, kb string) error {
	return s.DocEngine.(interface {
		RestoreChunkHistory(context.Context, []map[string]any, string, string) error
	}).RestoreChunkHistory(ctx, rows, base, kb)
}

func TestDocumentIngestAndStopParsingScratch(t *testing.T) {
	f := scratch.New(t)
	t.Chdir("../../..")
	original := dao.DB
	dao.DB = f.DB
	t.Cleanup(func() { dao.DB = original })
	factory := storage.GetStorageFactory()
	previous := factory.GetStorage()
	factory.SetStorage(f.Store)
	t.Cleanup(func() { factory.SetStorage(previous) })
	if redisengine.Get() != nil {
		t.Fatal("unexpected existing Redis client")
	}
	if err := redisengine.InitWithConfig(t.Context(), f.Config.Redis); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		if err := redisengine.Close(); err != nil {
			t.Error(err)
		}
	})
	redisengine.Get().GetClient().AddHook(documentQueuePrefix(f.Prefix))
	if err := f.DB.AutoMigrate(&entity.Knowledgebase{}, &entity.Document{}, &entity.UserTenant{}, &entity.Task{}, &entity.File2Document{}, &entity.UserCanvas{}, &entity.IngestionTask{}); err != nil {
		t.Fatal(err)
	}
	ctx := t.Context()
	owner, kb, actor, flowID := f.Prefix+"o", f.Prefix+"kb", f.Prefix+"a", f.Prefix+"flow"
	active, idle, done := "1", "0", "3"
	pdf, csv, pipeline, other := f.Prefix+"pdf", f.Prefix+"table", f.Prefix+"pipe", f.Prefix+"other"
	pdfName, csvName := "sample.pdf", "data.csv"
	for _, row := range []any{
		&entity.UserTenant{ID: f.Prefix + "m", TenantID: owner, UserID: actor, Role: "admin", Status: &active},
		&entity.Knowledgebase{ID: kb, TenantID: owner, CreatedBy: owner, Status: &active, Name: kb, ParserConfig: entity.JSONMap{"llm_id": "model", "enable_metadata": true, "metadata": map[string]any{"foo": "value"}, "field_map": "old"}, ChunkNum: 1, TokenNum: 7},
		&entity.Knowledgebase{ID: other, TenantID: "foreign", CreatedBy: "foreign", Status: &active, Name: other, ParserConfig: entity.JSONMap{}},
		&entity.UserCanvas{ID: flowID, UserID: owner, CanvasCategory: "dataflow_canvas", DSL: entity.JSONMap{}},
		&entity.Document{ID: pdf, KbID: kb, CreatedBy: owner, Status: &active, Run: &done, ParserID: "naive", Type: "pdf", Location: &pdfName, Name: &pdfName, ChunkNum: 1, TokenNum: 7, ProcessDuration: 23, ParserConfig: entity.JSONMap{"task_page_size": 2}},
		&entity.Document{ID: csv, KbID: kb, CreatedBy: owner, Status: &active, Run: &idle, ParserID: "table", Type: "txt", Location: &csvName, Name: &csvName, ParserConfig: entity.JSONMap{}},
		&entity.Document{ID: pipeline, KbID: kb, CreatedBy: owner, Status: &active, Run: &idle, ParserID: "naive", PipelineID: &flowID, ParserConfig: entity.JSONMap{}},
		&entity.Document{ID: other, KbID: other, CreatedBy: "foreign", Status: &active, Run: &idle, ParserID: "naive", ParserConfig: entity.JSONMap{}},
		&entity.Task{ID: f.Prefix + "old", DocID: pdf, Progress: 1},
	} {
		if err := f.DB.Create(row).Error; err != nil {
			t.Fatal(err)
		}
	}
	for key, body := range map[string][]byte{pdfName: []byte(strings.Repeat("/Type /Page ", 3)), csvName: []byte(strings.Repeat("a,b\n", 3001))} {
		if err := f.Store.Put(kb, key, body); err != nil {
			t.Fatal(err)
		}
		f.ReadObject(t, kb, key, body)
	}
	endpoint, err := url.Parse(f.Config.Elasticsearch.Hosts)
	if err != nil || endpoint.Hostname() != "127.0.0.1" || endpoint.Scheme != "http" {
		t.Fatal("scratch elasticsearch required")
	}
	es, err := elasticsearch.NewEngine(f.Config.Elasticsearch)
	if err != nil {
		t.Fatal(err)
	}
	defer es.Close()
	base := "multirag_" + owner
	if exists, err := es.ChunkStoreExists(ctx, base, kb); err != nil || exists {
		t.Fatal("scratch index precondition", err)
	}
	f.Journal.Event("reserve-owner-index", map[string]any{"index": base})
	defer func() {
		ctx := context.Background()
		req, err := http.NewRequestWithContext(ctx, "DELETE", endpoint.String()+"/"+base, nil)
		if err != nil {
			t.Error(err)
			return
		}
		if f.Config.Elasticsearch.Username != "" {
			req.SetBasicAuth(f.Config.Elasticsearch.Username, f.Config.Elasticsearch.Password)
		}
		resp, err := http.DefaultClient.Do(req)
		if err != nil {
			t.Error(err)
			return
		}
		resp.Body.Close()
		if resp.StatusCode != http.StatusOK {
			t.Error("owner index delete HTTP status", resp.StatusCode)
		}
		exists, err := es.ChunkStoreExists(ctx, base, kb)
		f.Journal.Event("cleanup-owner-index", map[string]any{"index": base, "confirmed": err == nil && !exists})
		if err != nil || exists {
			t.Error("owner index cleanup failed", err)
		}
	}()
	if err := es.CreateChunkStore(ctx, base, kb, 4, "naive"); err != nil {
		t.Fatal(err)
	}
	insert := func(doc, id string) {
		t.Helper()
		if failed, err := es.InsertChunks(ctx, []map[string]any{{"id": id, "doc_id": doc, "kb_id": kb, "available_int": 0}}, base, kb); err != nil || len(failed) > 0 {
			t.Fatal(err, failed)
		}
	}
	insert(pdf, "old")
	insert(pipeline, "sibling")
	store := &deleteHistoryFailure{DocEngine: es}
	svc := NewDocumentService(store)
	svc.engineType = serverconfig.EngineElasticsearch
	chunks := NewDocumentService(store)
	chunks.engineType = serverconfig.EngineElasticsearch
	read := func(doc, status string, numTasks, numHistory, kbTokens int) {
		t.Helper()
		var run string
		var count, tokens int
		if err := f.Read.QueryRow("select run,(select count(*) from t_ai_tasks where doc_id=$1),(select token_num from t_ai_knowledgebases where id=$2) from t_ai_documents where id=$1", doc, kb).Scan(&run, &count, &tokens); err != nil || run != status || count != numTasks || tokens != kbTokens {
			t.Fatal(run, count, tokens, err)
		}
		rows, err := svc.parseChunkHistory(ctx, base, kb, []string{doc})
		if err != nil || len(rows) != numHistory {
			t.Fatal("history", rows, err)
		}
	}
	oldKey := f.Prefix + f.Prefix + "old-cancel"
	assertRerun := func(wantFlag int64, wantSeconds float64) {
		t.Helper()
		if n, err := f.Redis.Exists(ctx, oldKey).Result(); err != nil || n != wantFlag {
			t.Fatal("stale task cancellation", n, err)
		}
		var duration float64
		if err := f.Read.QueryRow("select process_duration from t_ai_documents where id=$1", pdf).Scan(&duration); err != nil || duration != wantSeconds {
			t.Fatal(duration, err)
		}
	}
	queue := f.Prefix + "te.0.common"
	request := &IngestDocumentRequest{DocIDs: []string{pdf, csv, pipeline, pdf}, Run: 1, ApplyKB: true, Delete: true}
	for _, bad := range []*IngestDocumentRequest{{DocIDs: []string{pdf, other}, Run: "1", Delete: true}, {DocIDs: []string{pdf}, Run: true}, {DocIDs: []string{pdf, "unknown"}, Run: "1"}} {
		if code, err := svc.Ingest(ctx, actor, bad); err == nil || code == 0 {
			t.Fatal(code, err)
		}
		read(pdf, done, 1, 1, 7)
	}
	// A live native job must also fence reset and classic chunk requests.
	// Canceling or clearing earlier documents would corrupt the whole batch.
	if err := f.DB.Create(&entity.IngestionTask{ID: "old-native", UserID: actor, DocumentID: pdf, DatasetID: kb, Status: common.IngestionTaskCompleted}).Error; err != nil {
		t.Fatal(err)
	}
	if err := f.DB.Create(&entity.IngestionTask{ID: "active-native", UserID: actor, DocumentID: csv, DatasetID: kb, Status: common.IngestionTaskRunning}).Error; err != nil {
		t.Fatal(err)
	}
	nativeCount := func(want int) {
		t.Helper()
		var count int
		if err := f.Read.QueryRow("select count(*) from ingestion_task where dataset_id=$1", kb).Scan(&count); err != nil || count != want {
			t.Fatal(count, err)
		}
	}
	for _, state := range []string{common.IngestionTaskRunning, common.IngestionTaskStopping} {
		if err := f.DB.Model(&entity.IngestionTask{}).Where("id=?", "active-native").Update("status", state).Error; err != nil {
			t.Fatal(err)
		}
		for _, run := range []string{"0", "1"} {
			if code, err := svc.Ingest(ctx, actor, &IngestDocumentRequest{DocIDs: []string{pdf, csv}, Run: run, Delete: true}); !errors.Is(err, errDocumentAlreadyRunning) || code != common.CodeDataError {
				t.Fatal(state, run, code, err)
			}
		}
		if _, _, err := svc.ParseChunks(ctx, actor, kb, &coresvc.ParseFileRequest{DocumentIDs: []string{pdf, csv}}); !errors.Is(err, errDocumentAlreadyRunning) {
			t.Fatal(err)
		}
		nativeCount(2)
		read(pdf, done, 1, 1, 7)
		assertRerun(0, 23)
		if size, err := f.Redis.XLen(ctx, queue).Result(); err != nil || size != 0 {
			t.Fatal(size, err)
		}
	}
	if err := f.DB.Model(&entity.IngestionTask{}).Where("id=?", "active-native").Update("status", common.IngestionTaskStopped).Error; err != nil {
		t.Fatal(err)
	}
	if err := f.Redis.Set(ctx, queue, "block", 0).Err(); err != nil {
		t.Fatal(err)
	}
	if code, err := svc.Ingest(ctx, actor, request); err == nil || code != common.CodeServerError {
		t.Fatal(code, err)
	}
	nativeCount(2)
	read(pdf, done, 1, 1, 7)
	assertRerun(0, 23)
	if err := f.Redis.Del(ctx, queue).Err(); err != nil {
		t.Fatal(err)
	}
	if code, err := svc.Ingest(ctx, actor, request); err != nil || code != 0 {
		t.Fatal(code, err)
	}
	read(pdf, active, 2, 0, 0)
	assertRerun(1, 0)
	read(csv, active, 2, 0, 0)
	read(pipeline, active, 1, 0, 0)
	var config, fieldMap bool
	if err := f.Read.QueryRow("select d.parser_config->>'llm_id'='model' and d.parser_config->>'enable_metadata'='true' and d.parser_config->>'task_page_size'='2', k.parser_config ? 'field_map' from t_ai_documents d join t_ai_knowledgebases k on k.id=d.kb_id where d.id=$1", pdf).Scan(&config, &fieldMap); err != nil || !config || fieldMap {
		t.Fatal(config, fieldMap, err)
	}
	messages, err := f.Redis.XRange(ctx, queue, "-", "+").Result()
	if err != nil || len(messages) != 5 {
		t.Fatal(len(messages), err)
	}
	var pdfTasks []string
	seenFlow := false
	for _, msg := range messages {
		var payload map[string]any
		if err := json.Unmarshal([]byte(msg.Values["message"].(string)), &payload); err != nil || payload["dataset_commit_id"] != kb {
			t.Fatal(payload, err)
		}
		var digest string
		var start, end int
		if err := f.Read.QueryRow("select digest,from_page,to_page from t_ai_tasks where id=$1 and doc_id=$2", payload["id"], payload["doc_id"]).Scan(&digest, &start, &end); err != nil || len(digest) != 16 || payload["digest"] != digest || payload["from_page"] != float64(start) || payload["to_page"] != float64(end) {
			t.Fatal(payload, err)
		}
		if payload["doc_id"] == pdf {
			if n, err := f.Redis.Exists(ctx, f.Prefix+payload["id"].(string)+"-cancel").Result(); err != nil || n != 0 {
				t.Fatal("replacement task was cancelled", n, err)
			}
			pdfTasks = append(pdfTasks, payload["id"].(string))
		}
		if payload["doc_id"] == pipeline {
			seenFlow = payload["tenant_id"] == owner && payload["kb_id"] == kb && payload["dataflow_id"] == flowID && payload["task_type"] == "dataflow" && payload["file"] == nil
		}
	}
	if len(pdfTasks) != 2 || !seenFlow {
		t.Fatal("missing dataflow or pdf")
	}
	insert(pdf, "partial")
	insert(csv, "keep")
	nativeCount(0)
	if err := f.DB.Create(&entity.IngestionTask{ID: "live-native", UserID: actor, DocumentID: pdf, DatasetID: kb, Status: common.IngestionTaskRunning}).Error; err != nil {
		t.Fatal(err)
	}
	stop := coresvc.StopParsingRequest{DocumentIDs: []string{pdf, pdf}}
	if _, code, err := chunks.StopParsing(ctx, "unauthorized", kb, stop); err == nil || code == 0 {
		t.Fatal(code, err)
	}
	if _, code, err := chunks.StopParsing(ctx, actor, kb, coresvc.StopParsingRequest{DocumentIDs: []string{pdf, other}}); err == nil || code == 0 {
		t.Fatal(code, err)
	}
	// A failing ingestion lookup must not be treated as an inactive task.
	if err := f.DB.Exec("ALTER TABLE ingestion_task RENAME COLUMN document_id TO doc_unavailable").Error; err != nil {
		t.Fatal(err)
	}
	if result, code, err := chunks.StopParsing(ctx, actor, kb, stop); result != nil || code != common.CodeServerError || err == nil {
		t.Fatalf("stop with failed task lookup: %v %v %v", result, code, err)
	}
	var unchanged bool
	if err := f.Read.QueryRow("SELECT i.status=$1 AND d.run='1' FROM ingestion_task i JOIN t_ai_documents d ON i.doc_unavailable=d.id WHERE i.id='live-native'", common.IngestionTaskRunning).Scan(&unchanged); err != nil || !unchanged {
		t.Fatal("failed read changed task state", err)
	}
	if err := f.DB.Exec("ALTER TABLE ingestion_task RENAME COLUMN doc_unavailable TO document_id").Error; err != nil {
		t.Fatal(err)
	}
	// A stop is not a reset. No chunk deletion should run, even when
	// the deletion path itself would lose the storage acknowledgement.
	store.fail = true
	if result, code, err := chunks.StopParsing(ctx, actor, kb, stop); err != nil || code != 0 || result.Data["success_count"] != 1 || len(result.Data["errors"].([]string)) != 1 {
		t.Fatal(result, code, err)
	}
	read(pdf, "2", 2, 1, 0)
	var nativeStatus string
	if err := f.Read.QueryRow("select status from ingestion_task where id='live-native'").Scan(&nativeStatus); err != nil || nativeStatus != common.IngestionTaskStopping {
		t.Fatal(nativeStatus, err)
	}
	nativeCount(1)
	read(csv, active, 2, 1, 0)
	for _, id := range pdfTasks {
		if n, err := f.Redis.Exists(ctx, f.Prefix+id+"-cancel").Result(); err != nil || n != 1 {
			t.Fatal("cancellation missing", err)
		}
		var progress float64
		if err := f.Read.QueryRow("select progress from t_ai_tasks where id=$1", id).Scan(&progress); err != nil || progress != -1 {
			t.Fatal(progress, err)
		}
	}
	reset := &IngestDocumentRequest{DocIDs: []string{pdf}, Run: "0", Delete: true}
	if code, err := svc.Ingest(ctx, actor, reset); !errors.Is(err, errDocumentAlreadyRunning) || code != common.CodeDataError {
		t.Fatal(code, err)
	}
	read(pdf, "2", 2, 1, 0)
	nativeCount(1)
	// A worker, not a second cancellation request, settles STOPPING.
	if _, code, err := chunks.StopParsing(ctx, actor, kb, stop); err != nil || code != 0 {
		t.Fatal(code, err)
	}
	var settling entity.IngestionTask
	if err := f.DB.Take(&settling, "id=?", "live-native").Error; err != nil || settling.Status != common.IngestionTaskStopping {
		t.Fatal(settling.Status, err)
	}
	if err := coresvc.NewIngestionTaskService().MarkStopped(t.Context(), f.DB, &settling); err != nil {
		t.Fatal(err)
	}
	if result, code, err := chunks.StopParsing(ctx, actor, kb, stop); err == nil || code != common.CodeDataError || result.Data["error_code"] != "DOC_STOP_PARSING_INVALID_STATE" {
		t.Fatal(result, code, err)
	}
	if code, err := svc.Ingest(ctx, actor, reset); err == nil || code != common.CodeServerError {
		t.Fatal(code, err)
	}
	read(pdf, "2", 2, 1, 0)
	nativeCount(1)
	store.fail = false
	if code, err := svc.Ingest(ctx, actor, reset); err != nil || code != 0 {
		t.Fatal(code, err)
	}
	read(pdf, "0", 0, 0, 0)
	nativeCount(0)
	if code, err := svc.Ingest(ctx, actor, &IngestDocumentRequest{DocIDs: []string{csv}, Run: "2"}); err != nil || code != 0 {
		t.Fatal(code, err)
	}
	read(csv, "2", 2, 1, 0)
	if code, err := svc.Ingest(ctx, actor, &IngestDocumentRequest{DocIDs: []string{csv}, Run: "0", Delete: true}); err != nil || code != 0 {
		t.Fatal(code, err)
	}
	read(csv, "0", 0, 0, 0)
	f.Journal.Event("ingest-queue-readback", map[string]any{"owner": owner, "actor": actor, "kb": kb, "queue": queue, "records": len(messages), "cancelled": pdfTasks, "dataflow": seenFlow})
}

func makeTestFileHeader(t *testing.T, field, filename string, content []byte) *multipart.FileHeader {
	t.Helper()
	var body bytes.Buffer
	writer := multipart.NewWriter(&body)
	part, err := writer.CreateFormFile(field, filename)
	if err != nil {
		t.Fatalf("create form file: %v", err)
	}
	if _, err := part.Write(content); err != nil {
		t.Fatalf("write form file: %v", err)
	}
	if err := writer.Close(); err != nil {
		t.Fatalf("close multipart writer: %v", err)
	}
	req := httptest.NewRequest(http.MethodPost, "/", &body)
	req.Header.Set("Content-Type", writer.FormDataContentType())
	if err := req.ParseMultipartForm(int64(len(content) + 1024)); err != nil {
		t.Fatalf("parse multipart form: %v", err)
	}
	fhs := req.MultipartForm.File[field]
	if len(fhs) != 1 {
		t.Fatalf("expected 1 file header, got %d", len(fhs))
	}
	return fhs[0]
}

func TestDatasetParserSnapshotIsIndependent(t *testing.T) {
	kb := &entity.Knowledgebase{ParserID: "manual", ParserConfig: entity.JSONMap{"Parser:one": map[string]any{"lang": "Chinese"}}}
	id, config := datasetParserSnapshot(kb)
	config["Parser:one"].(map[string]any)["lang"] = "English"
	if id != "manual" || kb.ParserConfig["Parser:one"].(map[string]any)["lang"] != "Chinese" {
		t.Fatalf("snapshot affected the dataset: %q %#v", id, kb.ParserConfig)
	}
	flow := "private"
	kb.PipelineID = &flow
	if id, cfg := datasetParserSnapshot(kb); id != "" || !reflect.DeepEqual(cfg, kb.ParserConfig) {
		t.Fatalf("active canvas lost its settings: %q %#v", id, cfg)
	}
}

func TestContentHashHex_MatchesPythonXXH128(t *testing.T) {
	tests := []struct {
		data []byte
		want string
	}{
		{data: []byte("abc"), want: "06b05ab6733a618578af5f94892f3950"},
		{data: []byte(""), want: "99aa06d3014798d86001c324468d497f"},
	}
	for _, tt := range tests {
		if got := contentHashHex(tt.data); got != tt.want {
			t.Fatalf("contentHashHex(%q)=%s, want %s", tt.data, got, tt.want)
		}
	}
}

func TestUploadDocumentsScratch(t *testing.T) {
	f := scratch.New(t)
	factory := storage.GetStorageFactory()
	oldStore, oldDB := factory.GetStorage(), dao.DB
	factory.SetStorage(f.Store)
	dao.DB = f.DB
	t.Cleanup(func() { factory.SetStorage(oldStore); dao.DB = oldDB })
	if err := f.DB.AutoMigrate(&entity.User{}, &entity.Tenant{}, &entity.UserTenant{}, &entity.Knowledgebase{}, &entity.Document{}, &entity.File{}, &entity.File2Document{}); err != nil {
		t.Fatal(err)
	}
	owner, active := f.Prefix, "1"
	pipeline := "pipeline"
	kb := &entity.Knowledgebase{ID: utility.GenerateUUID(), TenantID: owner, CreatedBy: owner, Status: &active, Name: "reports", ParserID: "manual", PipelineID: &pipeline, ParserConfig: entity.JSONMap{"extra": "keep"}}
	for _, row := range []any{&entity.User{ID: owner, Email: owner + "@example.invalid", IsActive: true, Status: &active}, &entity.Tenant{ID: owner, Status: &active}, &entity.UserTenant{ID: utility.GenerateUUID(), UserID: owner, TenantID: owner, Role: "owner", Status: &active}, kb} {
		if err := f.DB.Create(row).Error; err != nil {
			t.Fatal(err)
		}
	}
	svc := NewDocumentService()
	ctx := t.Context()
	// Read through the independent connection so the constructor alone cannot
	// hide a disabled document or an unexpected parsing state on commit.
	checkEnabled := func(id string) {
		t.Helper()
		var status, run string
		if err := f.Read.QueryRow("SELECT status, run FROM t_ai_documents WHERE id=$1 AND kb_id=$2", id, kb.ID).Scan(&status, &run); err != nil {
			t.Fatal(err)
		}
		if status != "1" || run != "0" {
			t.Fatalf("new document %s has status=%q run=%q", id, status, run)
		}
	}
	upload := func(name string) ([]map[string]any, []string) {
		return svc.UploadLocalDocuments(ctx, kb, owner, []*multipart.FileHeader{makeTestFileHeader(t, "file", name, []byte("abc"))}, "nested/path", map[string]any{"table_column_mode": "manual"})
	}
	for _, want := range []string{"deck.PPTX", "deck(1).PPTX"} {
		rows, fail := upload("deck.PPTX")
		if len(fail) > 0 || len(rows) != 1 {
			t.Fatal(fail)
		}
		doc := rows[0]
		if doc["parser_id"] != "" || doc["pipeline_id"] != pipeline || doc["name"] != want || doc["size"] != int64(3) || doc["location"] != "nested/path/"+want || doc["content_hash"] != "06b05ab6733a618578af5f94892f3950" || doc["parser_config"].(map[string]any)["extra"] != "keep" || doc["parser_config"].(map[string]any)["table_column_mode"] != "manual" {
			t.Fatal(doc)
		}
		checkEnabled(doc["id"].(string))
		f.ReadObject(t, kb.ID, "nested/path/"+want, []byte("abc"))
	}
	// A lost acknowledgement and a key reused by another upload must both
	// preserve the document's object. Only the first case is our own success.
	var saved entity.Document
	if err := f.DB.Where("kb_id=? AND name=?", kb.ID, "deck.PPTX").Take(&saved).Error; err != nil {
		t.Fatal(err)
	}
	for _, own := range []bool{true, false} {
		if !own {
			saved.ID = utility.GenerateUUID()
		}
		committed, err := svc.reconcileUpload(ctx, f.Store, &saved, []linkObject{{bucket: kb.ID, key: *saved.Location}})
		if err != nil || committed != own {
			t.Fatal("incorrect upload recovery", own, committed, err)
		}
		f.ReadObject(t, kb.ID, *saved.Location, []byte("abc"))
	}
	if len(kb.ParserConfig) != 1 {
		t.Fatal("request changed dataset config")
	}
	doc, code, err := svc.UploadEmptyDocument(ctx, kb, owner, "virtual")
	if err != nil || code != 0 || doc["type"] != "virtual" || doc["location"] != "" || doc["parser_id"] != "" {
		t.Fatal(doc, code, err)
	}
	checkEnabled(doc["id"].(string))
	if _, code, err = svc.UploadEmptyDocument(ctx, kb, owner, "virtual"); code != common.CodeDataError || err == nil {
		t.Fatal("duplicate virtual document accepted")
	}
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/html")
		_, _ = w.Write([]byte("<html><body>test</body></html>"))
	}))
	defer server.Close()
	if _, _, err = svc.UploadWebDocument(ctx, kb, owner, "blocked", "http://127.0.0.1/internal"); err == nil {
		t.Fatal("private address accepted")
	}
	svc.fetchWebDocument = func(ctx context.Context, raw string, limit int64) ([]byte, http.Header, string, error) {
		if raw != server.URL {
			return nil, nil, "", errors.New("unexpected web document URL")
		}
		req, err := http.NewRequestWithContext(ctx, http.MethodGet, raw, nil)
		if err != nil {
			return nil, nil, "", err
		}
		response, err := server.Client().Do(req)
		if err != nil {
			return nil, nil, "", err
		}
		defer response.Body.Close()
		body, err := io.ReadAll(io.LimitReader(response.Body, limit))
		return body, response.Header, raw, err
	}
	web, code, err := svc.UploadWebDocument(ctx, kb, owner, "网页", server.URL)
	if err != nil || code != 0 || web["source_type"] != "web" || web["name"] != "网页.html" {
		t.Fatal(web, code, err)
	}
	checkEnabled(web["id"].(string))
	if _, code, err := svc.UploadEmptyDocument(ctx, kb, "foreign", "registered.doc"); err == nil || code == 0 {
		t.Fatal("foreign create")
	}
	registered, code, err := svc.UploadEmptyDocument(ctx, kb, owner, "registered.doc")
	if err != nil || code != 0 || registered["id"] == "" || registered["parser_config"] == nil {
		t.Fatal(registered, code, err)
	}
	checkEnabled(registered["id"].(string))

	// Keep the stale request pointer. The locked dataset now uses a builtin.
	if err := f.DB.Model(&entity.Knowledgebase{}).Where("id=?", kb.ID).Updates(map[string]any{"pipeline_id": nil, "parser_id": "book"}).Error; err != nil {
		t.Fatal(err)
	}
	media := []string{"photo.png", "audio.mp3", "slides.PPTX", "mail.EML"}
	for _, name := range media {
		rows, failures := upload(name)
		if len(failures) != 0 || len(rows) != 1 || rows[0]["parser_id"] != "book" {
			t.Fatal(name, rows, failures)
		}
		var matches bool
		if err := f.Read.QueryRow("SELECT parser_id='book' AND pipeline_id IS NULL AND parser_config->>'extra'='keep' AND parser_config->>'table_column_mode'='manual' FROM t_ai_documents WHERE id=$1", rows[0]["id"]).Scan(&matches); err != nil || !matches {
			t.Fatal(name, matches, err)
		}
		checkEnabled(rows[0]["id"].(string))
		f.ReadObject(t, kb.ID, "nested/path/"+name, []byte("abc"))
	}
	before := f.ObjectKeys(t)
	f.Store.PutFailure = true
	if rows, fail := upload("failed.txt"); len(rows) != 0 || len(fail) != 1 {
		t.Fatal("lost write ack accepted")
	}
	f.Store.PutFailure = false
	if err := f.DB.Exec("ALTER TABLE t_ai_file2documents ADD CONSTRAINT force_link_failure CHECK (false) NOT VALID").Error; err != nil {
		t.Fatal(err)
	}
	if rows, fail := upload("failed.txt"); len(rows) != 0 || len(fail) != 1 {
		t.Fatal("link failure hidden")
	}
	if after := f.ObjectKeys(t); !reflect.DeepEqual(before, after) || len(after) != 3+len(media) {
		t.Fatal(before, after)
	}
	var count, docs, linked, files int
	if err := f.Read.QueryRow(`SELECT doc_num,(SELECT count(*) FROM t_ai_documents),(SELECT count(*) FROM t_ai_documents d JOIN t_ai_file2documents l ON l.document_id=d.id JOIN t_ai_files f ON f.id=l.file_id WHERE d.status='1' AND f.tenant_id=$2 AND f.name=d.name),(SELECT count(*) FROM t_ai_files WHERE type<>'folder') FROM t_ai_knowledgebases WHERE id=$1`, kb.ID, owner).Scan(&count, &docs, &linked, &files); err != nil || count != 5+len(media) || docs != count || linked != count || files != count {
		t.Fatal(err, count, docs, linked, files)
	}
	f.Journal.Event("dataset-upload-readback", map[string]any{"documents": docs, "links": linked, "objects": before, "put_and_link_failures_compensated": true})
}

func TestUpdateDatasetDocumentImmutableZeroValues(t *testing.T) {
	var service DocumentService
	count, progress := int64(0), 0.0
	req := UpdateDatasetDocumentRequest{ChunkCount: &count, TokenCount: &count, Progress: &progress}
	present := map[string]bool{"chunk_count": true, "token_count": true, "progress": true}
	for _, tc := range []struct {
		chunks, tokens int64
		progress       float64
		changed        string
	}{
		{10, 100, .5, "chunk_count"}, {0, 100, 0, "token_count"}, {0, 0, .5, "progress"}, {0, 0, 1e-10, "progress"}, {0, 0, 0, ""},
	} {
		doc := entity.Document{ChunkNum: tc.chunks, TokenNum: tc.tokens, Progress: tc.progress}
		code, err := service.validateDatasetDocumentUpdate(t.Context(), nil, &doc, &req, present)
		if tc.changed == "" {
			if err != nil || code != common.CodeSuccess {
				t.Fatal(err, code)
			}
		} else if err == nil || code != common.CodeDataError || err.Error() != fmt.Sprintf("Can't change `%s`.", tc.changed) {
			t.Fatal(tc, err, code)
		}
		if code, err := service.validateDatasetDocumentUpdate(t.Context(), nil, &doc, &UpdateDatasetDocumentRequest{}, present); code != common.CodeSuccess || err != nil {
			t.Fatal(err, code)
		}
	}
}
