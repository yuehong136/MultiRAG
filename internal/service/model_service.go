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

package service

import (
	"bytes"
	"context"
	"encoding/base64"
	"encoding/binary"
	"encoding/json"
	"errors"
	"fmt"
	"image"
	"image/png"
	"maps"
	"math"
	"net"
	"net/url"
	"slices"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/entity"
	modelModule "multirag/internal/entity/models"
	"multirag/internal/utility"

	"go.uber.org/zap"
	"gorm.io/gorm"
	"gorm.io/gorm/clause"
)

func NewModelProviderService() *ModelProviderService {
	return NewModelProviderServiceWithFactory(nil)
}

// NewModelProviderServiceWithFactory uses the same SQL binding policy with a driver factory.
// A nil factory selects the built-in drivers.
func NewModelProviderServiceWithFactory(factory modelModule.DriverFactory) *ModelProviderService {
	return NewModelProviderServiceWithCatalog(dao.GetModelProviderManager(), factory)
}

// NewModelProviderServiceWithCatalog binds a catalog and request-local driver factory.
func NewModelProviderServiceWithCatalog(catalog *modelModule.ProviderManager, factory modelModule.DriverFactory) *ModelProviderService {
	return &ModelProviderService{
		providerManager:      catalog,
		driverFactory:        factory,
		modelProviderDAO:     dao.NewTenantModelProviderDAO(),
		modelInstanceDAO:     dao.NewTenantModelInstanceDAO(),
		modelDAO:             dao.NewTenantModelDAO(),
		modelGroupDAO:        dao.NewTenantModelGroupDAO(),
		modelGroupMappingDAO: dao.NewTenantModelGroupMappingDAO(),
		userTenantDAO:        dao.NewUserTenantDAO(),
	}
}

type ModelProviderService struct {
	driverFactory        modelModule.DriverFactory
	providerManager      *modelModule.ProviderManager
	modelProviderDAO     *dao.TenantModelProviderDAO
	modelInstanceDAO     *dao.TenantModelInstanceDAO
	modelDAO             *dao.TenantModelDAO
	modelGroupDAO        *dao.TenantModelGroupDAO
	modelGroupMappingDAO *dao.TenantModelGroupMappingDAO
	userTenantDAO        *dao.UserTenantDAO
}

func normalizeModelRegion(region string) string {
	region = strings.TrimSpace(region)
	if region == "" {
		return "default"
	}
	return region
}

func (m *ModelProviderService) AddModelProvider(ctx context.Context, providerName, userID string) (common.ErrorCode, error) {

	if m.providerManager == nil {
		return common.CodeServerError, errors.New("provider catalog unavailable")
	}
	catalog := m.providerManager.FindProvider(strings.TrimSpace(providerName))
	if catalog == nil {
		return common.CodeNotFound, errors.New("provider not found")
	}
	providerName = catalog.Name

	tenants, err := m.userTenantDAO.GetByUserIDAndRole(ctx, dao.DB, userID, "owner")
	if err != nil {
		return common.CodeServerError, err
	}

	if len(tenants) == 0 {
		return common.CodeNotFound, errors.New("user has no tenants")
	}

	tenantID := tenants[0].TenantID

	providerID := utility.GenerateToken()

	tenantModelProvider := &entity.TenantModelProvider{
		ID:           providerID,
		ProviderName: providerName,
		TenantID:     tenantID,
	}
	err = dao.DB.WithContext(ctx).Transaction(func(tx *gorm.DB) error {
		var tenant entity.Tenant
		if err := tx.Clauses(clause.Locking{Strength: "UPDATE"}).Where("id = ? AND status = ?", tenantID, "1").Take(&tenant).Error; err != nil {
			return err
		}
		var owner entity.UserTenant
		if err := tx.Where("tenant_id = ? AND user_id = ? AND role = ? AND status = ?", tenantID, userID, "owner", "1").Take(&owner).Error; err != nil {
			return err
		}
		var existing int64
		if err := tx.Model(&entity.TenantModelProvider{}).Where("tenant_id=? AND lower(provider_name)=?", tenantID, strings.ToLower(providerName)).Count(&existing).Error; err != nil {
			return err
		}
		if existing == 1 {
			return nil
		}
		if existing > 1 {
			return gorm.ErrDuplicatedKey
		}
		return tx.Create(tenantModelProvider).Error
	})
	if errors.Is(err, gorm.ErrDuplicatedKey) {
		return common.CodeConflict, errors.New("model provider already exists")
	}
	if errors.Is(err, gorm.ErrRecordNotFound) {
		return common.CodeNotFound, errors.New("active owned tenant unavailable")
	}
	if err != nil {
		return common.CodeServerError, fmt.Errorf("fail to create model provider: %w", err)
	}
	return common.CodeSuccess, nil
}

func (m *ModelProviderService) ListProvidersOfTenant(ctx context.Context, userID string) ([]map[string]any, common.ErrorCode, error) {
	return m.ProviderInventory(ctx, userID, false, false)
}

// ProviderInventory joins catalog capabilities with the selected tenant's
// registrations. URL and capability fields never come from instance secrets.
func (m *ModelProviderService) ProviderInventory(ctx context.Context, userID string, available, paged bool) ([]map[string]any, common.ErrorCode, error) {
	if m.providerManager == nil {
		return nil, common.CodeServerError, errors.New("provider catalog unavailable")
	}
	if available && !paged {
		providers, err := m.providerManager.ListProviders()
		if err != nil {
			return nil, common.CodeNotFound, err
		}
		for _, provider := range providers {
			delete(provider, "url_suffix")
			delete(provider, "tags")
		}
		return providers, common.CodeSuccess, nil
	}
	tenantID, err := activeOwnedModelTenant(ctx, userID)
	if err != nil {
		return nil, common.CodeNotFound, err
	}
	providers, err := m.modelProviderDAO.GetByTenantID(ctx, dao.DB, tenantID)
	if err != nil {
		return nil, common.CodeServerError, err
	}
	var configuredIDs []string
	if err := dao.DB.WithContext(ctx).Model(&entity.TenantModelProvider{}).Joins("JOIN tenant_model_instance i ON i.provider_id = tenant_model_provider.id").Where("tenant_id = ?", tenantID).Distinct("i.provider_id").Pluck("i.provider_id", &configuredIDs).Error; err != nil {
		return nil, common.CodeServerError, err
	}
	registered := map[string]entity.ModelType{}
	if paged && !available && len(configuredIDs) > 0 {
		var existing []entity.TenantModel
		if err := dao.DB.WithContext(ctx).Select("provider_id", "model_type").Distinct("provider_id", "model_type").Where("provider_id IN ?", configuredIDs).Find(&existing).Error; err != nil {
			return nil, common.CodeServerError, err
		}
		for _, model := range existing {
			registered[model.ProviderID] |= entity.ModelType(model.ModelType)
		}
	}
	variants := map[string]int{}
	for _, p := range providers {
		variants[strings.ToLower(p.ProviderName)]++
	}
	configured := map[string]bool{}
	result := make([]map[string]any, 0, len(providers))
	for _, p := range providers {
		row, err := m.providerManager.GetProviderByName(p.ProviderName)
		if err != nil {
			if !paged {
				continue
			}
			row = map[string]any{"name": p.ProviderName}
		}
		if !paged && isExcludedTenantProvider(p.ProviderName) {
			continue
		}
		// Keep historical spelling when variants coexist and an exact name
		// is necessary to select the correct registration.
		if variants[strings.ToLower(p.ProviderName)] > 1 {
			row["name"] = p.ProviderName
		}
		name := row["name"].(string)
		configured[name] = slices.Contains(configuredIDs, p.ID)
		row["id"] = p.ID
		result = append(result, row)
	}
	if available {
		result, err = m.providerManager.ListProviders()
		if err != nil {
			return nil, common.CodeNotFound, err
		}
	}
	for _, row := range result {
		name := row["name"].(string)
		row["has_instance"] = configured[name]
		if !paged {
			continue
		}
		id, _ := row["id"].(string)
		mask := registered[id]
		if catalog := m.providerManager.FindProvider(name); catalog != nil {
			if len(catalog.URL) > 0 {
				row["url"] = catalog.URL
			} else {
				delete(row, "url")
			}
			for _, model := range catalog.Models {
				if model != nil {
					mask |= entity.ModelTypeFromStrings(model.ModelTypes)
				}
			}
		}
		switch strings.ToLower(name) {
		case "openai-api-compatible":
			mask |= entity.ModelTypeChat | entity.ModelTypeImage2Text | entity.ModelTypeEmbedding | entity.ModelTypeRerank | entity.ModelTypeSpeech2Text | entity.ModelTypeTTS
		case "mineru", "paddleocr", "opendataloader", "somark":
			mask |= entity.ModelTypeOCR
		}
		capabilities := (mask &^ entity.ModelTypeDocumentParse).HumanReadable()
		if capabilities == nil {
			capabilities = []string{}
		}
		slices.Sort(capabilities)
		row["status"], row["model_types"] = "active", capabilities
		delete(row, "url_suffix")
		delete(row, "tags")
	}
	return result, common.CodeSuccess, nil
}

func (m *ModelProviderService) DeleteModelProvider(ctx context.Context, userID, providerName string) (common.ErrorCode, error) {
	return m.mutateOwnedModelResources(ctx, providerName, userID, func(tx *gorm.DB, provider *entity.TenantModelProvider) error {
		var instances []entity.TenantModelInstance
		if err := tx.Clauses(clause.Locking{Strength: "UPDATE"}).Where("provider_id = ?", provider.ID).Find(&instances).Error; err != nil {
			return err
		}
		if len(instances) > 0 {
			var models []entity.TenantModel
			if err := tx.Clauses(clause.Locking{Strength: "UPDATE"}).Where("provider_id = ?", provider.ID).Find(&models).Error; err != nil {
				return err
			}
			if err := protectDefaultModels(tx, provider.TenantID, models); err != nil {
				return err
			}
			if err := tx.Unscoped().Where("provider_id = ?", provider.ID).Delete(&entity.TenantModel{}).Error; err != nil {
				return err
			}
			if err := tx.Unscoped().Where("provider_id = ?", provider.ID).Delete(&entity.TenantModelInstance{}).Error; err != nil {
				return err
			}
		}
		return tx.Unscoped().Delete(provider).Error
	})
}

// ListSupportedModels keeps SQL ownership checks and remote discovery
// in the request's cancellation scope. No inventory result is persisted.
func (m *ModelProviderService) ListSupportedModels(ctx context.Context, providerName, instanceName, userID string) ([]map[string]interface{}, error) {
	if ctx == nil {
		return nil, errors.New("request context is required")
	}
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	if m.providerManager == nil {
		return nil, errors.New("model provider catalog is unavailable")
	}
	var tenants []*entity.UserTenant
	if err := dao.DB.WithContext(ctx).Where("user_id = ? AND role = ? AND status = ?", userID, "owner", "1").Find(&tenants).Error; err != nil {
		return nil, errors.New("fail to get tenant")
	}
	if len(tenants) == 0 {
		return nil, errors.New("user has no tenants")
	}
	var provider entity.TenantModelProvider
	if err := dao.LookupTenantProvider(dao.DB.WithContext(ctx), tenants[0].TenantID, providerName, &provider); err != nil {
		return nil, err
	}
	var instance entity.TenantModelInstance
	if err := dao.LookupModelInstance(dao.DB.WithContext(ctx), provider.ID, instanceName, &instance); err != nil {
		return nil, err
	}
	providerInfo := m.providerManager.FindProvider(provider.ProviderName)
	if providerInfo == nil {
		return nil, fmt.Errorf("provider %s not found", providerName)
	}
	driver, apiConfig, err := instanceModelDriver(providerInfo, &instance, m.driverFactory)
	if err != nil {
		return nil, err
	}
	apiConfig.Context = ctx
	apiConfig.Catalog = m.providerManager
	modelList, err := driver.ListModels(ctx, apiConfig)
	if err != nil {
		return nil, err
	}
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	result := make([]map[string]interface{}, 0, len(modelList))
	for _, model := range modelList {
		result = append(result, map[string]interface{}{
			"name":          model.Name,
			"max_dimension": model.MaxDimension,
			"dimensions":    model.Dimensions,
			"max_tokens":    model.MaxTokens,
			"model_types":   model.ModelTypes,
			"thinking":      model.Thinking,
			"tools":         model.Tools,
		})
	}
	return result, nil
}

func (m *ModelProviderService) CreateProviderInstance(ctx context.Context, providerName, instanceName, apiKey, userID, region string, baseURLs ...string) (common.ErrorCode, error) {
	change := InstanceChange{Name: &instanceName, Key: &apiKey, Region: &region}
	if len(baseURLs) > 0 {
		change.BaseURL = &baseURLs[0]
	}
	_, code, err := m.SaveInstance(ctx, userID, providerName, "", change)
	return code, err
}

