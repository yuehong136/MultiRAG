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
	"context"
	"errors"
	"fmt"
	"strings"
	"unicode"
	"unicode/utf8"

	"gorm.io/gorm"
	"gorm.io/gorm/clause"
	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/engine"
	"multirag/internal/entity"
	"multirag/internal/entity/models"
)

// TenantService tenant service
type TenantService struct {
	modelProvider    *ModelProviderService
	tenantDAO        *dao.TenantDAO
	userTenantDAO    *dao.UserTenantDAO
	modelProviderDAO *dao.TenantModelProviderDAO
	modelInstanceDAO *dao.TenantModelInstanceDAO
	modelDAO         *dao.TenantModelDAO
	docEngine        engine.DocEngine
}

// NewTenantService create tenant service
func NewTenantService(documentEngines ...engine.DocEngine) *TenantService {
	store := engine.Get()
	if len(documentEngines) > 0 {
		store = documentEngines[0]
	}
	return &TenantService{
		tenantDAO:        dao.NewTenantDAO(),
		userTenantDAO:    dao.NewUserTenantDAO(),
		modelProviderDAO: dao.NewTenantModelProviderDAO(),
		modelInstanceDAO: dao.NewTenantModelInstanceDAO(),
		modelDAO:         dao.NewTenantModelDAO(),
		docEngine:        store,
	}
}

// TenantInfoResponse tenant information response
type TenantInfoResponse struct {
	TenantID        string  `json:"tenant_id"`
	Name            *string `json:"name,omitempty"`
	LLMID           string  `json:"llm_id"`
	EmbDID          string  `json:"embd_id"`
	RerankID        string  `json:"rerank_id"`
	ASRID           string  `json:"asr_id"`
	Img2TxtID       string  `json:"img2txt_id"`
	TTSID           *string `json:"tts_id,omitempty"`
	TenantLLMID     *string `json:"tenant_llm_id,omitempty"`
	TenantEmbdID    *string `json:"tenant_embd_id,omitempty"`
	TenantRerankID  *string `json:"tenant_rerank_id,omitempty"`
	TenantASRID     *string `json:"tenant_asr_id,omitempty"`
	TenantImg2TxtID *string `json:"tenant_img2txt_id,omitempty"`
	TenantTTSID     *string `json:"tenant_tts_id,omitempty"`
	TenantOCRID     *string `json:"tenant_ocr_id,omitempty"`
	OCRID           *string `json:"ocr_id,omitempty"`
	ParserIDs       string  `json:"parser_ids"`
	Role            string  `json:"role"`
}

// GetTenantInfo get tenant information for the current user (owner tenant)
func (s *TenantService) GetTenantInfo(ctx context.Context, userID string) (*TenantInfoResponse, error) {
	tenantInfos, err := s.tenantDAO.GetInfoByUserID(ctx, dao.DB, userID)
	if err != nil {
		return nil, err
	}
	if len(tenantInfos) == 0 {
		return nil, nil // No tenant found (should not happen for valid user)
	}
	// Return the first tenant (should be only one owner tenant per user)
	ti := tenantInfos[0]
	return &TenantInfoResponse{
		TenantID:        ti.TenantID,
		Name:            ti.Name,
		LLMID:           ti.LLMID,
		EmbDID:          ti.EmbDID,
		RerankID:        ti.RerankID,
		ASRID:           ti.ASRID,
		Img2TxtID:       ti.Img2TxtID,
		TTSID:           ti.TTSID,
		TenantLLMID:     ti.TenantLLMID,
		TenantEmbdID:    ti.TenantEmbdID,
		TenantRerankID:  ti.TenantRerankID,
		TenantASRID:     ti.TenantASRID,
		TenantImg2TxtID: ti.TenantImg2TxtID,
		TenantTTSID:     ti.TenantTTSID,
		TenantOCRID:     ti.TenantOCRID,
		OCRID:           ti.OCRID,
		ParserIDs:       ti.ParserIDs,
		Role:            ti.Role,
	}, nil
}

