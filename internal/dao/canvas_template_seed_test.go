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

func TestCanvasBuiltinsDoNotBindModels(t *testing.T) {
	files, err := filepath.Glob(filepath.Join("..", "..", "agent", "templates", "*.json"))
	if err != nil || len(files) == 0 {
		t.Fatalf("Missing built-in templates: %v", err)
	}
	slots, retrievals, tools := 0, 0, 0
	var toolIDs map[string]int
	var inspect func(any, string)
	inspect = func(value any, file string) {
		switch v := value.(type) {
		case map[string]any:
			if list, ok := v["tools"].([]any); ok {
				for _, entry := range list {
					tool, ok := entry.(map[string]any)
					if !ok || tool["component_name"] == "Agent" {
						continue
					}
					id, _ := tool["id"].(string)
					if id == "" {
						t.Errorf("%s contains a tool without an ID", file)
					}
					tools++
					toolIDs[id]++
				}
			}
			if v["component_name"] == "Retrieval" || v["label"] == "Retrieval" {
				retrievals++
				params, ok := v["params"].(map[string]any)
				if !ok {
					params, _ = v["form"].(map[string]any)
				}
				_, legacy := params["kb_ids"]
				if legacy || params["retrieval_from"] != "dataset" || !reflect.DeepEqual(params["dataset_ids"], []any{}) {
					t.Errorf("%s must prompt for a dataset on each retrieval node and tool", file)
				}
			}
			for key, item := range v {
				if key == "llm_id" {
					slots++
					if item != "" {
						t.Errorf("%s has a bound model in the catalog", file)
					}
				}
				inspect(item, file)
			}
		case []any:
			for _, item := range v {
				inspect(item, file)
			}
		}
	}
	for _, file := range files {
		content, err := os.ReadFile(file)
		if err != nil {
			t.Fatal(err)
		}
		row, err := parseCanvasTemplateFile(content)
		if err != nil {
			t.Fatalf("%s: %v", file, err)
		}
		toolIDs = make(map[string]int)
		inspect(map[string]any(row.DSL), file)
		for id, count := range toolIDs {
			if count != 2 {
				t.Errorf("%s: tool %q occurs %d times, want once in the graph and once in the component", file, id, count)
			}
		}
	}
	if tools < 42 {
		t.Fatalf("Only %d tool entries across the graph and runtime", tools)
	}
	if retrievals < 22 {
		t.Fatalf("Only %d built-in retrieval slots across the graph and runtime", retrievals)
	}
	if slots < 52 {
		t.Fatalf("Only %d built-in model slots found", slots)
	}
}
