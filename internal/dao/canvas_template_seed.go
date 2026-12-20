package dao

import (
	"bytes"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"strings"

	"gorm.io/gorm"
	"gorm.io/gorm/clause"

	"multirag/internal/entity"
	"multirag/internal/utility"
)

// SeedCanvasTemplates updates only the IDs shipped by this installation.
// A missing catalogue (for example in a standalone binary) is non-destructive.
func SeedCanvasTemplates(db *gorm.DB) error {
	return seedCanvasTemplates(db, filepath.Join(utility.GetProjectRoot(), "agent", "templates"))
}

func seedCanvasTemplates(db *gorm.DB, dir string) error {
	files, err := os.ReadDir(dir)
	if os.IsNotExist(err) {
		return nil
	}
	if err != nil {
		return err
	}
	rows := make([]*entity.CanvasTemplate, 0, len(files))
	seen := make(map[string]bool)
	for _, f := range files {
		if f.IsDir() || !strings.HasSuffix(f.Name(), ".json") {
			continue
		}
		raw, err := os.ReadFile(filepath.Join(dir, f.Name()))
		if err != nil {
			return err
		}
		row, err := parseCanvasTemplateFile(raw)
		if err != nil {
			return fmt.Errorf("%s: %w", f.Name(), err)
		}
		if seen[row.ID] {
			return fmt.Errorf("duplicate template ID %q", row.ID)
		}
		seen[row.ID] = true
		rows = append(rows, row)
	}
	if len(rows) == 0 {
		return nil
	}
	return db.Clauses(clause.OnConflict{
		Columns:   []clause.Column{{Name: "id"}},
		DoUpdates: clause.AssignmentColumns([]string{"avatar", "title", "description", "canvas_type", "canvas_types", "canvas_category", "dsl", "update_time", "update_date"}),
	}).Create(&rows).Error
}

func parseCanvasTemplateFile(raw []byte) (*entity.CanvasTemplate, error) {
	decoder := json.NewDecoder(bytes.NewReader(raw))
	decoder.UseNumber()
	var data map[string]any
	if err := decoder.Decode(&data); err != nil {
		return nil, err
	}

	tmpl := &entity.CanvasTemplate{
		CanvasCategory: "agent_canvas",
	}

	if !json.Valid(raw) {
		return nil, fmt.Errorf("invalid template JSON")
	}
	switch v := data["id"].(type) {
	case string, json.Number:
		tmpl.ID = fmt.Sprint(v)
	}
	if v, ok := data["title"].(map[string]any); ok {
		tmpl.Title = entity.JSONMap(v)
	}
	if v, ok := data["description"].(map[string]any); ok {
		tmpl.Description = entity.JSONMap(v)
	}
	if v, ok := data["avatar"].(string); ok && v != "" {
		tmpl.Avatar = &v
	}
	if v, ok := data["canvas_category"].(string); ok && v != "" {
		tmpl.CanvasCategory = v
	}

	canvasTypes := collectCanvasTypes(data["canvas_type"], data["canvas_types"])
	tmpl.CanvasTypes = canvasTypes
	if len(canvasTypes) > 0 {
		if first, ok := canvasTypes[0].(string); ok {
			tmpl.CanvasType = &first
		}
	}

	if v, ok := data["dsl"].(map[string]any); ok {
		tmpl.DSL = entity.JSONMap(v)
	}

	if strings.TrimSpace(tmpl.ID) == "" || len(tmpl.ID) > 32 || tmpl.DSL == nil || tmpl.Title == nil {
		return nil, fmt.Errorf("invalid canvas template id, title or DSL")
	}
	return tmpl, nil
}

func collectCanvasTypes(rawType, rawTypes any) entity.JSONSlice {
	seen := make(map[string]struct{})
	result := entity.JSONSlice{}

	add := func(s string) {
		s = strings.TrimSpace(s)
		if s == "" {
			return
		}
		if _, ok := seen[s]; ok {
			return
		}
		seen[s] = struct{}{}
		result = append(result, s)
	}

	if s, ok := rawType.(string); ok {
		add(s)
	}

	switch v := rawTypes.(type) {
	case []any:
		for _, item := range v {
			if s, ok := item.(string); ok {
				add(s)
			}
		}
	case []string:
		for _, s := range v {
			add(s)
		}
	case string:
		add(v)
	}

	return result
}