// TenantListItem tenant list item response
type TenantListItem struct {
	TenantID     string  `json:"tenant_id"`
	Role         string  `json:"role"`
	Nickname     string  `json:"nickname"`
	Email        string  `json:"email"`
	Avatar       string  `json:"avatar"`
	UpdateDate   string  `json:"update_date"`
	DeltaSeconds float64 `json:"delta_seconds"`
}

// TenantLLMService tenant LLM service
// This service handles operations related to tenant-specific LLM configurations
type TenantLLMService struct {
	tenantLLMDAO *dao.TenantLLMDAO
}

// NewTenantLLMService creates a new TenantLLMService instance
func NewTenantLLMService() *TenantLLMService {
	return &TenantLLMService{
		tenantLLMDAO: dao.NewTenantLLMDAO(),
	}
}

// GetAPIKey retrieves the tenant LLM record by tenant ID and model name
//
// This method splits the model name into name and factory parts using the "@" separator,
// then queries the database for the matching tenant LLM configuration.
//
// Parameters:
//   - tenantID: the unique identifier of the tenant
//   - modelName: the model name, optionally including factory suffix (e.g., "gpt-4@OpenAI")
//
// Returns:
//   - *entity.TenantLLM: the tenant LLM record if found, nil otherwise
//   - error: an error if the query fails, nil otherwise
func (s *TenantLLMService) GetAPIKey(ctx context.Context, tenantID, modelName string) (*entity.TenantLLM, error) {
	modelName, factory := s.SplitModelNameAndFactory(modelName)

	var tenantLLM *entity.TenantLLM
	var err error

	if factory == "" {
		tenantLLM, err = s.tenantLLMDAO.GetByTenantIDAndLLMName(ctx, dao.DB, tenantID, modelName)
	} else {
		tenantLLM, err = s.tenantLLMDAO.GetByTenantIDLLMNameAndFactory(ctx, dao.DB, tenantID, modelName, factory)
	}

	if err != nil {
		return nil, err
	}

	return tenantLLM, nil
}

// SplitModelNameAndFactory splits a model name into name and factory parts
func (s *TenantLLMService) SplitModelNameAndFactory(modelName string) (string, string) {
	arr := strings.Split(modelName, "@")
	if len(arr) < 2 {
		return modelName, ""
	}
	if len(arr) > 2 {
		return strings.Join(arr[0:len(arr)-1], "@"), arr[len(arr)-1]
	}
	return arr[0], arr[1]
}

// EnsureTenantModelIDForParams ensures tenant model IDs are populated for LLM-related parameters
//
// This method iterates through a predefined list of LLM-related parameter keys (llm_id, embd_id,
// asr_id, img2txt_id, rerank_id, tts_id) and automatically populates the corresponding tenant_*
// fields (tenant_llm_id, tenant_embd_id, etc.) with the tenant LLM record IDs.
//
// If a parameter key exists and its corresponding tenant_* key doesn't exist, this method will:
//  1. Query the tenant LLM record using GetAPIKey
//  2. If found, set the tenant_* key to the record's ID
//  3. If not found, set the tenant_* key to 0
//
// Parameters:
//   - tenantID: the unique identifier of the tenant
//   - params: a map of parameters to be updated (will be modified in place)
//
// Returns:
//   - map[string]interface{}: the updated parameters map (same as input, modified in place)
func (s *TenantLLMService) EnsureTenantModelIDForParams(ctx context.Context, tenantID string, params map[string]interface{}) map[string]interface{} {
	paramKeys := []string{"llm_id", "embd_id", "asr_id", "img2txt_id", "rerank_id", "tts_id"}

	for _, key := range paramKeys {
		tenantKey := "tenant_" + key

		if value, exists := params[key]; exists && value != nil && value != "" {
			if _, tenantExists := params[tenantKey]; !tenantExists {
				modelName, ok := value.(string)
				if !ok || modelName == "" {
					continue
				}

				tenantLLM, err := s.GetAPIKey(ctx, tenantID, modelName)
				if err == nil && tenantLLM != nil {
					params[tenantKey] = tenantLLM.ID
				} else {
					params[tenantKey] = int64(0)
				}
			}
		}
	}

	return params
}

