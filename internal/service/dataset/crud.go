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

	"go.uber.org/zap"
	"gorm.io/gorm"

	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/entity"
	"multirag/internal/entity/models"
	coresvc "multirag/internal/service"
	docsvc "multirag/internal/service/document"
	"multirag/internal/utility"
)

var (
	datasetSupportedAvatarMIMETypes = map[string]struct{}{
		"image/jpeg": {},
		"image/png":  {},
	}
	datasetAllowedOrderByFields = map[string]struct{}{
		"create_time": {},
		"update_time": {},
	}
)

// ListDatasetFilters counts all readable datasets, independent of the active page.
func (s *DatasetService) ListDatasetFilters(ctx context.Context, userID string) (map[string]any, error) {
	owners, err := s.kbDAO.GetOwnerFilter(ctx, dao.DB, userID)
	if err != nil {
		return nil, err
	}
	var total int64
	for _, owner := range owners {
		total += owner.Count
	}
	return map[string]any{"filter": map[string]any{"owner": owners}, "total": total}, nil
}

// ListDatasets lists datasets with pagination and filtering.
func (s *DatasetService) ListDatasets(ctx context.Context, id, name string, page, pageSize int, orderby string, desc bool, keywords string, ownerIDs []string, parserID, userID string, includeParsingStatus bool) ([]map[string]interface{}, int64, common.ErrorCode, error) {
	id = strings.TrimSpace(id)
	if id != "" {
		normalizedID, err := coresvc.NormalizeDatasetID(id)
		if err != nil {
			return nil, 0, common.CodeDataError, err
		}
		id = normalizedID

		kbs, err := s.kbDAO.GetKBByIDAndUserID(ctx, dao.DB, id, userID)
		if err != nil {
			return nil, 0, common.CodeServerError, errors.New("database operation failed")
		}
		if len(kbs) == 0 {
			return nil, 0, common.CodeDataError, fmt.Errorf("user '%s' lacks permission for dataset '%s'", userID, id)
		}
	}

	name = strings.TrimSpace(name)
	if name != "" {
		kbs, err := s.kbDAO.GetKBByNameAndUserID(ctx, dao.DB, name, userID)
		if err != nil {
			return nil, 0, common.CodeServerError, errors.New("database operation failed")
		}
		if len(kbs) == 0 {
			return nil, 0, common.CodeDataError, fmt.Errorf("user '%s' lacks permission for dataset '%s'", userID, name)
		}
	}

	if page <= 0 {
		page = 1
	}
	if pageSize <= 0 {
		pageSize = 30
	}

	orderby = strings.TrimSpace(orderby)
	if _, ok := datasetAllowedOrderByFields[orderby]; !ok {
		orderby = "create_time"
	}

	keywords = strings.TrimSpace(keywords)
	parserID = strings.TrimSpace(parserID)

	// Empty owner ids do not change the query, so only keep the meaningful ones.
	tenantIDs := make([]string, 0, len(ownerIDs))
	for _, ownerID := range ownerIDs {
		ownerID = strings.TrimSpace(ownerID)
		if ownerID != "" {
			tenantIDs = append(tenantIDs, ownerID)
		}
	}

	kbs, total, err := s.kbDAO.GetByTenantIDs(ctx, dao.DB, tenantIDs, userID, page, pageSize, orderby, desc, id, name, keywords, parserID)
	if err != nil {
		return nil, 0, common.CodeServerError, errors.New("database operation failed")
	}

	modelIDs := make([]string, 0, len(kbs))
	for _, kb := range kbs {
		if kb != nil && kb.TenantID == userID {
			if key, ok := coresvc.ModelLabelID(kb.TenantEmbdID, kb.EmbdID); ok {
				modelIDs = append(modelIDs, key)
			}
		}
	}
	labels, err := dao.NewTenantModelDAO().ModelLabels(ctx, dao.DB, userID, modelIDs)
	if err != nil {
		return nil, 0, common.CodeServerError, errors.New("database operation failed")
	}

	var statusByKB map[string]map[string]int64
	if includeParsingStatus && len(kbs) > 0 {
		ids := make([]string, 0, len(kbs))
		for _, kb := range kbs {
			if kb != nil {
				ids = append(ids, kb.ID)
			}
		}
		statusByKB, err = s.documentDAO.GetParsingStatusByKBIDs(ctx, dao.DB, ids)
		if err != nil {
			return nil, 0, common.CodeServerError, errors.New("database operation failed")
		}
	}
	data := make([]map[string]interface{}, 0, len(kbs))
	for _, kb := range kbs {
		if kb == nil {
			continue
		}
		item := datasetListItemToMap(kb)
		if kb.TenantID == userID {
			display := coresvc.ResolveTenantModelDisplayName(kb.TenantEmbdID, kb.EmbdID, entity.ModelTypeEmbedding, labels)
			item["embedding_model"] = display
			if binding, ok := coresvc.ModelLabelID(kb.TenantEmbdID, kb.EmbdID); ok && (kb.TenantEmbdID != nil || display != kb.EmbdID) {
				item["tenant_embd_id"] = binding
			}
		}
		for key, count := range statusByKB[kb.ID] {
			item[key] = count
		}
		data = append(data, item)
	}

	return data, total, common.CodeSuccess, nil
}

