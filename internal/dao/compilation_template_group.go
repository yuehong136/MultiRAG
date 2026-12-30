package dao

import (
	"strings"

	"gorm.io/gorm"
	"gorm.io/gorm/clause"

	"multirag/internal/entity"
)

type CompilationGroupQuery struct {
	Keywords, Scope, OrderBy string
	Desc                     bool
	Page, PageSize           int
}

func ListCompilationGroups(db *gorm.DB, tenant string, params CompilationGroupQuery) ([]entity.CompilationTemplateGroup, int64, error) {
	q := db.Model(&entity.CompilationTemplateGroup{}).Where("tenant_id=?", tenant)
	if params.Scope != "" {
		q = q.Where("scope=?", params.Scope)
	}
	if params.Keywords != "" {
		literal := strings.NewReplacer("!", "!!", "%", "!%", "_", "!_").Replace(params.Keywords)
		q = q.Where("name LIKE ? ESCAPE '!'", "%"+literal+"%")
	}
	var count int64
	if err := q.Count(&count).Error; err != nil {
		return nil, 0, err
	}
	column := "create_time"
	if params.OrderBy == "name" || params.OrderBy == "update_time" {
		column = params.OrderBy
	}
	var groups []entity.CompilationTemplateGroup
	err := q.Order(clause.OrderByColumn{Column: clause.Column{Name: column}, Desc: params.Desc}).Order("id ASC").
		Offset((params.Page - 1) * params.PageSize).Limit(params.PageSize).Find(&groups).Error
	return groups, count, err
}

func CompilationGroup(db *gorm.DB, tenant, id string, lock bool) (entity.CompilationTemplateGroup, error) {
	var group entity.CompilationTemplateGroup
	if lock {
		db = db.Clauses(clause.Locking{Strength: "UPDATE"})
	}
	err := db.Where("tenant_id=? AND id=?", tenant, id).Take(&group).Error
	return group, err
}

// Assignments live on both datasets and documents. The caller holds the
// group's write lock so a new locked assignment cannot race this check.
func CompilationGroupInUse(db *gorm.DB, tenant, id string) (bool, error) {
	referenced := func(alias string) string {
		field := alias + ".parser_config->'compilation_template_group_id'"
		if db.Dialector.Name() == "postgres" {
			return "(" + field + " = to_jsonb(?::text) OR " + field + " @> jsonb_build_array(?::text))"
		}
		return "(json_extract(" + alias + ".parser_config, '$.compilation_template_group_id') = ? OR EXISTS (SELECT 1 FROM json_each(" + alias + ".parser_config, '$.compilation_template_group_id') WHERE value=?))"
	}
	var n int64
	if err := db.Table("t_ai_knowledgebases k").Where("k.tenant_id=? AND k.status='1' AND "+referenced("k"), tenant, id, id).Count(&n).Error; err != nil || n > 0 {
		return n > 0, err
	}
	err := db.Table("t_ai_documents d").Joins("JOIN t_ai_knowledgebases k ON k.id=d.kb_id").Where("k.tenant_id=? AND "+referenced("d"), tenant, id, id).Count(&n).Error
	return n > 0, err
}