// GetTenantList get tenant list for a user
func (s *TenantService) GetTenantList(ctx context.Context, userID string) ([]*TenantListItem, error) {
	tenants, err := s.userTenantDAO.GetTenantsByUserID(ctx, dao.DB, userID)
	if err != nil {
		return nil, err
	}

	result := make([]*TenantListItem, len(tenants))

	for i, t := range tenants {
		// Parse update_date and calculate delta_seconds
		var deltaSeconds float64
		if t.UpdateDate != "" {
			deltaSeconds, err = common.DeltaSeconds(t.UpdateDate)
			if err != nil {
				return nil, err
			}
		}

		result[i] = &TenantListItem{
			TenantID:     t.TenantID,
			Role:         t.Role,
			Nickname:     t.Nickname,
			Email:        t.Email,
			Avatar:       t.Avatar,
			UpdateDate:   t.UpdateDate,
			DeltaSeconds: deltaSeconds,
		}
	}

	return result, nil
}

// CreateMetadataStore creates the document metadata table for a tenant
func (s *TenantService) CreateMetadataStore(ctx context.Context, tenantID string) (common.ErrorCode, error) {
	// Call document engine to create doc meta table
	err := s.docEngine.CreateMetadataStore(ctx, tenantID)
	if err != nil {
		return common.CodeServerError, fmt.Errorf("failed to create metadata table: %w", err)
	}

	return common.CodeSuccess, nil
}

// DeleteMetadataStore deletes the document metadata table for a tenant
func (s *TenantService) DeleteMetadataStore(ctx context.Context, tenantID string) (common.ErrorCode, error) {
	// Call document engine to delete doc meta table
	err := s.docEngine.DropMetadataStore(ctx, tenantID)
	if err != nil {
		return common.CodeServerError, fmt.Errorf("failed to delete doc meta table: %w", err)
	}

	return common.CodeSuccess, nil
}

// InsertMetadataFromFile validates the entire uploaded batch before writing to the document store.
func (s *TenantService) InsertMetadataFromFile(ctx context.Context, tenantID string, input common.DatasetImport) (interface{}, common.ErrorCode, error) {
	if len(input.Chunks) == 0 {
		return nil, common.CodeDataError, fmt.Errorf("no chunks found in file")
	}

	seen := map[[2]string]bool{}
	for _, row := range input.Chunks {
		kbID, _ := row["kb_id"].(string)
		docID, _ := row["id"].(string)
		if strings.TrimSpace(kbID) == "" || strings.TrimSpace(docID) == "" {
			return nil, common.CodeDataError, fmt.Errorf("metadata identities are required")
		}
		pair := [2]string{kbID, docID}
		fields, ok := row["meta_fields"].(map[string]any)
		if seen[pair] || !ok || fields == nil {
			return nil, common.CodeDataError, fmt.Errorf("invalid or duplicate metadata row")
		}
		seen[pair] = true
		if _, err := DecodeDocumentMetadata(fields); err != nil {
			return nil, common.CodeDataError, err
		}
		kb, err := dao.NewKnowledgebaseDAO().GetReadableByID(ctx, dao.DB, kbID, tenantID)
		if err != nil || kb.TenantID != tenantID {
			return nil, common.CodeForbidden, fmt.Errorf("metadata dataset must belong to tenant")
		}
		var count int64
		if err := dao.DB.WithContext(ctx).Model(&entity.Document{}).Where("id = ? AND kb_id = ? AND status = ?", docID, kbID, string(entity.StatusValid)).Count(&count).Error; err != nil {
			return nil, common.CodeServerError, err
		}
		if count != 1 {
			return nil, common.CodeDataError, fmt.Errorf("metadata document does not belong to dataset")
		}
	}
	if err := NewMetadataService(s.docEngine).EnsureMetadataStore(ctx, tenantID); err != nil {
		return nil, common.CodeServerError, errors.New("metadata store unavailable")
	}
	result, err := s.docEngine.InsertMetadata(ctx, input.Chunks, tenantID)
	if err != nil {
		return nil, common.CodeServerError, fmt.Errorf("failed to insert metadata: %w", err)
	}

	return result, common.CodeSuccess, nil
}