// The HTTP handler returns err.Error() verbatim. Preserve the driver error
// for callers without sending row details or SQL to the client.
type datasetSaveError struct{ cause error }

func (e *datasetSaveError) Error() string { return "Failed to save dataset" }
func (e *datasetSaveError) Unwrap() error { return e.cause }

// CreateDataset creates a new dataset.
func (s *DatasetService) CreateDataset(ctx context.Context, req *coresvc.CreateDatasetRequest, tenantID string) (map[string]interface{}, common.ErrorCode, error) {
	if !common.IsValidString(req.Name) {
		return nil, common.CodeDataError, errors.New("Dataset name must be string.")
	}

	name := strings.TrimSpace(req.Name)
	if name == "" {
		return nil, common.CodeDataError, errors.New("dataset name can't be empty")
	}
	if len(name) > entity.DatasetNameLimit {
		return nil, common.CodeDataError, fmt.Errorf("Dataset name length is %d which is large than %d", len(name), entity.DatasetNameLimit)
	}

	tenant, err := s.tenantDAO.GetByID(ctx, dao.DB, tenantID)
	if err != nil || tenant == nil {
		return nil, common.CodeDataError, errors.New("Tenant not found.")
	}

	parserID := ""
	permission := "me"
	embeddingModel := ""
	parserConfig := req.ParserConfig
	requestedParser, requestedPipeline := req.ParserID, req.PipelineID
	description := req.Description
	avatar := req.Avatar
	var language *string

	if req.Description != nil && len(*req.Description) > 65535 {
		return nil, common.CodeDataError, errors.New("String should have at most 65535 characters")
	}
	if req.Avatar != nil {
		if len(*req.Avatar) > 65535 {
			return nil, common.CodeDataError, errors.New("String should have at most 65535 characters")
		}
		if err := validateDatasetAvatar(*req.Avatar); err != nil {
			return nil, common.CodeDataError, err
		}
	}
	if req.Permission != nil {
		permission = strings.TrimSpace(*req.Permission)
		if permission != "me" && permission != "team" {
			return nil, common.CodeDataError, errors.New("Input should be 'me' or 'team'")
		}
	}
	if req.EmbeddingModel != nil {
		embeddingModel = strings.TrimSpace(*req.EmbeddingModel)
		if err := validateDatasetEmbeddingModel(embeddingModel); err != nil {
			return nil, common.CodeDataError, err
		}
	}
	if err := validateDatasetParserConfigSize(parserConfig); err != nil {
		return nil, common.CodeDataError, err
	}

	// ext mirrors the Python REST implementation and overrides known top-level fields.
	if err := coresvc.ValidateParserExtension(req.Ext, req.ParseType); err != nil {
		return nil, common.CodeDataError, err
	}
	for key, value := range req.Ext {
		switch key {
		case "name":
			nameValue, ok := value.(string)
			if !ok {
				return nil, common.CodeDataError, errors.New("Dataset name must be string.")
			}
			nameValue = strings.TrimSpace(nameValue)
			if nameValue == "" {
				return nil, common.CodeDataError, errors.New("dataset name can't be empty")
			}
			if len(nameValue) > entity.DatasetNameLimit {
				return nil, common.CodeDataError, fmt.Errorf("Dataset name length is %d which is large than %d", len(nameValue), entity.DatasetNameLimit)
			}
			name = nameValue
		case "description":
			descriptionValue, ok := value.(string)
			if !ok {
				return nil, common.CodeDataError, errors.New("Description must be string.")
			}
			if len(descriptionValue) > 65535 {
				return nil, common.CodeDataError, errors.New("String should have at most 65535 characters")
			}
			description = &descriptionValue
		case "avatar":
			avatarValue, ok := value.(string)
			if !ok {
				return nil, common.CodeDataError, errors.New("Avatar must be string.")
			}
			if len(avatarValue) > 65535 {
				return nil, common.CodeDataError, errors.New("String should have at most 65535 characters")
			}
			if err := validateDatasetAvatar(avatarValue); err != nil {
				return nil, common.CodeDataError, err
			}
			avatar = &avatarValue
		case "language":
			languageValue, ok := value.(string)
			if !ok {
				return nil, common.CodeDataError, errors.New("Language must be string.")
			}
			languageValue = strings.TrimSpace(languageValue)
			language = &languageValue
		case "permission":
			permissionValue, ok := value.(string)
			if !ok {
				return nil, common.CodeDataError, errors.New("Permission must be string.")
			}
			permissionValue = strings.TrimSpace(permissionValue)
			if permissionValue != "me" && permissionValue != "team" {
				return nil, common.CodeDataError, errors.New("Input should be 'me' or 'team'")
			}
			permission = permissionValue
		case "embedding_model", "embd_id":
			embeddingModelValue, ok := value.(string)
			if !ok {
				return nil, common.CodeDataError, errors.New("Embedding model identifier must follow <model_name>@<provider> or <model_name>@<instance>@<provider> format")
			}
			embeddingModelValue = strings.TrimSpace(embeddingModelValue)
			if err := validateDatasetEmbeddingModel(embeddingModelValue); err != nil {
				return nil, common.CodeDataError, err
			}
			embeddingModel = embeddingModelValue
		case "parser_id", "pipeline_id":
			id, ok := value.(string)
			if !ok {
				return nil, common.CodeDataError, fmt.Errorf("%s must be a string", key)
			}
			if key == "parser_id" {
				requestedParser = &id
			} else {
				requestedPipeline = &id
			}
		case "parser_config":
			parserConfigValue, ok := value.(map[string]interface{})
			if !ok {
				return nil, common.CodeDataError, errors.New("parser_config must be valid JSON")
			}
			if err := validateDatasetParserConfigSize(parserConfigValue); err != nil {
				return nil, common.CodeDataError, err
			}
			parserConfig = parserConfigValue
		}
	}

	requestedParser, requestedPipeline, err = coresvc.SelectDatasetParser(req.ParseType, requestedParser, requestedPipeline)
	if err != nil {
		return nil, common.CodeDataError, err
	}
	var pipelineID *string
	if requestedPipeline != nil {
		pipelineID, err = normalizeDatasetPipelineID(*requestedPipeline)
		if err != nil {
			return nil, common.CodeDataError, err
		}
	}
	if requestedParser != nil {
		parserID = strings.TrimSpace(*requestedParser)
		if err := coresvc.ValidateParserID(parserID); err != nil {
			return nil, common.CodeDataError, err
		}
	} else {
		parserID = "naive"
	}

	if req.AutoMetadataConfig != nil {
		parserConfig = applyAutoMetadataConfig(parserConfig, req.AutoMetadataConfig)
	}

	if pipelineID == nil {
		parserConfig, err = coresvc.BuiltinParserConfig(parserID, nil, parserConfig)
		if err != nil {
			return nil, common.CodeDataError, err
		}
		parserConfig["llm_id"] = datasetChatModel(tenant)
		if err := validateDatasetParserConfigSize(parserConfig); err != nil {
			return nil, common.CodeDataError, err
		}
	}

	embdID := tenant.EmbdID
	tenantEmbdID := tenant.TenantEmbdID
	if embeddingModel == "" {
		if tenantEmbdID == nil {
			embeddingModel = embdID
		} else if models.IsRegisteredModelID(*tenantEmbdID) {
			embeddingModel = *tenantEmbdID
		}
	}
	if embeddingModel != "" {
		registeredID, err := coresvc.NewModelProviderService().DatasetEmbeddingID(ctx, tenantID, embeddingModel)
		if err != nil {
			return nil, common.CodeDataError, fmt.Errorf("Unauthorized model: <%s>", embeddingModel)
		}
		embdID = embeddingModel
		tenantEmbdID = nil
		if registeredID != "" {
			id := registeredID
			tenantEmbdID = &id
		}
	}

	kbID := utility.GenerateToken()

	status := string(entity.StatusValid)
	existing, err := s.kbDAO.GetByName(ctx, dao.DB, name, tenantID)
	if err != nil && !errors.Is(err, gorm.ErrRecordNotFound) {
		return nil, common.CodeServerError, errors.New("database operation failed")
	}
	if existing != nil {
		return nil, common.CodeDataError, fmt.Errorf("Dataset name '%s' already exists", name)
	}

	kb := &entity.Knowledgebase{
		ID:           kbID,
		Name:         name,
		TenantID:     tenantID,
		CreatedBy:    tenantID,
		ParserID:     parserID,
		PipelineID:   pipelineID,
		ParserConfig: parserConfig,
		Permission:   permission,
		EmbdID:       embdID,
		TenantEmbdID: tenantEmbdID,
		Status:       &status,
	}

	if description != nil {
		kb.Description = description
	}
	if avatar != nil {
		kb.Avatar = avatar
	}
	if language != nil {
		kb.Language = language
	}

	if pipelineID != nil {
		err = dao.DB.WithContext(ctx).Transaction(func(tx *gorm.DB) error {
			defaults, err := datasetPipelineDefaults(tx, tenantID, *pipelineID, parserConfig)
			if err != nil {
				return err
			}
			cfg, err := defaults.parserConfig(defaults.params, parserConfig, datasetChatModel(tenant))
			if err != nil {
				return err
			}
			kb.ParserConfig = cfg
			return tx.Create(kb).Error
		})
	} else {
		err = s.kbDAO.Create(ctx, dao.DB, kb)
	}
	if errors.Is(err, docsvc.ErrPipelineUnavailable) || errors.Is(err, errDatasetParserConfig) {
		return nil, common.CodeDataError, err
	}
	if err != nil {
		// GORM can discard the constraint name. Don't label an unrelated
		// unique violation (e.g. the primary key) as a duplicate name.
		if dao.IsDuplicateKeyErr(err) {
			if conflict, lookupErr := s.kbDAO.GetByName(ctx, dao.DB, name, tenantID); lookupErr == nil && conflict != nil {
				return nil, common.CodeDataError, fmt.Errorf("Dataset name '%s' already exists", name)
			}
		}
		fields := []zap.Field{zap.String("error_type", fmt.Sprintf("%T", err))}
		var state interface{ SQLState() string }
		if errors.As(err, &state) {
			fields = append(fields, zap.String("sql_state", state.SQLState()))
		}
		common.Error("failed to save dataset", nil, fields...)
		return nil, common.CodeServerError, &datasetSaveError{cause: err}
	}

	createdKB, err := s.kbDAO.GetByID(ctx, dao.DB, kbID)
	if err != nil || createdKB == nil {
		return nil, common.CodeServerError, errors.New("Dataset created failed")
	}

	return datasetToMap(createdKB), common.CodeSuccess, nil
}

