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
	"context"
	"errors"
	"fmt"
	"strings"
	"time"
	"unicode/utf8"

	"gorm.io/gorm"
	"gorm.io/gorm/clause"

	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/engine"
	"multirag/internal/entity"
	coresvc "multirag/internal/service"
	docsvc "multirag/internal/service/document"
)

func limitStrings(values []string, limit int) []string {
	if len(values) <= limit {
		return values
	}
	return values[:limit]
}

func datasetConnectorsOrEmpty(connectors []*dao.ConnectorDatasetListItem) []*dao.ConnectorDatasetListItem {
	if connectors == nil {
		return make([]*dao.ConnectorDatasetListItem, 0)
	}
	return connectors
}

func datasetUpdateEmbeddingID(req coresvc.UpdateDatasetRequest) (string, bool, error) {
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
	if err := validateDatasetEmbeddingModel(embdID); err != nil {
		return "", true, err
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

func (s *DatasetService) UpdateDataset(ctx context.Context, datasetID, userID string, req coresvc.UpdateDatasetRequest, store engine.DocEngine) (map[string]any, common.ErrorCode, error) {
	datasetID = strings.TrimSpace(datasetID)
	req, err := coresvc.NormalizeDatasetUpdateExt(req)
	if err == nil {
		req.ParserID, req.PipelineID, err = coresvc.SelectDatasetParser(req.ParseType, req.ParserID, req.PipelineID)
	}
	if err != nil {
		return nil, common.CodeDataError, err
	}
	var result map[string]any
	code := common.CodeServerError
	var tenantID string
	var rankWriteAttempted bool
	err = dao.DB.WithContext(ctx).Transaction(func(tx *gorm.DB) error {
		access, err := datasetForSettings(tx, datasetID, userID, true)
		if err != nil {
			return err
		}
		if !access.canEditSettings() {
			return gorm.ErrRecordNotFound
		}
		kb := &access.kb
		tenantID = kb.TenantID
		if req.Permission != nil && !access.owner {
			code = common.CodeDataError
			return errors.New("Only dataset owner can change permission")
		}
		updates, err := s.datasetUpdateFields(ctx, req, kb)
		if err != nil {
			code = common.CodeDataError
			return err
		}
		if err := updateDatasetParser(tx, access, req, updates); err != nil {
			if errors.Is(err, docsvc.ErrPipelineUnavailable) || errors.Is(err, errDatasetParserConfig) {
				code = common.CodeDataError
			}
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
		if len(updates) == 0 && req.Connectors == nil && req.ParserConfig == nil && !req.ParserConfigProvided {
			code = common.CodeDataError
			return errors.New("No properties were modified")
		}
		if len(updates) > 0 {
			if err := tx.Model(&entity.Knowledgebase{}).Where("id=?", kb.ID).Updates(updates).Error; err != nil {
				if name, ok := updates["name"].(string); ok && dao.IsDuplicateKeyErr(err) {
					code = common.CodeDataError
					return fmt.Errorf("Dataset name '%s' already exists", name)
				}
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
		result["connectors"] = datasetConnectorsOrEmpty(connectors)
		if req.Pagerank != nil && *req.Pagerank != kb.Pagerank {
			if !engine.SupportsPageRank(store) {
				code = common.CodeDataError
				return errors.New("'pagerank' can only be set when doc_engine is elasticsearch")
			}
			if store == nil {
				return errors.New("document engine unavailable")
			}
			rankWriteAttempted = true
			return updateDatasetPagerank(ctx, store, kb.TenantID, kb.ID, *req.Pagerank)
		}
		return nil
	})
	if err != nil {
		if rankWriteAttempted {
			// Resolve ambiguous commits and concurrent updates from the persisted
			// SQL value, keeping the dataset locked until ES agrees.
			restoreCtx := context.WithoutCancel(ctx)
			undo := dao.DB.WithContext(restoreCtx).Transaction(func(tx *gorm.DB) error {
				var kb entity.Knowledgebase
				if err := tx.Clauses(clause.Locking{Strength: "UPDATE"}).Select("id", "pagerank").Where("id=? AND tenant_id=?", datasetID, tenantID).Take(&kb).Error; err != nil {
					return err
				}
				return updateDatasetPagerank(restoreCtx, store, tenantID, datasetID, kb.Pagerank)
			})
			if undo != nil {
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
	ctx, cancel := context.WithTimeout(ctx, 30*time.Second)
	defer cancel()
	filter := map[string]any{"kb_id": datasetID}
	fields := map[string]any{common.PAGERANK_FLD: rank}
	if rank == 0 {
		filter["exists"] = common.PAGERANK_FLD
		fields = map[string]any{"remove": common.PAGERANK_FLD}
	}
	return store.UpdateChunks(ctx, filter, fields, "multirag_"+tenantID, datasetID)
}

func (s *DatasetService) datasetUpdateFields(ctx context.Context, req coresvc.UpdateDatasetRequest, kb *entity.Knowledgebase) (map[string]any, error) {
	updates := map[string]any{}
	if req.Name != nil {
		name := strings.TrimSpace(*req.Name)
		if name == "" {
			return nil, errors.New("`name` is required.")
		}
		if utf8.RuneCountInString(name) > 128 {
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
	parser, provided, err := coresvc.DatasetUpdateParserID(req)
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
		if pipeline == nil && !provided && kb.ParserID == "" {
			updates["parser_id"] = "naive"
		}
	} else if provided && kb.PipelineID != nil {
		updates["pipeline_id"] = (*string)(nil)
	}
	emb, explicit, err := datasetUpdateEmbeddingID(req)
	if err != nil {
		return nil, err
	}
	if explicit {
		models := coresvc.NewModelProviderService()
		if emb == kb.EmbdID && kb.TenantEmbdID != nil {
			_, err = models.GetEmbeddingModelByIDWithContext(ctx, kb.TenantID, *kb.TenantEmbdID)
		} else {
			model, bindErr := models.GetEmbeddingModelWithContext(ctx, kb.TenantID, emb)
			err = bindErr
			updates["tenant_embd_id"] = nil
			if model != nil && model.APIConfig != nil && model.APIConfig.RegisteredModelID != "" {
				updates["tenant_embd_id"] = model.APIConfig.RegisteredModelID
			}
		}
		if err != nil {
			return nil, fmt.Errorf("Unauthorized embedding model: <%s>", emb)
		}
		updates["embd_id"] = emb
	}
	return updates, nil
}

func updateDatasetParser(tx *gorm.DB, access *datasetSettingsAccess, req coresvc.UpdateDatasetRequest, updates map[string]any) error {
	tenant, kb := &access.tenant, &access.kb
	if req.AutoMetadataConfig != nil {
		req.ParserConfig = applyAutoMetadataConfig(req.ParserConfig, req.AutoMetadataConfig)
	}
	parser, provided := updates["parser_id"].(string)
	if !provided {
		parser = kb.ParserID
	}
	current := ""
	if kb.PipelineID != nil {
		current = *kb.PipelineID
	}
	selected := current
	change, explicit := updates["pipeline_id"].(*string)
	if explicit {
		selected = ""
		if change != nil {
			selected = *change
		}
	}
	if selected != "" {
		if !explicit && len(coresvc.DatasetSettings(req.ParserConfig)) == len(req.ParserConfig) {
			if len(req.ParserConfig) > 0 {
				cfg, err := (datasetPipeline{}).parserConfig(kb.ParserConfig, req.ParserConfig, "")
				if err != nil {
					return err
				}
				updates["parser_config"] = cfg
			}
			return nil
		}
		if !access.owner {
			var canvas entity.UserCanvas
			err := tx.Clauses(clause.Locking{Strength: "SHARE"}).Select("id").
				Where("id = ? AND user_id = ? AND permission = ?", selected, kb.TenantID, "team").Take(&canvas).Error
			if errors.Is(err, gorm.ErrRecordNotFound) {
				return docsvc.ErrPipelineUnavailable
			}
			if err != nil {
				return err
			}
		}
		defaults, err := datasetPipelineDefaults(tx, kb.TenantID, selected, req.ParserConfig)
		if err != nil {
			return err
		}
		base := map[string]any(kb.ParserConfig)
		model := ""
		if selected != current {
			base = common.DeepMergeMaps(defaults.params, coresvc.DatasetSettings(kb.ParserConfig))
			model = datasetChatModel(tenant)
		}
		if selected != current || len(req.ParserConfig) > 0 {
			cfg, err := defaults.parserConfig(base, req.ParserConfig, model)
			if err != nil {
				return err
			}
			updates["parser_config"] = cfg
		}
		return nil
	}
	switched := current != "" || (provided && common.CanonicalParserID(parser) != common.CanonicalParserID(kb.ParserID))
	if len(req.ParserConfig) == 0 && !switched {
		return nil
	}
	base := map[string]any(kb.ParserConfig)
	if switched {
		base = coresvc.DatasetSettings(kb.ParserConfig)
	}
	if parser == "" {
		parser = "naive"
	}
	patch := normalizeDatasetUpdateParserConfig(req.ParserConfig)
	cfg, err := coresvc.BuiltinParserConfig(parser, base, patch)
	if err != nil {
		return fmt.Errorf("%w: %v", errDatasetParserConfig, err)
	}
	if children, ok := cfg["enable_children"].(bool); ok && !children && patch["parent_child"] != nil {
		cfg["parent_child"] = map[string]any{}
	}
	if roles, ok := patch["table_column_roles"]; ok {
		cfg["table_column_roles"] = roles
	}
	if err := validateDatasetParserConfigSize(cfg); err != nil {
		return fmt.Errorf("%w: %v", errDatasetParserConfig, err)
	}
	updates["parser_config"] = entity.JSONMap(cfg)
	return nil
}