// ModelItem describes one tenant default-model selection.
type ModelItem struct {
	ModelID       *ModelReference `json:"model_id,omitempty"`
	ModelProvider *string         `json:"model_provider"`
	ModelInstance *string         `json:"model_instance"`
	ModelName     *string         `json:"model_name"`
	ModelType     string          `json:"model_type"`
	Enable        bool            `json:"enable"`
}

// GetDefaultModelName returns the stored reference unchanged, or empty when unset.
func (s *TenantService) GetDefaultModelName(ctx context.Context, tenantID string, modelType entity.ModelType) (string, error) {
	tenant, err := s.tenantDAO.GetByID(ctx, dao.DB, tenantID)
	if err != nil {
		return "", err
	}
	return tenantDefaultModelName(tenant, modelType)
}
func optionalModelSelector(value *string) string {
	if value == nil {
		return ""
	}
	return *value
}

func tenantDefaultModelName(tenant *entity.Tenant, modelType entity.ModelType) (string, error) {
	switch modelType {
	case entity.ModelTypeChat:
		return tenant.LLMID, nil
	case entity.ModelTypeEmbedding:
		return tenant.EmbdID, nil
	case entity.ModelTypeRerank:
		return tenant.RerankID, nil
	case entity.ModelTypeSpeech2Text:
		return tenant.ASRID, nil
	case entity.ModelTypeImage2Text:
		return tenant.Img2TxtID, nil
	case entity.ModelTypeOCR:
		return optionalModelSelector(tenant.OCRID), nil
	case entity.ModelTypeTTS:
		return optionalModelSelector(tenant.TTSID), nil
	default:
		return "", fmt.Errorf("unsupported default model type: %s", modelType)
	}
}

// GetModelInfo parses and validates a stored tenant default-model identifier.
func (s *TenantService) GetModelInfo(ctx context.Context, tenantID, defaultModel, modelType string) (*string, *string, *string, bool, error) {
	typ, err := normalizeCustomModelType(modelType)
	if err != nil {
		return nil, nil, nil, false, err
	}
	name, instance, provider, err := splitModelInstance(defaultModel)
	if builtin, ok := builtinEmbeddingName(defaultModel); ok && typ == entity.ModelTypeEmbedding {
		name, instance, provider = builtin, "default", "Builtin"
	} else if err != nil {
		return nil, nil, nil, false, err
	}
	_, _, _, err = s.tenantModels().getModelConfig(ctx, dao.DB, tenantID, defaultModel, typ)
	if errors.Is(err, errModelDisabled) || errors.Is(err, errModelInstanceDisabled) {
		return &provider, &instance, &name, false, nil
	}
	if err != nil {
		return nil, nil, nil, false, err
	}
	return &provider, &instance, &name, true, nil
}

// ListTenantDefaultModels lists the valid default models of the user's owned tenant.
func (s *TenantService) ListTenantDefaultModels(ctx context.Context, userID string) ([]ModelItem, error) {
	tenantInfos, err := s.tenantDAO.GetInfoByUserID(ctx, dao.DB, userID)
	if err != nil {
		return nil, err
	}
	if len(tenantInfos) == 0 {
		return nil, nil
	}

	ownedTenant := tenantInfos[0]
	var result []ModelItem
	appendModel := func(defaultModel, lookupType, responseType string) {
		if defaultModel == "" {
			return
		}
		provider, instance, name, enabled, modelErr := s.GetModelInfo(ctx, ownedTenant.TenantID, defaultModel, lookupType)
		if modelErr == nil {
			result = append(result, ModelItem{
				ModelProvider: provider,
				ModelInstance: instance,
				ModelName:     name,
				ModelType:     responseType,
				Enable:        enabled,
			})
		}
	}

	appendModel(ownedTenant.LLMID, "chat", "llm")
	appendModel(ownedTenant.EmbDID, "embedding", "embedding")
	appendModel(ownedTenant.RerankID, "rerank", "rerank")
	appendModel(ownedTenant.ASRID, "asr", "asr")
	appendModel(ownedTenant.Img2TxtID, "image2text", "image2text")
	appendModel(optionalModelSelector(ownedTenant.TTSID), "tts", "tts")
	appendModel(optionalModelSelector(ownedTenant.OCRID), "ocr", "ocr")
	return result, nil
}