func (m *ModelProviderService) ListProviderInstances(ctx context.Context, providerName, userID string) ([]map[string]interface{}, common.ErrorCode, error) {

	// Get tenant ID from user
	tenants, err := m.userTenantDAO.GetByUserIDAndRole(ctx, dao.DB, userID, "owner")
	if err != nil {
		return nil, common.CodeServerError, err
	}

	if len(tenants) == 0 {
		return nil, common.CodeNotFound, errors.New("user has no tenants")
	}

	tenantID := tenants[0].TenantID

	// Check if provider exists
	provider, err := m.modelProviderDAO.GetByTenantSelector(ctx, dao.DB, tenantID, providerName)
	if err != nil {
		return nil, common.CodeServerError, err
	}

	// Check if provider exists
	instances, err := m.modelInstanceDAO.GetAllInstancesByProviderID(ctx, dao.DB, provider.ID)
	if err != nil {
		return nil, common.CodeServerError, err
	}

	result := make([]map[string]any, 0, len(instances))
	for _, instance := range instances {
		item, err := instanceProjection(provider, instance)
		if err != nil {
			return nil, common.CodeServerError, err
		}
		result = append(result, item)
	}
	return result, common.CodeSuccess, nil
}

// instanceProjection is shared by creation, rename and subsequent reads.
// Only expose the supported transport fields, never raw saved configuration.
// Only field names explicitly approved for this provider can leave the
// credential envelope. Account identifiers and tokens stay server-side.
var instanceFields = map[string][]string{
	"minimax":        {"group_id"},
	"azure-openai":   {"api_version"},
	"openrouter":     {"provider_order"},
	"fish audio":     {"fish_audio_refid"},
	"xunfei spark":   {"spark_app_id"},
	"mineru":         {"mineru_apiserver", "mineru_output_dir", "mineru_backend", "mineru_server_url"},
	"paddleocr":      {"paddleocr_base_url", "paddleocr_api_url", "paddleocr_algorithm"},
	"opendataloader": {"opendataloader_apiserver", "opendataloader_timeout"},
}

var instanceIndicators = map[string]struct{ field, flag string }{
	"google cloud":   {"google_project_id", "has_project"},
	"tencent cloud":  {"TencentCloud_sid", "has_secret_id"},
	"baiduyiyan":     {"yiyan_ak", "has_access_id"},
	"xunfei spark":   {"spark_api_key", "has_speech_credentials"},
	"paddleocr":      {"paddleocr_access_token", "has_token"},
	"opendataloader": {"opendataloader_api_key", "has_token"},
}

func instanceSettings(provider, credential string) map[string]any {
	provider = strings.ToLower(strings.TrimSpace(provider))
	fields, indicator := instanceFields[provider], instanceIndicators[provider]
	if len(fields) == 0 && indicator.field == "" {
		return nil
	}
	var values map[string]any
	if json.Unmarshal([]byte(credential), &values) != nil {
		return nil
	}
	if nested, ok := values["api_key"].(map[string]any); ok {
		values = nested
	}
	lookup := func(field string) any {
		if value, present := values[field]; present {
			return value
		}
		return values[strings.ToUpper(field)]
	}
	result := make(map[string]any)
	for _, field := range fields {
		value := lookup(field)
		text, _ := value.(string)
		if order, ok := value.([]any); ok && field == "provider_order" {
			items := make([]string, 0, len(order))
			for _, item := range order {
				name, ok := item.(string)
				if !ok {
					items = nil
					break
				}
				items = append(items, name)
			}
			text = strings.Join(items, ",")
		}
		if seconds, ok := value.(float64); ok && field == "opendataloader_timeout" && math.Trunc(seconds) == seconds {
			text = strconv.FormatFloat(seconds, 'f', -1, 64)
		}
		if strings.TrimSpace(text) == "" || len([]rune(text)) > 2048 || strings.IndexFunc(text, func(r rune) bool { return r < 32 }) >= 0 {
			continue
		}
		if strings.HasSuffix(field, "_url") || strings.HasSuffix(field, "_apiserver") {
			endpoint, err := url.Parse(text)
			if err != nil || (endpoint.Scheme != "http" && endpoint.Scheme != "https") || endpoint.Hostname() == "" || endpoint.User != nil || endpoint.RawQuery != "" || endpoint.Fragment != "" || strings.Contains(text, "\\") {
				continue
			}
		}
		result[field] = strings.TrimSpace(text)
	}
	if provider == "mineru" {
		switch strings.ToLower(fmt.Sprint(values["mineru_delete_output"])) {
		case "1", "true":
			result["mineru_delete_output"] = true
		case "0", "false":
			result["mineru_delete_output"] = false
		}
	}
	if indicator.field != "" {
		if private, ok := lookup(indicator.field).(string); ok && strings.TrimSpace(private) != "" {
			result[indicator.flag] = true
		}
	}
	return result
}

func instanceProjection(provider *entity.TenantModelProvider, instance *entity.TenantModelInstance) (map[string]any, error) {
	extra, err := decodeProviderInstanceExtra(instance.Extra)
	if err != nil {
		return nil, err
	}
	safe, err := json.Marshal(extra)
	if err != nil {
		return nil, err
	}
	row := map[string]any{
		"id": instance.ID, "instance_name": instance.InstanceName,
		"provider_id": provider.ID, "provider_name": provider.ProviderName,
		"has_api_key": instance.APIKey != "", "status": instance.Status,
		"region": extra.Region, "base_url": extra.BaseURL, "extra": string(safe),
	}
	if settings := instanceSettings(provider.ProviderName, instance.APIKey); len(settings) > 0 {
		row["provider_settings"] = settings
	}
	return row, nil
}

func (m *ModelProviderService) ShowProviderInstance(ctx context.Context, providerName, instanceName, userID string) (map[string]interface{}, common.ErrorCode, error) {

	// Get tenant ID from user
	tenants, err := m.userTenantDAO.GetByUserIDAndRole(ctx, dao.DB, userID, "owner")
	if err != nil {
		return nil, common.CodeServerError, err
	}

	if len(tenants) == 0 {
		return nil, common.CodeNotFound, errors.New("user has no tenants")
	}

	tenantID := tenants[0].TenantID

	// Check if provider exists
	provider, err := m.modelProviderDAO.GetByTenantSelector(ctx, dao.DB, tenantID, providerName)
	if err != nil {
		return nil, common.CodeServerError, err
	}

	instance, err := m.modelInstanceDAO.GetByProviderSelector(ctx, dao.DB, provider.ID, instanceName)
	if err != nil {
		return nil, common.CodeServerError, err
	}
	result, err := instanceProjection(provider, instance)
	if err != nil {
		return nil, common.CodeServerError, err
	}
	return result, common.CodeSuccess, nil
}

func (m *ModelProviderService) ShowInstanceBalance(ctx context.Context, providerName, instanceName, userID string) (map[string]interface{}, common.ErrorCode, error) {
	if err := ctx.Err(); err != nil {
		return nil, common.CodeServerError, err
	}

	// Get tenant ID from user
	tenants, err := m.userTenantDAO.GetByUserIDAndRole(ctx, dao.DB, userID, "owner")
	if err != nil {
		return nil, common.CodeServerError, err
	}

	if len(tenants) == 0 {
		return nil, common.CodeNotFound, errors.New("user has no tenants")
	}

	tenantID := tenants[0].TenantID

	// Check if provider exists
	provider, err := m.modelProviderDAO.GetByTenantSelector(ctx, dao.DB, tenantID, providerName)
	if err != nil {
		return nil, common.CodeServerError, err
	}

	instance, err := m.modelInstanceDAO.GetByProviderSelector(ctx, dao.DB, provider.ID, instanceName)
	if err != nil {
		return nil, common.CodeServerError, err
	}

	providerInfo := m.providerManager.FindProvider(provider.ProviderName)
	if providerInfo == nil {
		return nil, common.CodeServerError, fmt.Errorf("provider %s not found", providerName)
	}

	driver, apiConfig, err := instanceModelDriver(providerInfo, instance, m.driverFactory)
	if err != nil {
		return nil, common.CodeDataError, err
	}
	apiConfig.Context = ctx
	result, err := driver.Balance(ctx, apiConfig)
	if err != nil {
		return nil, common.CodeServerError, err
	}
	return result, common.CodeSuccess, nil
}

// ModelVerification reports only public identity and a bounded failure category.
type ModelVerification struct {
	ModelName string `json:"model_name"`
	ModelType string `json:"model_type"`
	Verified  bool   `json:"verified"`
	Attempted bool   `json:"attempted"`
	Reason    string `json:"reason,omitempty"`
}

type ProviderVerification struct {
	ModelVerification
	Results []ModelVerification `json:"results"`
}

// CheckInstanceConnection never sends a saved credential to a supplied endpoint.
// Release all read transactions before making a provider call.
func (m *ModelProviderService) CheckInstanceConnection(ctx context.Context, providerName, instanceName, userID, modelID string, req CheckConnectionRequest) (*ProviderVerification, common.ErrorCode, error) {
	tenantID, err := activeOwnedModelTenant(ctx, userID)
	if err != nil {
		return nil, common.CodeForbidden, errors.New("No authorization.")
	}
	db := dao.DB.WithContext(ctx)
	var provider entity.TenantModelProvider
	var instance entity.TenantModelInstance
	if dao.LookupTenantProvider(db, tenantID, providerName, &provider) != nil ||
		dao.LookupModelInstance(db, provider.ID, instanceName, &instance) != nil || instance.Status != "active" ||
		req.InstanceID != "" && instance.ID != req.InstanceID {
		return nil, common.CodeNotFound, errors.New("Provider instance not found.")
	}
	if m.providerManager == nil {
		return nil, common.CodeServerError, errors.New("Provider catalog unavailable.")
	}
	def := m.providerManager.FindProvider(provider.ProviderName)
	if def == nil {
		return nil, common.CodeNotFound, errors.New("Provider not found.")
	}
	extra, err := decodeProviderInstanceExtra(instance.Extra)
	if err != nil || req.APIKey != nil && strings.TrimSpace(*req.APIKey) != instance.APIKey || req.BaseURL != "" && req.BaseURL != extra.BaseURL || req.Region != "" && normalizeModelRegion(req.Region) != normalizeModelRegion(extra.Region) {
		return nil, common.CodeArgumentError, errInvalidModelChange
	}
	driver, config, err := instanceModelDriver(def, &instance, m.driverFactory)
	if err != nil {
		return nil, common.CodeDataError, errInvalidModelChange
	}
	if req.ConnectionOnly {
		if modelID != "" || req.ModelIDs != nil || req.ModelInfo != nil || req.CustomModels != nil || req.CustomModel != nil {
			return nil, common.CodeArgumentError, errInvalidModelChange
		}
		code, err := checkWithoutInference(ctx, config, driver)
		return nil, code, err
	}
	if req.ModelIDs != nil || req.CustomModels != nil || req.CustomModel != nil || req.ModelInfo != nil && (len(req.ModelInfo) == 0 || len(req.ModelInfo) > 100 || modelID != "") {
		return nil, common.CodeArgumentError, errInvalidModelChange
	}
	query := db.Where("provider_id=? AND instance_id=? AND status=?", provider.ID, instance.ID, "active")
	if modelID != "" {
		if !modelModule.IsRegisteredModelID(modelID) {
			return nil, common.CodeArgumentError, errInvalidModelChange
		}
		query = query.Where("id=?", modelID)
	}
	if len(req.ModelInfo) > 0 {
		names := make([]string, 0, len(req.ModelInfo))
		for _, item := range req.ModelInfo {
			names = append(names, item.Name)
		}
		query = query.Where("model_name IN ?", names)
	} else {
		query = query.Where("model_type <> 0").Order("create_time, id").Limit(1)
	}
	var saved []entity.TenantModel
	if err := query.Find(&saved).Error; err != nil || len(saved) == 0 || len(req.ModelInfo) > 0 && len(saved) != len(req.ModelInfo) {
		return nil, common.CodeNotFound, errors.New("Model not found.")
	}
	rows := make(map[string]entity.TenantModel, len(saved))
	for _, row := range saved {
		rows[row.ModelName] = row
	}
	entries := slices.Clone(req.ModelInfo)
	if entries == nil {
		entries = []InstanceModelInfo{{Name: saved[0].ModelName}}
	}
	for i, entry := range entries {
		row, ok := rows[entry.Name]
		kinds, err := storedModelTypes(&row)
		if !ok || err != nil {
			return nil, common.CodeDataError, errInvalidModelChange
		}
		if len(entry.Types) > 0 {
			selected, err := normalizeCustomModelTypes("", entry.Types)
			if err != nil || !entity.ModelType(row.ModelType).Has(entity.ModelTypeFromStrings(selected)) || int(entity.ModelTypeFromStrings(selected))&^row.ModelType != 0 {
				return nil, common.CodeArgumentError, errInvalidModelChange
			}
			kinds = selected
		}
		entries[i] = InstanceModelInfo{Name: row.ModelName, Types: kinds, MaxTokens: new(int)}
	}
	report, code, probeErr := verifyProviderModel(ctx, driver, config, def.Name, entries)
	if err := ctx.Err(); err != nil {
		return nil, common.CodeServerError, err
	}
	if report == nil {
		return nil, code, probeErr
	}
	if err := m.updateModelVerifyResults(ctx, userID, provider, instance, rows, report.Results); err != nil {
		return nil, common.CodeConflict, errors.New("Model registration changed during verification.")
	}
	return report, code, probeErr
}

