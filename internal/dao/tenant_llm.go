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
	"fmt"
	"strings"

	"multirag/internal/entity"
	"multirag/internal/entity/models"

	"gorm.io/gorm"
)

// TenantLLMDAO tenant LLM data access object
type TenantLLMDAO struct{}

// NewTenantLLMDAO create tenant LLM DAO
func NewTenantLLMDAO() *TenantLLMDAO {
	return &TenantLLMDAO{}
}

// GetByID get tenant LLM by primary key ID
func (dao *TenantLLMDAO) GetByID(ctx context.Context, db *gorm.DB, id int64) (*entity.TenantLLM, error) {
	var tenantLLM entity.TenantLLM
	err := db.WithContext(ctx).Where("id = ?", id).First(&tenantLLM).Error
	if err != nil {
		return nil, err
	}
	return &tenantLLM, nil
}

// GetByTenantAndModelName get tenant LLM by tenant ID and model name
func (dao *TenantLLMDAO) GetByTenantAndModelName(ctx context.Context, db *gorm.DB, tenantID, providerName string, modelName string) (*entity.TenantLLM, error) {
	var tenantLLM entity.TenantLLM
	err := db.WithContext(ctx).Where("tenant_id = ? AND llm_factory = ? AND llm_name = ?", tenantID, providerName, modelName).First(&tenantLLM).Error
	if err != nil {
		return nil, err
	}
	return &tenantLLM, nil
}

// Existing numeric bindings predate the canonical ASR and vision labels.
func storedCapabilityNames(modelType entity.ModelType) []string {
	switch modelType {
	case entity.ModelTypeSpeech2Text:
		return []string{"asr", "speech2text"}
	case entity.ModelTypeImage2Text:
		return []string{"vision", "image2text"}
	default:
		return []string{modelType.String()}
	}
}

// GetByTenantNameAndType get tenant LLM by tenant ID, model name, and model type
func (dao *TenantLLMDAO) GetByTenantNameAndType(ctx context.Context, db *gorm.DB, tenantID, modelName string, modelType entity.ModelType) (*entity.TenantLLM, error) {
	var tenantLLM entity.TenantLLM
	err := db.WithContext(ctx).Where("tenant_id = ? AND llm_name = ? AND mdl_type IN ?", tenantID, modelName, storedCapabilityNames(modelType)).First(&tenantLLM).Error
	if err != nil {
		return nil, err
	}
	return &tenantLLM, nil
}

// GetByTenantAndType get tenant LLM by tenant ID and model type
func (dao *TenantLLMDAO) GetByTenantAndType(ctx context.Context, db *gorm.DB, tenantID string, modelType entity.ModelType) (*entity.TenantLLM, error) {
	var tenantLLM entity.TenantLLM
	err := db.WithContext(ctx).Where("tenant_id = ? AND mdl_type IN ?", tenantID, storedCapabilityNames(modelType)).First(&tenantLLM).Error
	if err != nil {
		return nil, err
	}
	return &tenantLLM, nil
}

// LookupTenantLLMByID looks up a TenantLLM record by ID and returns the record plus composite model name.
func LookupTenantLLMByID(ctx context.Context, db *gorm.DB, tenantLLMDao *TenantLLMDAO, id int64) (*entity.TenantLLM, string, error) {
	tenantLLM, err := tenantLLMDao.GetByID(ctx, db, id)
	if err != nil {
		return nil, "", fmt.Errorf("failed to get tenant_llm by id %d: %w", id, err)
	}
	if tenantLLM == nil || tenantLLM.LLMName == nil || *tenantLLM.LLMName == "" {
		return nil, "", fmt.Errorf("tenant_llm record not found for id %d", id)
	}
	compositeName := fmt.Sprintf("%s@%s", *tenantLLM.LLMName, tenantLLM.LLMFactory)
	return tenantLLM, compositeName, nil
}

// LookupTenantLLMByName looks up a TenantLLM record by tenant name and model type.
func LookupTenantLLMByName(ctx context.Context, db *gorm.DB, tenantLLMDao *TenantLLMDAO, tenantID, name string, modelType entity.ModelType) (*entity.TenantLLM, string, error) {
	// Parse factory from name if present (e.g., "model@Factory")
	modelName, factory, err := splitModelNameAndFactory(ctx, db, name)
	if err != nil {
		return nil, "", err
	}

	// If factory is found, use factory-based lookup
	if factory != "" {
		return LookupTenantLLMByFactory(ctx, db, tenantLLMDao, tenantID, factory, modelName, modelType)
	}

	tenantLLM, err := tenantLLMDao.GetByTenantNameAndType(ctx, db, tenantID, modelName, modelType)
	if err != nil {
		return nil, "", fmt.Errorf("failed to get tenant_llm by name %s: %w", name, err)
	}
	if tenantLLM == nil || tenantLLM.LLMName == nil || *tenantLLM.LLMName == "" {
		return nil, "", fmt.Errorf("tenant_llm record not found for name %s", name)
	}
	compositeName := fmt.Sprintf("%s@%s", *tenantLLM.LLMName, tenantLLM.LLMFactory)
	return tenantLLM, compositeName, nil
}

