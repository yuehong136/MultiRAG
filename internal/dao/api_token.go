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
	"context"
	"crypto/sha256"
	"fmt"
	"multirag/internal/entity"
	"os"
	"strings"

	"gorm.io/gorm"
)

// APITokenDAO API token data access object
type APITokenDAO struct{}

// NewAPITokenDAO create API token DAO
func NewAPITokenDAO() *APITokenDAO {
	return &APITokenDAO{}
}

// Create creates a new API token
func (dao *APITokenDAO) Create(ctx context.Context, db *gorm.DB, apiToken *entity.APIToken) error {
	return db.WithContext(ctx).Create(apiToken).Error
}

// GetByTenantID gets API tokens by tenant ID
func (dao *APITokenDAO) GetByTenantID(ctx context.Context, db *gorm.DB, tenantID string) ([]*entity.APIToken, error) {
	var tokens []*entity.APIToken
	err := db.WithContext(ctx).Where("tenant_id = ? AND (source IS NULL OR source <> ?)", tenantID, "search_detail").Find(&tokens).Error
	return tokens, err
}

// DeleteByTenantID deletes all API tokens by tenant ID (hard delete)
func (dao *APITokenDAO) DeleteByTenantID(ctx context.Context, db *gorm.DB, tenantID string) (int64, error) {
	result := db.WithContext(ctx).Unscoped().Where("tenant_id = ?", tenantID).Delete(&entity.APIToken{})
	return result.RowsAffected, result.Error
}

// GetByAPIToken returns (nil, nil) for an unknown key. It preserves the single binding and
// refuses disabled tenants. A duplicate key must never choose an arbitrary owner.
func (dao *APITokenDAO) GetByAPIToken(ctx context.Context, db *gorm.DB, token string) (*entity.APIToken, error) {
	if os.Getenv("DISABLE_SDK") != "" || token == "" {
		return nil, gorm.ErrRecordNotFound
	}
	var tokens []entity.APIToken
	if err := db.WithContext(ctx).Where("token = ? OR beta = ?", token, token).Limit(2).Find(&tokens).Error; err != nil {
		return nil, err
	}
	if len(tokens) == 0 {
		return nil, nil
	}
	if len(tokens) != 1 || tokens[0].Token != token || tokens[0].Beta != nil && *tokens[0].Beta == token || tokens[0].TenantID == "" {
		return nil, gorm.ErrRecordNotFound
	}
	var active int64
	if err := db.WithContext(ctx).Model(&entity.Tenant{}).Where("id = ? AND status = ?", tokens[0].TenantID, "1").Count(&active).Error; err != nil {
		return nil, err
	}
	if active != 1 {
		return nil, gorm.ErrRecordNotFound
	}
	return &tokens[0], nil
}

// GetByBeta returns at most two candidates so duplicate or ambiguous credentials
// can never pick an arbitrary tenant. Public detail links are stored as digests.
func (dao *APITokenDAO) GetByBeta(ctx context.Context, db *gorm.DB, beta string) ([]*entity.APIToken, error) {
	var tokens []*entity.APIToken
	query := db.WithContext(ctx).Where("beta = ? OR token = ?", beta, beta)
	if strings.HasPrefix(beta, "sbd_") {
		digest := fmt.Sprintf("%x", sha256.Sum256([]byte(beta)))
		query = query.Or("source = ? AND description = ?", "search_detail", digest)
	}
	if err := query.Limit(2).Find(&tokens).Error; err != nil {
		return nil, err
	}
	if len(tokens) != 1 || tokens[0].Token == beta {
		return nil, gorm.ErrRecordNotFound
	}
	return tokens, nil
}

// DeleteByDialogIDs deletes API tokens by dialog IDs (hard delete)
func (dao *APITokenDAO) DeleteByDialogIDs(ctx context.Context, db *gorm.DB, dialogIDs []string) (int64, error) {
	if len(dialogIDs) == 0 {
		return 0, nil
	}
	result := db.WithContext(ctx).Unscoped().Where("dialog_id IN ?", dialogIDs).Delete(&entity.APIToken{})
	return result.RowsAffected, result.Error
}

// DeleteByTenantIDAndToken deletes a specific API token by tenant ID and token value
func (dao *APITokenDAO) DeleteByTenantIDAndToken(ctx context.Context, db *gorm.DB, tenantID, token string) (int64, error) {
	result := db.WithContext(ctx).Unscoped().Where("tenant_id = ? AND token = ?", tenantID, token).Delete(&entity.APIToken{})
	return result.RowsAffected, result.Error
}

// BackfillBeta performs a compare-and-set and returns the persisted winner with its update timestamps.
func (dao *APITokenDAO) BackfillBeta(ctx context.Context, db *gorm.DB, tenantID, token, candidate string) (*entity.APIToken, error) {
	if candidate == "" {
		return nil, fmt.Errorf("empty beta candidate")
	}
	result := db.WithContext(ctx).Model(&entity.APIToken{}).Where("tenant_id = ? AND token = ? AND (beta IS NULL OR beta = '')", tenantID, token).Update("beta", candidate)
	if result.Error != nil {
		return nil, result.Error
	}
	var stored entity.APIToken
	if err := db.WithContext(ctx).Where("tenant_id = ? AND token = ?", tenantID, token).First(&stored).Error; err != nil {
		return nil, err
	}
	if stored.Beta == nil || *stored.Beta == "" {
		return nil, fmt.Errorf("beta readback is empty")
	}
	return &stored, nil
}