func (m *ModelProviderService) updateModelVerifyResults(ctx context.Context, userID string, provider entity.TenantModelProvider, instance entity.TenantModelInstance, rows map[string]entity.TenantModel, results []ModelVerification) error {
	_, err := m.mutateOwnedModelResources(ctx, provider.ID, userID, func(tx *gorm.DB, current *entity.TenantModelProvider) error {
		if current.ID != provider.ID || current.TenantID != provider.TenantID || current.ProviderName != provider.ProviderName {
			return errModelSelectorMismatch
		}
		var live entity.TenantModelInstance
		if err := tx.Clauses(clause.Locking{Strength: "UPDATE"}).Where("id=? AND provider_id=? AND status=?", instance.ID, provider.ID, "active").Take(&live).Error; err != nil {
			return err
		}
		if live.InstanceName != instance.InstanceName || live.APIKey != instance.APIKey || live.Extra != instance.Extra {
			return errModelSelectorMismatch
		}
		for _, result := range results {
			if !result.Attempted {
				continue
			}
			prev, ok := rows[result.ModelName]
			if !ok {
				return errModelSelectorMismatch
			}
			var model entity.TenantModel
			if err := tx.Clauses(clause.Locking{Strength: "UPDATE"}).Where("id=? AND provider_id=? AND instance_id=? AND status=?", prev.ID, current.ID, live.ID, "active").Take(&model).Error; err != nil {
				return err
			}
			if model.ModelName != prev.ModelName || model.ModelType != prev.ModelType || model.Extra != prev.Extra {
				return errModelSelectorMismatch
			}
			extra := map[string]json.RawMessage{}
			if model.Extra != "" && (json.Unmarshal([]byte(model.Extra), &extra) != nil || extra == nil) {
				return errInvalidModelChange
			}
			if extra["max_tokens"] == nil {
				limit := 0
				if preset := m.providerManager.FindModel(m.providerManager.FindProvider(provider.ProviderName), model.ModelName); preset != nil {
					limit = preset.MaxTokens
				}
				extra["max_tokens"] = json.RawMessage(strconv.Itoa(limit))
			}
			extra["verify"] = json.RawMessage(`"fail"`)
			if result.Verified {
				extra["verify"] = json.RawMessage(`"success"`)
			}
			raw, err := json.Marshal(extra)
			if err != nil {
				return err
			}
			if err := tx.Model(&model).Update("extra", string(raw)).Error; err != nil {
				return err
			}
		}
		return ctx.Err()
	})
	return err
}

// firstProbeModel skips unusable discovery rows before a single implicit probe.
// Once a request has been sent, its failure is final for this verification.
func firstProbeModel(provider string, remote []modelModule.ListModelResponse) (InstanceModelInfo, bool) {
	for _, row := range remote {
		name := strings.TrimSpace(row.Name)
		if name == "" || len(name) > 128 || strings.Contains(name, "@") {
			continue
		}
		kinds := row.ModelTypes
		if len(kinds) == 0 {
			kinds = modelModule.InferCompatibleModelTypes(name)
		}
		for _, kind := range kinds {
			typ, err := normalizeCustomModelType(strings.TrimSpace(kind))
			if err != nil || strings.EqualFold(provider, "FunASR") && typ != entity.ModelTypeSpeech2Text {
				continue
			}
			return InstanceModelInfo{Name: name, Types: []string{typ.String()}, MaxTokens: new(int)}, true
		}
	}
	return InstanceModelInfo{}, false
}

// verifyProviderModel uses at most four workers within one deadline. Every
// model has its own result, even when its capability has already succeeded.
func verifyProviderModel(ctx context.Context, driver modelModule.ModelDriver, api *modelModule.APIConfig, provider string, entries []InstanceModelInfo) (*ProviderVerification, common.ErrorCode, error) {
	if err := ctx.Err(); err != nil {
		return nil, common.CodeServerError, err
	}
	probe, cancel := context.WithTimeout(ctx, 25*time.Second)
	defer cancel()
	if entries == nil {
		scoped := *api
		scoped.Context = probe
		remote, err := driver.ListModels(probe, &scoped)
		if err := ctx.Err(); err != nil {
			return nil, common.CodeServerError, err
		}
		if err != nil {
			// Discovery errors can contain credentials, query strings and raw
			// provider responses. Only emit a bounded failure classification.
			kind := "provider"
			switch {
			case errors.Is(err, context.DeadlineExceeded):
				kind = "timeout"
			case errors.Is(err, context.Canceled):
				kind = "canceled"
			}
			common.Warn("Failed to list remote models", zap.String("reason", kind))
		}
		if err != nil || len(remote) == 0 {
			return nil, common.CodeDataError, errors.New("No available model to verify.")
		}
		entry, ok := firstProbeModel(provider, remote)
		if !ok {
			return nil, common.CodeDataError, errors.New("No available model to verify.")
		}
		entries = []InstanceModelInfo{entry}
	}
	if len(entries) == 0 || (&InstanceChange{Models: entries}).validate(false) != nil {
		return nil, common.CodeArgumentError, errInvalidModelChange
	}
	report := &ProviderVerification{Results: make([]ModelVerification, len(entries))}
	for i, entry := range entries {
		if strings.EqualFold(provider, "FunASR") && (len(entry.Types) != 1 || entry.Types[0] != "speech2text") {
			return nil, common.CodeArgumentError, errInvalidModelChange
		}
		report.Results[i] = ModelVerification{ModelName: entry.Name, ModelType: entry.Types[0], Reason: "timeout"}
	}
	var next atomic.Int32
	var group sync.WaitGroup
	for range min(4, len(entries)) {
		group.Go(func() {
			for probe.Err() == nil {
				i := int(next.Add(1)) - 1
				if i >= len(entries) {
					return
				}
				row := &report.Results[i]
				row.Attempted = true
				config := *api
				config.Context, config.ModelName = probe, row.ModelName
				err := verifyModelCapability(probe, driver, &config, row.ModelType)
				if probe.Err() != nil {
					continue
				}
				var transport net.Error
				switch {
				case err == nil:
					row.Verified = true
					row.Reason = ""
				case errors.Is(err, modelModule.ErrUnsupportedCapability):
					row.Reason = "unavailable"
				case errors.Is(err, context.DeadlineExceeded):
					row.Reason = "timeout"
				case errors.As(err, &transport):
					row.Reason = "network"
					if transport.Timeout() {
						row.Reason = "timeout"
					}
				case errors.Is(err, errEmptyProbe):
					row.Reason = "empty"
				default:
					row.Reason = "failed"
				}
			}
		})
	}
	group.Wait()
	if err := ctx.Err(); err != nil {
		return nil, common.CodeServerError, err
	}
	for _, row := range report.Results {
		if row.Verified {
			report.ModelVerification = row
			return report, common.CodeSuccess, nil
		}
	}
	if probe.Err() != nil {
		return report, common.CodeDataError, errors.New("Provider connection verification timed out")
	}
	return report, common.CodeDataError, errors.New("Provider connection verification failed")
}

var errEmptyProbe = errors.New("no usable model response")

func verifyModelCapability(ctx context.Context, driver modelModule.ModelDriver, api *modelModule.APIConfig, kind string) error {
	name := api.ModelName
	switch kind {
	case "chat", "image2text":
		var prompt any = "Hi"
		vision, thinking, limit := kind == "image2text", false, 16
		if vision {
			prompt = []map[string]any{{"type": "text", "text": "Describe this image."}, {"type": "image_url", "image_url": map[string]any{"url": "data:image/png;base64," + base64.StdEncoding.EncodeToString(minimalPNG())}}}
		}
		response, err := driver.ChatWithMessages(ctx, name, []modelModule.Message{{Role: "user", Content: prompt}}, api, &modelModule.ChatConfig{MaxTokens: &limit, Vision: &vision, Thinking: &thinking}, nil)
		if err != nil {
			return err
		}
		if response == nil || response.Answer == nil || strings.TrimSpace(*response.Answer) == "" || strings.Contains(*response.Answer, "**ERROR**") {
			return errEmptyProbe
		}
	case "embedding":
		vectors, err := driver.Embed(ctx, &name, []string{"test"}, api, &modelModule.EmbeddingConfig{}, nil)
		if err != nil {
			return err
		}
		if len(vectors) != 1 || vectors[0].Index != 0 || len(vectors[0].Embedding) == 0 {
			return errEmptyProbe
		}
		for _, v := range vectors[0].Embedding {
			if math.IsNaN(v) || math.IsInf(v, 0) {
				return errEmptyProbe
			}
		}
	case "rerank":
		response, err := driver.Rerank(ctx, &name, "test", []string{"test"}, api, &modelModule.RerankConfig{TopN: 1}, nil)
		if err != nil {
			return err
		}
		if response == nil || len(response.Data) != 1 || response.Data[0].Index != 0 || math.IsNaN(response.Data[0].RelevanceScore) || math.IsInf(response.Data[0].RelevanceScore, 0) {
			return errEmptyProbe
		}
	case "tts":
		tts, ok := driver.(modelModule.TTSDriver)
		if !ok {
			return modelModule.ErrUnsupportedCapability
		}
		input, options := "hello", &modelModule.TTSConfig{}
		// The OpenAI and Groq drivers require an explicit voice; keep the
		// provider defaults for all drivers that can choose one themselves.
		switch driver.(type) {
		case *modelModule.OpenAIModel:
			options.Voice = "alloy"
		case *modelModule.GroqModel:
			options.Voice, options.Format = "troy", "wav"
			if name == "canopylabs/orpheus-arabic-saudi" {
				input, options.Voice = "مرحبا", "noura"
			}
		}
		speech, err := tts.AudioSpeech(ctx, &name, input, api, options, nil)
		if err != nil {
			return err
		}
		if modelModule.ValidateTTSResponse(speech) != nil {
			return errEmptyProbe
		}
	case "speech2text":
		return verifyASRModel(ctx, driver, name, api)
	case "ocr":
		if _, ok := driver.(*modelModule.MistralOCRModel); ok {
			return driver.CheckConnection(ctx, api)
		}
		return verifyOCRModel(ctx, driver, name, api)
	case "doc_parse":
		return driver.CheckConnection(ctx, api)
	default:
		return modelModule.ErrUnsupportedCapability
	}
	return nil
}

func verifyASRModel(ctx context.Context, driver modelModule.ModelDriver, name string, api *modelModule.APIConfig) error {
	asr, ok := driver.(modelModule.ASRDriver)
	if !ok {
		return modelModule.ErrUnsupportedCapability
	}
	response, err := asr.TranscribeAudio(ctx, &name, generateTestWAV(), api, &modelModule.ASRConfig{Format: "wav"}, nil)
	if err != nil {
		return err
	}
	// A silent recording may legitimately produce an empty string.
	if modelModule.ValidateASRResponse(response) != nil || strings.Contains(*response.Text, "**ERROR**") {
		return errEmptyProbe
	}
	return nil
}

func verifyOCRModel(ctx context.Context, driver modelModule.ModelDriver, name string, api *modelModule.APIConfig) error {
	ocr, ok := driver.(modelModule.OCRDriver)
	if !ok {
		return modelModule.ErrUnsupportedCapability
	}
	response, err := ocr.OCRFile(ctx, &name, minimalPNG(), api, &modelModule.OCRConfig{}, nil)
	if err != nil {
		return err
	}
	if modelModule.ValidateOCRResponse(response) != nil || strings.Contains(*response.Text, "**ERROR**") {
		return errEmptyProbe
	}
	return nil
}

// A one-pixel image needs no file or temporary object.
func minimalPNG() []byte {
	var out bytes.Buffer
	_ = png.Encode(&out, image.NewGray(image.Rect(0, 0, 1, 1)))
	return out.Bytes()
}

