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

package service

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"gorm.io/gorm"
	"gorm.io/gorm/clause"
	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/engine"
	"multirag/internal/entity"
	"multirag/internal/server"
	"strings"
	"unicode/utf8"
)

type DatasetConnectorRequest struct {
	ID        string `json:"id"`
	AutoParse string `json:"auto_parse,omitempty"`
}

type UpdateDatasetRequest struct {
	SimilarityThreshold    *float64                   `json:"similarity_threshold,omitempty"`
	VectorSimilarityWeight *float64                   `json:"vector_similarity_weight,omitempty"`
	Name                   *string                    `json:"name,omitempty"`
	Avatar                 *string                    `json:"avatar,omitempty"`
	Description            *string                    `json:"description,omitempty"`
	Language               *string                    `json:"language,omitempty"`
	Connectors             *[]DatasetConnectorRequest `json:"connectors,omitempty"`
	EmbdID                 *string                    `json:"embd_id,omitempty"`
	EmbeddingModel         *string                    `json:"embedding_model,omitempty"`
	Permission             *string                    `json:"permission,omitempty"`
	ParserID               *string                    `json:"parser_id,omitempty"`
	ChunkMethod            *string                    `json:"chunk_method,omitempty"`
	Pagerank               *int64                     `json:"pagerank,omitempty"`
	ParserConfig           map[string]interface{}     `json:"parser_config,omitempty"`
	PipelineID             *string                    `json:"pipeline_id,omitempty"`
	AutoMetadataConfig     *AutoMetadataConfig        `json:"auto_metadata_config,omitempty"`
	Ext                    map[string]interface{}     `json:"ext,omitempty"`
}

func datasetUpdateParserID(req UpdateDatasetRequest) (string, bool, error) {
	parserID := ""
	provided := false
	if req.ParserID != nil {
		parserID = strings.TrimSpace(*req.ParserID)
		provided = true
	}
	if req.ChunkMethod != nil {
		parserID = strings.TrimSpace(*req.ChunkMethod)
		provided = true
	}
	if !provided {
		return "", false, nil
	}
	if err := validateDatasetChunkMethod(parserID); err != nil {
		return "", true, err
	}
	return parserID, true, nil
}

func datasetUpdateEmbeddingID(req UpdateDatasetRequest) (string, bool, error) {
	embdID := ""
	provided := false
	if req.EmbdID != nil {
		embdID = strings.TrimSpace(*req.EmbdID)
		provided = true
	}
	if req.EmbeddingModel != nil {
		embdID = strings.TrimSpace(*req.EmbeddingModel)
		provided = true
	}
	if !provided {
		return "", false, nil
	}
	if embdID != "" {
		if err := validateDatasetEmbeddingModel(embdID); err != nil {
			return "", true, err
		}
	}
	return embdID, true, nil
}

func normalizeDatasetUpdateParserConfig(parserConfig map[string]interface{}) map[string]interface{} {
	normalized := common.DeepMergeMaps(nil, parserConfig)
	parentChild, _ := normalized["parent_child"].(map[string]interface{})
	if parentChild == nil {
		parentChild = map[string]interface{}{}
	}

	if datasetBoolValue(parentChild["use_parent_child"]) {
		childrenDelimiter, ok := parentChild["children_delimiter"]
		if !ok {
			childrenDelimiter = "\n"
		}
		normalized["children_delimiter"] = childrenDelimiter
		enableChildren, ok := parentChild["use_parent_child"]
		if !ok {
			enableChildren = true
		}
		normalized["enable_children"] = enableChildren
	} else if _, provided := normalized["parent_child"]; provided {
		normalized["children_delimiter"] = ""
		normalized["enable_children"] = false
		normalized["parent_child"] = map[string]interface{}{}
	}

	if extFields, ok := normalized["ext"].(map[string]interface{}); ok {
		delete(normalized, "ext")
		for key, value := range extFields {
			normalized[key] = value
		}
	}

	return normalized
}

func datasetBoolValue(value interface{}) bool {
	switch typedValue := value.(type) {
	case bool:
		return typedValue
	case string:
		return typedValue == "1" || strings.EqualFold(typedValue, "true")
	case int:
		return typedValue != 0
	case int64:
		return typedValue != 0
	case float64:
		return typedValue != 0
	default:
		return false
	}
}

