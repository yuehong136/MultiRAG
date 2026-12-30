package service

import (
	"context"
	"errors"
	"math"

	"gorm.io/gorm"

	"multirag/internal/engine"
	"multirag/internal/entity"
	"multirag/internal/entity/models"
	"multirag/internal/service/nav"
	"multirag/internal/service/nlp"
)

// NewDatasetNavigation installs the same scoped model resolution for HTTP
// readers and background compilation. Neither process caches user credentials.
func NewDatasetNavigation(db *gorm.DB, store engine.DocEngine) nav.NavService {
	return nlp.NewNavService(db, store, navigationModels{db})
}

type navigationModels struct{ db *gorm.DB }

func (m navigationModels) Embed(ctx context.Context, kb *entity.Knowledgebase, text string, query bool) ([]float32, error) {
	bound, err := IngestionEmbeddingModel(ctx, m.db, kb)
	if err != nil {
		return nil, err
	}
	request := *bound
	config := models.EmbeddingConfig{}
	if bound.EmbeddingConfig != nil {
		config = *bound.EmbeddingConfig
	}
	config.Query = query
	request.EmbeddingConfig = &config
	embeddings, err := request.Embed(ctx, []string{text})
	if err != nil {
		return nil, err
	}
	if len(embeddings) != 1 || len(embeddings[0].Embedding) == 0 {
		return nil, errors.New("invalid navigation embedding")
	}
	out := make([]float32, len(embeddings[0].Embedding))
	for i, x := range embeddings[0].Embedding {
		if math.IsNaN(x) || math.Abs(x) > math.MaxFloat32 {
			return nil, errors.New("non-finite navigation embedding")
		}
		out[i] = float32(x)
	}
	return out, ctx.Err()
}
