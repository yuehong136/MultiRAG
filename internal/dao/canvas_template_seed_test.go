package dao

import (
	"github.com/glebarez/sqlite"
	"gorm.io/gorm"
	"os"
	"path/filepath"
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

func TestSeedCanvasTemplatesRetiresOnlyKnownBuiltins(t *testing.T) {
	db, err := gorm.Open(sqlite.Open(":memory:"), &gorm.Config{})
	if err != nil {
		t.Fatal(err)
	}
	if err := db.AutoMigrate(&entity.CanvasTemplate{}); err != nil {
		t.Fatal(err)
	}
	dir := filepath.Join(t.TempDir(), "templates")
	if err := os.Mkdir(dir, 0700); err != nil {
		t.Fatal(err)
	}
	write := func(name, raw string) {
		t.Helper()
		if err := os.WriteFile(filepath.Join(dir, name), []byte(raw), 0600); err != nil {
			t.Fatal(err)
		}
	}
	write("../retired_templates.json", `[{"id":"old","canvas_category":"agent_canvas","title":{"en":"old"}},{"id":"changed","canvas_category":"agent_canvas","title":{"en":"old"}}]`)
	write("current.json", `{"id":"current","title":{"en":"first"},"dsl":{}}`)
	for _, id := range []string{"old", "changed", "local"} {
		if err := db.Create(&entity.CanvasTemplate{ID: id, Title: entity.JSONMap{"en": id}}).Error; err != nil {
			t.Fatal(err)
		}
	}
	if err := seedCanvasTemplates(t.Context(), db, dir); err != nil {
		t.Fatal(err)
	}
	write("current.json", `{"id":"current","title":{"en":"second"},"dsl":{}}`)
	if err := seedCanvasTemplates(t.Context(), db, dir); err != nil {
		t.Fatal(err)
	}
	var rows []entity.CanvasTemplate
	if err := db.Order("id").Find(&rows).Error; err != nil {
		t.Fatal(err)
	}
	if len(rows) != 3 || rows[0].ID != "changed" || rows[1].Title["en"] != "second" || rows[2].ID != "local" {
		t.Fatalf("templates after reseed %+v", rows)
	}
	write("current.json", `{"id":"current","title":{"en":"broken"},"dsl":{}}`)
	write("../retired_templates.json", `[{"id":"local"}]`)
	if err := seedCanvasTemplates(t.Context(), db, dir); err == nil {
		t.Fatal("invalid retired identity accepted")
	}
	var current entity.CanvasTemplate
	if err := db.Take(&current, "id=?", "current").Error; err != nil || current.Title["en"] != "second" {
		t.Fatalf("partial changes %v %v", current, err)
	}
}
