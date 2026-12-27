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

package dataset

import (
	"encoding/json"
	"errors"
	"fmt"
	"strings"

	"gorm.io/gorm"

	"multirag/internal/agent/canvas"
	"multirag/internal/common"
	"multirag/internal/entity"
	"multirag/internal/entity/models"
	"multirag/internal/ingestion/pipeline"
	coresvc "multirag/internal/service"
	docsvc "multirag/internal/service/document"
)

func validateDatasetAvatar(avatar string) error {
	if !strings.Contains(avatar, ",") {
		return errors.New("missing MIME prefix. Expected format: data:<mime>;base64,<data>")
	}

	prefix, _, _ := strings.Cut(avatar, ",")
	if !strings.HasPrefix(prefix, "data:") {
		return errors.New("invalid MIME prefix format. Must start with 'data:'")
	}

	mimeType, _, _ := strings.Cut(strings.TrimPrefix(prefix, "data:"), ";")
	if _, ok := datasetSupportedAvatarMIMETypes[mimeType]; !ok {
		return errors.New("unsupported MIME type. Allowed: [image/jpeg image/png]")
	}

	return nil
}

func validateDatasetEmbeddingModel(embeddingModel string) error {
	if _, ok := coresvc.RegisteredSelector(embeddingModel); ok {
		return nil
	}
	if embeddingModel == "" {
		return errors.New("Embedding model identifier must follow <model_name>@<provider> or <model_name>@<instance>@<provider> format")
	}

	modelName, provider, ok := strings.Cut(embeddingModel, "@")
	if !ok {
		return errors.New("Embedding model identifier must follow <model_name>@<provider> or <model_name>@<instance>@<provider> format")
	}
	if strings.TrimSpace(modelName) == "" || strings.TrimSpace(provider) == "" {
		return errors.New("both model_name and provider must be non-empty strings")
	}

	return nil
}

func normalizeDatasetPipelineID(pipelineID string) (*string, error) {
	pipelineID = strings.TrimSpace(pipelineID)
	if pipelineID == "" {
		return nil, nil
	}
	if len(pipelineID) != 32 {
		return nil, errors.New("pipeline_id must be 32 hex characters")
	}
	for _, char := range pipelineID {
		if !strings.ContainsRune("0123456789abcdefABCDEF", char) {
			return nil, errors.New("pipeline_id must be hexadecimal")
		}
	}

	normalized := strings.ToLower(pipelineID)
	return &normalized, nil
}

func datasetChatModel(tenant *entity.Tenant) string {
	if tenant.TenantLLMID != nil && models.IsRegisteredModelID(*tenant.TenantLLMID) {
		return *tenant.TenantLLMID
	}
	return tenant.LLMID
}

var errDatasetParserConfig = errors.New("Invalid dataset parser configuration")

type datasetPipeline struct {
	params  map[string]any
	parsers map[string]bool
}

// Lock the owned canvas through the write. A foreign or non-dataflow ID must
// never expose even the default parameters of its components.
func datasetPipelineDefaults(tx *gorm.DB, tenantID, id string, patch map[string]any) (*datasetPipeline, error) {
	raw, err := docsvc.OwnedPipelineDSL(tx, tenantID, id)
	if err != nil {
		return nil, err
	}
	dsl := map[string]any(raw)
	if inner, ok := dsl["dsl"].(map[string]any); ok {
		dsl = inner
	}
	graph, err := canvas.DecodeFromDSL(dsl)
	if err != nil || graph.Components["File"].Obj.ComponentName != "File" || len(graph.Path) > 0 || len(graph.Components["File"].Upstream) > 0 {
		return nil, errDatasetParserConfig
	}
	parsers := make(map[string]bool)
	for key, value := range patch {
		node, known := graph.Components[key]
		if !known {
			if strings.Contains(key, ":") {
				return nil, errDatasetParserConfig
			}
			continue
		}
		params, ok := value.(map[string]any)
		if !ok || params == nil || node.Obj.ComponentName == "File" {
			return nil, errDatasetParserConfig
		}
		if node.Obj.ComponentName == "Extractor" {
			if ref, exists := params["llm_id"]; exists {
				if _, ok := ref.(string); !ok {
					return nil, errDatasetParserConfig
				}
			}
		}
		if node.Obj.ComponentName == "Parser" {
			if setups, present := params["setups"]; present {
				families, ok := setups.(map[string]any)
				if !ok || families == nil {
					return nil, errDatasetParserConfig
				}
				if _, outputs := families["outputs"]; outputs {
					return nil, errDatasetParserConfig
				}
			}
		}
		if _, hasOutputs := params["outputs"]; hasOutputs {
			return nil, errDatasetParserConfig
		}
	}
	for _, node := range graph.Components {
		for _, edges := range [][]string{node.Upstream, node.Downstream} {
			for _, next := range edges {
				if _, ok := graph.Components[next]; !ok {
					return nil, errDatasetParserConfig
				}
			}
		}
	}
	defaults := common.ExtractPipelineDefaults(dsl)
	// Older Extractor nodes may omit the optional reference. Keep a caller's
	// selection through parameter filtering even if the canvas had no value.
	for key, node := range graph.Components {
		if node.Obj.ComponentName == "Parser" {
			parsers[key] = true
		}
		if node.Obj.ComponentName != "Extractor" {
			continue
		}
		if params, ok := defaults[key].(map[string]any); ok {
			if _, present := params["llm_id"]; !present {
				params["llm_id"] = ""
			}
		}
	}
	return &datasetPipeline{params: defaults, parsers: parsers}, nil
}