// generateTestWAV creates a minimal silent WAV (16-bit mono PCM, 0.5 second,
// 16000 Hz sample rate) as a byte slice. Mirrors Python
// sequence2txt_model.py's _generate_test_wav: pure stdlib, no dependencies.
func generateTestWAV() []byte {
	const (
		sampleRate      = 16000
		durationSeconds = 0.5
		numChannels     = 1
		bitsPerSample   = 16
	)
	numSamples := int(sampleRate * durationSeconds)
	dataSize := numSamples * numChannels * (bitsPerSample / 8)

	var buf []byte

	// RIFF header
	buf = append(buf, []byte("RIFF")...)
	buf = binary.LittleEndian.AppendUint32(buf, uint32(36+dataSize))
	buf = append(buf, []byte("WAVE")...)

	// fmt sub-chunk
	buf = append(buf, []byte("fmt ")...)
	buf = binary.LittleEndian.AppendUint32(buf, 16)                  // sub-chunk size
	buf = binary.LittleEndian.AppendUint16(buf, 1)                   // PCM
	buf = binary.LittleEndian.AppendUint16(buf, uint16(numChannels)) // mono
	buf = binary.LittleEndian.AppendUint32(buf, uint32(sampleRate))
	buf = binary.LittleEndian.AppendUint32(buf, uint32(sampleRate*numChannels*bitsPerSample/8)) // byte rate
	buf = binary.LittleEndian.AppendUint16(buf, uint16(numChannels*bitsPerSample/8))            // block align
	buf = binary.LittleEndian.AppendUint16(buf, uint16(bitsPerSample))

	// data sub-chunk
	buf = append(buf, []byte("data")...)
	buf = binary.LittleEndian.AppendUint32(buf, uint32(dataSize))
	buf = append(buf, make([]byte, dataSize)...) // silence

	return buf
}

var errDuplicateInstance = errors.New("instance name already exists")
var errInvalidModelChange = errors.New("invalid model changes")

// A nil key preserves the credential. An explicit empty key is valid for local providers.
func (m *ModelProviderService) AlterProviderInstance(ctx context.Context, userID, providerName, instanceName, newInstanceName string, apiKey *string) (common.ErrorCode, error) {
	if instanceName == "" || (newInstanceName == "" && apiKey == nil) {
		return common.CodeBadRequest, errInvalidModelChange
	}
	change := InstanceChange{Key: apiKey}
	if newInstanceName != "" {
		change.Name = &newInstanceName
	}
	_, code, err := m.SaveInstance(ctx, userID, providerName, instanceName, change)
	return code, err
}

// Model rows reference the stable instance ID. Only composite tenant defaults need rewriting.
func renameInstanceDefaults(tx *gorm.DB, provider *entity.TenantModelProvider, oldName, newName string) error {
	var tenant entity.Tenant
	if err := tx.Where("id = ?", provider.TenantID).First(&tenant).Error; err != nil {
		return err
	}
	changes := map[string]any{}
	for column, selector := range map[string]string{"llm_id": tenant.LLMID, "embd_id": tenant.EmbdID, "asr_id": tenant.ASRID, "img2txt_id": tenant.Img2TxtID, "tts_id": optionalModelSelector(tenant.TTSID), "rerank_id": tenant.RerankID, "ocr_id": optionalModelSelector(tenant.OCRID)} {
		model, instance, name, err := splitModelInstance(selector)
		if err == nil && instance == oldName && name == provider.ProviderName {
			changes[column] = model + "@" + newName + "@" + name
		}
	}
	if len(changes) == 0 {
		return nil
	}
	result := tx.Model(&tenant).Updates(changes)
	if result.Error == nil && result.RowsAffected != 1 {
		return gorm.ErrRecordNotFound
	}
	return result.Error
}

// Resolve all requested IDs and names before deleting anything. Lock in
// deterministic order and collapse aliases pointing to the same instance.
func instancesForDeletion(tx *gorm.DB, providerID string, selectors []string) ([]entity.TenantModelInstance, error) {
	var candidates []entity.TenantModelInstance
	if err := tx.Clauses(clause.Locking{Strength: "UPDATE"}).Select("id", "instance_name").
		Where("provider_id = ? AND (id IN ? OR instance_name IN ?)", providerID, selectors, selectors).
		Order("id").Find(&candidates).Error; err != nil {
		return nil, err
	}
	bySelector := make(map[string]string, len(candidates)*2)
	for _, instance := range candidates {
		bySelector[instance.InstanceName] = instance.ID
	}
	for _, instance := range candidates {
		bySelector[instance.ID] = instance.ID
	}
	selected := make(map[string]bool, len(selectors))
	var missing []string
	for _, selector := range selectors {
		id, found := bySelector[selector]
		if !found {
			missing = append(missing, selector)
			continue
		}
		selected[id] = true
	}
	if len(missing) > 0 {
		return nil, fmt.Errorf("provider instances %q: %w", missing, gorm.ErrRecordNotFound)
	}
	return slices.DeleteFunc(candidates, func(item entity.TenantModelInstance) bool { return !selected[item.ID] }), nil
}

func (m *ModelProviderService) DropProviderInstances(ctx context.Context, providerName, userID string, instances []string) (common.ErrorCode, error) {
	if len(instances) == 0 {
		return common.CodeBadRequest, errors.New("instances is required")
	}
	names, err := deletionNames(instances)
	if err != nil {
		return common.CodeBadRequest, err
	}
	return m.mutateOwnedModelResources(ctx, providerName, userID, func(tx *gorm.DB, provider *entity.TenantModelProvider) error {
		instances, err := instancesForDeletion(tx, provider.ID, names)
		if err != nil {
			return err
		}
		for _, instance := range instances {
			var models []entity.TenantModel
			if err := tx.Clauses(clause.Locking{Strength: "UPDATE"}).Where("provider_id = ? AND instance_id = ?", provider.ID, instance.ID).Find(&models).Error; err != nil {
				return err
			}
			if err := protectDefaultModels(tx, provider.TenantID, models); err != nil {
				return err
			}
			if err := tx.Unscoped().Where("provider_id = ? AND instance_id = ?", provider.ID, instance.ID).Delete(&entity.TenantModel{}).Error; err != nil {
				return err
			}
			result := tx.Unscoped().Where("provider_id = ? AND id = ?", provider.ID, instance.ID).Delete(&entity.TenantModelInstance{})
			if result.Error != nil {
				return result.Error
			}
			if result.RowsAffected != 1 {
				return gorm.ErrRecordNotFound
			}
		}
		return nil
	})
}

func (m *ModelProviderService) DropInstanceModels(ctx context.Context, providerName, instanceName, userID string, modelIDs, models []string) (common.ErrorCode, error) {
	if strings.TrimSpace(instanceName) == "" || len(modelIDs)+len(models) == 0 {
		return common.CodeBadRequest, errors.New("instance and model_ids or models are required")
	}
	ids, names := slices.Clone(modelIDs), slices.Clone(models)
	for _, selectors := range [][]string{ids, names} {
		for i, selector := range selectors {
			selectors[i] = strings.TrimSpace(selector)
			if selectors[i] == "" {
				return common.CodeBadRequest, errors.New("model selectors cannot be empty")
			}
		}
	}
	return m.mutateOwnedModelResources(ctx, providerName, userID, func(tx *gorm.DB, provider *entity.TenantModelProvider) error {
		lock := clause.Locking{Strength: "UPDATE"}
		var instance entity.TenantModelInstance
		if err := dao.LookupModelInstance(tx.Clauses(lock), provider.ID, instanceName, &instance); err != nil {
			return err
		}
		var rows []entity.TenantModel
		err := tx.Clauses(lock).Where("provider_id = ? AND instance_id = ?", provider.ID, instance.ID).
			Where("(id IN ? OR model_name IN ?)", ids, names).Order("id").Find(&rows).Error
		if err != nil {
			return err
		}
		foundIDs, foundNames := map[string]bool{}, map[string]bool{}
		for _, row := range rows {
			foundIDs[row.ID], foundNames[row.ModelName] = true, true
		}
		for _, id := range ids {
			if !foundIDs[id] {
				return fmt.Errorf("model ID %q: %w", id, gorm.ErrRecordNotFound)
			}
		}
		for _, name := range names {
			if !foundNames[name] {
				return fmt.Errorf("model %q: %w", name, gorm.ErrRecordNotFound)
			}
		}
		if err := protectDefaultModels(tx, provider.TenantID, rows); err != nil {
			return err
		}
		for _, row := range rows {
			// A missing override enables a catalog model for name-based inference.
			if row.Status != "active" {
				if m.providerManager == nil {
					return errors.New("provider catalog unavailable")
				}
				if _, err := m.providerManager.GetModelByName(provider.ProviderName, row.ModelName); err == nil {
					return errCatalogModelDeletion
				}
			}
			count, err := m.modelDAO.DeleteByModelIDAndProviderIDAndInstanceID(ctx, tx, row.ID, provider.ID, instance.ID)
			if err != nil {
				return err
			}
			if count != 1 {
				return gorm.ErrRecordNotFound
			}
		}
		return nil
	})
}

func (m *ModelProviderService) ListInstanceModels(ctx context.Context, providerName, instanceName, userID string) ([]map[string]interface{}, error) {
	// Get tenant ID from user
	tenants, err := m.userTenantDAO.GetByUserIDAndRole(ctx, dao.DB, userID, "owner")
	if err != nil {
		return nil, err
	}

	if len(tenants) == 0 {
		return nil, errors.New("user has no tenants")
	}

	tenantID := tenants[0].TenantID

	// Check if provider exists
	provider, err := m.modelProviderDAO.GetByTenantSelector(ctx, dao.DB, tenantID, providerName)
	if err != nil {
		return nil, err
	}

	// Get instance
	instance, err := m.modelInstanceDAO.GetByProviderSelector(ctx, dao.DB, provider.ID, instanceName)
	if err != nil {
		return nil, err
	}

	var tenant entity.Tenant
	if err := dao.DB.WithContext(ctx).Where("id = ? AND status = ?", tenantID, "1").Take(&tenant).Error; err != nil {
		return nil, err
	}
	// A catalog describes supported models, not what a tenant registered.
	if err := m.repairMissingModelTypes(dao.DB.WithContext(ctx), tenantID, instance.ID, ""); err != nil {
		return nil, err
	}
	storedModels, err := m.modelDAO.GetModelsByInstanceID(ctx, dao.DB, instance.ID)
	if err != nil {
		return nil, err
	}

	// Older registrations such as the initial ASR default have a composite
	// selector and a numeric binding but no tenant_model row.
	allModels := make([]map[string]any, 0, len(storedModels))
	seen := map[string]bool{}
	for _, stored := range storedModels {
		item, err := m.registeredModelProjection(provider, instance, stored)
		if err != nil {
			return nil, err
		}
		if types := item["model_types"].([]string); len(types) > 0 {
			item["model_type"] = types[0]
		}
		allModels = append(allModels, item)
		seen[stored.ModelName] = true
	}
	for _, selector := range []string{tenant.LLMID, tenant.EmbdID, tenant.ASRID, tenant.Img2TxtID, tenant.RerankID, optionalModelSelector(tenant.TTSID), optionalModelSelector(tenant.OCRID)} {
		name, configuredInstance, factory, err := splitModelInstance(selector)
		if err != nil || configuredInstance != instance.InstanceName || factory != provider.ProviderName || seen[name] || m.providerManager == nil {
			continue
		}
		definition, err := m.providerManager.GetModelByName(provider.ProviderName, name)
		if err != nil || len(definition.ModelTypes) == 0 {
			continue
		}
		allModels = append(allModels, map[string]any{
			"name": name, "rank": definition.CatalogRank(), "max_tokens": definition.MaxTokens,
			"model_type": definition.ModelTypes[0], "model_types": slices.Clone(definition.ModelTypes),
			"status": "active", "effective_status": instance.Status, "verify": "unknown",
		})
		seen[name] = true
	}
	slices.SortStableFunc(allModels, compareModelInventory)
	return allModels, nil
}

