package dao

import (
	"context"
	"encoding/json"
	"errors"
	"strings"

	"gorm.io/gorm"

	"multirag/internal/entity"
)

// CompilationTemplates resolves one group or one unambiguous child ID.
// The tenant predicate applies to both queries and preserves group order.
func CompilationTemplates(ctx context.Context, db *gorm.DB, tenant, groupID, templateID string) ([]map[string]any, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	invalid := errors.New("compilation template unavailable")
	if db == nil || strings.TrimSpace(tenant) == "" || (groupID == "") == (templateID == "") {
		return nil, invalid
	}
	query := db.WithContext(ctx).Table("t_ai_compilation_template_groups").Select("templates").Where("tenant_id=?", tenant)
	if groupID != "" {
		query = query.Where("id=?", groupID)
	} else if db.Dialector.Name() == "postgres" {
		payload, err := json.Marshal([]map[string]string{{"id": templateID}})
		if err != nil {
			return nil, err
		}
		query = query.Where("templates @> ?::jsonb", string(payload))
	} else {
		query = query.Where("EXISTS (SELECT 1 FROM json_each(templates) WHERE json_extract(value, '$.id') = ?)", templateID)
	}
	var rows []struct{ Templates json.RawMessage }
	if err := query.Limit(2).Scan(&rows).Error; err != nil {
		return nil, err
	}
	if len(rows) != 1 {
		return nil, invalid
	}
	var templates []map[string]any
	if json.Unmarshal(rows[0].Templates, &templates) != nil || len(templates) == 0 {
		return nil, invalid
	}
	var result []map[string]any
	seen := map[string]bool{}
	for _, template := range templates {
		id, _ := template["id"].(string)
		kind, _ := template["kind"].(string)
		if strings.TrimSpace(id) == "" || strings.TrimSpace(kind) == "" || seen[id] {
			return nil, invalid
		}
		seen[id] = true
		if templateID == "" || templateID == id {
			result = append(result, template)
		}
	}
	if len(result) == 0 {
		return nil, invalid
	}
	return result, ctx.Err()
}

// CompilationChatIDs checks the selected registrations without fetching any
// provider credentials or making a model request.
func CompilationChatIDs(db *gorm.DB, tenant string, ids []string) (int64, error) {
	if len(ids) == 0 {
		return 0, nil
	}
	var count int64
	err := db.Table("tenant_model m").
		Joins("JOIN tenant_model_instance i ON i.id=m.instance_id AND i.provider_id=m.provider_id").
		Joins("JOIN tenant_model_provider p ON p.id=m.provider_id").
		Where("m.id IN ? AND p.tenant_id=? AND m.status=? AND i.status=? AND (m.model_type & ?)<>0", ids, tenant, "active", "active", int(entity.ModelTypeChat)).
		Count(&count).Error
	return count, err
}
