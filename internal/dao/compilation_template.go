package dao

import (
	"context"
	"encoding/json"
	"errors"
	"strings"

	"gorm.io/gorm"
)

// CompilationTemplates resolves an ordered set of groups under one tenant.
// Template IDs are stable across edits. Never substitute a same-named group,
// reveal whether a foreign ID exists, or compile a partial selection.
func CompilationTemplates(ctx context.Context, db *gorm.DB, tenant string, ids []string) ([]map[string]any, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	invalid := errors.New("compilation template group unavailable")
	if db == nil || tenant == "" || len(ids) == 0 {
		return nil, invalid
	}
	var rows []struct {
		ID        string
		Templates json.RawMessage
	}
	if err := db.WithContext(ctx).Table("t_ai_compilation_template_groups").Select("id,templates").Where("tenant_id=? AND id IN ?", tenant, ids).Scan(&rows).Error; err != nil {
		return nil, err
	}
	groups := make(map[string][]map[string]any, len(rows))
	for _, row := range rows {
		var templates []map[string]any
		if json.Unmarshal(row.Templates, &templates) != nil || len(templates) == 0 {
			return nil, invalid
		}
		groups[row.ID] = templates
	}
	var result []map[string]any
	seen := map[string]bool{}
	for _, id := range ids {
		if strings.TrimSpace(id) == "" || len(groups[id]) == 0 {
			return nil, invalid
		}
		for _, tpl := range groups[id] {
			key, _ := tpl["id"].(string)
			kind, _ := tpl["kind"].(string)
			if strings.TrimSpace(key) == "" || strings.TrimSpace(kind) == "" {
				return nil, invalid
			}
			if !seen[key] {
				seen[key] = true
				result = append(result, tpl)
			}
		}
	}
	return result, nil
}