func (m *ModelProviderService) AlterModel(ctx context.Context, providerName, instanceName, modelName, userID, modelID string, updateDict map[string]any) (map[string]any, common.ErrorCode, error) {
	modelName, modelID = strings.TrimSpace(modelName), strings.TrimSpace(modelID)
	status, _ := updateDict["status"].(string)
	if len(updateDict) == 0 {
		return nil, common.CodeBadRequest, errInvalidModelChange
	}
	for key := range updateDict {
		switch key {
		case "status":
			if status != "active" && status != "inactive" {
				return nil, common.CodeBadRequest, errors.New("status must be active or inactive")
			}
		case "model_type", "max_tokens", "extra":
		default:
			return nil, common.CodeBadRequest, errInvalidModelChange
		}
	}
	if modelID == "" && modelName == "" {
		return nil, common.CodeBadRequest, errors.New("model name or model ID is required")
	}
	var result map[string]any
	code, err := m.mutateOwnedModelResources(ctx, providerName, userID, func(tx *gorm.DB, provider *entity.TenantModelProvider) error {
		lock := clause.Locking{Strength: "UPDATE"}
		var instance entity.TenantModelInstance
		if err := dao.LookupModelInstance(tx.Clauses(lock), provider.ID, instanceName, &instance); err != nil {
			return err
		}
		query := tx.Clauses(lock).Where("provider_id = ? AND instance_id = ?", provider.ID, instance.ID)
		if modelID != "" {
			query = query.Where("id = ?", modelID)
		} else {
			query = query.Where("model_name = ?", modelName)
		}
		var model entity.TenantModel
		err := query.First(&model).Error
		if modelID == "" && status != "" && len(updateDict) == 1 && errors.Is(err, gorm.ErrRecordNotFound) {
			if m.providerManager == nil {
				return errors.New("provider catalog unavailable")
			}
			schema, lookupErr := m.providerManager.GetModelByName(provider.ProviderName, modelName)
			if lookupErr != nil {
				return gorm.ErrRecordNotFound
			}
			if len(schema.ModelTypes) == 0 {
				return fmt.Errorf("provider %q model %q has no model types", providerName, modelName)
			}
			model = entity.TenantModel{
				ID:         utility.GenerateToken(),
				ProviderID: provider.ID,
				InstanceID: instance.ID,
				ModelName:  modelName,
				ModelType:  int(entity.ModelTypeFromStrings(schema.ModelTypes)),
				Status:     status,
			}
			err = tx.Create(&model).Error
		}
		if err != nil {
			return err
		}
		if modelName != "" && modelName != model.ModelName {
			return errModelSelectorMismatch
		}
		changes := map[string]any{}
		if status != "" && model.Status != status {
			changes["status"] = status
		}
		if status == "" || len(updateDict) > 1 {
			if err := alterModelMetadata(provider.ProviderName, &model, updateDict, changes); err != nil {
				return err
			}
		}
		if len(changes) > 0 {
			if mask, ok := changes["model_type"].(int); ok && model.ModelType&^mask != 0 {
				if err := protectDefaultModels(tx, provider.TenantID, []entity.TenantModel{model}); err != nil {
					return err
				}
			}
			write := tx.Model(&model).Where("provider_id = ? AND instance_id = ?", provider.ID, instance.ID).Updates(changes)
			if write.Error != nil {
				return write.Error
			}
			if write.RowsAffected != 1 {
				return gorm.ErrRecordNotFound
			}
		}
		result, err = m.registeredModelProjection(provider, &instance, &model)
		return err
	})
	if err != nil {
		return nil, code, err
	}
	return result, code, nil
}

func alterModelMetadata(provider string, model *entity.TenantModel, fields, changes map[string]any) error {
	options := instanceModelOptions{}
	var extra customModelExtra
	if model.Extra != "" && json.Unmarshal([]byte(model.Extra), &extra) != nil {
		return errInvalidModelChange
	}
	if value, ok := fields["extra"]; ok {
		attrs, ok := value.(map[string]any)
		if !ok || len(attrs) == 0 {
			return errInvalidModelChange
		}
		for name, v := range attrs {
			switch name {
			case "thinking", "dimensions", "max_dimension", "max_tokens", "is_tools":
				if v == nil {
					return errInvalidModelChange
				}
			default:
				if !validSoMarkOption(name, v) {
					return errInvalidModelChange
				}
				if options.parser == nil {
					options.parser = map[string]any{}
				}
				options.parser[name] = v
			}
		}
		raw, err := json.Marshal(attrs)
		if err != nil || json.Unmarshal(raw, &extra) != nil {
			return errInvalidModelChange
		}
	}
	if value, ok := fields["model_type"]; ok {
		var types []string
		if typ, ok := value.(string); ok {
			types = []string{typ}
		} else {
			raw, err := json.Marshal(value)
			if err != nil || json.Unmarshal(raw, &types) != nil {
				return errInvalidModelChange
			}
		}
		normalized, err := normalizeCustomModelTypes("", types)
		if err != nil || len(normalized) == 0 {
			return errInvalidModelChange
		}
		extra.ModelTypes = normalized
		changes["model_type"] = int(entity.ModelTypeFromStrings(normalized))
	}
	if value, ok := fields["max_tokens"]; ok {
		tokens, ok := value.(int)
		if !ok {
			return errInvalidModelChange
		}
		extra.MaxTokens = tokens
	}
	mask := model.ModelType
	if updated, ok := changes["model_type"].(int); ok {
		mask = updated
		if mask != model.ModelType {
			extra.Verify = "unknown"
		}
	}
	types := entity.ModelType(mask).StoredNames()
	extra.ModelTypes = types
	options.Tools, options.Thinking = extra.Tools, extra.Thinking
	if !options.valid(provider, types) {
		return errInvalidModelChange
	}
	if len(options.parser) > 0 {
		previous := soMarkModelOptions(model.Extra)
		for name, value := range options.parser {
			if previous[name] != value {
				extra.Verify = "unknown"
			}
		}
	}
	if extra.MaxTokens < 0 || extra.MaxTokens > math.MaxInt32 || extra.MaxDimension < 0 || extra.Thinking != nil && !entity.ModelType(mask).Has(entity.ModelTypeChat|entity.ModelTypeImage2Text) {
		return errInvalidModelChange
	}
	for _, dimension := range extra.Dimensions {
		if dimension <= 0 || extra.MaxDimension > 0 && dimension > extra.MaxDimension {
			return errInvalidModelChange
		}
	}
	// Keep provider-specific metadata on a partial update. Only the typed
	// fields above are writable or projected to consumers.
	stored := map[string]json.RawMessage{}
	if model.Extra != "" && (json.Unmarshal([]byte(model.Extra), &stored) != nil || stored == nil) {
		return errInvalidModelChange
	}
	encoded, err := encodeModelOptions(extra, options.parser)
	if err != nil || json.Unmarshal(encoded, &stored) != nil {
		return errInvalidModelChange
	}
	data, err := json.Marshal(stored)
	if err != nil || len(data) > 1024 {
		return errInvalidModelChange
	}
	changes["extra"] = string(data)
	return nil
}

func (m *ModelProviderService) ChatToModelWithMessages(ctx context.Context, providerName, instanceName, modelName, userID string, messages []modelModule.Message, apiConfig *modelModule.APIConfig, modelConfig *modelModule.ChatConfig, modelUsage *common.ModelUsage) (*modelModule.ChatResponse, common.ErrorCode, error) {
	if err := modelModule.ValidateMessages(messages); err != nil {
		return nil, common.CodeBadRequest, err
	}
	bound, code, err := m.PrepareUserChatModel(ctx, providerName, instanceName, modelName, userID, apiConfig, modelConfig, modelUsage)
	if err != nil {
		return nil, code, err
	}
	response, err := bound.ChatWithMessages(ctx, messages, nil, modelUsage)
	if err != nil {
		return nil, common.CodeServerError, err
	}
	if err := modelModule.ValidateChatResponse(response); err != nil {
		return nil, common.CodeServerError, err
	}
	return response, common.CodeSuccess, nil
}

// applyModelChatDefaults respects explicit false and uses the selected model's defaults.
func applyModelChatDefaults(model *modelModule.Model, config *modelModule.ChatConfig) {
	config.ModelClass = model.Class
	if config.MaxTokens == nil && model.MaxTokens > 0 {
		tokens := model.MaxTokens
		config.MaxTokens = &tokens
	}
	if config.Thinking == nil && model.Thinking != nil {
		value := model.Thinking.DefaultValue
		config.Thinking = &value
	}
}

func (m *ModelProviderService) ChatToModelStreamWithSender(ctx context.Context, providerName, instanceName, modelName, userID string, messages []modelModule.Message, apiConfig *modelModule.APIConfig, modelConfig *modelModule.ChatConfig, modelUsage *common.ModelUsage, sender func(*string, *string) error) (common.ErrorCode, error) {
	if err := modelModule.ValidateMessages(messages); err != nil {
		return common.CodeBadRequest, err
	}
	bound, code, err := m.PrepareUserChatModel(ctx, providerName, instanceName, modelName, userID, apiConfig, modelConfig, modelUsage)
	if err != nil {
		return code, err
	}
	if err := bound.ChatStreamlyWithSender(ctx, messages, nil, modelUsage, sender); err != nil {
		return common.CodeServerError, err
	}
	return common.CodeSuccess, nil
}

// GetEmbeddingModel binds the shared driver to tenant credentials.
func (m *ModelProviderService) GetEmbeddingModel(ctx context.Context, tenantID, compositeName string) (*modelModule.EmbeddingModel, error) {
	return m.getEmbeddingModel(ctx, dao.DB, tenantID, compositeName)
}

func (m *ModelProviderService) getEmbeddingModel(ctx context.Context, db *gorm.DB, tenantID, compositeName string) (*modelModule.EmbeddingModel, error) {
	if err := requireActiveModelTenant(ctx, db, tenantID); err != nil {
		return nil, err
	}
	return m.bindEmbeddingModel(ctx, db, tenantID, compositeName)
}

func (m *ModelProviderService) bindEmbeddingModel(ctx context.Context, db *gorm.DB, tenantID, compositeName string) (*modelModule.EmbeddingModel, error) {
	driver, name, config, err := m.getModelConfig(ctx, db, tenantID, compositeName, entity.ModelTypeEmbedding)
	if err != nil {
		return nil, err
	}
	return m.newEmbeddingModel(driver, name, config), nil
}
func (m *ModelProviderService) GetRerankModel(ctx context.Context, tenantID, compositeName string) (*modelModule.RerankModel, error) {
	if err := requireActiveModelTenant(ctx, dao.DB, tenantID); err != nil {
		return nil, err
	}
	return m.bindRerankModel(ctx, dao.DB, tenantID, compositeName)
}

func (m *ModelProviderService) bindRerankModel(ctx context.Context, db *gorm.DB, tenantID, compositeName string) (*modelModule.RerankModel, error) {
	driver, name, config, err := m.getModelConfig(ctx, db, tenantID, compositeName, entity.ModelTypeRerank)
	if err != nil {
		return nil, err
	}
	return modelModule.NewRerankModel(driver, &name, config), nil
}
func (m *ModelProviderService) GetChatModel(ctx context.Context, tenantID, compositeName string) (*modelModule.ChatModel, error) {
	return m.getChatModel(ctx, dao.DB, tenantID, compositeName)
}

func (m *ModelProviderService) getChatModel(ctx context.Context, db *gorm.DB, tenantID, compositeName string) (*modelModule.ChatModel, error) {
	if err := requireActiveModelTenant(ctx, db, tenantID); err != nil {
		return nil, err
	}
	return m.bindChatModel(ctx, db, tenantID, compositeName)
}

func (m *ModelProviderService) bindChatModel(ctx context.Context, db *gorm.DB, tenantID, compositeName string) (*modelModule.ChatModel, error) {
	defaults := modelModule.ChatConfig{}
	driver, name, config, err := m.getModelConfig(ctx, db, tenantID, compositeName, entity.ModelTypeChat, &defaults)
	if err != nil {
		return nil, err
	}
	result := modelModule.NewChatModel(driver, &name, config)
	if defaults.ModelClass == nil && m.providerManager != nil {
		providerName := modelProviderName(compositeName)
		if providerName == "" {
			providerName = driver.Name()
		}
		if definition, err := m.providerManager.GetModelByName(providerName, name); err == nil {
			applyModelChatDefaults(definition, &defaults)
		}
	}
	result.ModelConfig = defaults
	return result, nil
}

func modelProviderName(compositeName string) string {
	_, provider, _ := strings.Cut(compositeName, "@")
	if index := strings.LastIndex(provider, "@"); index >= 0 {
		provider = provider[index+1:]
	}
	return provider
}

// splitModelInstance accepts legacy model@provider and current
// model@instance@provider names written by SetTenantDefaultModels.
func splitModelInstance(compositeName string) (string, string, string, error) {
	// Only the two rightmost separators belong to the registry binding.
	last := strings.LastIndexByte(compositeName, '@')
	if last < 0 {
		return "", "", "", fmt.Errorf("invalid model name format")
	}
	name, provider := compositeName[:last], compositeName[last+1:]
	instance := "default"
	if i := strings.LastIndexByte(name, '@'); i >= 0 {
		name, instance = name[:i], name[i+1:]
	}
	if strings.TrimSpace(name) == "" || strings.TrimSpace(instance) == "" || strings.TrimSpace(provider) == "" {
		return "", "", "", fmt.Errorf("empty model name component")
	}
	return name, instance, provider, nil
}

func (m *ModelProviderService) getModelConfig(ctx context.Context, db *gorm.DB, tenantID, compositeName string, modelType entity.ModelType, chatDefaults ...*modelModule.ChatConfig) (modelModule.ModelDriver, string, *modelModule.APIConfig, error) {
	return m.getModelConfigWithIdentity(ctx, db, tenantID, compositeName, modelType, nil, chatDefaults...)
}

