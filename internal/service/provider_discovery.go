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
	if provider == nil || !strings.EqualFold(provider.Name, "OpenAI-API-Compatible") {
		return nil, common.CodeNotFound
	}
	if request.Region != "" && request.Region != "default" || utf8.RuneCountInString(request.APIKey) > 16384 {
		return nil, common.CodeArgumentError
	}
	key, err := models.CompatibleAccessToken(request.APIKey)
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
	slices.SortFunc(entries, func(a, b models.ListModelResponse) int { return strings.Compare(a.Name, b.Name) })
	rows := make([]map[string]any, 0, len(entries))
	for _, item := range entries {
		if item.MaxTokens == nil || len(item.ModelTypes) == 0 {
			return nil, common.CodeServerError
		}
		rows = append(rows, map[string]any{"model_name": item.Name, "display_name": item.Name, "model_types": item.ModelTypes, "max_tokens": *item.MaxTokens, "is_tools": false, "features": []string{}, "source": "remote", "rank": 500})
	}
	return rows, common.CodeSuccess
}
