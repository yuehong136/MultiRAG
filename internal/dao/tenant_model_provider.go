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
	"errors"
	"gorm.io/gorm"
	"multirag/internal/entity"
	"strings"
)

// TenantModelProviderDAO tenant model provider data access object
type TenantModelProviderDAO struct{}

// NewTenantModelProviderDAO create tenant model provider DAO
func NewTenantModelProviderDAO() *TenantModelProviderDAO {
	return &TenantModelProviderDAO{}
}

func (dao *TenantModelProviderDAO) Create(provider *entity.TenantModelProvider) error {
	return DB.Create(provider).Error
}

// GetByID get tenant model provider by primary key (id)
func (dao *TenantModelProviderDAO) GetByID(id string) (*entity.TenantModelProvider, error) {
	var provider entity.TenantModelProvider
	err := DB.Where("id = ?", id).First(&provider).Error
	if err != nil {
		return nil, err
	}
	return &provider, nil
}

// TenantProviderByName preserves exact legacy identities. Only a unique
// case-insensitive match in the same tenant can serve as a fallback.
func TenantProviderByName(db *gorm.DB, tenantID, providerName string) *gorm.DB {
	name := strings.TrimSpace(providerName)
	folded := strings.ToLower(name)
	matches := db.Session(&gorm.Session{NewDB: true}).Model(&entity.TenantModelProvider{}).
		Select("count(*)").Where("tenant_id=? AND lower(provider_name)=?", tenantID, folded)
	return db.Where("tenant_id=?", tenantID).
		Where("provider_name=? OR (lower(provider_name)=? AND (?)=1)", name, folded, matches)
}

// LookupTenantProvider accepts a registration ID or a name. ID precedence
// applies only within the selected tenant. Runtime model names keep their
// separate, name-only resolution through TenantProviderByName.
func LookupTenantProvider(tx *gorm.DB, tenantID, selector string, provider *entity.TenantModelProvider) error {
	selector = strings.TrimSpace(selector)
	err := tx.Session(&gorm.Session{}).Where("tenant_id = ? AND id = ?", tenantID, selector).Take(provider).Error
	if errors.Is(err, gorm.ErrRecordNotFound) {
		return TenantProviderByName(tx, tenantID, selector).Take(provider).Error
	}
	return err
}

func (dao *TenantModelProviderDAO) GetByTenantSelector(tenantID, selector string) (*entity.TenantModelProvider, error) {
	var provider entity.TenantModelProvider
	if err := LookupTenantProvider(DB, tenantID, selector, &provider); err != nil {
		return nil, err
	}
	return &provider, nil
}

// DeleteByTenantID deletes all model providers by tenant ID (hard delete)
func (dao *TenantModelProviderDAO) DeleteByTenantID(tenantID string) (int64, error) {
	result := DB.Unscoped().Where("tenant_id = ?", tenantID).Delete(&entity.TenantModelProvider{})
	return result.RowsAffected, result.Error
}

// DeleteByTenantID deletes all providers by tenant ID (hard delete)
func (dao *TenantModelProviderDAO) DeleteByTenantIDAndProviderName(tenantID, providerName string) (int64, error) {
	result := DB.Unscoped().Where("tenant_id = ? AND provider_name = ?", tenantID, providerName).Delete(&entity.TenantModelProvider{})
	return result.RowsAffected, result.Error
}

// ListByID list tenant model providers by ID
func (dao *TenantModelProviderDAO) ListByID(id string) ([]string, error) {
	var providerNames []string
	err := DB.Model(&entity.TenantModelProvider{}).
		Where("tenant_id = ?", id).
		Pluck("provider_name", &providerNames).Error
	return providerNames, err
}

func (d *TenantModelProviderDAO) GetByTenantIDWithContext(ctx context.Context, tenant string) ([]*entity.TenantModelProvider, error) {
	rows := []*entity.TenantModelProvider{}
	err := DB.WithContext(ctx).Where("tenant_id = ?", tenant).Order("provider_name, id").Find(&rows).Error
	return rows, err
}