func (m *ModelProviderService) getModelConfigWithIdentity(ctx context.Context, db *gorm.DB, tenantID, compositeName string, modelType entity.ModelType, identity *EmbeddingModelIdentity, chatDefaults ...*modelModule.ChatConfig) (modelModule.ModelDriver, string, *modelModule.APIConfig, error) {
	if err := ctx.Err(); err != nil {
		return nil, "", nil, err
	}
	if compositeName == "" {
		var err error
		var tenant entity.Tenant
		err = db.WithContext(ctx).Where("id = ? AND status = ?", tenantID, "1").First(&tenant).Error
		if err == nil {
			if id := tenantDefaultBindingID(&tenant, modelType); id != nil {
				return m.getModelConfigByID(ctx, db, tenantID, *id, modelType, identity, chatDefaults...)
			}
			compositeName, err = tenantDefaultModelName(&tenant, modelType)
		}
		if err != nil {
			return nil, "", nil, err
		}
		if strings.TrimSpace(compositeName) == "" {
			return nil, "", nil, fmt.Errorf("no default %s model is set", modelType)
		}
	}
	if id, ok := RegisteredSelector(compositeName); ok {
		return m.getModelConfigByID(ctx, db, tenantID, id, modelType, identity, chatDefaults...)
	}
	if modelType == entity.ModelTypeEmbedding {
		if name, ok := builtinEmbeddingName(compositeName); ok {
			return m.getBuiltinModelConfig(ctx, db, tenantID, name, "default", modelType, identity)
		}
	}
	name, instanceName, providerName, err := splitModelInstance(compositeName)
	if err != nil {
		return nil, "", nil, err
	}
	if strings.EqualFold(providerName, "Builtin") {
		return m.getBuiltinModelConfig(ctx, db, tenantID, name, instanceName, modelType, identity)
	}
	if m.providerManager == nil {
		return nil, "", nil, fmt.Errorf("model providers are not initialized")
	}
	providerInfo := m.providerManager.FindProvider(providerName)
	if providerInfo == nil {
		return nil, "", nil, fmt.Errorf("provider %s not found", providerName)
	}
	var provider entity.TenantModelProvider
	err = dao.TenantProviderByName(db.WithContext(ctx), tenantID, providerName).Take(&provider).Error
	if errors.Is(err, gorm.ErrRecordNotFound) && strings.Count(compositeName, "@") == 1 {
		return m.getLegacyModelConfig(ctx, db, tenantID, providerName, name, modelType, providerInfo, identity)
	}

	if err != nil {
		return nil, "", nil, err
	}
	var instance entity.TenantModelInstance
	err = dao.LookupModelInstance(db.WithContext(ctx), provider.ID, instanceName, &instance)
	if errors.Is(err, gorm.ErrRecordNotFound) && strings.Count(compositeName, "@") == 1 {
		return m.getLegacyModelConfig(ctx, db, tenantID, providerName, name, modelType, providerInfo, identity)
	}
	if err != nil {
		return nil, "", nil, err
	}
	if instance.Status != "active" {
		return nil, "", nil, errModelInstanceDisabled
	}
	model, registeredID, err := m.instanceModelDefinition(ctx, db, providerInfo, provider.ID, instance.ID, name)
	if err != nil {
		return nil, "", nil, err
	}
	driver, resolved, config, err := m.getModelConfigFromProviderInstance(ctx, providerInfo, &instance, name, model, modelType, identity, chatDefaults...)
	if config != nil {
		config.RegisteredModelID = registeredID
		config.TenantID, config.InstanceID, config.ProviderName = provider.TenantID, instance.ID, provider.ProviderName
	}
	return driver, resolved, config, err
}

// getModelConfigFromProviderInstance binds the resolved model and credentials for both selectors.
func (m *ModelProviderService) getModelConfigFromProviderInstance(ctx context.Context, providerInfo *modelModule.Provider, instance *entity.TenantModelInstance, name string, model *modelModule.Model, modelType entity.ModelType, identity *EmbeddingModelIdentity, chatDefaults ...*modelModule.ChatConfig) (modelModule.ModelDriver, string, *modelModule.APIConfig, error) {
	supported := false
	for _, typ := range model.ModelTypes {
		if modelTypeMatches(typ, modelType) {
			supported = true
		}
	}
	if !supported {
		return nil, "", nil, fmt.Errorf("model type mismatch")
	}
	if len(chatDefaults) > 0 {
		applyModelChatDefaults(model, chatDefaults[0])
	}
	driver, config, err := instanceModelDriver(providerInfo, instance, m.driverFactory)
	if err == nil && identity != nil {
		extra, extraErr := decodeProviderInstanceExtra(instance.Extra)
		if extraErr != nil {
			return nil, "", nil, extraErr
		}
		endpoint, endpointErr := extra.endpoint(providerInfo)
		if endpointErr != nil {
			return nil, "", nil, endpointErr
		}
		*identity, err = resolvedEmbeddingIdentity(driver, providerInfo.Name, name, endpoint, extra.Region, config)
		if err != nil {
			return nil, "", nil, err
		}
	}
	if config != nil {
		config.Context = ctx
		config.ModelInfo = model
	}
	return driver, name, config, err
}

// getLegacyModelConfig keeps old tenant credentials usable while removing the
// duplicate provider implementation. Only a missing provider/default instance
// can select this path; database failures and disabled models remain errors.
func (m *ModelProviderService) getLegacyModelConfig(ctx context.Context, db *gorm.DB, tenantID, providerName, name string, modelType entity.ModelType, providerInfo *modelModule.Provider, identities ...*EmbeddingModelIdentity) (modelModule.ModelDriver, string, *modelModule.APIConfig, error) {
	var legacy entity.TenantLLM
	err := db.WithContext(ctx).Where("tenant_id = ? AND llm_factory = ? AND llm_name = ?", tenantID, providerName, name).First(&legacy).Error
	if err != nil {
		return nil, "", nil, err
	}
	return m.bindLegacyModelConfig(ctx, name, modelType, providerInfo, &legacy, identities...)
}

// A numeric TenantLLM selector binds this exact row; it must never be re-resolved
// through a modern same-name provider instance.
func (m *ModelProviderService) bindLegacyModelConfig(ctx context.Context, name string, modelType entity.ModelType, providerInfo *modelModule.Provider, legacy *entity.TenantLLM, identities ...*EmbeddingModelIdentity) (modelModule.ModelDriver, string, *modelModule.APIConfig, error) {
	if legacy.Status != "1" {
		return nil, "", nil, errModelDisabled
	}
	if legacy.ModelType == nil || strings.TrimSpace(*legacy.ModelType) == "" {
		// A nullable legacy declaration can use a known catalog capability;
		// an unknown custom model has no evidence authorizing any capability.
		definition, err := m.providerManager.GetModelByName(providerInfo.Name, name)
		if err != nil {
			return nil, "", nil, fmt.Errorf("legacy model type is missing")
		}
		supported := false
		for _, typ := range definition.ModelTypes {
			supported = supported || modelTypeMatches(typ, modelType)
		}
		if !supported {
			return nil, "", nil, fmt.Errorf("model type mismatch")
		}
	} else if !modelTypeMatches(*legacy.ModelType, modelType) {
		return nil, "", nil, fmt.Errorf("model type mismatch")
	}
	if (legacy.APIKey == nil || *legacy.APIKey == "") && !providerAllowsEmptyModelKey(providerInfo.Name) {
		return nil, "", nil, fmt.Errorf("model API key is missing")
	}
	urls := providerInfo.URL
	if providerInfo.Name == modelModule.AIMLAPIProvider || (legacy.APIBase != nil && *legacy.APIBase != "") {
		var base string
		if legacy.APIBase != nil {
			base = *legacy.APIBase
		}
		extra, err := decodeProviderInstanceExtra(`{"region":"default","base_url":` + strconv.Quote(base) + `}`)
		if err != nil {
			return nil, "", nil, err
		}
		if providerInfo.Name == modelModule.AIMLAPIProvider {
			extra.BaseURL, err = extra.endpoint(providerInfo)
			if err != nil {
				return nil, "", nil, err
			}
		}
		urls = map[string]string{"default": extra.BaseURL}
	}
	if strings.TrimSpace(urls["default"]) == "" && !strings.EqualFold(providerInfo.Name, "Bedrock") {
		return nil, "", nil, fmt.Errorf("model base URL is missing")
	}
	var factory modelModule.DriverFactory = modelModule.NewModelFactory()
	if m.driverFactory != nil {
		factory = m.driverFactory
	}
	driver, err := factory.CreateModelDriver(providerInfo.Name, urls, providerInfo.URLSuffix)
	if err == nil && len(identities) > 0 && identities[0] != nil {
		*identities[0], err = resolvedEmbeddingIdentity(driver, providerInfo.Name, name, urls["default"], "default", &modelModule.APIConfig{Context: ctx, APIKey: legacy.APIKey})
		if err != nil {
			return nil, "", nil, err
		}
	}
	return driver, name, &modelModule.APIConfig{Context: ctx, APIKey: legacy.APIKey, TenantID: legacy.TenantID, ProviderName: legacy.LLMFactory}, err
}

// Chat accepts the multimodal capability as well as text chat. Media remains
// specific: OCR must never select a TTS or image-to-text declaration.
func modelTypeMatches(raw string, expected entity.ModelType) bool {
	actual, err := normalizeCustomModelType(raw)
	if err != nil {
		return false
	}
	if expected == entity.ModelTypeChat|entity.ModelTypeImage2Text {
		return actual == entity.ModelTypeChat || actual == entity.ModelTypeImage2Text
	}
	return actual == expected || expected == entity.ModelTypeChat && actual == entity.ModelTypeImage2Text
}

// Match complete configured names before splitting: the TEI model itself
// can contain @, including a revision or an organization-specific suffix.
func builtinEmbeddingName(reference string) (string, bool) {
	name := strings.TrimSpace(common.GetEnv(common.EnvTEIModel))
	if name == "" {
		return "", false
	}
	if reference == name+"@Builtin" || reference == name+"@default@Builtin" {
		return name, true
	}
	if reference == name && !validModelReference(reference) && !strings.HasPrefix(reference, "model:") {
		return name, true
	}
	return "", false
}

func configuredBuiltinEmbedding(name, instance string, modelType entity.ModelType) (*modelModule.BuiltinModel, string, error) {
	if modelType != entity.ModelTypeEmbedding || instance != "default" {
		return nil, "", fmt.Errorf("builtin supports the default embedding instance only")
	}
	configured := false
	for _, profile := range strings.FieldsFunc(common.GetEnv(common.EnvComposeProfiles), func(r rune) bool { return r == ',' || r == ' ' || r == '\t' || r == '\n' }) {
		configured = configured || strings.HasPrefix(profile, "tei-") && len(profile) > len("tei-")
	}
	endpoint := strings.TrimSpace(common.GetEnv(common.EnvTEIBaseURL))
	if !configured || name != strings.TrimSpace(common.GetEnv(common.EnvTEIModel)) || endpoint == "" {
		return nil, "", fmt.Errorf("builtin TEI model is not configured")
	}
	driver, err := modelModule.NewBuiltinModel(endpoint, name)
	return driver, endpoint, err
}

func checkBuiltinEnrollment(db *gorm.DB, tenantID, name string, allowUnregistered bool) error {
	_, err := builtinEnrollment(db, tenantID, name, allowUnregistered)
	return err
}

// The tenant's configured default can use a shared TEI endpoint without a
// numeric registration. A disabled or conflicting enrollment remains binding.
func builtinEnrollment(db *gorm.DB, tenantID, name string, allowUnregistered bool) (*entity.TenantLLM, error) {
	var bindings []entity.TenantLLM
	if err := db.Select("id", "status", "mdl_type").Where("tenant_id = ? AND llm_factory = ? AND llm_name = ?", tenantID, "Builtin", name).Limit(2).Find(&bindings).Error; err != nil {
		return nil, err
	}
	if len(bindings) == 0 && allowUnregistered {
		return nil, nil
	}
	if len(bindings) != 1 || bindings[0].ModelType == nil || *bindings[0].ModelType != entity.ModelTypeEmbedding.String() {
		return nil, gorm.ErrRecordNotFound
	}
	if bindings[0].Status != "1" {
		return nil, errModelDisabled
	}
	return &bindings[0], nil
}

func tenantBuiltinEmbedding(db *gorm.DB, tenantID, name string) (*entity.TenantLLM, error) {
	var tenant entity.Tenant
	if err := db.Session(&gorm.Session{}).Where("id = ? AND status = ?", tenantID, "1").First(&tenant).Error; err != nil {
		return nil, err
	}
	defaultName, configured := builtinEmbeddingName(tenant.EmbdID)
	return builtinEnrollment(db, tenantID, name, tenant.TenantEmbdID == nil && configured && name == defaultName)
}

