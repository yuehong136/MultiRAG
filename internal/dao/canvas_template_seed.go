package dao

import (
	"bytes"
	"context"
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

// SeedCanvasTemplates updates catalog entries and retires known built-ins.
// A missing catalogue (for example in a standalone binary) is non-destructive.
func SeedCanvasTemplates(ctx context.Context, db *gorm.DB) error {
	if err := ctx.Err(); err != nil {
		return err
	}
	db = db.WithContext(ctx)
	return seedCanvasTemplates(ctx, db, filepath.Join(utility.GetProjectRoot(), "agent", "templates"))
}

func seedCanvasTemplates(ctx context.Context, db *gorm.DB, dir string) error {
	if err := ctx.Err(); err != nil {
		return err
	}
	db = db.WithContext(ctx)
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
	retired, err := readRetiredTemplates(filepath.Join(filepath.Dir(dir), "retired_templates.json"))
	if err != nil {
		return err
	}
	return db.Transaction(func(tx *gorm.DB) error {
		if err := tx.Clauses(clause.OnConflict{
			Columns:   []clause.Column{{Name: "id"}},
			DoUpdates: clause.AssignmentColumns([]string{"avatar", "title", "description", "canvas_type", "canvas_types", "canvas_category", "dsl", "update_time", "update_date"}),
		}).Create(&rows).Error; err != nil {
			return err
		}
		// This is a shared installation. Absence from the files on disk does
		// not establish ownership of an arbitrary database row.
		for _, entry := range retired {
			if seen[entry.ID] {
				continue
			}
			var title any = []byte(entry.Title)
			if tx.Dialector.Name() == "postgres" {
				title = string(entry.Title)
			}
			if err := tx.Where("id = ? AND canvas_category = ? AND title = ?", entry.ID, entry.Category, title).Delete(&entity.CanvasTemplate{}).Error; err != nil {
				return err
			}
		}
		return nil
	})
}

type retiredTemplate struct {
	ID       string          `json:"id"`
	Category string          `json:"canvas_category"`
	Title    json.RawMessage `json:"title"`
}

func readRetiredTemplates(name string) ([]retiredTemplate, error) {
	raw, err := os.ReadFile(name)
	if os.IsNotExist(err) {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	var entries []retiredTemplate
	if err := json.Unmarshal(raw, &entries); err != nil {
		return nil, err
	}
	if entries == nil {
		return nil, fmt.Errorf("invalid retired template list")
	}
	for i, entry := range entries {
		var value any
		if entry.ID == "" || len(entry.ID) > 32 || entry.Category == "" || json.Unmarshal(entry.Title, &value) != nil {
			return nil, fmt.Errorf("invalid retired template identity")
		}
		switch v := value.(type) {
		case string:
			if v == "" {
				return nil, fmt.Errorf("empty retired template title")
			}
		case map[string]any:
			if len(v) == 0 {
				return nil, fmt.Errorf("empty retired template title")
			}
		default:
			return nil, fmt.Errorf("invalid retired template title")
		}
		entries[i].Title, err = json.Marshal(value)
		if err != nil {
			return nil, err
		}
	}
	return entries, nil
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
