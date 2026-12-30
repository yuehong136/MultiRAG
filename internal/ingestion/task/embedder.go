//
//  Copyright 2026 The InfiniFlow Authors. All Rights Reserved.
//
//  Licensed under the Apache License, Version 2.0 (the "License");
//  you may not use this file except in compliance with the License.
//  You may obtain a copy of the License at
//
//      http://www.apache.org/licenses/LICENSE-2.0
//
//  Unless required by applicable law or agreed to in writing, software
//  distributed under the License is distributed on an "AS IS" BASIS,
//  WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
//  See the License for the specific language governing permissions and
//  limitations under the License.
//

package task

import (
	"context"
	"errors"
	"fmt"
	"math"
	"strings"

	"gorm.io/gorm"

	"multirag/internal/entity"
	"multirag/internal/entity/models"
	componentpkg "multirag/internal/ingestion/component"
	"multirag/internal/ingestion/task/indexdoc"
	"multirag/internal/service"
	"multirag/internal/tokenizer"
)

type tokenizerEmbedder struct{ model *models.EmbeddingModel }

func (e tokenizerEmbedder) MaxTokens() int { return e.model.MaxTokens }
func (e tokenizerEmbedder) Encode(ctx context.Context, texts []string) ([]componentpkg.EmbeddingResult, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	if e.model == nil || e.model.APIConfig == nil || e.model.ModelDriver == nil {
		return nil, errors.New("missing embedding configuration")
	}
	bound := *e.model
	config := *bound.APIConfig
	config.Context = ctx
	bound.APIConfig = &config
	data, err := bound.Embed(ctx, texts)
	if ctx.Err() != nil {
		return nil, ctx.Err()
	}
	if err != nil || len(data) != len(texts) {
		return nil, errors.New("dataset embedding failed")
	}
	out := make([]componentpkg.EmbeddingResult, len(data))
	for i, item := range data {
		count := item.TokenCount
		// Local TEI has no usage field. Match the fallback for non-tokenizer terminals.
		if count == 0 {
			count = tokenizer.NumTokensFromString(texts[i])
		}
		out[i] = componentpkg.EmbeddingResult{Vector: item.Embedding, TokenCount: count}
	}
	return out, nil
}

// newEmbedderResolver only accepts a dataset authorized by lookupDocument.
// An unbound dataset has no encoder. An explicit embedding request then
// fails at the tokenizer, before any calls to a tenant default provider.
func newEmbedderResolver(getEmbeddingModel func(context.Context, *gorm.DB, *entity.Knowledgebase) (*models.EmbeddingModel, error)) componentpkg.EmbedderResolver {
	return func(ctx context.Context, db *gorm.DB, kb *entity.Knowledgebase) (componentpkg.Embedder, error) {
		if kb == nil || kb.ID == "" || kb.TenantID == "" {
			return nil, errors.New("task dataset embedding unavailable")
		}
		if kb.TenantEmbdID == nil && strings.TrimSpace(kb.EmbdID) == "" {
			return nil, nil
		}
		model, err := getEmbeddingModel(ctx, db, kb)
		if err != nil {
			return nil, err
		}
		if model == nil || model.APIConfig == nil || model.ModelDriver == nil {
			return nil, errors.New("missing embedding configuration")
		}
		return tokenizerEmbedder{model}, nil
	}
}

func init() {
	componentpkg.DefaultEmbedderResolver = newEmbedderResolver(service.IngestionEmbeddingModel)
}

// getEmbeddingDimension encodes a test string to determine vector dimension.
func getEmbeddingDimension(ctx context.Context, model *models.EmbeddingModel) (int, error) {
	embeds, err := model.Embed(ctx, []string{"ok"})
	if err != nil {
		return 0, fmt.Errorf("test encode failed: %w", err)
	}
	if len(embeds) == 0 {
		return 0, fmt.Errorf("test encode returned no embeddings")
	}
	return len(embeds[0].Embedding), nil
}
func encodeTexts(ctx context.Context, model *models.EmbeddingModel, texts []string) ([][]float64, int, error) {
	if model == nil || model.ModelDriver == nil {
		return nil, 0, fmt.Errorf("embedding model unavailable")
	}
	if model.MaxTokens > 0 {
		texts = indexdoc.TruncateTexts(texts, model.MaxTokens)
	}
	embeds, err := model.Embed(ctx, texts)
	if err != nil {
		return nil, 0, err
	}
	if len(embeds) != len(texts) {
		return nil, 0, fmt.Errorf("vector count mismatch: %d vs %d", len(embeds), len(texts))
	}
	vecs := make([][]float64, len(embeds))
	totalTokens := 0
	for i, v := range embeds {
		for _, value := range v.Embedding {
			if math.IsNaN(value) || math.IsInf(value, 0) {
				return nil, 0, errors.New("non-finite vector")
			}
		}
		vecs[i] = v.Embedding
		count := v.TokenCount
		if count == 0 {
			count = tokenizer.NumTokensFromString(texts[i])
		}
		if count < 0 || count > math.MaxInt-totalTokens {
			return nil, 0, errors.New("embedding token count overflow")
		}
		totalTokens += count
	}
	return vecs, totalTokens, nil
}
