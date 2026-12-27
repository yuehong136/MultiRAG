package dao_test

import (
	"multirag/internal/dao"
	"multirag/internal/entity"
	"multirag/internal/testsupport/scratch"
	"testing"
)

func TestDocumentGetChunkingConfigScansParserConfig(t *testing.T) {
	db := scratch.New(t).DB
	if err := db.AutoMigrate(&entity.Tenant{}, &entity.Knowledgebase{}, &entity.Document{}); err != nil {
		t.Fatal(err)
	}
	for _, row := range []any{
		&entity.Tenant{ID: "owner"},
		&entity.Knowledgebase{ID: "dataset", TenantID: "owner", Name: "test", EmbdID: "embedding", CreatedBy: "owner", ParserConfig: entity.JSONMap{}},
		&entity.Document{ID: "doc", KbID: "dataset", CreatedBy: "owner", ParserID: "naive", Type: "pdf", ParserConfig: entity.JSONMap{"chunk_token_num": 128, "delimiter": "\n"}},
	} {
		if err := db.Create(row).Error; err != nil {
			t.Fatal(err)
		}
	}
	config, err := dao.NewDocumentDAO().GetChunkingConfig(t.Context(), db.WithContext(t.Context()), "doc")
	if err != nil {
		t.Fatal(err)
	}
	parser, ok := config["parser_config"].(entity.JSONMap)
	if !ok || parser["chunk_token_num"] != float64(128) || parser["delimiter"] != "\n" || config["tenant_id"] != "owner" || config["embd_id"] != "embedding" {
		t.Fatal(config)
	}
}
