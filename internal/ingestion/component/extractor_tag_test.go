package component

import (
	"context"
	"errors"
	"fmt"
	"math"
	"reflect"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/cloudwego/eino/components/model"
	eschema "github.com/cloudwego/eino/schema"
	"github.com/xuri/excelize/v2"
	"gorm.io/gorm"

	"multirag/internal/entity"
	"multirag/internal/ingestion/component/schema"
	"multirag/internal/tokenizer"
)

func TestExtractorTagsRecordFormats(t *testing.T) {
	rows := []schema.TagLabel{{Content: "prefix\nRAGFlow, the\nguide", Tags: []string{"RAG", "ops_example"}}, {Content: "中文", Tags: []string{"测试"}}}
	csv := "\ufeffprefix\r\n\"RAGFlow, the\r\nguide\",\"RAG, ops.example, ops_example\"\r\n\r\n中文,测试"
	if got, err := parseTagSourceByFilename([]byte(csv), "names.CSV"); err != nil || !reflect.DeepEqual(got, rows) {
		t.Fatal(got, err)
	}
	tsv := "prefix\nRAGFlow, the\nguide\tRAG,ops.example\n中文\t测试"
	if got, err := parseTagSourceByFilename([]byte(tsv), "names.txt"); err != nil || !reflect.DeepEqual(got, rows) {
		t.Fatal(got, err)
	}
	book := excelize.NewFile()
	defer book.Close()
	if _, err := book.NewSheet("second"); err != nil {
		t.Fatal(err)
	}
	for i, name := range []string{"Sheet1", "second"} {
		row := []string{rows[i].Content, strings.Join(rows[i].Tags, ",")}
		if err := book.SetSheetRow(name, "A1", &row); err != nil {
			t.Fatal(err)
		}
	}
	data, err := book.WriteToBuffer()
	if err != nil {
		t.Fatal(err)
	}
	if got, err := parseTagSourceByFilename(data.Bytes(), "examples.xlsx"); err != nil || !reflect.DeepEqual(got, rows) {
		t.Fatal(got, err)
	}
	for _, file := range []string{"nothing", "invalid.xls", "bad.xlsx", "evil.html"} {
		if got, err := parseTagSourceByFilename([]byte(csv), file); err == nil || got != nil {
			t.Fatal(file, got)
		}
	}
	if got, err := parseTagSourceByFilename([]byte("a\tb\n"+strings.Repeat("x", tagLineMax+1)), "large.txt"); err == nil || got != nil {
		t.Fatal("partial source accepted")
	}
	if got, err := parseTagSourceByFilename([]byte{0xff}, "bad.txt"); err == nil || got != nil {
		t.Fatal("invalid UTF-8")
	}
}

func TestExtractorTagsMatchAndScore(t *testing.T) {
	requireTokenizerPool(t)
	labels := []schema.TagLabel{{Content: "apple pear", Tags: []string{"fruit", "fresh", "food"}}, {Content: "apple tree", Tags: []string{"fruit"}}}
	index, err := buildIndexedTagSource(t.Context(), tagSourceVersion{Language: "English"}, labels)
	if err != nil {
		t.Fatal(err)
	}
	if index.allTags["fruit"] != 3.0/1004 || index.allTags["fresh"] != 2.0/1004 {
		t.Fatal(index.allTags)
	}
	if math.Round(0.2/1001/(2.0/1001)) != 0 {
		t.Fatal("single-row regression fixture")
	}
	for _, text := range []string{"apple apple", "apple pear"} {
		if got, err := index.match(text, 2); err != nil || !reflect.DeepEqual(got, map[string]int{"fresh": 1, "food": 1}) {
			t.Fatal(text, got, err)
		}
	}
	for _, text := range []string{"apple rock", ""} {
		if got, err := index.match(text, 2); err != nil || got != nil {
			t.Fatal(text, got, err)
		}
	}
	if score := jaccardOverlap(map[string]struct{}{"a": {}}, map[string]struct{}{"a": {}, "b": {}}); score != 0.5 {
		t.Fatal(score)
	}
}

func TestExtractorTagsResponseFiltering(t *testing.T) {
	vocab := map[string]float64{"ops_example": 1, "a": 1, "b": 1}
	for _, text := range []string{"<think>{\"a\":9}</think>\n```json\n{\"tags\":{\"ops.example\":9,\"other\":10}}\n```", "Answer: {\"ops.example\":9,\"a\":6.1}"} {
		if got := parseTaggerResponse(text, vocab, 1); !reflect.DeepEqual(got, map[string]int{"ops_example": 9}) {
			t.Fatal(got)
		}
	}
	if got := parseTaggerResponse(`{"b":8,"a":8}`, vocab, 1); !reflect.DeepEqual(got, map[string]int{"a": 8}) {
		t.Fatal(got)
	}
	for _, text := range []string{`**ERROR** {"a":2}`, `bad`, `{"extra":1,"b":0,"a":11}`, `{"a":true,"b":"9"}`} {
		if got := parseTaggerResponse(text, vocab, 1); len(got) != 0 {
			t.Fatal(text, got)
		}
	}
}