// DeleteDatasets deletes multiple datasets.
func (s *DatasetService) DeleteDatasets(ctx context.Context, ids []string, deleteAll bool, tenantID string) (map[string]interface{}, common.ErrorCode, error) {
	normalizedIDs := make([]string, 0, len(ids))
	seenIDs := make(map[string]struct{}, len(ids))

	// Canonicalize ids once so every downstream DAO call sees the same 32-character hex format.
	for _, id := range ids {
		normalizedID, err := coresvc.NormalizeDatasetID(strings.TrimSpace(id))
		if err != nil {
			return nil, common.CodeDataError, err
		}
		if _, exists := seenIDs[normalizedID]; exists {
			return nil, common.CodeDataError, fmt.Errorf("Duplicate ids: '%s'", normalizedID)
		}
		seenIDs[normalizedID] = struct{}{}
		normalizedIDs = append(normalizedIDs, normalizedID)
	}

	if len(normalizedIDs) == 0 {
		if !deleteAll {
			return map[string]interface{}{"success_count": 0}, common.CodeSuccess, nil
		}

		kbs, err := s.kbDAO.Query(ctx, dao.DB, map[string]interface{}{"tenant_id": tenantID})
		if err != nil {
			return nil, common.CodeServerError, errors.New("database operation failed")
		}
		for _, kb := range kbs {
			normalizedIDs = append(normalizedIDs, kb.ID)
		}
	}

	kbs := make([]*entity.Knowledgebase, 0, len(normalizedIDs))
	unauthorizedIDs := make([]string, 0)
	for _, id := range normalizedIDs {
		kb, err := s.kbDAO.GetByIDAndTenantID(ctx, dao.DB, id, tenantID)
		if err != nil || kb == nil {
			unauthorizedIDs = append(unauthorizedIDs, id)
			continue
		}
		kbs = append(kbs, kb)
	}
	if len(unauthorizedIDs) > 0 {
		return nil, common.CodeDataError, fmt.Errorf("User '%s' lacks permission for datasets: '%s'", tenantID, strings.Join(unauthorizedIDs, ", "))
	}

	errorsList := make([]string, 0)
	successCount := 0
	for _, kb := range kbs {
		if err := s.deleteDataset(ctx, tenantID, kb); err != nil {
			errorsList = append(errorsList, err.Error())
			continue
		}
		successCount++
	}

	if len(errorsList) == 0 {
		return map[string]interface{}{"success_count": successCount}, common.CodeSuccess, nil
	}

	details := strings.Join(errorsList, "; ")
	if len(details) > 128 {
		details = details[:128]
	}
	errorMessage := fmt.Sprintf(
		"Successfully deleted %d datasets, %d failed. Details: %s...",
		successCount,
		len(errorsList),
		details,
	)
	if successCount == 0 {
		return nil, common.CodeDataError, errors.New(errorMessage)
	}

	return map[string]interface{}{
		"success_count": successCount,
		"errors":        limitStrings(errorsList, 5),
	}, common.CodeSuccess, nil
}

