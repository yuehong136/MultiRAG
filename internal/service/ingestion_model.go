package service

import (
	"context"
	"errors"
	"strings"

	"github.com/cloudwego/eino/components/model"

	"multirag/internal/dao"
	"multirag/internal/entity"
	"multirag/internal/entity/models"
	"multirag/internal/tokenizer"
)

// ResolveIngestionModel enforces the same tenant model bindings as agent runs.
func ResolveIngestionModel(ctx context.Context, tenantID, modelID string) (model.ToolCallingChatModel, error) {
	return resolveAgentModel(ctx, tenantID, modelID)
}

// EmbedIngestionChunks uses the dataset's persisted embedding selection,
// even when a pipeline input supplies a different model or tenant.
func EmbedIngestionChunks(ctx context.Context, kb *entity.Knowledgebase, texts []string) ([][]float64, error) {
	bound, err := IngestionEmbeddingModel(ctx, kb)
	if err != nil {
		return nil, err
	}
	if bound.MaxTokens > 0 {
		trimmed := make([]string, len(texts))
		for i, text := range texts {
			trimmed[i] = tokenizer.TrimContentToTokenLimit(text, bound.MaxTokens)
		}
		texts = trimmed
	}
	data, err := bound.Embed(texts)
	if err != nil {
		return nil, errors.New("dataset embedding failed")
	}
	return models.EmbeddingVectors(data, len(texts))
}

// IngestionEmbeddingModel binds the dataset model using the same active tenant
// and registered model identity checks as the tokenizer component.
func IngestionEmbeddingModel(ctx context.Context, kb *entity.Knowledgebase) (*models.EmbeddingModel, error) {
	if kb == nil || kb.TenantID == "" {
		return nil, errors.New("missing dataset tenant")
	}
	if kb.TenantEmbdID == nil && kb.EmbdID == "" {
		tenant, err := dao.NewTenantDAO().GetByID(kb.TenantID)
		if err != nil || tenant == nil || tenant.Status == nil || *tenant.Status != "1" {
			return nil, errors.New("dataset tenant unavailable")
		}
		fallback := *kb
		fallback.TenantEmbdID, fallback.EmbdID = tenant.TenantEmbdID, tenant.EmbdID
		kb = &fallback
	}
	provider := NewModelProviderService()
	var bound *models.EmbeddingModel
	var err error
	if kb.TenantEmbdID != nil {
		bound, err = provider.GetEmbeddingModelByIDWithContext(ctx, kb.TenantID, *kb.TenantEmbdID)
	} else {
		bound, err = provider.GetEmbeddingModelWithContext(ctx, kb.TenantID, kb.EmbdID)
	}
	if err != nil || bound == nil {
		return nil, errors.New("dataset embedding model unavailable")
	}
	return bound, nil
}

// ResolveIngestionPDFModel binds page rendering to an active tenant's image model.
func ResolveIngestionPDFModel(ctx context.Context, tenantID, modelID string) (models.ModelDriver, string, *models.APIConfig, error) {
	if err := ctx.Err(); err != nil {
		return nil, "", nil, err
	}
	if tenantID == "" {
		return nil, "", nil, errors.New("image model requires a tenant")
	}
	if err := requireActiveModelTenant(ctx, tenantID); err != nil {
		return nil, "", nil, err
	}
	provider := NewModelProviderService()
	if id, ok := strings.CutPrefix(modelID, "model:"); ok {
		if !models.IsRegisteredModelID(id) {
			return nil, "", nil, errors.New("invalid registered image model ID")
		}
		return provider.getRegisteredModelConfigByID(ctx, tenantID, id, entity.ModelTypeImage2Text)
	}
	return provider.getModelConfigWithContext(ctx, tenantID, modelID, entity.ModelTypeImage2Text)
}