func TestExtractorTagsCacheIsolation(t *testing.T) {
	cache := newBoundedTagCache(2)
	a, b, c := tagSourceVersion{Tenant: "a", Language: "nl"}, tagSourceVersion{Tenant: "a", Language: "en"}, tagSourceVersion{Tenant: "b", Language: "nl"}
	first := cache.store(&indexedTagSource{version: a})
	cache.store(&indexedTagSource{version: b})
	if cache.load(a) != first {
		t.Fatal("not reused")
	}
	cache.store(&indexedTagSource{version: c})
	if cache.load(a) != first || cache.load(b) != nil || cache.load(c) == nil {
		t.Fatal("wrong LRU order")
	}
	var group sync.WaitGroup
	for range 32 {
		group.Go(func() {
			if cache.store(&indexedTagSource{version: a}) != first {
				t.Error("concurrent cache miss")
			}
		})
	}
	group.Wait()
	key := taggerCacheKey(a, "model", "example", "sensitive text")
	if strings.Contains(key, "sensitive") || key == taggerCacheKey(b, "model", "example", "sensitive text") || key == taggerCacheKey(c, "model", "example", "sensitive text") || key == taggerCacheKey(a, "next", "example", "sensitive text") || key == taggerCacheKey(a, "model", "other", "sensitive text") {
		t.Fatal("unsafe cache key")
	}
}

func seedTagSource(t *testing.T, db *gorm.DB, bucket string, data []byte) {
	t.Helper()
	for _, stmt := range []string{
		"CREATE TABLE t_ai_knowledgebases(id text, tenant_id text, permission text, created_by text, status text)",
		"INSERT INTO t_ai_knowledgebases VALUES('kb','tenant','team','owner','1')",
		"CREATE TABLE t_ai_tenants(id text,status text,tenant_llm_id text,llm_id text)",
		"INSERT INTO t_ai_tenants(id,status) VALUES('tenant','1')",
		"CREATE TABLE t_ai_user_tenants(tenant_id text,user_id text,status text,role text)",
		"INSERT INTO t_ai_user_tenants VALUES('tenant','reader','1','normal')",
	} {
		if err := db.Exec(stmt).Error; err != nil {
			t.Fatal(err)
		}
	}
	status, location := "1", "examples.csv"
	for _, value := range []any{
		&entity.Document{ID: "doc", KbID: "kb", Status: &status, ParserConfig: entity.JSONMap{}},
		&entity.File{ID: bucket, Name: "home", Type: "folder", TenantID: "tenant", ParentID: bucket},
		&entity.File{ID: "source", ParentID: bucket, TenantID: "tenant", Name: location, Location: &location, Type: "doc", Size: int64(len(data))},
	} {
		if err := db.Create(value).Error; err != nil {
			t.Fatal(err)
		}
	}
}

type tagModel struct {
	model.ToolCallingChatModel
	calls, active, maximum atomic.Int32
}

func (m *tagModel) ContextWindow() int { return 256 }
func (m *tagModel) Generate(ctx context.Context, msgs []*eschema.Message, _ ...model.Option) (*eschema.Message, error) {
	if deadline, ok := ctx.Deadline(); !ok || time.Until(deadline) < 9*time.Minute || time.Until(deadline) > 10*time.Minute {
		return nil, errors.New("unexpected tag generation deadline")
	}
	m.calls.Add(1)
	now := m.active.Add(1)
	defer m.active.Add(-1)
	for prev := m.maximum.Load(); now > prev && !m.maximum.CompareAndSwap(prev, now); prev = m.maximum.Load() {
	}
	if !strings.Contains(msgs[0].Content, "fruit") || tokenizer.NumTokensFromString(msgs[0].Content)+tokenizer.NumTokensFromString(msgs[1].Content) > 256 {
		return nil, errors.New("bad prompt")
	}
	select {
	case <-ctx.Done():
		return nil, ctx.Err()
	case <-time.After(20 * time.Millisecond):
	}
	if msgs[1].Content == "fail" {
		return nil, errors.New("controlled model failure")
	}
	return &eschema.Message{Content: `{"fruit":7,"invalid":9}`}, nil
}

