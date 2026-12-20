package component

import (
	"context"
	"fmt"
	"multirag/internal/entity"
	"multirag/internal/entity/models"
)

type mediaModelResolver func(context.Context, string, entity.ModelType) (models.ModelDriver, string, *models.APIConfig, error)
type mediaResolverKey struct{}
type mediaTenantKey struct{}

func mediaTenantID(ctx context.Context, inputs map[string]any) string {
	tenantID, _ := ctx.Value(mediaTenantKey{}).(string)
	return getStringOr(inputs, "tenant_id", tenantID)
}

// WithMediaModelResolver binds model selection to the task owner. Pipeline
// input fields may originate from the DSL and cannot establish a tenant.
func WithMediaModelResolver(ctx context.Context, tenantID string, resolve mediaModelResolver) context.Context {
	ctx = context.WithValue(ctx, mediaTenantKey{}, tenantID)
	return context.WithValue(ctx, mediaResolverKey{}, mediaModelResolver(func(ctx context.Context, requested string, t entity.ModelType) (models.ModelDriver, string, *models.APIConfig, error) {
		if tenantID == "" || requested != tenantID || resolve == nil {
			return nil, "", nil, fmt.Errorf("invalid media model tenant")
		}
		return resolve(ctx, tenantID, t)
	}))
}
func resolveTenantModelByType(ctx context.Context, tenantID string, t entity.ModelType) (models.ModelDriver, string, *models.APIConfig, error) {
	resolve, _ := ctx.Value(mediaResolverKey{}).(mediaModelResolver)
	if resolve == nil {
		return nil, "", nil, fmt.Errorf("missing tenant media model resolver")
	}
	return resolve(ctx, tenantID, t)
}