// A save merges nested defaults. A later run replaces only the supplied
// top-level parameter keys of each component.
func (p datasetPipeline) parserConfig(base, patch map[string]any, seedModel string) (entity.JSONMap, error) {
	if p.params != nil {
		patch = coresvc.FilterPipelineParams(p.params, patch)
	}
	cfg := common.MergePipelineParameters(base, patch, p.params, p.parsers)
	if err := pipeline.NormalizeParserConfigPages(cfg, p.parsers); err != nil {
		return nil, fmt.Errorf("%w: %v", errDatasetParserConfig, err)
	}
	common.InjectExtractorLLMID(cfg, seedModel)
	if err := validateDatasetParserConfigSize(cfg); err != nil {
		return nil, fmt.Errorf("%w: %v", errDatasetParserConfig, err)
	}
	return cfg, nil
}

func validateDatasetParserConfigSize(parserConfig map[string]interface{}) error {
	if len(parserConfig) == 0 {
		return nil
	}

	data, err := json.Marshal(parserConfig)
	if err != nil {
		return errors.New("parser_config must be valid JSON")
	}
	if len(data) > 65535 {
		return fmt.Errorf("parser config exceeds size limit (max 65,535 characters). Current size: %d", len(data))
	}

	return nil
}

func applyAutoMetadataConfig(parserConfig map[string]interface{}, config *coresvc.AutoMetadataConfig) map[string]interface{} {
	if parserConfig == nil {
		parserConfig = make(map[string]interface{})
	}

	fields := make([]map[string]interface{}, 0, len(config.Fields))
	for _, field := range config.Fields {
		fields = append(fields, map[string]interface{}{
			"name":            field.Name,
			"type":            field.Type,
			"description":     field.Description,
			"examples":        field.Examples,
			"restrict_values": field.RestrictValues,
		})
	}
	parserConfig["metadata"] = fields
	enableMetadata := true
	if config.Enabled != nil {
		enableMetadata = *config.Enabled
	}
	parserConfig["enable_metadata"] = enableMetadata
	return parserConfig
}

func datasetListItemToMap(kb *entity.KnowledgebaseListItem) map[string]interface{} {
	item := map[string]interface{}{
		"id":              kb.ID,
		"name":            kb.Name,
		"tenant_id":       kb.TenantID,
		"permission":      kb.Permission,
		"document_count":  kb.DocNum,
		"token_num":       kb.TokenNum,
		"chunk_count":     kb.ChunkNum,
		"parser_id":       kb.ParserID,
		"embedding_model": kb.EmbdID,
		"nickname":        kb.Nickname,
	}

	if kb.Avatar != nil {
		item["avatar"] = *kb.Avatar
	}
	if kb.Language != nil {
		item["language"] = *kb.Language
	}
	if kb.Description != nil {
		item["description"] = *kb.Description
	}
	if kb.TenantAvatar != nil {
		item["tenant_avatar"] = *kb.TenantAvatar
	}
	if kb.UpdateTime != nil {
		item["update_time"] = *kb.UpdateTime
	}

	return item
}

func datasetToMap(kb *entity.Knowledgebase) map[string]interface{} {
	item := map[string]interface{}{
		"id":                       kb.ID,
		"tenant_id":                kb.TenantID,
		"name":                     kb.Name,
		"embedding_model":          kb.EmbdID,
		"permission":               kb.Permission,
		"created_by":               kb.CreatedBy,
		"document_count":           kb.DocNum,
		"token_num":                kb.TokenNum,
		"chunk_count":              kb.ChunkNum,
		"similarity_threshold":     kb.SimilarityThreshold,
		"vector_similarity_weight": kb.VectorSimilarityWeight,
		"parser_id":                kb.ParserID,
		"parser_config":            kb.ParserConfig,
		"pagerank":                 kb.Pagerank,
		"create_time":              kb.CreateTime,
	}

	if kb.Avatar != nil {
		item["avatar"] = *kb.Avatar
	}
	if kb.Language != nil {
		item["language"] = *kb.Language
	}
	if kb.Description != nil {
		item["description"] = *kb.Description
	}
	if kb.PipelineID != nil {
		item["pipeline_id"] = *kb.PipelineID
	}
	if kb.GraphragTaskID != nil {
		item["graphrag_task_id"] = *kb.GraphragTaskID
	}
	if kb.GraphragTaskFinishAt != nil {
		item["graphrag_task_finish_at"] = kb.GraphragTaskFinishAt.Format("2006-01-02 15:04:05")
	}
	if kb.RaptorTaskID != nil {
		item["raptor_task_id"] = *kb.RaptorTaskID
	}
	if kb.RaptorTaskFinishAt != nil {
		item["raptor_task_finish_at"] = kb.RaptorTaskFinishAt.Format("2006-01-02 15:04:05")
	}
	if kb.MindmapTaskID != nil {
		item["mindmap_task_id"] = *kb.MindmapTaskID
	}
	if kb.MindmapTaskFinishAt != nil {
		item["mindmap_task_finish_at"] = kb.MindmapTaskFinishAt.Format("2006-01-02 15:04:05")
	}
	if kb.ArtifactTaskID != nil {
		item["artifact_task_id"] = *kb.ArtifactTaskID
	}
	if kb.ArtifactTaskFinishAt != nil {
		item["artifact_task_finish_at"] = kb.ArtifactTaskFinishAt.Format("2006-01-02 15:04:05")
	}
	if kb.SkillTaskID != nil {
		item["skill_task_id"] = *kb.SkillTaskID
	}
	if kb.SkillTaskFinishAt != nil {
		item["skill_task_finish_at"] = kb.SkillTaskFinishAt.Format("2006-01-02 15:04:05")
	}
	if kb.UpdateTime != nil {
		item["update_time"] = *kb.UpdateTime
	}

	return item
}
