package service

import (
	"strings"

	"multirag/internal/dao"
	"multirag/internal/entity"
)

// ModelLabelID prefers an explicit binding, even when it is stale. Older
// datasets may have a registration ID only in the original model field.
func ModelLabelID(binding *string, raw string) (string, bool) {
	if binding != nil && strings.TrimSpace(*binding) != "" {
		return RegisteredSelector(strings.TrimSpace(*binding))
	}
	return RegisteredSelector(strings.TrimSpace(raw))
}

// ResolveTenantModelDisplayName formats a capability-matched registration
// from an owner-scoped page. It never looks up credentials or changes a binding.
func ResolveTenantModelDisplayName(binding *string, raw string, capability entity.ModelType, labels map[string]dao.TenantModelLabel) string {
	fallback := strings.TrimSpace(raw)
	id, ok := ModelLabelID(binding, raw)
	if !ok {
		return fallback
	}
	m, found := labels[id]
	if !found || m.ModelType&int(capability) == 0 {
		return fallback
	}
	model, instance, provider := strings.TrimSpace(m.ModelName), strings.TrimSpace(m.InstanceName), strings.TrimSpace(m.ProviderName)
	if model == "" || instance == "" || provider == "" {
		return fallback
	}
	return model + "@" + instance + "@" + provider
}