func (m *ModelProviderService) getBuiltinModelConfig(ctx context.Context, db *gorm.DB, tenantID, name, instance string, modelType entity.ModelType, identity *EmbeddingModelIdentity) (modelModule.ModelDriver, string, *modelModule.APIConfig, error) {
	driver, endpoint, err := configuredBuiltinEmbedding(name, instance, modelType)
	if err != nil {
		return nil, "", nil, err
	}
	if _, err := tenantBuiltinEmbedding(db.WithContext(ctx), tenantID, name); err != nil {
		return nil, "", nil, err
	}
	if identity != nil {
		*identity = EmbeddingModelIdentity{Provider: "builtin", Model: name, Endpoint: strings.TrimRight(endpoint, "/"), Region: "default"}
	}
	return driver, name, &modelModule.APIConfig{Context: ctx}, nil
}

// EmbeddingModelIdentity describes the selected embedding space without tenant
// credentials. Dimensions are checked from the stored vectors by retrieval;
// the model catalog has no reliable dimension field.
type EmbeddingModelIdentity struct {
	Provider string
	Model    string
	Endpoint string
	Region   string
}

// ResolvedEmbeddingIdentity performs the same active, typed SQL binding as an
// embedding call, without sending a provider request or exposing its API key.
func (m *ModelProviderService) ResolvedEmbeddingIdentity(ctx context.Context, tenantID, compositeName string) (EmbeddingModelIdentity, error) {
	var identity EmbeddingModelIdentity
	if err := requireActiveModelTenant(ctx, dao.DB, tenantID); err != nil {
		return identity, err
	}
	_, _, _, err := m.getModelConfigWithIdentity(ctx, dao.DB, tenantID, compositeName, entity.ModelTypeEmbedding, &identity)
	return identity, err
}

func requireActiveModelTenant(ctx context.Context, db *gorm.DB, tenantID string) error {
	if err := ctx.Err(); err != nil {
		return err
	}
	var tenant entity.Tenant
	return db.WithContext(ctx).Select("id").Where("id = ? AND status = ?", tenantID, "1").First(&tenant).Error
}

func resolvedEmbeddingIdentity(driver modelModule.ModelDriver, provider, name, endpoint, region string, config *modelModule.APIConfig) (EmbeddingModelIdentity, error) {
	if resolver, ok := driver.(interface {
		ResolveEmbeddingEndpoint(string, *modelModule.APIConfig) (string, string, error)
	}); ok {
		var err error
		endpoint, region, err = resolver.ResolveEmbeddingEndpoint(name, config)
		if err != nil {
			return EmbeddingModelIdentity{}, err
		}
	}
	extra, err := decodeProviderInstanceExtra(`{"region":"default","base_url":` + strconv.Quote(endpoint) + `}`)
	if err != nil {
		return EmbeddingModelIdentity{}, err
	}
	if extra.BaseURL == "" {
		return EmbeddingModelIdentity{}, fmt.Errorf("embedding identity endpoint is unavailable")
	}
	return EmbeddingModelIdentity{Provider: strings.ToLower(provider), Model: name, Endpoint: strings.TrimRight(extra.BaseURL, "/"), Region: region}, nil
}

// getModelInstanceAndProviderByID resolves the registered chain inside the caller's DB scope.
func getModelInstanceAndProviderByID(ctx context.Context, db *gorm.DB, tenantID, modelID string, typ entity.ModelType) (entity.TenantModel, entity.TenantModelInstance, entity.TenantModelProvider, error) {
	db = db.WithContext(ctx)
	var model entity.TenantModel
	var instance entity.TenantModelInstance
	var provider entity.TenantModelProvider
	query := db.Session(&gorm.Session{}).Where("id = ? AND status = ?", modelID, "active")
	query = query.Where("(model_type & ?) <> 0", int(typ))
	err := query.Take(&model).Error
	if err == nil {
		err = db.Session(&gorm.Session{}).Where("id = ? AND provider_id = ? AND status = ?", model.InstanceID, model.ProviderID, "active").Take(&instance).Error
	}
	if err == nil {
		err = db.Session(&gorm.Session{}).Where("id = ? AND tenant_id = ?", instance.ProviderID, tenantID).Take(&provider).Error
	}
	return model, instance, provider, err
}

func (m *ModelProviderService) getRegisteredModelConfigByID(ctx context.Context, db *gorm.DB, tenantID, modelID string, modelType entity.ModelType) (modelModule.ModelDriver, string, *modelModule.APIConfig, error) {
	if !modelModule.IsRegisteredModelID(modelID) {
		return nil, "", nil, fmt.Errorf("invalid registered model ID")
	}
	return m.getModelConfigByID(ctx, db, tenantID, modelID, modelType, nil)
}

func (m *ModelProviderService) bindRegisteredModel(ctx context.Context, db *gorm.DB, tenantID, modelID string, modelType entity.ModelType, identity *EmbeddingModelIdentity, defaults ...*modelModule.ChatConfig) (modelModule.ModelDriver, string, *modelModule.APIConfig, error) {
	stored, instance, provider, err := getModelInstanceAndProviderByID(ctx, db, tenantID, modelID, modelType)
	if err != nil {
		return nil, "", nil, err
	}
	if m.providerManager == nil {
		return nil, "", nil, fmt.Errorf("model provider catalog unavailable")
	}
	providerInfo := m.providerManager.FindProvider(provider.ProviderName)
	if providerInfo == nil {
		return nil, "", nil, fmt.Errorf("model provider unavailable")
	}
	model, err := m.registeredModelDefinition(providerInfo, &stored)
	if err != nil {
		return nil, "", nil, err
	}
	driver, name, config, err := m.getModelConfigFromProviderInstance(ctx, providerInfo, &instance, stored.ModelName, model, modelType, identity, defaults...)
	if config != nil {
		config.RegisteredModelID = modelID
		config.TenantID, config.InstanceID, config.ProviderName = provider.TenantID, instance.ID, provider.ProviderName
	}
	return driver, name, config, err
}

func (m *ModelProviderService) getModelConfigByID(ctx context.Context, db *gorm.DB, tenantID, id string, modelType entity.ModelType, identity *EmbeddingModelIdentity, defaults ...*modelModule.ChatConfig) (modelModule.ModelDriver, string, *modelModule.APIConfig, error) {
	if err := requireActiveModelTenant(ctx, db, tenantID); err != nil {
		return nil, "", nil, err
	}
	if modelModule.IsRegisteredModelID(id) {
		return m.bindRegisteredModel(ctx, db, tenantID, id, modelType, identity, defaults...)
	}
	numeric, err := legacyBindingID(id)
	if err != nil {
		return nil, "", nil, err
	}
	var binding entity.TenantLLM
	if err := db.WithContext(ctx).Where("id = ? AND tenant_id = ? AND status = ?", numeric, tenantID, "1").First(&binding).Error; err != nil {
		return nil, "", nil, err
	}
	if binding.LLMName == nil || strings.TrimSpace(*binding.LLMName) == "" || binding.ModelType == nil || !modelTypeMatches(*binding.ModelType, modelType) {
		return nil, "", nil, fmt.Errorf("active typed model binding unavailable")
	}
	name := *binding.LLMName
	if strings.EqualFold(binding.LLMFactory, "Builtin") {
		return m.getBuiltinModelConfig(ctx, db, tenantID, name, "default", modelType, identity)
	}
	if m.providerManager == nil {
		return nil, "", nil, fmt.Errorf("model providers are not initialized")
	}
	provider := m.providerManager.FindProvider(binding.LLMFactory)
	if provider == nil {
		return nil, "", nil, fmt.Errorf("model provider unavailable")
	}
	name, err = dao.NumericModelName(ctx, db, m.providerManager, &binding)
	if err != nil {
		return nil, "", nil, err
	}
	return m.bindLegacyModelConfig(ctx, name, modelType, provider, &binding, identity)
}

func (m *ModelProviderService) GetEmbeddingModelByIDWithContext(ctx context.Context, tenantID, id string) (*modelModule.EmbeddingModel, error) {
	return m.getEmbeddingModelByID(ctx, dao.DB, tenantID, id)
}

func (m *ModelProviderService) getEmbeddingModelByID(ctx context.Context, db *gorm.DB, tenantID, id string) (*modelModule.EmbeddingModel, error) {
	driver, name, config, err := m.getModelConfigByID(ctx, db, tenantID, id, entity.ModelTypeEmbedding, nil)
	if err != nil {
		return nil, err
	}
	return m.newEmbeddingModel(driver, name, config), nil
}
func (m *ModelProviderService) GetRerankModelByIDWithContext(ctx context.Context, tenantID, id string) (*modelModule.RerankModel, error) {
	driver, name, config, err := m.getModelConfigByID(ctx, dao.DB, tenantID, id, entity.ModelTypeRerank, nil)
	if err != nil {
		return nil, err
	}
	return modelModule.NewRerankModel(driver, &name, config), nil
}
func (m *ModelProviderService) GetChatModelByIDWithContext(ctx context.Context, tenantID, id string) (*modelModule.ChatModel, error) {
	return m.getChatModelByID(ctx, dao.DB, tenantID, id)
}

func (m *ModelProviderService) getChatModelByID(ctx context.Context, db *gorm.DB, tenantID, id string) (*modelModule.ChatModel, error) {
	return m.chatModelForCapabilities(ctx, db, tenantID, id, entity.ModelTypeChat)
}

func (m *ModelProviderService) chatModelForCapabilities(ctx context.Context, db *gorm.DB, tenantID, id string, capabilities entity.ModelType) (*modelModule.ChatModel, error) {
	driver, name, config, err := m.getModelConfigByID(ctx, db, tenantID, id, capabilities, nil)
	if err != nil {
		return nil, err
	}
	result := modelModule.NewChatModel(driver, &name, config)
	if config.ModelInfo != nil {
		applyModelChatDefaults(config.ModelInfo, &result.ModelConfig)
	} else if m.providerManager != nil {
		var binding entity.TenantLLM
		if err := db.WithContext(ctx).Select("llm_factory").Where("id = ? AND tenant_id = ?", id, tenantID).First(&binding).Error; err != nil {
			return nil, err
		}
		if definition, err := m.providerManager.GetModelByName(binding.LLMFactory, name); err == nil {
			applyModelChatDefaults(definition, &result.ModelConfig)
		}
	}
	return result, nil
}
func (m *ModelProviderService) ResolvedEmbeddingIdentityByID(ctx context.Context, tenantID, id string) (EmbeddingModelIdentity, error) {
	var identity EmbeddingModelIdentity
	_, _, _, err := m.getModelConfigByID(ctx, dao.DB, tenantID, id, entity.ModelTypeEmbedding, &identity)
	return identity, err
}

func tenantDefaultBindingID(tenant *entity.Tenant, modelType entity.ModelType) *string {
	switch modelType {
	case entity.ModelTypeChat:
		return tenant.TenantLLMID
	case entity.ModelTypeEmbedding:
		return tenant.TenantEmbdID
	case entity.ModelTypeRerank:
		return tenant.TenantRerankID
	case entity.ModelTypeSpeech2Text:
		return tenant.TenantASRID
	case entity.ModelTypeImage2Text:
		return tenant.TenantImg2TxtID
	case entity.ModelTypeTTS:
		return tenant.TenantTTSID
	case entity.ModelTypeOCR:
		return tenant.TenantOCRID
	}
	return nil
}

type AddModelRequest struct {
	ProviderName string         `json:"provider_name"`
	InstanceName string         `json:"instance_name"`
	Models       []ModelRequest `json:"models"`
	Single       bool           `json:"-"` // Only for the single model_type registration endpoint.
}

type ModelRequest struct {
	ProviderName string   `json:"provider_name"`
	InstanceName string   `json:"instance_name"`
	ModelName    string   `json:"model_name" binding:"required"`
	ModelType    string   `json:"model_type"`
	ModelTypes   []string `json:"model_types"`
	MaxTokens    int      `json:"max_tokens"`
	MaxDimension int      `json:"max_dimension"`
	Dimensions   []int    `json:"dimensions"`
	Thinking     *bool    `json:"thinking"`
	Tools        *bool    `json:"-"`
	parser       map[string]any
}

