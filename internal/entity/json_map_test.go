package entity_test

import (
	"reflect"
	"testing"

	"multirag/internal/entity"
	"multirag/internal/testsupport/scratch"
)

func TestJSONMapPostgresRoundTrip(t *testing.T) {
	s := scratch.New(t)
	migrate := func() {
		t.Helper()
		if err := s.DB.AutoMigrate(&entity.Knowledgebase{}); err != nil {
			t.Fatal(err)
		}
	}
	migrate()
	fixtures := map[string]entity.JSONMap{"empty": {}, "nested": {"rules": []any{map[string]any{"title": "章节", "enabled": true}}}}
	for name, value := range fixtures {
		if err := s.DB.Create(&entity.Knowledgebase{ID: name, TenantID: "owner", CreatedBy: "owner", Name: name, ParserConfig: value}).Error; err != nil {
			t.Fatal(err)
		}
	}
	migrate()
	for name, value := range fixtures {
		var typ string
		var stored entity.JSONMap
		err := s.Read.QueryRowContext(t.Context(), "SELECT pg_typeof(parser_config)::text, parser_config FROM t_ai_knowledgebases WHERE id=$1", name).Scan(&typ, &stored)
		if err != nil || typ != "jsonb" || !reflect.DeepEqual(stored, value) {
			t.Fatalf("%s type=%s stored=%v err=%v", name, typ, stored, err)
		}
	}
}
