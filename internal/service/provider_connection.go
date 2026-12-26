package service

import (
	"context"
	"errors"
	"fmt"
	"net"
	"strings"
	"time"

	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/entity"
	"multirag/internal/entity/models"
)

// CheckConnectionRequest probes submitted credentials without persisting them.
type CheckConnectionRequest struct {
	APIKey  *string `json:"api_key"`
	Region  string  `json:"region"`
	BaseURL string  `json:"base_url"`
}

func (m *ModelProviderService) CheckConnection(ctx context.Context, providerName, userID string, req CheckConnectionRequest) (common.ErrorCode, error) {
	if req.APIKey == nil {
		return common.CodeArgumentError, errors.New("api_key is required.")
	}
	if err := ctx.Err(); err != nil {
		return common.CodeServerError, err
	}
	// Resolve active ownership before making any external request.
	var count int64
	err := dao.DB.WithContext(ctx).Model(&entity.UserTenant{}).
		Joins("JOIN t_ai_tenants t ON t.id = t_ai_user_tenants.tenant_id AND t.status = ?", "1").
		Where("t_ai_user_tenants.user_id = ? AND t_ai_user_tenants.status = ? AND t_ai_user_tenants.role = ?", userID, "1", "owner").Count(&count).Error
	if err != nil {
		if ctx.Err() != nil {
			return common.CodeServerError, ctx.Err()
		}
		return common.CodeServerError, errors.New("Unable to authorize provider check.")
	}
	if userID == "" || count == 0 {
		return common.CodeForbidden, errors.New("No authorization.")
	}
	if m.providerManager == nil {
		return common.CodeServerError, errors.New("Provider catalog unavailable.")
	}
	provider := m.providerManager.FindProvider(providerName)
	if provider == nil {
		return common.CodeNotFound, errors.New("Provider not found.")
	}
	region := normalizeModelRegion(req.Region)
	// A submitted region must never silently select another region's endpoint.
	if !strings.EqualFold(provider.Name, "Bedrock") && provider.URL[region] == "" && !(region == "default" && strings.EqualFold(provider.Class, "local")) {
		return common.CodeArgumentError, errors.New("Unsupported provider region.")
	}
	if strings.EqualFold(provider.Class, "local") && strings.TrimSpace(req.BaseURL) == "" {
		return common.CodeArgumentError, errors.New("Local provider requires base_url.")
	}
	extra, err := EncodeProviderInstanceExtra(region, req.BaseURL)
	if err != nil {
		return common.CodeArgumentError, errors.New("Invalid provider endpoint.")
	}
	driver, config, err := instanceModelDriver(provider, &entity.TenantModelInstance{APIKey: strings.TrimSpace(*req.APIKey), Extra: extra, Status: "active"}, m.driverFactory)
	if err != nil {
		return common.CodeArgumentError, errors.New("Invalid provider credentials or endpoint.")
	}
	return probeProviderConnection(ctx, config, driver.CheckConnection)
}

// A catalog probe only checks the connection, never an individual model.
// Use the same deadline and safe error surface for new and stored connections.
func probeProviderConnection(ctx context.Context, config *models.APIConfig, check func(*models.APIConfig) error) (common.ErrorCode, error) {
	probe, cancel := context.WithTimeout(ctx, 30*time.Second)
	defer cancel()
	config.Context = probe
	err := probe.Err()
	if err == nil {
		err = check(config)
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
		return common.CodeServerError, errors.New("provider connection check is unsupported")
	case err != nil:
		return common.CodeServerError, errors.New("Provider connection failed.")
	default:
		return common.CodeSuccess, nil
	}
}