// Tenant.embd_id stores the entire reference in a varchar(128). Keep
// catalog choices writable without restricting legacy registered bindings.
func validateBuiltinDefault(name, instance string, typ entity.ModelType) error {
	if !utf8.ValidString(name) || utf8.RuneCountInString(name+"@Builtin") > 128 || strings.IndexFunc(name, func(r rune) bool { return !unicode.IsPrint(r) }) >= 0 {
		return fmt.Errorf("invalid builtin default model name")
	}
	_, _, err := configuredBuiltinEmbedding(name, instance, typ)
	return err
}

// AvailableBuiltinEmbedding returns only the public selection fields. A
// tenant can switch back from a registered model without a synthetic ID.
func (s *TenantService) AvailableBuiltinEmbedding(ctx context.Context, userID string) (*ModelItem, error) {
	name := strings.TrimSpace(common.GetEnv(common.EnvTEIModel))
	if err := validateBuiltinDefault(name, "default", entity.ModelTypeEmbedding); err != nil {
		return nil, nil
	}
	tenantID, err := activeOwnedModelTenant(ctx, userID)
	if err != nil {
		return nil, err
	}
	if err := checkBuiltinEnrollment(dao.DB.WithContext(ctx), tenantID, name, true); err != nil {
		if errors.Is(err, gorm.ErrRecordNotFound) || errors.Is(err, errModelDisabled) {
			return nil, nil
		}
		return nil, err
	}
	provider, instance := "Builtin", "default"
	return &ModelItem{ModelProvider: &provider, ModelInstance: &instance, ModelName: &name, ModelType: "embedding", Enable: true}, nil
}

