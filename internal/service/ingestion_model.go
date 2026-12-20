package service

import (
	"context"
	"errors"
	"github.com/cloudwego/eino/components/model"
	"multirag/internal/entity"
	"multirag/internal/entity/models"
)

// ResolveIngestionModel enforces the same tenant model bindings as agent runs.
func ResolveIngestionModel(ctx context.Context, tenantID, modelID string) (model.ToolCallingChatModel, error) {
	return resolveAgentModel(ctx, tenantID, modelID)
}

// EmbedIngestionChunks uses the dataset's persisted embedding selection,
// even when a pipeline input supplies a different model or tenant.
func EmbedIngestionChunks(ctx context.Context, kb *entity.Knowledgebase, texts []string) ([][]float64, error) {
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
	data, err := bound.Embed(texts)
	if err != nil {
		return nil, errors.New("dataset embedding failed")
	}
	return models.EmbeddingVectors(data, len(texts))
}
