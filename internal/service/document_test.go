package service

import (
	"multirag/internal/common"
	"multirag/internal/entity"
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
