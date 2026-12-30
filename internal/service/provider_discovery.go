package service

import (
	"context"
	"errors"
	"net"
	"net/url"
	"slices"
	"strconv"
	"strings"
	"time"
	"unicode/utf8"

	"gorm.io/gorm"

	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/entity"
	"multirag/internal/entity/models"
)

type ProviderDiscoveryRequest struct {
	APIKey  string `json:"api_key"`
	BaseURL string `json:"base_url"`
	Region  string `json:"region"`
}

func validDiscoveryURL(base string, authenticated bool) bool {
	if base != strings.TrimSpace(base) || strings.ContainsAny(base, "\\?#%") || utf8.RuneCountInString(base) > 2048 {
		return false
	}
	u, err := url.Parse(base)
	if err != nil || u.Scheme != "http" && u.Scheme != "https" || u.Hostname() == "" || u.User != nil || strings.HasSuffix(u.Host, ":") {
		return false
	}
	if port := u.Port(); port != "" {
		n, err := strconv.Atoi(port)
		if err != nil || n <= 0 || n > 65535 {
			return false
		}
	}
	for _, segment := range strings.Split(u.Path, "/") {
		if segment == "." || segment == ".." {
			return false
		}
	}
	ip := net.ParseIP(u.Hostname())
	if ip.IsLinkLocalUnicast() || ip.IsMulticast() || ip.IsUnspecified() {
		return false
	}
	return !authenticated || u.Scheme == "https" || ip.IsLoopback()
}

// DiscoverProviderModels reads a complete live inventory using only the
// caller's draft. No saved credential is ever paired with a supplied URL.
func (m *ModelProviderService) DiscoverProviderModels(ctx context.Context, userID, selector string, request ProviderDiscoveryRequest) ([]map[string]any, common.ErrorCode) {
	tenant, err := activeOwnedModelTenant(ctx, userID)
	if err != nil {
		return nil, common.CodeForbidden
	}
	var registered entity.TenantModelProvider
	err = dao.LookupTenantProvider(dao.DB.WithContext(ctx), tenant, selector, &registered)
	if err == nil {
		selector = registered.ProviderName
	} else if !errors.Is(err, gorm.ErrRecordNotFound) {
		return nil, common.CodeServerError
	}
	if m.providerManager == nil {
		return nil, common.CodeServerError
	}
	provider := m.providerManager.FindProvider(selector)
	if provider == nil || provider.Name != models.AIMLAPIProvider && provider.Name != models.GreenPTProvider && provider.Name != "HuggingFace" && !strings.EqualFold(provider.Name, "OpenAI-API-Compatible") {
		return nil, common.CodeNotFound
	}
	if request.Region != "" && request.Region != "default" || utf8.RuneCountInString(request.APIKey) > 16384 {
		return nil, common.CodeArgumentError
	}
	key, err := models.CompatibleAccessToken(request.APIKey)
	if provider.Name == models.AIMLAPIProvider || provider.Name == models.GreenPTProvider {
		if key == "" {
			return nil, common.CodeArgumentError
		}
		if provider.Name == models.AIMLAPIProvider {
			request.BaseURL = models.AIMLAPIEndpoint(request.BaseURL)
		} else if request.BaseURL == "" {
			request.BaseURL = provider.URL["default"]
		}
	}
	if provider.Name == "HuggingFace" && !models.IsHuggingFaceInferenceRoot(request.BaseURL) {
		return nil, common.CodeArgumentError
	}
	if err != nil || !validDiscoveryURL(request.BaseURL, key != "") {
		return nil, common.CodeArgumentError
	}
	var factory models.DriverFactory = models.NewModelFactory()
	if m.driverFactory != nil {
		factory = m.driverFactory
	}
	driver, err := factory.CreateModelDriver(provider.Name, map[string]string{"default": request.BaseURL}, provider.URLSuffix)
	if err != nil {
		return nil, common.CodeServerError
	}
	ctx, cancel := context.WithTimeout(ctx, 30*time.Second)
	defer cancel()
	entries, err := driver.ListModels(ctx, &models.APIConfig{APIKey: &key})
	if err != nil || ctx.Err() != nil {
		return nil, common.CodeServerError
	}
	var presets map[string]InstanceModelInfo
	if provider.Name == models.AIMLAPIProvider || provider.Name == models.GreenPTProvider {
		catalog, err := m.catalogInventory(provider.Name, request.Region)
		if err != nil {
			return nil, common.CodeServerError
		}
		presets = make(map[string]InstanceModelInfo, len(catalog))
		for _, preset := range catalog {
			presets[preset.Name] = preset
		}
	}
	rows := make([]map[string]any, 0, len(entries))
	for _, item := range entries {
		if item.MaxTokens == nil || len(item.ModelTypes) == 0 {
			return nil, common.CodeServerError
		}
		// The live inventory can omit the tool declaration. Combine capabilities
		// without mutating the shared catalog or registering unselected entries.
		types, limit, tools, output := item.ModelTypes, *item.MaxTokens, false, item.MaxOutput
		if preset, ok := presets[item.Name]; ok {
			types = slices.Clone(types)
			for _, kind := range preset.Types {
				if !slices.Contains(types, kind) {
					types = append(types, kind)
				}
			}
			limit = max(limit, *preset.MaxTokens)
			if output == nil {
				output = preset.maxOutput
			}
			tools = preset.Extra.Tools != nil && *preset.Extra.Tools
			delete(presets, item.Name)
		}
		row := discoveryModelRow(item.Name, types, limit, tools, "remote")
		if output != nil {
			row["max_output"] = *output
		}
		rows = append(rows, row)
	}
	for _, preset := range presets {
		tools := preset.Extra.Tools != nil && *preset.Extra.Tools
		row := discoveryModelRow(preset.Name, preset.Types, *preset.MaxTokens, tools, "static")
		if preset.maxOutput != nil {
			row["max_output"] = *preset.maxOutput
		}
		rows = append(rows, row)
	}
	slices.SortFunc(rows, func(a, b map[string]any) int {
		return strings.Compare(a["model_name"].(string), b["model_name"].(string))
	})
	return rows, common.CodeSuccess
}

func discoveryModelRow(name string, types []string, limit int, tools bool, source string) map[string]any {
	features := []string{}
	if tools {
		features = append(features, "is_tools")
	}
	return map[string]any{"model_name": name, "display_name": name, "model_types": types, "max_tokens": limit, "is_tools": tools, "features": features, "source": source, "rank": 500}
}
