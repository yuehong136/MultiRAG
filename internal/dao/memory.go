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

// Package dao implements the data access layer
// This file implements Memory-related database operations
// Consistent with Python memory_service.py
package dao

import (
	"context"
	"fmt"
	"strings"

	"gorm.io/gorm"
	"multirag/internal/entity"
)

// Memory type bit flag constants, consistent with Python MemoryType enum
const (
	MemoryTypeRaw        = 0b0001 // Raw memory (binary: 0001)
	MemoryTypeSemantic   = 0b0010 // Semantic memory (binary: 0010)
	MemoryTypeEpisodic   = 0b0100 // Episodic memory (binary: 0100)
	MemoryTypeProcedural = 0b1000 // Procedural memory (binary: 1000)
)

// MemoryTypeMap maps memory type names to bit flags
// Exported for use by service package
var MemoryTypeMap = map[string]int{
	"raw":        MemoryTypeRaw,
	"semantic":   MemoryTypeSemantic,
	"episodic":   MemoryTypeEpisodic,
	"procedural": MemoryTypeProcedural,
}

// CalculateMemoryType converts memory type names array to bit flags integer
//
// Parameters:
//   - memoryTypeNames: Memory type names array
//
// Returns:
//   - int64: Bit flags integer
//
// Example:
//
//	CalculateMemoryType([]string{"raw", "semantic"}) returns 3 (0b0011)
func CalculateMemoryType(memoryTypeNames []string) int64 {
	memoryType := 0
	for _, name := range memoryTypeNames {
		lowerName := strings.ToLower(name)
		if mt, ok := MemoryTypeMap[lowerName]; ok {
			memoryType |= mt
		}
	}
	return int64(memoryType)
}

// GetMemoryTypeHuman converts memory type bit flags to human-readable names
//
// Parameters:
//   - memoryType: Bit flags integer representing memory types
//
// Returns:
//   - []string: Array of human-readable memory type names
//
// Example:
//
//	GetMemoryTypeHuman(3) returns ["raw", "semantic"]
func GetMemoryTypeHuman(memoryType int64) []string {
	var result []string
	if memoryType&int64(MemoryTypeRaw) != 0 {
		result = append(result, "raw")
	}
	if memoryType&int64(MemoryTypeSemantic) != 0 {
		result = append(result, "semantic")
	}
	if memoryType&int64(MemoryTypeEpisodic) != 0 {
		result = append(result, "episodic")
	}
	if memoryType&int64(MemoryTypeProcedural) != 0 {
		result = append(result, "procedural")
	}
	return result
}

// MemoryDAO handles all Memory-related database operations
type MemoryDAO struct{}

// NewMemoryDAO creates a new MemoryDAO instance
//
// Returns:
//   - *MemoryDAO: Initialized DAO instance
func NewMemoryDAO() *MemoryDAO {
	return &MemoryDAO{}
}

// Create inserts a new memory record into the database
//
// Parameters:
//   - memory: Memory model pointer
//
// Returns:
//   - error: Database operation error
func (dao *MemoryDAO) Create(ctx context.Context, db *gorm.DB, memory *entity.Memory) error {
	return db.WithContext(ctx).Create(memory).Error
}

// GetByID retrieves a memory record by ID from database
//
// Parameters:
//   - id: Memory ID
//
// Returns:
//   - *entity.Memory: Memory model pointer
//   - error: Database operation error
func (dao *MemoryDAO) GetByID(ctx context.Context, db *gorm.DB, id string) (*entity.Memory, error) {
	var memory entity.Memory
	err := db.WithContext(ctx).Where("id = ?", id).First(&memory).Error
	if err != nil {
		return nil, err
	}
	return &memory, nil
}

// GetByTenantID retrieves all memories for a tenant
//
// Parameters:
//   - tenantID: Tenant ID
//
// Returns:
//   - []*entity.Memory: Memory model pointer array
//   - error: Database operation error
func (dao *MemoryDAO) GetByTenantID(ctx context.Context, db *gorm.DB, tenantID string) ([]*entity.Memory, error) {
	var memories []*entity.Memory
	err := db.WithContext(ctx).Where("tenant_id = ?", tenantID).Find(&memories).Error
	return memories, err
}

// GetByNameAndTenant checks if memory exists by name and tenant ID
// Used for duplicate name deduplication
//
// Parameters:
//   - name: Memory name
//   - tenantID: Tenant ID
//
// Returns:
//   - []*entity.Memory: Matching memory list (for existence check)
//   - error: Database operation error
func (dao *MemoryDAO) GetByNameAndTenant(ctx context.Context, db *gorm.DB, name string, tenantID string) ([]*entity.Memory, error) {
	var memories []*entity.Memory
	err := db.WithContext(ctx).Where("name = ? AND tenant_id = ?", name, tenantID).Find(&memories).Error
	return memories, err
}