// LookupTenantLLMByFactory looks up a TenantLLM record by tenant, factory, and model name.
func LookupTenantLLMByFactory(ctx context.Context, db *gorm.DB, tenantLLMDao *TenantLLMDAO, tenantID, factory, name string, modelType entity.ModelType) (*entity.TenantLLM, string, error) {
	tenantLLM, err := tenantLLMDao.GetByTenantFactoryAndModelName(ctx, db, tenantID, factory, name)
	if err != nil {
		return nil, "", fmt.Errorf("failed to get tenant_llm by factory %s and name %s: %w", factory, name, err)
	}
	if tenantLLM == nil || tenantLLM.LLMName == nil || *tenantLLM.LLMName == "" {
		return nil, "", fmt.Errorf("tenant_llm record not found for factory %s and name %s", factory, name)
	}
	compositeName := fmt.Sprintf("%s@%s", *tenantLLM.LLMName, tenantLLM.LLMFactory)
	return tenantLLM, compositeName, nil
}

// GetByTenantAndFactory get tenant LLM by tenant ID, model type and factory
func (dao *TenantLLMDAO) GetByTenantAndFactory(ctx context.Context, db *gorm.DB, tenantID string, modelType entity.ModelType, factory string) (*entity.TenantLLM, error) {
	var tenantLLM entity.TenantLLM
	err := db.WithContext(ctx).Where("tenant_id = ? AND mdl_type IN ? AND llm_factory = ?", tenantID, storedCapabilityNames(modelType), factory).First(&tenantLLM).Error
	if err != nil {
		return nil, err
	}
	return &tenantLLM, nil
}

// ListByTenant list all tenant LLMs for a tenant
func (dao *TenantLLMDAO) ListByTenant(ctx context.Context, db *gorm.DB, tenantID string) ([]entity.TenantLLM, error) {
	var tenantLLMs []entity.TenantLLM
	err := db.WithContext(ctx).Where("tenant_id = ?", tenantID).Find(&tenantLLMs).Error
	if err != nil {
		return nil, err
	}
	return tenantLLMs, nil
}

// GetByTenantFactoryAndModelName get tenant LLM by tenant ID, factory and model name
func (dao *TenantLLMDAO) GetByTenantFactoryAndModelName(ctx context.Context, db *gorm.DB, tenantID, factory, modelName string) (*entity.TenantLLM, error) {
	var tenantLLM entity.TenantLLM
	err := db.WithContext(ctx).Where("tenant_id = ? AND llm_factory = ? AND llm_name = ?", tenantID, factory, modelName).First(&tenantLLM).Error
	if err != nil {
		return nil, err
	}
	return &tenantLLM, nil
}

// Create create a new tenant LLM record
func (dao *TenantLLMDAO) Create(ctx context.Context, db *gorm.DB, tenantLLM *entity.TenantLLM) error {
	return db.WithContext(ctx).Create(tenantLLM).Error
}

// Update update an existing tenant LLM record
func (dao *TenantLLMDAO) Update(ctx context.Context, db *gorm.DB, tenantLLM *entity.TenantLLM) error {
	return db.WithContext(ctx).Save(tenantLLM).Error
}

// Delete delete a tenant LLM record by tenant ID, factory and model name
func (dao *TenantLLMDAO) Delete(ctx context.Context, db *gorm.DB, tenantID, factory, modelName string) error {
	return db.WithContext(ctx).Where("tenant_id = ? AND llm_factory = ? AND llm_name = ?", tenantID, factory, modelName).Delete(&entity.TenantLLM{}).Error
}

// GetMyLLMs get tenant LLMs with factory details
func (dao *TenantLLMDAO) GetMyLLMs(ctx context.Context, db *gorm.DB, tenantID string) ([]entity.MyLLM, error) {
	var myLLMs []entity.MyLLM

	err := db.WithContext(ctx).Table("t_ai_tenant_llms tl").
		Select("tl.id, tl.llm_factory, lf.logo, lf.tags, tl.mdl_type, tl.llm_name, tl.used_tokens, tl.status").
		Joins("JOIN t_ai_llm_factories lf ON tl.llm_factory = lf.name").
		Where("tl.tenant_id = ? AND tl.api_key IS NOT NULL", tenantID).
		Find(&myLLMs).Error
	if err != nil {
		return nil, err
	}
	return myLLMs, nil
}

