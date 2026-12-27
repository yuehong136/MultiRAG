package entity_test

import (
	"encoding/json"
	"reflect"
	"testing"

	"multirag/internal/entity"
	"multirag/internal/testsupport/scratch"
)

func TestDocumentMetadataSurvivesSchemaRefresh(t *testing.T) {
	f := scratch.New(t)
	if err := f.DB.AutoMigrate(&entity.Document{}); err != nil {
		t.Fatal(err)
	}
	populated := entity.JSONMap{"city": "上海", "labels": []any{"a", "b"}, "keep": false}
	for id, value := range map[string]*entity.JSONMap{"absent": nil, "empty": {}, "legacy": &populated} {
		row := entity.Document{ID: id, KbID: f.Prefix, ParserID: "naive", ParserConfig: entity.JSONMap{}, Type: "txt", CreatedBy: f.Prefix, MetaFields: value}
		if err := f.DB.Create(&row).Error; err != nil {
			t.Fatal(err)
		}
	}
	if err := f.DB.AutoMigrate(&entity.Document{}); err != nil {
		t.Fatal(err)
	}
	for id, value := range map[string]*entity.JSONMap{"absent": nil, "empty": {}, "legacy": &populated} {
		var doc entity.Document
		if err := f.DB.Take(&doc, "id=?", id).Error; err != nil || !reflect.DeepEqual(doc.MetaFields, value) {
			t.Fatalf("document %s: %v %v", id, doc.MetaFields, err)
		}
		var stored []byte
		if err := f.Read.QueryRow("SELECT meta_fields FROM t_ai_documents WHERE id=$1", id).Scan(&stored); err != nil {
			t.Fatal(err)
		}
		if value == nil {
			if stored != nil {
				t.Fatalf("unexpected metadata %s", stored)
			}
			continue
		}
		var decoded entity.JSONMap
		if err := json.Unmarshal(stored, &decoded); err != nil || !reflect.DeepEqual(decoded, *value) {
			t.Fatalf("stored metadata %s: %v %v", id, decoded, err)
		}
	}
}