// GetDataset returns a readable dataset, its document size and public connector metadata.
func (s *DatasetService) GetDataset(ctx context.Context, datasetID, userID string) (map[string]interface{}, common.ErrorCode, error) {
	datasetID, err := coresvc.NormalizeDatasetID(strings.TrimSpace(datasetID))
	if err != nil {
		return nil, common.CodeDataError, err
	}
	kb, err := s.kbDAO.GetReadableByID(ctx, dao.DB, datasetID, userID)
	if errors.Is(err, gorm.ErrRecordNotFound) {
		return nil, common.CodeForbidden, coresvc.ErrDatasetAccessDenied
	}
	if err != nil {
		return nil, common.CodeServerError, errors.New("database operation failed")
	}
	size, err := s.documentDAO.SumSizeByDatasetID(ctx, dao.DB, datasetID)
	if err != nil {
		return nil, common.CodeServerError, errors.New("database operation failed")
	}
	connectors, err := s.connectorDAO.ListByDatasetID(ctx, dao.DB, datasetID, kb.TenantID)
	if err != nil {
		return nil, common.CodeServerError, errors.New("database operation failed")
	}
	data := datasetToMap(kb)
	data["size"], data["connectors"] = size, datasetConnectorsOrEmpty(connectors)
	return data, common.CodeSuccess, nil
}

