package dao

import (
	"context"
	"gorm.io/gorm"
	"multirag/internal/entity"
)

// ListMCPDatasets shares retrieval authorization and a stable pagination order.
func (d *KnowledgebaseDAO) ListMCPDatasets(ctx context.Context, db *gorm.DB, userID string, page, size int) ([]entity.Knowledgebase, error) {
	var rows []entity.Knowledgebase
	err := readableKnowledgebases(ctx, db, userID).Select("id,name,description,embd_id").Order("create_time DESC,id DESC").Offset((page - 1) * size).Limit(size).Find(&rows).Error
	return rows, err
}

// ListMCPChats projects only display fields of active chats in active memberships.
func (d *ChatDAO) ListMCPChats(ctx context.Context, userID string, page, size int) ([]entity.Chat, error) {
	var rows []entity.Chat
	err := DB.WithContext(ctx).Model(&entity.Chat{}).Select("t_ai_dialogs.id,t_ai_dialogs.name,t_ai_dialogs.description").
		Joins("JOIN t_ai_tenants ON t_ai_tenants.id=t_ai_dialogs.tenant_id AND t_ai_tenants.status=?", "1").
		Where("t_ai_dialogs.status=?", "1").
		Where("EXISTS (SELECT 1 FROM t_ai_user_tenants m WHERE m.user_id=? AND m.tenant_id=t_ai_dialogs.tenant_id AND m.status=? AND m.role IN ?)", userID, "1", []string{"owner", "admin", "normal"}).
		Order("t_ai_dialogs.create_time DESC,t_ai_dialogs.id DESC").Offset((page - 1) * size).Limit(size).Find(&rows).Error
	return rows, err
}
