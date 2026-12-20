//
//  Copyright 2026 The InfiniFlow Authors. All Rights Reserved.
//
//  Licensed under the Apache License, Version 2.0 (the "License");
//  you may not use this file except in compliance with the License.
//  You may obtain a copy of the License at
//
//      http://www.apache.org/licenses/LICENSE-2.0
//
//  Unless required by applicable law or agreed to in writing, software
//  distributed under the License is distributed on an "AS IS" BASIS,
//  WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
//  See the License for the specific language governing permissions and
//  limitations under the License.
//

package dao

import (
	"strings"
	"time"

	"gorm.io/gorm"
	"gorm.io/gorm/clause"

	"multirag/internal/entity"
)

// ChatDAO chat data access object
type ChatDAO struct{}

// NewChatDAO create chat DAO
func NewChatDAO() *ChatDAO {
	return &ChatDAO{}
}

// ListByTenantID list chats by tenant ID
func (dao *ChatDAO) ListByTenantID(tenantID string, status string) ([]*entity.Chat, error) {
	var chats []*entity.Chat

	query := DB.Model(&entity.Chat{}).
		Where("tenant_id = ?", tenantID)

	if status != "" {
		query = query.Where("status = ?", status)
	}

	// Order by create_time desc
	if err := query.Order("create_time DESC").Find(&chats).Error; err != nil {
		return nil, err
	}

	return chats, nil
}

// ListByTenantIDs list chats by tenant IDs with pagination and filtering
func (dao *ChatDAO) ListByTenantIDs(tenantIDs []string, userID string, page, pageSize int, orderby string, desc bool, keywords string) ([]*entity.Chat, int64, error) {
	var chats []*entity.Chat
	var total int64

	query := DB.Model(&entity.Chat{}).
		Joins("JOIN t_ai_tenants ON t_ai_tenants.id = t_ai_dialogs.tenant_id AND t_ai_tenants.status = ?", "1").
		Where("t_ai_dialogs.status = ?", string(entity.StatusValid)).
		Where("EXISTS (SELECT 1 FROM t_ai_user_tenants ut WHERE ut.tenant_id=t_ai_dialogs.tenant_id AND ut.user_id=? AND ut.status='1' AND ut.role IN ?)", userID, []string{"owner", "admin", "normal"})
	if tenantIDs != nil {
		query = query.Where("t_ai_dialogs.tenant_id IN ?", tenantIDs)
	}
	if keywords != "" {
		query = query.Where("LOWER(t_ai_dialogs.name) LIKE ?", "%"+strings.ToLower(keywords)+"%")
	}
	switch orderby {
	case "name", "create_time", "update_time", "create_date", "update_date", "id":
	default:
		orderby = "create_time"
	}
	direction := " ASC"
	if desc {
		direction = " DESC"
	}
	query = query.Order("t_ai_dialogs." + orderby + direction).Order("t_ai_dialogs.id" + direction)

	// Count total
	if err := query.Count(&total).Error; err != nil {
		return nil, 0, err
	}

	// Apply pagination
	if page > 0 && pageSize > 0 {
		offset := (page - 1) * pageSize
		if err := query.Offset(offset).Limit(pageSize).Find(&chats).Error; err != nil {
			return nil, 0, err
		}
	} else {
		if err := query.Find(&chats).Error; err != nil {
			return nil, 0, err
		}
	}

	return chats, total, nil
}

// ListByOwnerIDs list chats by owner IDs with filtering (manual pagination)
func (dao *ChatDAO) ListByOwnerIDs(ownerIDs []string, userID string, orderby string, desc bool, keywords string) ([]*entity.Chat, int64, error) {
	var chats []*entity.Chat

	// Build query with join to user table
	query := DB.Model(&entity.Chat{}).
		Select(`
			t_ai_dialogs.*,
			t_ai_users.nickname,
			t_ai_users.avatar as tenant_avatar
		`).
		Joins("LEFT JOIN t_ai_users ON t_ai_dialogs.tenant_id = t_ai_users.id").
		Where("(t_ai_dialogs.tenant_id IN ? OR t_ai_dialogs.tenant_id = ?) AND t_ai_dialogs.status = ?", ownerIDs, userID, "1")

	// Apply keyword filter
	if keywords != "" {
		query = query.Where("LOWER(t_ai_dialogs.name) LIKE ?", "%"+strings.ToLower(keywords)+"%")
	}

	// Filter by owner IDs (additional filter to ensure tenant_id is in ownerIDs)
	query = query.Where("t_ai_dialogs.tenant_id IN ?", ownerIDs)

	// Apply ordering
	orderDirection := "ASC"
	if desc {
		orderDirection = "DESC"
	}
	query = query.Order(orderby + " " + orderDirection)

	// Get all matching records
	if err := query.Find(&chats).Error; err != nil {
		return nil, 0, err
	}

	total := int64(len(chats))

	return chats, total, nil
}

// GetByID gets chat by ID
func (dao *ChatDAO) GetByID(id string) (*entity.Chat, error) {
	var chat entity.Chat
	err := DB.Where("id = ?", id).First(&chat).Error
	if err != nil {
		return nil, err
	}
	return &chat, nil
}

