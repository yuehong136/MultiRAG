package service

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"multirag/internal/dao"
	"net/url"
	"slices"
	"strings"

	"gorm.io/gorm"
	"multirag/internal/common"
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
func EncodeProviderInstanceExtra(region, baseURL string) (string, error) {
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

// Private proxies are valid overrides, but a known regional endpoint
// cannot silently transport a key to another of the provider's regions.
func validRegionalEndpoint(provider *models.Provider, extra *providerInstanceExtra) bool {
	if provider == nil || extra == nil {
		return false
	}
	expected := provider.URL[extra.Region]
	if expected == "" {
		return false
	}
	if extra.BaseURL == "" {
		return true
	}
	target, err := url.Parse(extra.BaseURL)
	if err != nil {
		return false
	}
	for _, endpoint := range provider.URL {
		official, err := url.Parse(endpoint)
		if err != nil || !strings.EqualFold(strings.TrimSuffix(target.Hostname(), "."), official.Hostname()) {
			continue
		}
		if provider.Name != "StepFun" {
			return endpoint == expected
		}
		// China and Step Plan share a host but accept different keys.
		selected, err := url.Parse(expected)
		return err == nil && target.Scheme == selected.Scheme && strings.EqualFold(target.Hostname(), selected.Hostname()) &&
			(target.Port() == "" || target.Port() == "443") && strings.TrimRight(target.EscapedPath(), "/") == selected.EscapedPath() &&
			target.User == nil && !target.ForceQuery && target.RawQuery == "" && target.Fragment == ""
	}
	return true
}

// An explicit instance URL, including the official one, takes precedence over
// operator defaults. Embedding cache identities use the same resolved URL.
func (extra providerInstanceExtra) endpoint(provider *models.Provider) (string, error) {
	if provider.Name == models.AIMLAPIProvider {
		base := models.AIMLAPIEndpoint(extra.BaseURL)
		if !validDiscoveryURL(base, true) {
			return "", fmt.Errorf("invalid AIMLAPI endpoint")
		}
		return base, nil
	}
	if extra.BaseURL != "" {
		return extra.BaseURL, nil
	}
	return provider.URL[extra.Region], nil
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
	if provider.Name == "StepFun" && !validRegionalEndpoint(provider, extra) {
		return nil, nil, fmt.Errorf("StepFun endpoint conflicts with region")
	}
	if provider.Name == "Tencent Hunyuan" && !validRegionalEndpoint(provider, extra) {
		return nil, nil, fmt.Errorf("Hunyuan endpoint conflicts with region")
	}
	baseURL, err := extra.endpoint(provider)
	if err != nil {
		return nil, nil, err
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
	Tools        *bool    `json:"is_tools,omitempty"`
	Verify       string   `json:"verify,omitempty"`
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
	switch entity.ModelTypeFromString(raw) {
	case entity.ModelTypeChat, entity.ModelTypeImage2Text, entity.ModelTypeSpeech2Text, entity.ModelTypeEmbedding, entity.ModelTypeRerank, entity.ModelTypeTTS, entity.ModelTypeOCR, documentParseType:
		return entity.ModelTypeFromString(raw), nil
	default:
		return 0, fmt.Errorf("invalid model type")
	}
}

var errCustomModelExists = errors.New("model already exists")
var errProviderInstanceExists = errors.New("provider instance already exists")

// AddCustomModel registers a single model on a provider instance.
func (m *ModelProviderService) AddCustomModel(ctx context.Context, request *ModelRequest, userID string) (common.ErrorCode, error) {
	if request == nil {
		return common.CodeBadRequest, fmt.Errorf("request is required")
	}
	_, code, err := m.AddModel(ctx, &AddModelRequest{ProviderName: request.ProviderName, InstanceName: request.InstanceName, Models: []ModelRequest{*request}}, userID)
	return code, err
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

func (m *ModelProviderService) instanceModelDefinition(ctx context.Context, db *gorm.DB, provider *models.Provider, providerID, instanceID, name string) (*models.Model, string, error) {
	stored, err := m.modelDAO.GetModelByProviderIDAndInstanceIDAndModelName(ctx, db, providerID, instanceID, name)
	if err != nil {
		if !errors.Is(err, gorm.ErrRecordNotFound) {
			return nil, "", err
		}
		model, err := m.catalogModelDefinition(provider, name)
		return model, "", err
	}
	model, err := m.registeredModelDefinition(provider, stored)
	if err != nil || !models.IsRegisteredModelID(stored.ID) {
		return model, "", err
	}
	return model, stored.ID, nil
}

func (m *ModelProviderService) registeredModelDefinition(provider *models.Provider, stored *entity.TenantModel) (*models.Model, error) {
	if stored.Status != "active" {
		return nil, errModelDisabled
	}
	definition, _ := m.catalogModelDefinition(provider, stored.ModelName)
	if definition == nil {
		class := provider.Class
		definition = &models.Model{Name: stored.ModelName, Class: &class}
	}
	return modelInfoWithTenantExtra(definition, stored)
}

func (m *ModelProviderService) userInstanceChatModel(ctx context.Context, providerName, instanceName, modelName, userID string, apiConfig *models.APIConfig, config *models.ChatConfig) (*models.ChatModel, common.ErrorCode, error) {
	if apiConfig != nil && apiConfig.RegisteredModelID != "" {
		driver, resolved, code, err := m.userInferenceModel(ctx, providerName, instanceName, modelName, userID, entity.ModelTypeChat, apiConfig)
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
		tenantID, err := activeOwnedModelTenant(ctx, userID)
		if err != nil {
			return nil, common.CodeNotFound, err
		}
		bound, err := m.GetChatModelByIDWithContext(ctx, tenantID, fmt.Sprint(*apiConfig.ModelID))
		if err != nil {
			return nil, common.CodeNotFound, err
		}
		if config != nil {
			selected := *config
			selected.ModelClass = bound.ModelConfig.ModelClass
			selected.ContextLength = bound.ModelConfig.ContextLength
			selected.MaxOutput = bound.ModelConfig.MaxOutput
			selected.LimitOutput()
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
	tenants, err := m.userTenantDAO.GetByUserIDAndRole(ctx, dao.DB, userID, "owner")
	if err != nil {
		return nil, common.CodeServerError, err
	}
	if len(tenants) == 0 {
		return nil, common.CodeNotFound, fmt.Errorf("user has no tenants")
	}
	bound, err := m.GetChatModel(ctx, tenants[0].TenantID, modelName+"@"+instanceName+"@"+providerName)
	if err != nil {
		return nil, common.CodeDataError, err
	}
	if apiConfig != nil {
		bound.APIConfig.Context = ctx
	}
	if config != nil {
		selected := *config
		if selected.Thinking == nil {
			selected.Thinking = bound.ModelConfig.Thinking
		}
		selected.ContextLength = bound.ModelConfig.ContextLength
		selected.MaxOutput = bound.ModelConfig.MaxOutput
		selected.LimitOutput()
		selected.ModelClass = bound.ModelConfig.ModelClass
		bound.ModelConfig = selected
	}
	return bound, common.CodeSuccess, nil
}

// A single registration accepts a partial capability hint. Batch declarations,
// replacements, and edits require a complete, valid set.
func registrationTypes(request ModelRequest, single bool) ([]string, error) {
	if !single {
		return normalizeCustomModelTypes(request.ModelType, request.ModelTypes)
	}
	declared := request.ModelTypes
	if declared == nil {
		declared = []string{request.ModelType}
	}
	types := make([]string, 0, len(declared))
	for _, value := range declared {
		kind, err := normalizeCustomModelType(value)
		if err != nil {
			continue
		}
		if slices.Contains(types, kind.String()) {
			return nil, fmt.Errorf("duplicate model capability")
		}
		types = append(types, kind.String())
	}
	return types, nil
}

func normalizeCustomModelTypes(primary string, declared []string) ([]string, error) {
	if declared == nil {
		typ, err := normalizeCustomModelType(primary)
		if err != nil {
			return nil, err
		}
		return []string{typ.String()}, nil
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
		if slices.Contains(result, typ.String()) {
			return nil, fmt.Errorf("duplicate model capability")
		}
		result = append(result, typ.String())
	}
	if primary != "" {
		typ, err := normalizeCustomModelType(primary)
		if err != nil || typ.String() != result[0] {
			return nil, fmt.Errorf("model_type must match first model_types capability")
		}
	}
	return result, nil
}

// PrepareUserChatModel resolves tenant authorization and credentials without provider IO.
func (m *ModelProviderService) PrepareUserChatModel(ctx context.Context, provider, instance, name, user string, api *models.APIConfig, config *models.ChatConfig, usage *common.ModelUsage) (*models.ChatModel, common.ErrorCode, error) {
	bound, code, err := m.userInstanceChatModel(ctx, provider, instance, name, user, api, config)
	if err == nil && usage != nil {
		usage.UserID, usage.Type = user, "chat"
		usage.ModelName = *bound.ModelName
		usage.ProviderName = bound.APIConfig.ProviderName
		usage.InstanceID = bound.APIConfig.InstanceID
		usage.TenantID = bound.APIConfig.TenantID
	}
	return bound, code, err
}
