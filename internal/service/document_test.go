package service

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"github.com/redis/go-redis/v9"
	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/engine"
	"multirag/internal/engine/elasticsearch"
	redisengine "multirag/internal/engine/redis"
	"multirag/internal/engine/types"
	"multirag/internal/entity"
	"multirag/internal/server"
	"multirag/internal/storage"
	"multirag/internal/testsupport/scratch"
	"net/http"
	"net/url"
	"strings"
	"testing"
)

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
		code, err := service.validateDatasetDocumentUpdate(nil, &doc, &UpdateDatasetDocumentRequest{ParserID: &c.parser}, map[string]bool{"parser_id": true})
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
	t.Chdir("../..")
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
	store, err := elasticsearch.NewEngine(&f.Config.Elasticsearch)
	if err != nil {
		t.Fatal(err)
	}
	defer store.Close()
	ctx := t.Context()
	if exists, err := store.MetadataStoreExists(ctx, owner); err != nil || exists {
		t.Fatal("scratch index collision", err)
	}
	f.Journal.Event("reserve-metadata-index", map[string]any{"index": BuildMetadataIndexName(owner)})
	defer func() {
		ctx := context.Background()
		if err := store.DropMetadataStore(ctx, owner); err != nil {
			t.Error(err)
		}
		exists, err := store.MetadataStoreExists(ctx, owner)
		f.Journal.Event("cleanup-metadata-index", map[string]any{"index": BuildMetadataIndexName(owner), "absent": !exists && err == nil})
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
	rows, err := store.Search(ctx, &types.SearchRequest{IndexNames: []string{BuildMetadataIndexName(owner)}, KbIDs: []string{kb}, Limit: 5, SelectFields: []string{"id", "meta_fields"}, IncludeUnavailable: true})
	if err != nil || rows.Total != 2 {
		t.Fatal(rows, err)
	}
	for _, row := range rows.Chunks {
		fields, err := decodeDocumentMetadata(row["meta_fields"])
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
	got := mergeFieldValues(1.0, 2.0)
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
	t.Chdir("../..")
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
	if err := redisengine.Init(&f.Config.Redis); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		if err := redisengine.Close(); err != nil {
			t.Error(err)
		}
	})
	redisengine.Get().GetClient().AddHook(documentQueuePrefix(f.Prefix))
	if err := f.DB.AutoMigrate(&entity.Knowledgebase{}, &entity.Document{}, &entity.UserTenant{}, &entity.Task{}, &entity.File2Document{}, &entity.UserCanvas{}); err != nil {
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
		&entity.UserCanvas{ID: flowID, UserID: owner},
		&entity.Document{ID: pdf, KbID: kb, CreatedBy: owner, Status: &active, Run: &done, ParserID: "naive", Type: "pdf", Location: &pdfName, Name: &pdfName, ChunkNum: 1, TokenNum: 7, ParserConfig: entity.JSONMap{"task_page_size": 2}},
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
	es, err := elasticsearch.NewEngine(&f.Config.Elasticsearch)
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
		resp, err := http.DefaultClient.Do(req)
		if err != nil {
			t.Error(err)
			return
		}
		resp.Body.Close()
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
	svc.engineType = server.EngineElasticsearch
	chunks := &ChunkService{docEngine: store, engineType: server.EngineElasticsearch}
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
	queue := f.Prefix + "te.0.common"
	request := &IngestDocumentRequest{DocIDs: []string{pdf, csv, pipeline, pdf}, Run: 1, ApplyKB: true, Delete: true}
	for _, bad := range []*IngestDocumentRequest{{DocIDs: []string{pdf, other}, Run: "1", Delete: true}, {DocIDs: []string{pdf}, Run: true}, {DocIDs: []string{pdf, "unknown"}, Run: "1"}} {
		if code, err := svc.Ingest(ctx, actor, bad); err == nil || code == 0 {
			t.Fatal(code, err)
		}
		read(pdf, done, 1, 1, 7)
	}
	if err := f.Redis.Set(ctx, queue, "block", 0).Err(); err != nil {
		t.Fatal(err)
	}
	if code, err := svc.Ingest(ctx, actor, request); err == nil || code != common.CodeServerError {
		t.Fatal(code, err)
	}
	read(pdf, done, 1, 1, 7)
	if err := f.Redis.Del(ctx, queue).Err(); err != nil {
		t.Fatal(err)
	}
	if code, err := svc.Ingest(ctx, actor, request); err != nil || code != 0 {
		t.Fatal(code, err)
	}
	read(pdf, active, 2, 0, 0)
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
	stop := StopParsingRequest{DocumentIDs: []string{pdf, pdf}}
	if _, code, err := chunks.StopParsing(ctx, "unauthorized", kb, stop); err == nil || code == 0 {
		t.Fatal(code, err)
	}
	if _, code, err := chunks.StopParsing(ctx, actor, kb, StopParsingRequest{DocumentIDs: []string{pdf, other}}); err == nil || code == 0 {
		t.Fatal(code, err)
	}
	store.fail = true
	if _, code, err := chunks.StopParsing(ctx, actor, kb, stop); err == nil || code != common.CodeServerError {
		t.Fatal(code, err)
	}
	read(pdf, active, 2, 1, 0)
	for _, id := range pdfTasks {
		if n, err := f.Redis.Exists(ctx, f.Prefix+id+"-cancel").Result(); err != nil || n != 0 {
			t.Fatal("cancellation leaked", err)
		}
	}
	store.fail = false
	if result, code, err := chunks.StopParsing(ctx, actor, kb, stop); err != nil || code != 0 || result.Data["success_count"] != 1 || len(result.Data["errors"].([]string)) != 1 {
		t.Fatal(result, code, err)
	}
	read(pdf, "2", 2, 0, 0)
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
	if result, code, err := chunks.StopParsing(ctx, actor, kb, stop); err == nil || code != common.CodeDataError || result.Data["error_code"] != "DOC_STOP_PARSING_INVALID_STATE" {
		t.Fatal(result, code, err)
	}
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