// normalizeDatasetUpdateExt applies supported extension fields through the same validation as the public fields.
func normalizeDatasetUpdateExt(req UpdateDatasetRequest) (UpdateDatasetRequest, error) {
	if len(req.Ext) == 0 {
		return req, nil
	}
	fields := map[string]any{}
	for key, v := range req.Ext {
		switch key {
		case "name", "description", "avatar", "language", "permission", "parser_config", "pipeline_id", "pagerank", "similarity_threshold", "vector_similarity_weight":
			fields[key] = v
		case "embd_id", "embedding_model":
			if req.EmbdID == nil && req.EmbeddingModel == nil {
				fields[key] = v
			}
		case "parser_id", "chunk_method":
			if req.ParserID == nil && req.ChunkMethod == nil {
				fields[key] = v
			}
		case "connectors", "auto_metadata_config", "ext", "parse_type":
			continue
		default:
			return req, fmt.Errorf("unsupported dataset extension field %q", key)
		}
	}
	req.Ext = nil
	raw, err := json.Marshal(req)
	if err != nil {
		return req, err
	}
	if err = json.Unmarshal(raw, &fields); err != nil {
		return req, err
	}
	raw, err = json.Marshal(fields)
	if err != nil {
		return req, err
	}
	var merged UpdateDatasetRequest
	err = json.Unmarshal(raw, &merged)
	return merged, err
}

func (s *DatasetsService) UpdateDataset(ctx context.Context, datasetID, tenantID string, req UpdateDatasetRequest, store engine.DocEngine) (map[string]any, common.ErrorCode, error) {
	req, err := normalizeDatasetUpdateExt(req)
	if err != nil {
		return nil, common.CodeDataError, err
	}
	var result map[string]any
	code := common.CodeServerError
	var oldRank *int64
	err = dao.DB.WithContext(ctx).Transaction(func(tx *gorm.DB) error {
		// A tenant lock serializes colliding renames across different datasets.
		var tenant entity.Tenant
		if err := tx.Clauses(clause.Locking{Strength: "UPDATE"}).Select("id").Where("id=? AND status=?", tenantID, "1").Take(&tenant).Error; err != nil {
			return err
		}
		var kb entity.Knowledgebase
		if err := tx.Clauses(clause.Locking{Strength: "UPDATE"}).Where("id=? AND tenant_id=? AND status=?", datasetID, tenantID, "1").Take(&kb).Error; err != nil {
			return err
		}
		updates, err := s.datasetUpdateFields(ctx, req, &kb)
		if err != nil {
			code = common.CodeDataError
			return err
		}
		if req.Name != nil {
			var n int64
			if err := tx.Model(&entity.Knowledgebase{}).Where("tenant_id=? AND status=? AND id<>? AND LOWER(name)=LOWER(?)", tenantID, "1", kb.ID, updates["name"]).Count(&n).Error; err != nil {
				return err
			}
			if n > 0 {
				code = common.CodeDataError
				return fmt.Errorf("Dataset name '%s' already exists", updates["name"])
			}
		}
		if len(updates) == 0 && req.Connectors == nil {
			code = common.CodeDataError
			return errors.New("No properties were modified")
		}
		if len(updates) > 0 {
			if err := tx.Model(&entity.Knowledgebase{}).Where("id=?", kb.ID).Updates(updates).Error; err != nil {
				return err
			}
		}
		var connectors []*dao.ConnectorDatasetListItem
		if req.Connectors != nil {
			links := make([]dao.DatasetConnectorLink, 0, len(*req.Connectors))
			for _, c := range *req.Connectors {
				id := strings.TrimSpace(c.ID)
				if id == "" || (c.AutoParse != "" && c.AutoParse != "0" && c.AutoParse != "1") {
					return dao.ErrInvalidDatasetConnector
				}
				links = append(links, dao.DatasetConnectorLink{ID: id, AutoParse: c.AutoParse})
			}
			connectors, err = s.connectorDAO.LinkDatasetConnectors(tx, kb.ID, tenantID, links)
		} else {
			connectors, err = s.connectorDAO.ListByDatasetIDInTx(tx, kb.ID, tenantID)
		}
		if err != nil {
			return err
		}
		var updated entity.Knowledgebase
		if err := tx.Where("id=?", kb.ID).Take(&updated).Error; err != nil {
			return err
		}
		result = datasetToMap(&updated)
		result["connectors"] = connectors
		if req.Pagerank != nil && *req.Pagerank != kb.Pagerank {
			if cfg := server.GetConfig(); cfg == nil || cfg.DocEngine.Type != server.EngineElasticsearch {
				code = common.CodeDataError
				return errors.New("'pagerank' can only be set when doc_engine is elasticsearch")
			}
			if store == nil {
				return errors.New("document engine unavailable")
			}
			oldRank = &kb.Pagerank
			return updateDatasetPagerank(ctx, store, kb.TenantID, kb.ID, *req.Pagerank)
		}
		return nil
	})
	if err != nil {
		if oldRank != nil {
			if undo := updateDatasetPagerank(context.WithoutCancel(ctx), store, tenantID, datasetID, *oldRank); undo != nil {
				return nil, common.CodeServerError, errors.New("Failed to restore dataset pagerank")
			}
		}
		if errors.Is(err, gorm.ErrRecordNotFound) {
			return nil, common.CodeDataError, errors.New("Dataset not found")
		}
		if errors.Is(err, dao.ErrInvalidDatasetConnector) {
			return nil, common.CodeDataError, err
		}
		if code == common.CodeServerError {
			return nil, code, errors.New("Database or document store operation failed")
		}
		return nil, code, err
	}
	return result, common.CodeSuccess, nil
}

