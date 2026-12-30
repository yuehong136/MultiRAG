package service

import (
	"context"
	"errors"
	"fmt"
	"net"
	"slices"
	"strings"
	"time"

	"multirag/internal/common"
	"multirag/internal/entity"
	"multirag/internal/entity/models"
)

// CheckConnectionModelInfo is a custom model selected in a connection draft.
// The instance editor uses InstanceModelInfo for its model_info declarations.
type CheckConnectionModelInfo struct {
	ModelName  string               `json:"model_name"`
	ModelTypes []string             `json:"model_types"`
	MaxTokens  *int                 `json:"max_tokens"`
	Tools      *bool                `json:"is_tools,omitempty"`
	Extra      instanceModelOptions `json:"extra,omitempty"`
}

type CheckConnectionRequest struct {
	APIKey         *string                    `json:"api_key,omitempty"`
	Region         string                     `json:"region,omitempty"`
	BaseURL        string                     `json:"base_url,omitempty"`
	InstanceID     string                     `json:"instance_id,omitempty"`
	ModelInfo      []InstanceModelInfo        `json:"model_info,omitempty"`
	ModelIDs       []string                   `json:"model_ids,omitempty"`
	CustomModel    *CheckConnectionModelInfo  `json:"custom_model,omitempty"`
	CustomModels   []CheckConnectionModelInfo `json:"custom_models,omitempty"`
	ConnectionOnly bool                       `json:"-"`
}

// Explicit draft selections and the instance inventory must agree before
// anything can contact a potentially billable endpoint.
func (m *ModelProviderService) selectedModels(provider string, req CheckConnectionRequest) ([]InstanceModelInfo, error) {
	if req.ModelInfo != nil {
		if req.ModelIDs != nil || req.CustomModel != nil || req.CustomModels != nil || len(req.ModelInfo) == 0 {
			return nil, errInvalidModelChange
		}
		entries := slices.Clone(req.ModelInfo)
		for i := range entries {
			entry := &entries[i]
			if len(entry.Types) == 0 {
				def := m.providerManager.FindProvider(provider)
				preset := m.providerManager.FindModel(def, entry.Name)
				switch {
				case preset != nil:
					entry.Types = preset.ModelTypes
				case strings.EqualFold(provider, "OpenAI-API-Compatible"):
					entry.Types = models.InferCompatibleModelTypes(entry.Name)
				default:
					return nil, errInvalidModelChange
				}
			}
			if entry.MaxTokens == nil {
				entry.MaxTokens = new(int)
			}
		}
		return entries, nil
	}
	if req.CustomModel != nil && req.CustomModels != nil {
		return nil, errInvalidModelChange
	}
	custom := req.CustomModels
	if req.CustomModel != nil {
		custom = []CheckConnectionModelInfo{*req.CustomModel}
	}
	if req.ModelIDs == nil && custom == nil {
		return nil, nil
	}
	if len(custom)+len(req.ModelIDs) > 100 || len(custom)+len(req.ModelIDs) == 0 {
		return nil, errInvalidModelChange
	}
	var entries []InstanceModelInfo
	for _, v := range custom {
		entry := InstanceModelInfo{Name: v.ModelName, Types: v.ModelTypes, MaxTokens: v.MaxTokens}
		entry.Extra = v.Extra
		if v.Tools != nil {
			if v.Extra.Tools != nil && *v.Extra.Tools != *v.Tools {
				return nil, errInvalidModelChange
			}
			entry.Extra.Tools = v.Tools
		}
		entries = append(entries, entry)
	}
	if len(req.ModelIDs) > 0 {
		inventory, err := m.catalogInventory(provider, req.Region)
		if err != nil {
			return nil, err
		}
		presets := make(map[string]InstanceModelInfo, len(inventory))
		for _, model := range inventory {
			presets[model.Name] = model
		}
		for _, name := range req.ModelIDs {
			model, ok := presets[name]
			if !ok {
				return nil, errInvalidModelChange
			}
			entries = append(entries, model)
		}
	}
	return entries, nil
}

