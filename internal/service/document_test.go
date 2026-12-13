package service

import (
	"context"
	"fmt"
	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/engine/elasticsearch"
	"multirag/internal/engine/types"
	"multirag/internal/entity"
	"multirag/internal/testsupport/scratch"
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
	}{{"other", []string{"a"}, update}, {owner, []string{"a", "foreign"}, update}, {owner, []string{"a"}, []DocumentMetadataUpdate{{Key: "bad"}}}} {
		if _, code, err := svc.BatchUpdateDocumentMetadatas(ctx, bad.actor, kb, &DocumentMetadataSelector{DocumentIDs: bad.ids}, bad.updates, nil); err == nil || code != common.CodeDataError {
			t.Fatal(code, err)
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