func (s *DatasetService) deleteDataset(ctx context.Context, tenantID string, kb *entity.Knowledgebase) error {
	return dao.DB.WithContext(ctx).Transaction(func(tx *gorm.DB) error {
		for _, id := range []*string{kb.GraphragTaskID, kb.RaptorTaskID, kb.MindmapTaskID, kb.ArtifactTaskID, kb.SkillTaskID} {
			if id != nil && *id != "" {
				// Tasks attached to this dataset's documents are removed below.
				// For a deleted sample document, only its sole referencing dataset
				// may reclaim the orphan index task.
				if err := tx.Where("id=? AND task_type IN ?", *id, []string{"graphrag", "raptor", "mindmap", "artifact", "skill"}).
					Where("NOT EXISTS (SELECT 1 FROM t_ai_documents d WHERE d.id=t_ai_tasks.doc_id)").
					Where("NOT EXISTS (SELECT 1 FROM t_ai_knowledgebases k WHERE k.id<>? AND (k.graphrag_task_id=? OR k.raptor_task_id=? OR k.mindmap_task_id=? OR k.artifact_task_id=? OR k.skill_task_id=?))", kb.ID, *id, *id, *id, *id, *id).
					Delete(&entity.Task{}).Error; err != nil {
					return err
				}
			}
		}
		var documents []entity.Document
		if err := tx.Where("kb_id = ?", kb.ID).Find(&documents).Error; err != nil {
			return fmt.Errorf("Delete dataset error for %s", kb.ID)
		}

		docIDs := make([]string, 0, len(documents))
		for _, document := range documents {
			docIDs = append(docIDs, document.ID)
		}

		if len(docIDs) > 0 {
			var mappings []entity.File2Document
			if err := tx.Where("document_id IN ?", docIDs).Find(&mappings).Error; err != nil {
				return fmt.Errorf("Delete dataset error for %s", kb.ID)
			}

			fileIDs := make([]string, 0, len(mappings))
			seenFileIDs := make(map[string]struct{}, len(mappings))
			for _, mapping := range mappings {
				if mapping.FileID == nil || *mapping.FileID == "" {
					continue
				}
				if _, exists := seenFileIDs[*mapping.FileID]; exists {
					continue
				}
				seenFileIDs[*mapping.FileID] = struct{}{}
				fileIDs = append(fileIDs, *mapping.FileID)
			}

			if err := tx.Where("doc_id IN ?", docIDs).Delete(&entity.Task{}).Error; err != nil {
				return fmt.Errorf("Delete dataset error for %s", kb.ID)
			}
			if err := tx.Where("document_id IN ?", docIDs).Delete(&entity.File2Document{}).Error; err != nil {
				return fmt.Errorf("Delete dataset error for %s", kb.ID)
			}
			if len(fileIDs) > 0 {
				if err := tx.Unscoped().Where("id IN ?", fileIDs).Delete(&entity.File{}).Error; err != nil {
					return fmt.Errorf("Delete dataset error for %s", kb.ID)
				}
			}
			if err := tx.Where("id IN ?", docIDs).Delete(&entity.Document{}).Error; err != nil {
				return fmt.Errorf("Delete dataset error for %s", kb.ID)
			}
		}

		if err := tx.Unscoped().
			Where("source_type = ? AND type = ? AND name = ? AND tenant_id = ?", string(entity.FileSourceKnowledgebase), "folder", kb.Name, tenantID).
			Delete(&entity.File{}).Error; err != nil {
			return fmt.Errorf("Delete dataset error for %s", kb.ID)
		}

		if err := tx.Where("id = ?", kb.ID).Delete(&entity.Knowledgebase{}).Error; err != nil {
			return fmt.Errorf("Delete dataset error for %s", kb.ID)
		}

		return nil
	})
}
