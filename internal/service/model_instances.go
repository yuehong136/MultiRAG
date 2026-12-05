package service

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/url"
	"slices"
	"strings"

	"gorm.io/gorm"
	"gorm.io/gorm/clause"
	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/entity"
	"multirag/internal/entity/models"
)

var (
	errModelDisabled         = errors.New("model is disabled")
	errModelInstanceDisabled = errors.New("model instance is disabled")
)

type providerInstanceExtra struct {
	Region  string `json:"region"`
	BaseURL string `json:"base_url,omitempty"`
}

func decodeProviderInstanceExtra(raw string) (*providerInstanceExtra, error) {
	extra := &providerInstanceExtra{}
	if strings.TrimSpace(raw) != "" {
		if err := json.Unmarshal([]byte(raw), extra); err != nil {
			return nil, fmt.Errorf("invalid model instance extra: %w", err)
		}
	}
	extra.Region = normalizeModelRegion(extra.Region)
	extra.BaseURL = strings.TrimSpace(extra.BaseURL)
	if extra.BaseURL != "" {
		parsed, err := url.Parse(extra.BaseURL)
		if err != nil || (parsed.Scheme != "http" && parsed.Scheme != "https") || parsed.Host == "" || parsed.User != nil || parsed.RawQuery != "" || parsed.Fragment != "" {
			return nil, fmt.Errorf("model base URL must be an HTTP(S) endpoint without credentials, query or fragment")
		}
	}
	return extra, nil
}
func encodeProviderInstanceExtra(region, baseURL string) (string, error) {
	raw, err := json.Marshal(providerInstanceExtra{Region: region, BaseURL: baseURL})
	if err != nil {
		return "", err
	}
	extra, err := decodeProviderInstanceExtra(string(raw))
	if err != nil {
		return "", err
	}
	raw, err = json.Marshal(extra)
	return string(raw), err
}
func instanceModelDriver(provider *models.Provider, instance *entity.TenantModelInstance, factories ...models.DriverFactory) (models.ModelDriver, *models.APIConfig, error) {
	if provider == nil || instance == nil {
		return nil, nil, fmt.Errorf("provider not found")
	}
	if instance.Status != "active" {
		return nil, nil, errModelInstanceDisabled
	}
	extra, err := decodeProviderInstanceExtra(instance.Extra)
	if err != nil {
		return nil, nil, err
	}
	baseURL := extra.BaseURL
	if baseURL == "" {
		baseURL = provider.URL[extra.Region]
	}
	if strings.TrimSpace(baseURL) == "" && !strings.EqualFold(provider.Name, "Bedrock") {
		return nil, nil, fmt.Errorf("model base URL is missing")
	}
	if instance.APIKey == "" && !providerAllowsEmptyModelKey(provider.Name) {
		return nil, nil, fmt.Errorf("model API key is missing")
	}
	var factory models.DriverFactory = models.NewModelFactory()
	if len(factories) > 0 && factories[0] != nil {
		factory = factories[0]
	}
	// Bedrock derives native runtime/control endpoints from validated credentials
	// when no instance override exists. Other drivers still require an endpoint.
	urls := map[string]string{}
	if baseURL != "" {
		urls["default"] = baseURL
		urls[extra.Region] = baseURL
	}
	driver, err := factory.CreateModelDriver(provider.Name, urls, provider.URLSuffix)
	return driver, &models.APIConfig{APIKey: &instance.APIKey, Region: &extra.Region}, err
}

type customModelExtra struct {
	MaxTokens    int      `json:"max_tokens"`
	MaxDimension int      `json:"max_dimension"`
	Dimensions   []int    `json:"dimensions"`
	Thinking     *bool    `json:"thinking,omitempty"`
	ModelTypes   []string `json:"model_types,omitempty"`
}