// ListValidByTenant lists valid tenant LLMs for a tenant
func (dao *TenantLLMDAO) ListValidByTenant(ctx context.Context, db *gorm.DB, tenantID string) ([]*entity.TenantLLM, error) {
	var tenantLLMs []*entity.TenantLLM
	err := db.WithContext(ctx).Where("tenant_id = ? AND api_key IS NOT NULL AND api_key != ? AND status = ?", tenantID, "", "1").Find(&tenantLLMs).Error
	if err != nil {
		return nil, err
	}
	return tenantLLMs, nil
}

// ListAllByTenant lists all tenant LLMs for a tenant
func (dao *TenantLLMDAO) ListAllByTenant(ctx context.Context, db *gorm.DB, tenantID string) ([]*entity.TenantLLM, error) {
	var tenantLLMs []*entity.TenantLLM
	err := db.WithContext(ctx).Where("tenant_id = ?", tenantID).Find(&tenantLLMs).Error
	if err != nil {
		return nil, err
	}
	return tenantLLMs, nil
}

// InsertMany inserts multiple tenant LLM records
func (dao *TenantLLMDAO) InsertMany(ctx context.Context, db *gorm.DB, tenantLLMs []*entity.TenantLLM) error {
	if len(tenantLLMs) == 0 {
		return nil
	}
	return db.WithContext(ctx).Create(&tenantLLMs).Error
}

// DeleteByTenantID deletes all tenant LLM records by tenant ID (hard delete)
func (dao *TenantLLMDAO) DeleteByTenantID(ctx context.Context, db *gorm.DB, tenantID string) (int64, error) {
	result := db.WithContext(ctx).Unscoped().Where("tenant_id = ?", tenantID).Delete(&entity.TenantLLM{})
	return result.RowsAffected, result.Error
}

// Only a known factory suffix is part of a composite selector. An unavailable
// catalog must not silently redirect a request to a different model.
func splitModelNameAndFactory(ctx context.Context, db *gorm.DB, modelName string) (string, string, error) {
	i := strings.LastIndexByte(modelName, '@')
	if i < 0 {
		return modelName, "", nil
	}
	factory := modelName[i+1:]
	var count int64
	if err := db.WithContext(ctx).Model(&entity.LLMFactories{}).Where("name = ?", factory).Count(&count).Error; err != nil {
		return "", "", err
	}
	if count == 0 {
		return modelName, "", nil
	}
	return modelName[:i], factory, nil
}

// GetByTenantIDAndLLMName gets tenant LLM by tenant ID and LLM name
// This is used to resolve tenant_llm_id from llm_id
// It supports both simple model names and factory-prefixed names (e.g., "gpt-4@OpenAI")
//
// Parameters:
//   - tenantID: The tenant identifier
//   - llmName: The LLM model name (can include factory prefix like "OpenAI@gpt-4")
//
// Returns:
//   - *entity.TenantLLM: The tenant LLM record
//   - error: Error if not found
//
// Example:
//
//	// Simple model name
//	tenantLLM, err := dao.GetByTenantIDAndLLMName("tenant123", "gpt-4")
//
//	// Model name with factory prefix
//	tenantLLM, err := dao.GetByTenantIDAndLLMName("tenant123", "gpt-4@OpenAI")
func (dao *TenantLLMDAO) GetByTenantIDAndLLMName(ctx context.Context, db *gorm.DB, tenantID string, llmName string) (*entity.TenantLLM, error) {
	var tenantLLM entity.TenantLLM

	// Split model name and factory from the combined format
	modelName, factory, err := splitModelNameAndFactory(ctx, db, llmName)
	if err != nil {
		return nil, err
	}

	// First attempt: try to find with model name only
	err = db.WithContext(ctx).Where("tenant_id = ? AND llm_name = ?", tenantID, modelName).First(&tenantLLM).Error
	if err == nil {
		return &tenantLLM, nil
	}

	// Second attempt: if factory is specified, try with both model name and factory
	if errors.Is(err, gorm.ErrRecordNotFound) && factory != "" {
		err = db.WithContext(ctx).Where("tenant_id = ? AND llm_name = ? AND llm_factory = ?", tenantID, modelName, factory).First(&tenantLLM).Error
		if err == nil {
			return &tenantLLM, nil
		}

		// Special handling for LocalAI and HuggingFace (matching Python logic)
		// These factories append "___FactoryName" to the model name
		if errors.Is(err, gorm.ErrRecordNotFound) && (factory == "LocalAI" || factory == "HuggingFace" || factory == "OpenAI-API-Compatible") {
			specialModelName := modelName + "___" + factory
			err = db.WithContext(ctx).Where("tenant_id = ? AND llm_name = ?", tenantID, specialModelName).First(&tenantLLM).Error
			if err == nil {
				return &tenantLLM, nil
			}
		}
	}

	// Return the last error (record not found)
	return nil, err
}