// SetTenantDefaultModels validates and stores one default model selection.
func (s *TenantService) SetTenantDefaultModels(ctx context.Context, userID, modelProvider, modelInstance, modelName, modelType, modelID string) error {
	typ, err := normalizeCustomModelType(modelType)
	if err != nil {
		return err
	}
	columns := map[entity.ModelType]string{
		entity.ModelTypeChat:        "llm_id",
		entity.ModelTypeEmbedding:   "embd_id",
		entity.ModelTypeRerank:      "rerank_id",
		entity.ModelTypeSpeech2Text: "asr_id",
		entity.ModelTypeImage2Text:  "img2txt_id",
		entity.ModelTypeTTS:         "tts_id",
		entity.ModelTypeOCR:         "ocr_id",
	}
	column, ok := columns[typ]
	if !ok {
		return fmt.Errorf("model type %s is invalid", modelType)
	}
	if modelID != "" && !models.IsRegisteredModelID(modelID) {
		return fmt.Errorf("invalid registered model ID")
	}
	return dao.DB.WithContext(ctx).Transaction(func(tx *gorm.DB) error {
		lock := clause.Locking{Strength: "UPDATE"}
		var owner entity.UserTenant
		if err := tx.Clauses(lock).Where("user_id = ? AND role = ? AND status = ?", userID, "owner", "1").Take(&owner).Error; err != nil {
			return err
		}
		var tenant entity.Tenant
		if err := tx.Clauses(lock).Where("id = ? AND status = ?", owner.TenantID, "1").Take(&tenant).Error; err != nil {
			return err
		}
		if modelID == "" && modelProvider == "Builtin" {
			if err := validateBuiltinDefault(modelName, modelInstance, typ); err != nil {
				return err
			}
			if err := checkBuiltinEnrollment(tx.Clauses(clause.Locking{Strength: "SHARE"}), tenant.ID, modelName, true); err != nil {
				return err
			}
			return tx.Model(&tenant).Updates(map[string]any{"embd_id": modelName + "@Builtin", "tenant_embd_id": nil}).Error
		}
		if modelID == "" && (modelProvider != "" || modelInstance != "" || modelName != "") {
			// A catalog entry can supply metadata for inference, but does not
			// authorize a default. Resolve the registration under the owner lock.
			var provider entity.TenantModelProvider
			if err := dao.LookupTenantProvider(tx, tenant.ID, modelProvider, &provider); err != nil {
				return err
			}
			var instance entity.TenantModelInstance
			if err := dao.LookupModelInstance(tx, provider.ID, modelInstance, &instance); err != nil {
				return err
			}
			var matches []string
			if err := tx.Model(&entity.TenantModel{}).Where("provider_id = ? AND instance_id = ? AND model_name = ?", provider.ID, instance.ID, modelName).
				Limit(2).Pluck("id", &matches).Error; err != nil {
				return err
			}
			if len(matches) != 1 || matches[0] == "" {
				return fmt.Errorf("model registration unavailable")
			}
			modelID = matches[0]
			modelInstance = instance.InstanceName
		}
		if modelID != "" {
			if err := s.tenantModels().repairMissingModelTypes(tx, tenant.ID, "", modelID); err != nil {
				return err
			}
			stored, instance, provider, err := getModelInstanceAndProviderByID(ctx, tx.Clauses(clause.Locking{Strength: "SHARE"}), tenant.ID, modelID, typ)
			if err != nil {
				return err
			}
			if modelProvider != "" {
				var selected entity.TenantModelProvider
				if err := dao.LookupTenantProvider(tx, tenant.ID, modelProvider, &selected); err != nil {
					return err
				}
				if selected.ID != provider.ID {
					return fmt.Errorf("model selection conflicts with model_id")
				}
			}
			if modelInstance != "" && modelInstance != instance.InstanceName ||
				modelName != "" && modelName != stored.ModelName {
				return fmt.Errorf("model selection conflicts with model_id")
			}
			modelProvider, modelInstance, modelName = provider.ProviderName, instance.InstanceName, stored.ModelName
			svc := s.tenantModels()
			if svc.providerManager == nil {
				return fmt.Errorf("provider catalog unavailable")
			}
			definition := svc.providerManager.FindProvider(modelProvider)
			if definition == nil {
				return fmt.Errorf("model provider unavailable")
			}
			model, err := svc.registeredModelDefinition(definition, &stored)
			if err != nil {
				return err
			}
			if _, _, _, err := svc.getModelConfigFromProviderInstance(tx.Statement.Context, definition, &instance, modelName, model, typ, nil); err != nil {
				return err
			}
		}
		defaultModel := ""
		if modelProvider != "" || modelInstance != "" || modelName != "" {
			if modelProvider == "" || modelInstance == "" || modelName == "" ||
				strings.Contains(modelProvider, "@") || strings.Contains(modelInstance, "@") {
				return fmt.Errorf("model provider, instance and name must form a valid selection")
			}
			defaultModel = fmt.Sprintf("%s@%s@%s", modelName, modelInstance, modelProvider)
		}
		updates := map[string]interface{}{column: defaultModel}
		if defaultModel == "" && (typ == entity.ModelTypeTTS || typ == entity.ModelTypeOCR) {
			updates[column] = nil
		}
		updates["tenant_"+column] = nil
		if models.IsRegisteredModelID(modelID) {
			updates["tenant_"+column] = modelID
		}
		return tx.Model(&tenant).Updates(updates).Error
	})
}

// NewTenantServiceWithModels shares the authorized catalog and driver factory with
// inference when an application supplies an explicit model service.
func NewTenantServiceWithModels(models *ModelProviderService) *TenantService {
	s := NewTenantService()
	s.modelProvider = models
	return s
}
func (s *TenantService) tenantModels() *ModelProviderService {
	if s.modelProvider != nil {
		return s.modelProvider
	}
	return NewModelProviderService()
}