func (m *ModelProviderService) CheckConnection(ctx context.Context, providerName, userID string, req CheckConnectionRequest) (*ProviderVerification, common.ErrorCode, error) {
	if err := ctx.Err(); err != nil {
		return nil, common.CodeServerError, err
	}
	if req.ConnectionOnly && (req.ModelIDs != nil || req.ModelInfo != nil || req.CustomModel != nil || req.CustomModels != nil || req.InstanceID != "") {
		return nil, common.CodeArgumentError, errInvalidModelChange
	}
	if req.InstanceID != "" {
		if !models.IsRegisteredModelID(req.InstanceID) {
			return nil, common.CodeArgumentError, errInvalidModelChange
		}
		return m.CheckInstanceConnection(ctx, providerName, req.InstanceID, userID, "", req)
	}
	if _, err := activeOwnedModelTenant(ctx, userID); err != nil {
		return nil, common.CodeForbidden, errors.New("No authorization.")
	}
	if m.providerManager == nil {
		return nil, common.CodeServerError, errors.New("Provider catalog unavailable.")
	}
	provider := m.providerManager.FindProvider(providerName)
	if provider == nil {
		return nil, common.CodeNotFound, errors.New("Provider not found.")
	}
	if req.APIKey == nil {
		if !strings.EqualFold(provider.Name, "FunASR") {
			return nil, common.CodeArgumentError, errors.New("api_key is required.")
		}
		req.APIKey = new(string)
	}
	region := normalizeModelRegion(req.Region)
	if !strings.EqualFold(provider.Name, "Bedrock") && provider.URL[region] == "" && !(region == "default" && strings.EqualFold(provider.Class, "local")) {
		return nil, common.CodeArgumentError, errors.New("Unsupported provider region.")
	}
	if strings.EqualFold(provider.Class, "local") && strings.TrimSpace(req.BaseURL) == "" {
		return nil, common.CodeArgumentError, errors.New("Local provider requires base_url.")
	}
	if provider.Name == "HuggingFace" && models.IsHuggingFaceInferenceRoot(req.BaseURL) && !validDiscoveryURL(req.BaseURL, *req.APIKey != "") {
		return nil, common.CodeArgumentError, errInvalidModelChange
	}
	if provider.Name == "StepFun" && !validRegionalEndpoint(provider, &providerInstanceExtra{Region: region, BaseURL: strings.TrimSpace(req.BaseURL)}) {
		return nil, common.CodeArgumentError, errors.New("StepFun endpoint conflicts with region.")
	}
	extra, err := EncodeProviderInstanceExtra(region, req.BaseURL)
	if err != nil {
		return nil, common.CodeArgumentError, errors.New("Invalid provider endpoint.")
	}
	driver, config, err := instanceModelDriver(provider, &entity.TenantModelInstance{APIKey: strings.TrimSpace(*req.APIKey), Extra: extra, Status: "active"}, m.driverFactory)
	if err != nil {
		return nil, common.CodeArgumentError, errors.New("Invalid provider credentials or endpoint.")
	}
	if req.ConnectionOnly {
		code, err := checkWithoutInference(ctx, config, driver)
		return nil, code, err
	}
	selected, err := m.selectedModels(provider.Name, req)
	if err != nil {
		return nil, common.CodeArgumentError, errInvalidModelChange
	}
	for _, entry := range selected {
		if !entry.Extra.valid(provider.Name, entry.Types) {
			return nil, common.CodeArgumentError, errInvalidModelChange
		}
	}
	if selected == nil && !(provider.Name == "HuggingFace" && models.IsHuggingFaceInferenceRoot(req.BaseURL)) {
		// An implicit catalog is not consent to probe every billed model.
		presets, err := m.catalogInventory(provider.Name, req.Region)
		if err != nil {
			return nil, common.CodeArgumentError, errInvalidModelChange
		}
		if len(presets) > 0 && !strings.EqualFold(provider.Name, "FunASR") {
			selected = presets[:1]
		}
	}
	return verifyProviderModel(ctx, driver, config, provider.Name, selected)
}

// The CLI connectivity command must not run an implicit chat or embedding.
// These drivers only implement CheckConnection by invoking a model.
func checkWithoutInference(ctx context.Context, config *models.APIConfig, driver models.ModelDriver) (common.ErrorCode, error) {
	switch driver.(type) {
	case *models.BuiltinModel, *models.XunFeiModel:
		return common.CodeServerError, fmt.Errorf("provider connection check is unsupported: %w", models.ErrUnsupportedCapability)
	}
	return probeProviderConnection(ctx, config, driver.CheckConnection)
}

// A catalog probe only checks the connection, never an individual model.
// Use the same deadline and safe error surface for new and stored connections.
func probeProviderConnection(ctx context.Context, config *models.APIConfig, check func(context.Context, *models.APIConfig) error) (common.ErrorCode, error) {
	probe, cancel := context.WithTimeout(ctx, 30*time.Second)
	defer cancel()
	config.Context = probe
	err := probe.Err()
	if err == nil {
		err = check(probe, config)
	}
	var transport net.Error
	switch {
	case errors.Is(probe.Err(), context.Canceled):
		return common.CodeServerError, context.Canceled
	case errors.Is(probe.Err(), context.DeadlineExceeded), errors.Is(err, context.DeadlineExceeded), errors.As(err, &transport) && transport.Timeout():
		return common.CodeServerError, fmt.Errorf("Provider connection timed out: %w", context.DeadlineExceeded)
	case errors.Is(err, context.Canceled):
		return common.CodeServerError, context.Canceled
	case errors.Is(err, models.ErrUnsupportedCapability):
		return common.CodeServerError, fmt.Errorf("provider connection check is unsupported: %w", models.ErrUnsupportedCapability)
	case err != nil:
		return common.CodeServerError, errors.New("Provider connection failed.")
	default:
		return common.CodeSuccess, nil
	}
}