func updateDatasetPagerank(ctx context.Context, store engine.DocEngine, tenantID, datasetID string, rank int64) error {
	filter := map[string]any{"kb_id": datasetID}
	fields := map[string]any{common.PAGERANK_FLD: rank}
	if rank == 0 {
		filter["exists"] = common.PAGERANK_FLD
		fields = map[string]any{"remove": common.PAGERANK_FLD}
	}
	return store.UpdateChunks(ctx, filter, fields, "multirag_"+tenantID, datasetID)
}

func (s *DatasetsService) datasetUpdateFields(ctx context.Context, req UpdateDatasetRequest, kb *entity.Knowledgebase) (map[string]any, error) {
	updates := map[string]any{}
	if req.Name != nil {
		name := strings.TrimSpace(*req.Name)
		if name == "" || utf8.RuneCountInString(name) > 128 {
			return nil, errors.New("Dataset name must have 1 to 128 characters")
		}
		updates["name"] = name
	}
	if req.Description != nil {
		if utf8.RuneCountInString(*req.Description) > 65535 {
			return nil, errors.New("Description exceeds 65535 characters")
		}
		updates["description"] = *req.Description
	}
	if req.Avatar != nil {
		if len(*req.Avatar) > 65535 {
			return nil, errors.New("Avatar exceeds 65535 characters")
		}
		if err := validateDatasetAvatar(*req.Avatar); err != nil {
			return nil, err
		}
		updates["avatar"] = *req.Avatar
	}
	if req.Language != nil {
		v := strings.TrimSpace(*req.Language)
		if utf8.RuneCountInString(v) > 32 {
			return nil, errors.New("Language exceeds 32 characters")
		}
		updates["language"] = v
	}
	if req.Permission != nil {
		v := strings.TrimSpace(*req.Permission)
		if v != "me" && v != "team" {
			return nil, errors.New("Input should be 'me' or 'team'")
		}
		updates["permission"] = v
	}
	for key, value := range map[string]*float64{"similarity_threshold": req.SimilarityThreshold, "vector_similarity_weight": req.VectorSimilarityWeight} {
		if value != nil {
			if *value < 0 || *value > 1 {
				return nil, fmt.Errorf("%s must be between zero and one", key)
			}
			updates[key] = *value
		}
	}
	if req.Pagerank != nil {
		if *req.Pagerank < 0 || *req.Pagerank > 100 {
			return nil, errors.New("Pagerank must be between 0 and 100")
		}
		updates["pagerank"] = *req.Pagerank
	}
	parser, provided, err := datasetUpdateParserID(req)
	if err != nil {
		return nil, err
	}
	if provided {
		updates["parser_id"] = parser
	}
	if req.PipelineID != nil {
		pipeline, err := normalizeDatasetPipelineID(*req.PipelineID)
		if err != nil {
			return nil, err
		}
		updates["pipeline_id"] = pipeline
	} else if provided && kb.PipelineID != nil {
		updates["pipeline_id"] = ""
	}
	emb, explicit, err := datasetUpdateEmbeddingID(req)
	if err != nil {
		return nil, err
	}
	if explicit {
		models := NewModelProviderService()
		if emb == "" {
			emb = kb.EmbdID
		}
		if emb == kb.EmbdID && kb.TenantEmbdID != nil {
			_, err = models.GetEmbeddingModelByIDWithContext(ctx, kb.TenantID, *kb.TenantEmbdID)
		} else {
			_, err = models.GetEmbeddingModelWithContext(ctx, kb.TenantID, emb)
			updates["tenant_embd_id"] = nil
		}
		if err != nil {
			return nil, fmt.Errorf("Unauthorized embedding model: <%s>", emb)
		}
		updates["embd_id"] = emb
	}
	if req.AutoMetadataConfig != nil {
		req.ParserConfig = applyAutoMetadataConfig(req.ParserConfig, req.AutoMetadataConfig)
	}
	if len(req.ParserConfig) > 0 {
		cfg := common.DeepMergeMaps(kb.ParserConfig, normalizeDatasetUpdateParserConfig(req.ParserConfig))
		if children, ok := cfg["enable_children"].(bool); ok && !children && req.ParserConfig["parent_child"] != nil {
			cfg["parent_child"] = map[string]any{}
		}
		if err := validateDatasetParserConfigSize(cfg); err != nil {
			return nil, err
		}
		updates["parser_config"] = entity.JSONMap(cfg)
	} else if provided && parser != kb.ParserID {
		updates["parser_config"] = entity.JSONMap(common.GetParserConfig(parser, nil))
	}
	return updates, nil
}
