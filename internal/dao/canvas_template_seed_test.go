package dao

import (
	"reflect"
	"testing"

	"multirag/internal/entity"
)

func TestCanvasTemplateSeedSchema(t *testing.T) {
	row, err := parseCanvasTemplateFile([]byte(`{"id":9223372036854775809,"title":{"en":"Example"},"canvas_type":" A ","canvas_types":["B","A"," "],"dsl":{"nodes":[]}}`))
	if err != nil || row.ID != "9223372036854775809" || row.CanvasCategory != "agent_canvas" || *row.CanvasType != "A" || !reflect.DeepEqual(row.CanvasTypes, entity.JSONSlice{"A", "B"}) {
		t.Fatal(row, err)
	}
	for _, bad := range []string{`{}`, `{"id":null,"title":{},"dsl":{}}`, `{"id":"1","title":{},"dsl":{}}{}`} {
		if _, err := parseCanvasTemplateFile([]byte(bad)); err == nil {
			t.Fatalf("invalid catalogue row accepted: %s", bad)
		}
	}
}
