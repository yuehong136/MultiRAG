package dao

import (
	"context"
	"errors"
	"gorm.io/gorm"
	"multirag/internal/entity"
)

// FileCommitDAO always carries the request transaction and resolved tenant/scope.
type FileCommitDAO struct {
	DB                 *gorm.DB
	TenantID, FolderID string
}

func (d FileCommitDAO) query(ctx context.Context) *gorm.DB {
	return d.DB.WithContext(ctx).Model(&entity.FileCommit{}).Where("tenant_id = ? AND folder_id = ?", d.TenantID, d.FolderID)
}
func (d FileCommitDAO) Get(ctx context.Context, id string) (*entity.FileCommit, error) {
	var c entity.FileCommit
	err := d.query(ctx).Where("id = ?", id).First(&c).Error
	return &c, err
}
func (d FileCommitDAO) Latest(ctx context.Context) (*entity.FileCommit, error) {
	var c entity.FileCommit
	err := d.query(ctx).Order("sequence DESC").First(&c).Error
	if errors.Is(err, gorm.ErrRecordNotFound) {
		return nil, nil
	}
	return &c, err
}
func (d FileCommitDAO) List(ctx context.Context, page, size int, desc bool) ([]entity.FileCommit, int64, error) {
	var count int64
	result := []entity.FileCommit{}
	if err := d.query(ctx).Count(&count).Error; err != nil {
		return nil, 0, err
	}
	order := "sequence ASC"
	if desc {
		order = "sequence DESC"
	}
	err := d.query(ctx).Order(order).Offset((page - 1) * size).Limit(size).Find(&result).Error
	return result, count, err
}
func (d FileCommitDAO) Items(ctx context.Context, id string) ([]entity.FileCommitItem, error) {
	if _, err := d.Get(ctx, id); err != nil {
		return nil, err
	}
	result := []entity.FileCommitItem{}
	err := d.DB.WithContext(ctx).Where("commit_id = ?", id).Order("file_id").Find(&result).Error
	return result, err
}

// CompilationDatasets mirrors the production compiler's read policy. User
// and tenant IDs need not match, including on privately owned datasets.
func CompilationDatasets(db *gorm.DB, userID string) *gorm.DB {
	return db.Model(&entity.Knowledgebase{}).
		Where("status = ? AND permission IN ?", "1", []string{"me", "team"}).
		Where(`EXISTS (SELECT 1 FROM t_ai_user_tenants m
            WHERE m.tenant_id=t_ai_knowledgebases.tenant_id AND m.user_id=? AND m.status='1'
            AND m.role IN ('owner','admin','normal')
            AND (m.role IN ('owner','admin') OR t_ai_knowledgebases.created_by=? OR t_ai_knowledgebases.permission='team'))`, userID, userID)
}

// VisibleCompilationVersions binds both dataset and tenant in the SQL read.
// A foreign or stale snapshot with the same file ID must never win the lookup.
func VisibleCompilationVersions(db *gorm.DB, userID string) *gorm.DB {
	visible := CompilationDatasets(db, userID).Select("1").
		Where("t_ai_knowledgebases.id=t_ai_compilation_versions.kb_id AND t_ai_knowledgebases.tenant_id=t_ai_compilation_versions.tenant_id")
		// The diff may quote text removed by this version. Check the union
	// of both editions' sources before counting, sorting or paging.
	from := "jsonb_array_elements_text(t_ai_compilation_versions.snapshot->'source_doc_ids') src(value)"
	switch db.Dialector.Name() {
	case "sqlite":
		from = "json_each(t_ai_compilation_versions.snapshot, '$.source_doc_ids') src"
	case "mysql":
		from = "JSON_TABLE(t_ai_compilation_versions.snapshot, '$.source_doc_ids[*]' COLUMNS(value VARCHAR(128) PATH '$')) src"
	}
	return db.Model(&entity.CompilationVersion{}).Where("EXISTS (?)", visible).Where(`NOT EXISTS (
        SELECT 1 FROM ` + from + ` WHERE NOT EXISTS (
            SELECT 1 FROM t_ai_documents d
            WHERE d.kb_id = t_ai_compilation_versions.kb_id AND d.id = src.value AND d.status = '1'
        )
    )`)
}