func TestExtractorTagsAuthorizedSource(t *testing.T) {
	requireTokenizerPool(t)
	db, store := withFileComponentTestDB(t), withMemoryStorage(t)
	data := []byte("apple pear,fruit")
	seedTagSource(t, db, "folder", data)
	if err := store.Put(t.Context(), "folder", "examples.csv", data); err != nil {
		t.Fatal(err)
	}
	tagger := &tagModel{}
	var resolutions atomic.Int32
	ctx := WithTaskDocument(t.Context(), "reader", "kb", "doc", func(_ context.Context, _ *gorm.DB, tenant, ref string) (model.ToolCallingChatModel, error) {
		if tenant != "tenant" || ref != "chosen" {
			t.Error(tenant, ref)
		}
		resolutions.Add(1)
		return tagger, nil
	})
	raw, err := NewExtractorComponent(map[string]any{"auto_tags": 1, "tag_file_id": "source", "llm_id": "chosen"})
	if err != nil {
		t.Fatal(err)
	}
	node := raw.(*ExtractorComponent)
	input := []map[string]any{{"text": "wrong", "content_with_weight": "apple pear", "tag_kwd": []string{"kept"}}, {"text": "pear", "tag_feas": map[string]int{"old": 2}}, {"text": "  "}}
	invoke := func(ctx context.Context, rows []map[string]any) []map[string]any {
		t.Helper()
		result, err := node.Invoke(ctx, db, map[string]any{"tenant_id": "tenant", "lang": "English", "chunks": rows})
		if err != nil {
			t.Fatal(err)
		}
		return result["chunks"].([]map[string]any)
	}
	got := invoke(ctx, input)
	if resolutions.Load() != 0 || got[0]["tag_feas"].(map[string]int)["fruit"] != 1 || !reflect.DeepEqual(got[1:], input[1:]) || len(input[0]) != 3 || got[0]["tag_kwd"].([]string)[0] != "kept" {
		t.Fatal(got)
	}
	input = append(input, map[string]any{"text": "fail"}, map[string]any{"text": strings.Repeat("pear tree leaf ", 300)})
	for i := range 22 {
		input = append(input, map[string]any{"text": fmt.Sprintf("river %d", i%21)})
	}
	got = invoke(ctx, input)
	if resolutions.Load() != 1 || tagger.calls.Load() != 23 || tagger.maximum.Load() > 8 || tagger.maximum.Load() <= 1 || got[3]["tag_feas"] != nil || got[0]["tag_feas"].(map[string]int)["fruit"] != 1 {
		t.Fatal(resolutions.Load(), tagger.calls.Load(), tagger.maximum.Load(), got[:4])
	}
	for _, row := range got[4:] {
		if !reflect.DeepEqual(row["tag_feas"], map[string]int{"fruit": 7}) {
			t.Fatal(row)
		}
	}
	if !reflect.DeepEqual(invoke(t.Context(), input), input) {
		t.Fatal("forged scope")
	}
	for _, statement := range []string{"UPDATE t_ai_files SET source_type='skill_file' WHERE id='source'", "UPDATE t_ai_files SET source_type='',tenant_id='other' WHERE id='source'", "DELETE FROM t_ai_files WHERE id='source'"} {
		if err := db.Exec(statement).Error; err != nil {
			t.Fatal(err)
		}
		if !reflect.DeepEqual(invoke(ctx, input), input) || resolutions.Load() != 1 {
			t.Fatal(statement)
		}
	}
}

func TestExtractorTagInvalidRecordRetainsFullSpan(t *testing.T) {
	source := "\"first\nitem\",tag\n\n\"raw\r\nline\",extra,column\nnext,a.b"
	want := []schema.TagLabel{{Content: "first\nitem", Tags: []string{"tag"}}, {Content: "\"raw\nline\",extra,column\nnext", Tags: []string{"a_b"}}}
	if got, err := parseTagSourceByFilename([]byte(source), "labels.csv"); err != nil || !reflect.DeepEqual(got, want) {
		t.Fatal(got, err)
	}
}

func TestExtractorTagQuotedTabExamples(t *testing.T) {
	const source = "\ufeff\r\n\"a\tb,\r\n\"\"quoted\"\"\"\t\"news,ops.example\"\r\nprefix\r\nsecond\tplain,tag\r\n"
	want := []schema.TagLabel{{Content: "a\tb,\n\"quoted\"", Tags: []string{"news", "ops_example"}}, {Content: "prefix\nsecond", Tags: []string{"plain", "tag"}}}
	if got, err := parseTagSourceByFilename([]byte(source), "labels.csv"); err != nil || !reflect.DeepEqual(got, want) {
		t.Fatal(got, err)
	}
}