func decodeCustomModelExtra(raw string) (*customModelExtra, error) {
	extra := &customModelExtra{}
	if err := json.Unmarshal([]byte(raw), extra); err != nil {
		return nil, fmt.Errorf("invalid custom model extra: %w", err)
	}
	var fields map[string]json.RawMessage
	if err := json.Unmarshal([]byte(raw), &fields); err != nil || fields["max_tokens"] == nil || string(fields["max_tokens"]) == "null" || extra.MaxTokens < 0 {
		return nil, fmt.Errorf("custom model max_tokens must be a nonnegative integer")
	}
	return extra, nil
}
func normalizeCustomModelType(raw string) (entity.ModelType, error) {
	switch raw {
	case "vision":
		raw = string(entity.ModelTypeImage2Text)
	case "asr":
		raw = string(entity.ModelTypeSpeech2Text)
	}
	switch entity.ModelType(raw) {
	case entity.ModelTypeChat, entity.ModelTypeImage2Text, entity.ModelTypeSpeech2Text, entity.ModelTypeEmbedding, entity.ModelTypeRerank, entity.ModelTypeTTS, entity.ModelTypeOCR, documentParseType:
		return entity.ModelType(raw), nil
	default:
		return "", fmt.Errorf("invalid model type")
	}
}

var errCustomModelExists = errors.New("model already exists")
var errProviderInstanceExists = errors.New("provider instance already exists")

// AddCustomModel remains the single-declaration entry used by the CLI consumer.
func (m *ModelProviderService) AddCustomModel(request *ModelRequest, userID string) (common.ErrorCode, error) {
	if request == nil {
		return common.CodeBadRequest, fmt.Errorf("request is required")
	}
	return m.AddModel(context.Background(), &AddModelRequest{ProviderName: request.ProviderName, InstanceName: request.InstanceName, Models: []ModelRequest{*request}}, userID)
}

func (m *ModelProviderService) instanceModelDefinition(provider *models.Provider, providerID, instanceID, name string) (*models.Model, error) {
	return m.instanceModelDefinitionWithContext(context.Background(), provider, providerID, instanceID, name)
}

func (m *ModelProviderService) catalogModelDefinition(provider *models.Provider, name string) (*models.Model, error) {
	model, err := m.providerManager.GetModelByName(provider.Name, name)
	if err != nil {
		return nil, err
	}
	if canonical, err := m.providerManager.GetModelByNameOrAlias(name); err == nil {
		definition := *model
		definition.MaxDimension = canonical.MaxDimension
		definition.Dimensions = canonical.Dimensions
		return &definition, nil
	}
	return model, nil
}

func (m *ModelProviderService) instanceModelDefinitionWithContext(ctx context.Context, provider *models.Provider, providerID, instanceID, name string) (*models.Model, error) {
	stored, err := m.modelDAO.GetModelByProviderIDAndInstanceIDAndModelNameWithContext(ctx, providerID, instanceID, name)
	if err != nil {
		if !errors.Is(err, gorm.ErrRecordNotFound) {
			return nil, err
		}
		return m.catalogModelDefinition(provider, name)
	}
	return m.registeredModelDefinition(provider, stored)
}

func (m *ModelProviderService) registeredModelDefinition(provider *models.Provider, stored *entity.TenantModel) (*models.Model, error) {
	if stored.Status != "active" {
		return nil, errModelDisabled
	}
	definition, _ := m.catalogModelDefinition(provider, stored.ModelName)
	// Status-only catalog rows inherit all capabilities. Older custom rows
	// without Extra retain the single capability stored in model_type.
	if stored.Extra == "" || stored.Extra == "{}" {
		if definition != nil {
			return definition, nil
		}
		types, err := normalizeCustomModelTypes(stored.ModelType, nil)
		if err != nil {
			return nil, err
		}
		class := provider.Class
		return &models.Model{Name: stored.ModelName, Class: &class, ModelTypes: types, ModelTypeMap: map[string]bool{types[0]: true}}, nil
	}
	if definition == nil {
		class := provider.Class
		definition = &models.Model{Name: stored.ModelName, Class: &class}
	}
	return modelInfoWithTenantExtra(definition, stored)
}

