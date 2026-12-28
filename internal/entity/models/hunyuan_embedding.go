package models

import (
	"context"
	"fmt"
	"strings"
	"unicode/utf8"

	"multirag/internal/common"
)

// The multimodal endpoint fuses all parts of an input into a single
// vector. Each document must therefore be submitted separately.
func (h *HunyuanModel) Embed(ctx context.Context, name *string, texts []string, api *APIConfig, config *EmbeddingConfig, modelUsage *common.ModelUsage) ([]EmbeddingData, error) {
	suffix := h.URLSuffix.Embedding
	options := embeddingHTTPOptions{rejectNonzeroCode: true, usage: modelUsage}
	if name != nil {
		switch *name {
		case "kinfra-text-embedding-0.6b", "kinfra-text-embedding-4b":
			options.fixedDimension = 1024
			if *name == "kinfra-text-embedding-4b" {
				options.fixedDimension = 2560
			}
			for _, text := range texts {
				if utf8.RuneCountInString(text) > 2000 {
					startUsage(modelUsage, "embedding")
					return nil, fmt.Errorf("Hunyuan embedding text exceeds 2000 characters")
				}
			}
		case "kinfra-vl-embedding-2b", "kinfra-vl-embedding-8b":
			if suffix != "" {
				suffix = strings.TrimRight(suffix, "/") + "/multimodal"
			}
			options.fixedDimension = 2048
			if *name == "kinfra-vl-embedding-8b" {
				options.fixedDimension = 4096
			}
			options.batchSize = 1
			options.input = func(batch []string) any { return []map[string]string{{"type": "text", "text": batch[0]}} }
		}
	}
	return embedHTTPWithConfig(h.httpClient, h.BaseURL, suffix, name, texts, api.withContext(ctx), config, options)
}