// UnmarshalJSON distinguishes a legal zero token limit from a missing value.
func (r *ModelRequest) UnmarshalJSON(data []byte) error {
	type declaration ModelRequest
	var payload struct {
		*declaration
		MaxTokens *int            `json:"max_tokens"`
		ModelType json.RawMessage `json:"model_type"`
	}
	payload.declaration = new(declaration)
	// The wire declaration must not reinterpret explicit null inventories or
	// duplicate fields as an omitted capability list.
	fields, err := StrictJSONObject(data)
	if err != nil {
		return fmt.Errorf("invalid model declaration")
	}
	for _, key := range []string{"model_name", "model_type", "model_types", "provider_name", "instance_name"} {
		if raw, exists := fields[key]; exists && strings.TrimSpace(string(raw)) == "null" {
			return fmt.Errorf("invalid model declaration")
		}
	}
	if err := json.Unmarshal(data, &payload); err != nil {
		return fmt.Errorf("invalid model declaration")
	}
	if payload.MaxTokens == nil {
		return fmt.Errorf("max_tokens is required")
	}
	decoded := ModelRequest(*payload.declaration)
	decoded.MaxTokens = *payload.MaxTokens
	if raw := payload.ModelType; raw != nil {
		if json.Unmarshal(raw, &decoded.ModelType) != nil {
			var types []*string
			if decoded.ModelTypes != nil || json.Unmarshal(raw, &types) != nil || types == nil {
				return errInvalidModelChange
			}
			decoded.ModelTypes = make([]string, len(types))
			for i, kind := range types {
				if kind == nil {
					return errInvalidModelChange
				}
				decoded.ModelTypes[i] = *kind
			}
		}
	}
	if raw, present := fields["extra"]; present {
		var options instanceModelOptions
		if json.Unmarshal(raw, &options) != nil || options.Tools == nil && options.Thinking == nil && len(options.parser) == 0 {
			return errInvalidModelChange
		}
		decoded.Tools = options.Tools
		decoded.parser = options.parser
		if options.Thinking != nil {
			if decoded.Thinking != nil && *decoded.Thinking != *options.Thinking {
				return errInvalidModelChange
			}
			decoded.Thinking = options.Thinking
		}
	}
	*r = decoded
	return nil
}

// AddModel declares the complete batch atomically under the owned instance lock.
func (m *ModelProviderService) AddModel(ctx context.Context, request *AddModelRequest, userID string) ([]map[string]any, common.ErrorCode, error) {
	if request == nil {
		return nil, common.CodeBadRequest, fmt.Errorf("request is required")
	}
	providerName, instanceName, requests := request.ProviderName, request.InstanceName, request.Models
	if providerName == "" || providerName != strings.TrimSpace(providerName) || instanceName == "" || instanceName != strings.TrimSpace(instanceName) || strings.Contains(instanceName, "@") || len(requests) == 0 || len(requests) > 100 {
		return nil, common.CodeBadRequest, fmt.Errorf("valid provider, instance and 1 to 100 models are required")
	}
	single := request.Single
	if single && len(requests) != 1 {
		return nil, common.CodeBadRequest, errInvalidModelChange
	}
	modelsToCreate := make([]entity.TenantModel, 0, len(requests))
	seen := make(map[string]bool, len(requests))
	for _, request := range requests {
		if request.ProviderName != "" && request.ProviderName != providerName || request.InstanceName != "" && request.InstanceName != instanceName {
			return nil, common.CodeBadRequest, fmt.Errorf("model declaration does not match route")
		}
		types, err := registrationTypes(request, single)
		if err != nil || request.MaxTokens < 0 || request.MaxTokens > math.MaxInt32 || strings.TrimSpace(request.ModelName) == "" || request.ModelName != strings.TrimSpace(request.ModelName) || seen[request.ModelName] {
			return nil, common.CodeBadRequest, fmt.Errorf("valid unique model names, types and nonnegative max_tokens are required")
		}
		if single && len(types) == 0 && (request.Tools != nil && *request.Tools || request.MaxDimension != 0 || len(request.Dimensions) > 0) {
			return nil, common.CodeBadRequest, errInvalidModelChange
		}
		if request.Thinking != nil && !slices.Contains(types, entity.ModelTypeChat.String()) && !slices.Contains(types, entity.ModelTypeImage2Text.String()) {
			return nil, common.CodeBadRequest, fmt.Errorf("thinking requires chat or image2text")
		}
		if request.MaxDimension < 0 {
			return nil, common.CodeBadRequest, fmt.Errorf("max_dimension must be non-negative")
		}
		for _, dimension := range request.Dimensions {
			if dimension <= 0 {
				return nil, common.CodeBadRequest, fmt.Errorf("dimensions must contain positive values")
			}
			if request.MaxDimension > 0 && dimension > request.MaxDimension {
				return nil, common.CodeBadRequest, fmt.Errorf("dimension %d exceeds max_dimension %d", dimension, request.MaxDimension)
			}
		}
		seen[request.ModelName] = true
		extra, err := encodeModelOptions(customModelExtra{MaxTokens: request.MaxTokens, Tools: request.Tools, Thinking: request.Thinking, ModelTypes: types, MaxDimension: request.MaxDimension, Dimensions: request.Dimensions}, request.parser)
		if err != nil {
			return nil, common.CodeServerError, err
		}
		id := utility.GenerateToken()
		modelsToCreate = append(modelsToCreate, entity.TenantModel{ID: id, ModelName: request.ModelName, ModelType: int(entity.ModelTypeFromStrings(types)), Status: "active", Extra: string(extra)})
	}
	rows := make([]map[string]any, 0, len(modelsToCreate))
	_, err := m.mutateOwnedModelResources(ctx, providerName, userID, func(tx *gorm.DB, provider *entity.TenantModelProvider) error {
		var instance entity.TenantModelInstance
		if err := dao.LookupModelInstance(tx.Clauses(clause.Locking{Strength: "UPDATE"}), provider.ID, instanceName, &instance); err != nil {
			return err
		}
		if instance.Status != "active" {
			return errModelInstanceDisabled
		}
		if m.providerManager == nil || (provider.ProviderName != "SoMark" && m.providerManager.FindProvider(provider.ProviderName) == nil) {
			return gorm.ErrRecordNotFound
		}
		for i := range modelsToCreate {
			model := &modelsToCreate[i]
			entry := requests[i]
			if single && model.ModelType == 0 {
				model.ModelType = int(m.catalogRepairMask(provider.ProviderName, model.ModelName, instance.Extra))
			}
			options := instanceModelOptions{Tools: entry.Tools, Thinking: entry.Thinking, parser: entry.parser}
			if !options.valid(provider.ProviderName, entity.ModelType(model.ModelType).StoredNames()) {
				return errInvalidModelChange
			}
			if _, err := m.providerManager.GetModelByName(provider.ProviderName, model.ModelName); err == nil {
				return errCustomModelExists
			}
			var count int64
			if err := tx.Model(&entity.TenantModel{}).Where("provider_id = ? AND instance_id = ? AND model_name = ?", provider.ID, instance.ID, model.ModelName).Count(&count).Error; err != nil {
				return err
			}
			if count > 0 {
				return errCustomModelExists
			}
			model.ProviderID, model.InstanceID = provider.ID, instance.ID
		}
		if err := tx.Create(&modelsToCreate).Error; err != nil {
			return err
		}
		for i := range modelsToCreate {
			row, err := m.registeredModelProjection(provider, &instance, &modelsToCreate[i])
			if err != nil {
				return err
			}
			rows = append(rows, row)
		}
		return nil
	})
	if errors.Is(err, errCustomModelExists) {
		return nil, common.CodeConflict, err
	}
	if errors.Is(err, gorm.ErrRecordNotFound) {
		return nil, common.CodeNotFound, fmt.Errorf("provider instance not found")
	}
	if errors.Is(err, errModelInstanceDisabled) {
		return nil, common.CodeDataError, err
	}
	if err != nil {
		return nil, common.CodeServerError, err
	}
	return rows, common.CodeSuccess, nil
}
func modelInfoWithTenantExtra(definition *modelModule.Model, stored *entity.TenantModel) (*modelModule.Model, error) {
	extra := &customModelExtra{}
	if stored.Extra != "" && stored.Extra != "{}" {
		var err error
		extra, err = decodeCustomModelExtra(stored.Extra)
		if err != nil {
			return nil, err
		}
	}
	model := *definition
	model.ModelTypes = slices.Clone(definition.ModelTypes)
	model.Dimensions = slices.Clone(definition.Dimensions)
	model.Alias = slices.Clone(definition.Alias)
	model.ModelTypeMap = maps.Clone(definition.ModelTypeMap)
	if definition.Tools != nil {
		tools := *definition.Tools
		model.Tools = &tools
	}
	if definition.Thinking != nil {
		thinking := *definition.Thinking
		model.Thinking = &thinking
	}
	if definition.MaxDimension != nil {
		maxDimension := *definition.MaxDimension
		model.MaxDimension = &maxDimension
	}
	if definition.Class != nil {
		class := *definition.Class
		model.Class = &class
	}
	if stored.Extra != "" && stored.Extra != "{}" {
		model.MaxTokens = extra.MaxTokens
	}
	if extra.Tools != nil {
		model.Tools = &modelModule.ModelTools{Support: *extra.Tools}
	}
	if extra.MaxDimension > 0 {
		model.MaxDimension = &extra.MaxDimension
	}
	if len(extra.Dimensions) > 0 {
		model.Dimensions = slices.Clone(extra.Dimensions)
	}
	types, err := storedModelTypes(stored)
	if err != nil {
		return nil, err
	}
	model.ModelTypes = types
	model.ModelTypeMap = make(map[string]bool, len(types))
	for _, typ := range types {
		model.ModelTypeMap[typ] = true
	}
	if extra.Thinking != nil {
		if model.Thinking == nil {
			model.Thinking = &modelModule.ModelThinking{}
		}
		model.Thinking.DefaultValue = *extra.Thinking
	}
	return &model, nil
}

// ListAllModels returns static metadata and its total, without consulting tenant state.
// Pages are zero based; size zero requests the complete catalog.
func (m *ModelProviderService) ListAllModels(page, size int) ([]map[string]any, int, error) {
	if page < 0 || size < 0 || (size == 0 && page != 0) || (size > 0 && page > math.MaxInt/size) {
		return nil, 0, fmt.Errorf("invalid catalog pagination")
	}
	if m.providerManager == nil {
		return nil, 0, fmt.Errorf("model catalog unavailable")
	}
	models := m.providerManager.ListAllModels()
	all := make([]map[string]any, 0, len(models))
	for _, model := range models {
		row := map[string]any{"name": model.Name, "model_types": model.ModelTypes, "max_tokens": model.MaxTokens}
		if len(model.Alias) > 0 {
			row["alias"] = model.Alias
		}
		if model.MaxDimension != nil {
			row["max_dimension"] = *model.MaxDimension
		}
		if model.Dimensions != nil {
			row["dimensions"] = model.Dimensions
		}
		if model.Thinking != nil {
			row["thinking"] = "supported"
		}
		if model.Tools != nil && model.Tools.Support {
			row["tools"] = "supported"
		}
		all = append(all, row)
	}
	total := len(all)
	if size == 0 {
		return all, total, nil
	}
	// Check before multiplication so arbitrarily large pages cannot wrap.
	if total == 0 || page > (total-1)/size {
		return []map[string]any{}, total, nil
	}
	start := page * size
	end := total
	if size < total-start {
		end = start + size
	}
	return all[start:end], total, nil
}

func (m *ModelProviderService) ShowModel(name string) (*modelModule.Model, error) {
	if strings.TrimSpace(name) == "" {
		return nil, fmt.Errorf("model name required")
	}
	if m.providerManager == nil {
		return nil, fmt.Errorf("model catalog unavailable")
	}
	return m.providerManager.GetModelByNameOrAlias(name)
}

// newEmbeddingModel snapshots metadata from this service's injected catalog.
// The driver receives the original callable ID even when an alias supplied it.
func (m *ModelProviderService) newEmbeddingModel(driver modelModule.ModelDriver, name string, config *modelModule.APIConfig) *modelModule.EmbeddingModel {
	bound := modelModule.NewEmbeddingModel(driver, &name, config)
	if config.ModelInfo != nil {
		bound.MaxDimension = config.ModelInfo.MaxDimension
		bound.Dimensions = config.ModelInfo.Dimensions
	} else if m.providerManager != nil {
		row := m.providerManager.DescribeSupportedModels(driver.Name(), []string{name})[0]
		if row.MaxTokens != nil {
			bound.MaxTokens = *row.MaxTokens
		}
		bound.MaxDimension = row.MaxDimension
		if row.Dimensions != nil {
			bound.Dimensions = *row.Dimensions
		}
	}
	return bound
}

// DatasetEmbeddingID validates the tenant binding and returns the stable
// registered ID when the selected embedding has one.
func (m *ModelProviderService) DatasetEmbeddingID(ctx context.Context, tenantID, selector string) (string, error) {
	_, _, cfg, err := m.getModelConfig(ctx, dao.DB, tenantID, selector, entity.ModelTypeEmbedding)
	if err != nil || cfg == nil {
		return "", err
	}
	return cfg.RegisteredModelID, nil
}