func (m *ModelProviderService) userInstanceChatModel(providerName, instanceName, modelName, userID string, apiConfig *models.APIConfig, config *models.ChatConfig) (*models.ChatModel, common.ErrorCode, error) {
	if apiConfig != nil && apiConfig.RegisteredModelID != "" {
		driver, resolved, code, err := m.userInferenceModel(providerName, instanceName, modelName, userID, entity.ModelTypeChat, apiConfig)
		if err != nil {
			return nil, code, err
		}
		name := resolved.ModelName
		bound := models.NewChatModel(driver, &name, resolved)
		if config != nil {
			bound.ModelConfig = *config
		}
		applyModelChatDefaults(resolved.ModelInfo, &bound.ModelConfig)
		return bound, common.CodeSuccess, nil
	}
	if apiConfig != nil && apiConfig.ModelID != nil {
		if providerName != "" || instanceName != "" || modelName != "" || *apiConfig.ModelID <= 0 {
			return nil, common.CodeBadRequest, fmt.Errorf("select a positive model_id exclusively")
		}
		tenantID, err := activeOwnedModelTenant(mediaContext(apiConfig), userID)
		if err != nil {
			return nil, common.CodeNotFound, err
		}
		bound, err := m.GetChatModelByIDWithContext(mediaContext(apiConfig), tenantID, *apiConfig.ModelID)
		if err != nil {
			return nil, common.CodeNotFound, err
		}
		if config != nil {
			selected := *config
			selected.ModelClass = bound.ModelConfig.ModelClass
			if selected.Thinking == nil {
				selected.Thinking = bound.ModelConfig.Thinking
			}
			bound.ModelConfig = selected
		}
		return bound, common.CodeSuccess, nil
	}
	for _, part := range []string{providerName, instanceName, modelName} {
		if strings.TrimSpace(part) == "" || strings.Contains(part, "@") {
			return nil, common.CodeBadRequest, fmt.Errorf("invalid model identifier")
		}
	}
	tenants, err := m.userTenantDAO.GetByUserIDAndRole(userID, "owner")
	if err != nil {
		return nil, common.CodeServerError, err
	}
	if len(tenants) == 0 {
		return nil, common.CodeNotFound, fmt.Errorf("user has no tenants")
	}
	bound, err := m.GetChatModelWithContext(mediaContext(apiConfig), tenants[0].TenantID, modelName+"@"+instanceName+"@"+providerName)
	if err != nil {
		return nil, common.CodeDataError, err
	}
	if apiConfig != nil {
		bound.APIConfig.Context = apiConfig.Context
	}
	if config != nil {
		selected := *config
		if selected.Thinking == nil {
			selected.Thinking = bound.ModelConfig.Thinking
		}
		if selected.MaxTokens == nil {
			selected.MaxTokens = bound.ModelConfig.MaxTokens
		}
		selected.ModelClass = bound.ModelConfig.ModelClass
		bound.ModelConfig = selected
	}
	return bound, common.CodeSuccess, nil
}

func createProviderInstanceRow(providerID string, instance *entity.TenantModelInstance) error {
	return dao.DB.Transaction(func(tx *gorm.DB) error {
		var provider entity.TenantModelProvider
		if err := tx.Clauses(clause.Locking{Strength: "UPDATE"}).Where("id = ?", providerID).First(&provider).Error; err != nil {
			return err
		}
		var existing entity.TenantModelInstance
		err := tx.Where("provider_id = ? AND instance_name = ?", providerID, instance.InstanceName).First(&existing).Error
		if err == nil {
			return errProviderInstanceExists
		}
		if !errors.Is(err, gorm.ErrRecordNotFound) {
			return err
		}
		return tx.Create(instance).Error
	})
}

// Keep the first capability in ModelType for existing single-type consumers.
// Older rows without Extra.model_types retain their original capability.
func normalizeCustomModelTypes(primary string, declared []string) ([]string, error) {
	if declared == nil {
		typ, err := normalizeCustomModelType(primary)
		if err != nil {
			return nil, err
		}
		return []string{string(typ)}, nil
	}
	if len(declared) == 0 {
		return nil, fmt.Errorf("model_types must not be empty")
	}
	result := make([]string, 0, len(declared))
	for _, raw := range declared {
		typ, err := normalizeCustomModelType(raw)
		if err != nil {
			return nil, err
		}
		if slices.Contains(result, string(typ)) {
			return nil, fmt.Errorf("duplicate model capability")
		}
		result = append(result, string(typ))
	}
	if primary != "" {
		typ, err := normalizeCustomModelType(primary)
		if err != nil || string(typ) != result[0] {
			return nil, fmt.Errorf("model_type must match first model_types capability")
		}
	}
	return result, nil
}

// PrepareUserChatModel resolves tenant authorization and credentials without provider IO.
func (m *ModelProviderService) PrepareUserChatModel(provider, instance, name, user string, api *models.APIConfig, config *models.ChatConfig) (*models.ChatModel, common.ErrorCode, error) {
	return m.userInstanceChatModel(provider, instance, name, user, api, config)
}
