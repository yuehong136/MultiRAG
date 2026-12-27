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

	"gorm.io/gorm"
	"multirag/internal/entity"
)

// TenantModelDAO tenant model data access object
type TenantModelDAO struct{}

// NewTenantModelDAO create tenant model DAO
func NewTenantModelDAO() *TenantModelDAO {
	return &TenantModelDAO{}
}

func (dao *TenantModelDAO) Create(instance *entity.TenantModel) error {
	return DB.Create(instance).Error
}

func (dao *TenantModelDAO) DeleteByModelIDAndProviderIDAndInstanceID(tx *gorm.DB, modelID, providerID, instanceID string) (int64, error) {
	result := tx.Unscoped().Where("id = ? AND provider_id = ? AND instance_id = ?", modelID, providerID, instanceID).Delete(&entity.TenantModel{})
	return result.RowsAffected, result.Error
}

func (dao *TenantModelDAO) UpdateStatusByIDAndScope(tx *gorm.DB, modelID, providerID, instanceID, status string) (int64, error) {
	result := tx.Model(&entity.TenantModel{}).Where("id = ? AND provider_id = ? AND instance_id = ?", modelID, providerID, instanceID).Update("status", status)
	return result.RowsAffected, result.Error
}

// GetByID get tenant model by primary key (id)
func (dao *TenantModelDAO) GetByID(id string) (*entity.TenantModel, error) {
	var model entity.TenantModel
	err := DB.Where("id = ?", id).First(&model).Error
	if err != nil {
		return nil, err
	}
	return &model, nil
}

func (dao *TenantModelDAO) GetModelByProviderIDAndInstanceIDAndModelName(providerID, instanceID, modelName string) (*entity.TenantModel, error) {
	return dao.GetModelByProviderIDAndInstanceIDAndModelNameWithContext(context.Background(), providerID, instanceID, modelName)
}

func (dao *TenantModelDAO) GetModelByProviderIDAndInstanceIDAndModelNameWithContext(ctx context.Context, providerID, instanceID, modelName string) (*entity.TenantModel, error) {
	var model entity.TenantModel
	err := DB.WithContext(ctx).Where("provider_id = ? AND instance_id = ? AND model_name = ?", providerID, instanceID, modelName).First(&model).Error
	if err != nil {
		return nil, err
	}
	return &model, nil
}

// GetModelsByInstanceID get all models by instance ID
func (dao *TenantModelDAO) GetModelsByInstanceID(instanceID string) ([]*entity.TenantModel, error) {
	var models []*entity.TenantModel
	err := DB.Where("instance_id = ?", instanceID).Find(&models).Error
	if err != nil {
		return nil, err
	}
	return models, nil
}

func (d *TenantModelDAO) GetModelsByProviderIDsAndInstanceIDsWithContext(ctx context.Context, providers, instances []string) ([]*entity.TenantModel, error) {
	rows := []*entity.TenantModel{}
	if len(providers) == 0 || len(instances) == 0 {
		return rows, nil
	}
	err := DB.WithContext(ctx).Where("provider_id IN ? AND instance_id IN ?", providers, instances).Order("model_name, id").Find(&rows).Error
	return rows, err
}

// TenantModelLabel is an owner-only projection. Do not select instance credentials here.
type TenantModelLabel struct {
	ID           string
	ModelType    int
	ModelName    string
	InstanceName string
	ProviderName string
}

// ModelLabels resolves a page of registrations in one query, including both
// halves of the instance/provider relationship in the tenant boundary.
func (dao *TenantModelDAO) ModelLabels(ctx context.Context, db *gorm.DB, ownerID string, ids []string) (map[string]TenantModelLabel, error) {
	if len(ids) == 0 {
		return nil, nil
	}
	var rows []TenantModelLabel
	err := db.WithContext(ctx).Model(&entity.TenantModel{}).
		Select("tenant_model.id, tenant_model.model_type, tenant_model.model_name, i.instance_name, p.provider_name").
		Joins("JOIN tenant_model_instance i ON i.id = tenant_model.instance_id AND i.provider_id = tenant_model.provider_id").
		Joins("JOIN tenant_model_provider p ON p.id = i.provider_id AND p.tenant_id = ?", ownerID).
		Where("tenant_model.id IN ? AND tenant_model.status = ? AND i.status = ?", ids, "active", "active").
		Scan(&rows).Error
	if err != nil {
		return nil, err
	}
	labels := make(map[string]TenantModelLabel, len(rows))
	for _, row := range rows {
		labels[row.ID] = row
	}
	return labels, nil
}