// GetByIDs retrieves memories by multiple IDs
//
// Parameters:
//   - ids: Memory ID list
//
// Returns:
//   - []*entity.Memory: Memory model pointer array
//   - error: Database operation error
func (dao *MemoryDAO) GetByIDs(ctx context.Context, db *gorm.DB, ids []string) ([]*entity.Memory, error) {
	var memories []*entity.Memory
	err := db.WithContext(ctx).Where("id IN ?", ids).Find(&memories).Error
	return memories, err
}

// UpdateByID updates a memory by ID
// Supports partial updates - only updates passed fields
// Automatically handles field type conversions
//
// Parameters:
//   - id: Memory ID
//   - updates: Fields to update map
//
// Returns:
//   - error: Database operation error
//
// Field type handling:
//   - memory_type: []string converts to bit flags integer
//   - temperature: string converts to float64
//   - name: Uses string value directly
//   - permissions, forgetting_policy: Uses string value directly
//
// Example:
//
//	updates := map[string]interface{}{"name": "NewName", "memory_type": []string{"semantic"}}
//	err := dao.UpdateByID(ctx, tx, "memory123", updates)
func (dao *MemoryDAO) UpdateByID(ctx context.Context, tx *gorm.DB, id string, updates map[string]interface{}) error {
	if updates == nil || len(updates) == 0 {
		return nil
	}

	for key, value := range updates {
		switch key {
		case "memory_type":
			if types, ok := value.([]string); ok {
				updates[key] = CalculateMemoryType(types)
			}
		case "temperature":
			if tempStr, ok := value.(string); ok {
				var temp float64
				fmt.Sscanf(tempStr, "%f", &temp)
				updates[key] = temp
			}
		}
	}

	return tx.WithContext(ctx).Model(&entity.Memory{}).Where("id = ?", id).Updates(updates).Error
}

// GetWithOwnerNameByID adds owner details without discarding the caller's
// authorization joins and legacy storage policy on the memory alias m.
func (dao *MemoryDAO) GetWithOwnerNameByID(ctx context.Context, scope *gorm.DB, id string) (*entity.MemoryListItem, error) {
	var item entity.MemoryListItem
	result := scope.WithContext(ctx).Select("m.*, owner.nickname AS owner_name").
		Joins("LEFT JOIN t_ai_users owner ON owner.id=m.tenant_id").
		Where("m.id = ?", id).Limit(1).Scan(&item)
	if result.Error != nil {
		return nil, result.Error
	}
	if result.RowsAffected == 0 {
		return nil, gorm.ErrRecordNotFound
	}
	return &item, nil
}

// GetByFilter applies the same authorization scope to both count and data.
func (dao *MemoryDAO) GetByFilter(ctx context.Context, scope *gorm.DB, tenantIDs []string, memoryTypes []string, storageType string, keywords string, page int, pageSize int) ([]*entity.MemoryListItem, int64, error) {
	scope = scope.WithContext(ctx)
	if tenantIDs != nil {
		scope = scope.Where("m.tenant_id IN ?", tenantIDs)
	}
	if len(memoryTypes) > 0 {
		scope = scope.Where("m.memory_type & ? > 0", CalculateMemoryType(memoryTypes))
	}
	if storageType != "" {
		scope = scope.Where("m.storage_type=?", storageType)
	}
	if keywords != "" {
		scope = scope.Where("m.name LIKE ?", "%"+keywords+"%")
	}
	var total int64
	if err := scope.Session(&gorm.Session{}).Select("*").Count(&total).Error; err != nil {
		return nil, 0, err
	}
	var records []*entity.MemoryListItem
	err := scope.Select("m.*, owner.nickname as owner_name").Joins("LEFT JOIN t_ai_users owner ON m.tenant_id=owner.id").
		Order("m.create_time IS NULL, m.create_time DESC, m.id DESC").Limit(pageSize).Offset((page - 1) * pageSize).Scan(&records).Error
	return records, total, err
}

// MemoryModelLabel is an owner-only projection. Do not select instance credentials here.
type MemoryModelLabel struct {
	ID           string
	ModelType    int
	ModelName    string
	InstanceName string
	ProviderName string
}

// ModelLabels resolves a page of registrations in one query, including both
// halves of the instance/provider relationship in the tenant boundary.
func (dao *MemoryDAO) ModelLabels(ctx context.Context, db *gorm.DB, ownerID string, ids []string) (map[string]MemoryModelLabel, error) {
	if len(ids) == 0 {
		return nil, nil
	}
	var rows []MemoryModelLabel
	err := db.WithContext(ctx).Model(&entity.TenantModel{}).
		Select("tenant_model.id, tenant_model.model_type, tenant_model.model_name, i.instance_name, p.provider_name").
		Joins("JOIN tenant_model_instance i ON i.id = tenant_model.instance_id AND i.provider_id = tenant_model.provider_id").
		Joins("JOIN tenant_model_provider p ON p.id = i.provider_id AND p.tenant_id = ?", ownerID).
		Where("tenant_model.id IN ? AND tenant_model.status = ? AND i.status = ?", ids, "active", "active").
		Scan(&rows).Error
	if err != nil {
		return nil, err
	}
	labels := make(map[string]MemoryModelLabel, len(rows))
	for _, row := range rows {
		labels[row.ID] = row
	}
	return labels, nil
}