// GetByTenantIDLLMNameAndFactory gets tenant LLM by tenant ID, LLM name and factory
// This is used when model name includes factory suffix (e.g., "model@factory")
//
// Parameters:
//   - tenantID: The tenant identifier
//   - llmName: The LLM model name
//   - factory: The LLM factory name
//
// Returns:
//   - *entity.TenantLLM: The tenant LLM record
//   - error: Error if not found
//
// Example:
//
//	tenantLLM, err := dao.GetByTenantIDLLMNameAndFactory("tenant123", "gpt-4", "OpenAI")
func (dao *TenantLLMDAO) GetByTenantIDLLMNameAndFactory(ctx context.Context, db *gorm.DB, tenantID, llmName, factory string) (*entity.TenantLLM, error) {
	var tenantLLM entity.TenantLLM
	err := db.WithContext(ctx).Where("tenant_id = ? AND llm_name = ? AND llm_factory = ?", tenantID, llmName, factory).First(&tenantLLM).Error
	if err != nil {
		return nil, err
	}
	return &tenantLLM, nil
}

// NumericModelName resolves the provider name of an already authorized numeric
// binding. Registration stores model@default-kind in that row. Legacy model
// names can contain a literal @, so the suffix alone cannot identify it.
func NumericModelName(ctx context.Context, db *gorm.DB, catalog *models.ProviderManager, binding *entity.TenantLLM) (string, error) {
	if binding == nil || binding.LLMName == nil {
		return "", fmt.Errorf("numeric binding has no model name")
	}
	name := *binding.LLMName
	model, instance, qualified := strings.Cut(name, "@")
	if !qualified || model == "" || binding.ModelType == nil || catalog == nil {
		return name, nil
	}
	var suffix, columns string
	if _, err := catalog.GetModelByName(binding.LLMFactory, name); err == nil {
		return name, nil
	}
	// Match the persisted type and selector written by InitializeAdminTenantModels.
	switch entity.ModelTypeFromString(*binding.ModelType) {
	case entity.ModelTypeChat:
		suffix, columns = "chat", "tenant_llm_id AS binding_id, llm_id AS selector"
	case entity.ModelTypeEmbedding:
		suffix, columns = "embedding", "tenant_embd_id AS binding_id, embd_id AS selector"
	case entity.ModelTypeRerank:
		suffix, columns = "rerank", "tenant_rerank_id AS binding_id, rerank_id AS selector"
	case entity.ModelTypeSpeech2Text:
		suffix, columns = "asr", "tenant_asr_id AS binding_id, asr_id AS selector"
	case entity.ModelTypeImage2Text:
		suffix, columns = "image2text", "tenant_img2txt_id AS binding_id, img2txt_id AS selector"
	default:
		return name, nil
	}
	if instance != "default-"+suffix {
		return name, nil
	}
	db = db.WithContext(ctx)
	var current struct {
		BindingID *string
		Selector  string
	}
	err := db.Model(&entity.Tenant{}).Select(columns).Where("id = ?", binding.TenantID).Take(&current).Error
	if errors.Is(err, gorm.ErrRecordNotFound) {
		return name, nil
	}
	if err != nil {
		return "", err
	}
	if current.BindingID != nil && *current.BindingID == fmt.Sprint(binding.ID) && current.Selector == name+"@"+binding.LLMFactory {
		return model, nil
	}
	// A historical reference can outlive a change of tenant default. Use the
	// owned registration to confirm only its name. The numeric row alone owns
	// the calling credentials, endpoint and status.
	var declarations []struct {
		TenantID, ProviderName, InstanceName, ModelName string
		ModelType                                       int
	}
	err = db.Raw(`SELECT p.tenant_id, p.provider_name, i.instance_name, m.model_name, m.model_type
		FROM tenant_model m
		JOIN tenant_model_instance i ON i.id = m.instance_id AND i.provider_id = m.provider_id
		JOIN tenant_model_provider p ON p.id = m.provider_id
		WHERE p.tenant_id = ? AND p.provider_name = ? AND i.instance_name = ?
		  AND m.model_name = ? AND (m.model_type & ?) <> 0`,
		binding.TenantID, binding.LLMFactory, instance, model, entity.ModelTypeFromString(suffix)).Scan(&declarations).Error
	if err != nil {
		return "", err
	}
	// Database collations can be case-insensitive even for provider identifiers.
	for _, row := range declarations {
		if row.TenantID == binding.TenantID && row.ProviderName == binding.LLMFactory &&
			row.InstanceName == instance && row.ModelName == model && entity.ModelType(row.ModelType).Has(entity.ModelTypeFromString(suffix)) {
			return model, nil
		}
	}
	return name, nil
}