// GetByIDAndStatus gets chat by ID and status
func (dao *ChatDAO) GetByIDAndStatus(id string, status string) (*entity.Chat, error) {
	var chat entity.Chat
	err := DB.Where("id = ? AND status = ?", id, status).First(&chat).Error
	if err != nil {
		return nil, err
	}
	return &chat, nil
}

// GetExistingNames gets existing dialog names for a tenant
func (dao *ChatDAO) GetExistingNames(tenantID string, status string) ([]string, error) {
	var names []string
	err := DB.Model(&entity.Chat{}).
		Where("tenant_id = ? AND status = ?", tenantID, status).
		Pluck("name", &names).Error
	return names, err
}

// Create creates a new chat/dialog
func (dao *ChatDAO) Create(chat *entity.Chat) error {
	return DB.Create(chat).Error
}

// UpdateByID updates a chat by ID
func (dao *ChatDAO) UpdateByID(id, tenantID string, updates map[string]interface{}) error {
	if updates == nil {
		updates = make(map[string]interface{})
	}

	now := time.Now().Local()
	updates["update_time"] = now.UnixMilli()
	updates["update_date"] = now.Truncate(time.Second)

	result := DB.Session(&gorm.Session{SkipHooks: true}).Model(&entity.Chat{}).Where("id = ? AND tenant_id = ? AND status = ?", id, tenantID, string(entity.StatusValid)).Updates(updates)
	if result.Error != nil {
		return result.Error
	}
	if result.RowsAffected == 0 {
		var count int64
		if err := DB.Model(&entity.Chat{}).Where("id = ? AND tenant_id = ? AND status = ?", id, tenantID, string(entity.StatusValid)).Count(&count).Error; err != nil {
			return err
		}
		if count == 0 {
			return gorm.ErrRecordNotFound
		}
	}
	return nil
}

// SoftDeleteOwned repeats the scope at the write boundary to close the read/write race.
func (dao *ChatDAO) SoftDeleteOwned(userID, chatID string) (bool, error) {
	result := DB.Model(&entity.Chat{}).Where("id = ? AND tenant_id = ? AND status = ?", chatID, userID, string(entity.StatusValid)).Update("status", string(entity.StatusInvalid))
	return result.RowsAffected == 1, result.Error
}

// DeleteByTenantID deletes all chats by tenant ID (hard delete)
func (dao *ChatDAO) DeleteByTenantID(tenantID string) (int64, error) {
	result := DB.Unscoped().Where("tenant_id = ?", tenantID).Delete(&entity.Chat{})
	return result.RowsAffected, result.Error
}

// GetAllDialogIDsByTenantID gets all dialog IDs by tenant ID
func (dao *ChatDAO) GetAllDialogIDsByTenantID(tenantID string) ([]string, error) {
	var dialogIDs []string
	err := DB.Model(&entity.Chat{}).
		Where("tenant_id = ?", tenantID).
		Pluck("id", &dialogIDs).Error
	return dialogIDs, err
}

// QueryByTenantIDAndID checks if a chat exists with given tenant_id and id
// Reference: Python DialogService.query(tenant_id=tenant.tenant_id, id=chat_id, status=StatusEnum.VALID.value)
// Used for permission verification in get_chat API
func (dao *ChatDAO) QueryByTenantIDAndID(tenantID string, chatID string, status string) ([]*entity.Chat, error) {
	var chats []*entity.Chat
	err := DB.Where("tenant_id = ? AND id = ? AND status = ?", tenantID, chatID, status).Find(&chats).Error
	return chats, err
}

func (dao *ChatDAO) ExistsByNameTenantStatus(name, tenantID, status string) (bool, error) {
	var count int64
	err := DB.Model(&entity.Chat{}).
		Where("name = ? AND tenant_id = ? AND status = ?", name, tenantID, status).
		Count(&count).Error
	return count > 0, err
}

// CreateREST preserves explicitly set zero thresholds despite GORM column defaults.
func (dao *ChatDAO) CreateREST(chat *entity.Chat) error {
	similarity, weight := chat.SimilarityThreshold, chat.VectorSimilarityWeight
	return DB.Transaction(func(tx *gorm.DB) error {
		var tenant entity.Tenant
		if err := tx.Clauses(clause.Locking{Strength: "UPDATE"}).Where("id=? AND status=?", chat.TenantID, string(entity.StatusValid)).Take(&tenant).Error; err != nil {
			return err
		}
		var count int64
		if err := tx.Model(&entity.Chat{}).Where("name=? AND tenant_id=? AND status=?", chat.Name, chat.TenantID, string(entity.StatusValid)).Count(&count).Error; err != nil {
			return err
		}
		if count > 0 {
			return gorm.ErrDuplicatedKey
		}
		if err := tx.Create(chat).Error; err != nil {
			return err
		}
		if similarity != chat.SimilarityThreshold || weight != chat.VectorSimilarityWeight {
			return tx.Model(chat).UpdateColumns(map[string]any{"similarity_threshold": similarity, "vector_similarity_weight": weight}).Error
		}
		return nil
	})
}
