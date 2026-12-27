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
)

// TenantModelInstanceDAO tenant model instance data access object
type TenantModelInstanceDAO struct{}

// NewTenantModelInstanceDAO create tenant model instance DAO
func NewTenantModelInstanceDAO() *TenantModelInstanceDAO {
	return &TenantModelInstanceDAO{}
}

func (dao *TenantModelInstanceDAO) Create(ctx context.Context, db *gorm.DB, instance *entity.TenantModelInstance) error {
	return db.WithContext(ctx).Create(instance).Error
}

func (dao *TenantModelInstanceDAO) GetAllInstancesByProviderID(ctx context.Context, db *gorm.DB, providerID string) ([]*entity.TenantModelInstance, error) {
	var instances []*entity.TenantModelInstance
	err := db.WithContext(ctx).Where("provider_id = ?", providerID).Order("create_time DESC NULLS LAST, instance_name, id").Find(&instances).Error
	if err != nil {
		return nil, err
	}
	return instances, nil
}

// LookupModelInstance applies the same ID-first rule to reads and locked
// mutations, never selecting an instance outside the resolved provider.
func LookupModelInstance(tx *gorm.DB, providerID, selector string, row *entity.TenantModelInstance) error {
	err := tx.Session(&gorm.Session{}).Where("provider_id = ? AND id = ?", providerID, selector).Take(row).Error
	if errors.Is(err, gorm.ErrRecordNotFound) {
		return tx.Where("provider_id = ? AND instance_name = ?", providerID, selector).Take(row).Error
	}
	return err
}

func (dao *TenantModelInstanceDAO) GetByProviderSelector(ctx context.Context, db *gorm.DB, providerID, selector string) (*entity.TenantModelInstance, error) {
	var instance entity.TenantModelInstance
	if err := LookupModelInstance(db.WithContext(ctx), providerID, selector, &instance); err != nil {
		return nil, err
	}
	return &instance, nil
}

// GetByID get tenant model instance by primary key (id)
func (dao *TenantModelInstanceDAO) GetByID(ctx context.Context, db *gorm.DB, id string) (*entity.TenantModelInstance, error) {
	var instance entity.TenantModelInstance
	err := db.WithContext(ctx).Where("id = ?", id).First(&instance).Error
	if err != nil {
		return nil, err
	}
	return &instance, nil
}

func (d *TenantModelInstanceDAO) GetByProviderIDs(ctx context.Context, db *gorm.DB, ids []string, activeOnly bool) ([]*entity.TenantModelInstance, error) {
	rows := []*entity.TenantModelInstance{}
	if len(ids) == 0 {
		return rows, nil
	}
	query := db.WithContext(ctx).Where("provider_id IN ?", ids)
	if activeOnly {
		query = query.Where("status = ?", "active")
	}
	err := query.Order("instance_name, id").Find(&rows).Error
	return rows, err
}
