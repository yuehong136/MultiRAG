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
	"github.com/cespare/xxhash/v2"
	"github.com/google/uuid"
	"gorm.io/gorm"
	"gorm.io/gorm/clause"
	"math"
	"math/rand"
	"multirag/internal/agent/canvas"
	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/engine"
	redisengine "multirag/internal/engine/redis"
	"multirag/internal/engine/types"
	"multirag/internal/entity"
	"multirag/internal/entity/models"
	"multirag/internal/ingestion/pipeline"
	"multirag/internal/server"

	"multirag/internal/utility"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"time"
	"unicode/utf8"
)

var ErrDatasetAccessDenied = errors.New("dataset is not accessible")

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

// DatasetService implements the RESTful dataset APIs from dataset_api.py.
type DatasetService struct {
	Retrieval    *ChunkService
	kbDAO        *dao.KnowledgebaseDAO
	documentDAO  *dao.DocumentDAO
	connectorDAO *dao.ConnectorDAO
	tenantDAO    *dao.TenantDAO
}

// NewDatasetService creates a new datasets service.
func NewDatasetService() *DatasetService {
	return &DatasetService{
		Retrieval:    NewChunkService(),
		kbDAO:        dao.NewKnowledgebaseDAO(),
		documentDAO:  dao.NewDocumentDAO(),
		connectorDAO: dao.NewConnectorDAO(),
		tenantDAO:    dao.NewTenantDAO(),
	}
}

// AutoMetadataField mirrors the REST dataset auto metadata field schema.
type AutoMetadataField struct {
	Name           string      `json:"name"`
	Type           string      `json:"type"`
	Description    *string     `json:"description,omitempty"`
	Examples       interface{} `json:"examples,omitempty"`
	RestrictValues bool        `json:"restrict_values,omitempty"`
}

// AutoMetadataConfig mirrors the REST dataset auto metadata schema.
type AutoMetadataConfig struct {
	Enabled *bool               `json:"enabled,omitempty"`
	Fields  []AutoMetadataField `json:"fields,omitempty"`
}

// CreateDatasetRequest represents the request for creating a dataset.
type CreateDatasetRequest struct {
	Name               string                 `json:"name" binding:"required"`
	Avatar             *string                `json:"avatar,omitempty"`
	Description        *string                `json:"description,omitempty"`
	EmbeddingModel     *string                `json:"embedding_model,omitempty"`
	Permission         *string                `json:"permission,omitempty"`
	ChunkMethod        *string                `json:"chunk_method,omitempty"`
	ParseType          *int                   `json:"parse_type,omitempty"`
	PipelineID         *string                `json:"pipeline_id,omitempty"`
	ParserConfig       map[string]interface{} `json:"parser_config,omitempty"`
	AutoMetadataConfig *AutoMetadataConfig    `json:"auto_metadata_config,omitempty"`
	Ext                map[string]interface{} `json:"ext,omitempty"`
}

// ListDatasets lists datasets with pagination and filtering.
func (s *DatasetService) ListDatasets(ctx context.Context, id, name string, page, pageSize int, orderby string, desc bool, keywords string, ownerIDs []string, parserID, userID string, includeParsingStatus bool) ([]map[string]interface{}, int64, common.ErrorCode, error) {
	id = strings.TrimSpace(id)
	if id != "" {
		normalizedID, err := normalizeDatasetID(id)
		if err != nil {
			return nil, 0, common.CodeDataError, err
		}
		id = normalizedID

		kbs, err := s.kbDAO.GetKBByIDAndUserID(id, userID)
		if err != nil {
			return nil, 0, common.CodeServerError, errors.New("Database operation failed")
		}
		if len(kbs) == 0 {
			return nil, 0, common.CodeDataError, fmt.Errorf("User '%s' lacks permission for dataset '%s'", userID, id)
		}
	}

	name = strings.TrimSpace(name)
	if name != "" {
		kbs, err := s.kbDAO.GetKBByNameAndUserID(name, userID)
		if err != nil {
			return nil, 0, common.CodeServerError, errors.New("Database operation failed")
		}
		if len(kbs) == 0 {
			return nil, 0, common.CodeDataError, fmt.Errorf("User '%s' lacks permission for dataset '%s'", userID, name)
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
	if len(tenantIDs) == 0 {
		joinedTenants, err := s.tenantDAO.GetJoinedTenantsByUserID(userID)
		if err != nil {
			return nil, 0, common.CodeServerError, errors.New("Database operation failed")
		}
		for _, joinedTenant := range joinedTenants {
			if joinedTenant == nil || joinedTenant.TenantID == "" {
				continue
			}
			tenantIDs = append(tenantIDs, joinedTenant.TenantID)
		}
	}

	kbs, total, err := s.kbDAO.GetByTenantIDs(ctx, tenantIDs, userID, page, pageSize, orderby, desc, id, name, keywords, parserID)
	if err != nil {
		return nil, 0, common.CodeServerError, errors.New("Database operation failed")
	}

	var statusByKB map[string]map[string]int64
	if includeParsingStatus && len(kbs) > 0 {
		ids := make([]string, 0, len(kbs))
		for _, kb := range kbs {
			if kb != nil {
				ids = append(ids, kb.ID)
			}
		}
		statusByKB, err = s.documentDAO.GetParsingStatusByKBIDs(ctx, ids)
		if err != nil {
			return nil, 0, common.CodeServerError, errors.New("Database operation failed")
		}
	}
	data := make([]map[string]interface{}, 0, len(kbs))
	for _, kb := range kbs {
		if kb == nil {
			continue
		}
		item := datasetListItemToMap(kb)
		for key, count := range statusByKB[kb.ID] {
			item[key] = count
		}
		data = append(data, item)
	}

	return data, total, common.CodeSuccess, nil
}

// CreateDataset creates a new dataset.
func (s *DatasetService) CreateDataset(req *CreateDatasetRequest, tenantID string) (map[string]interface{}, common.ErrorCode, error) {
	if !common.IsValidString(req.Name) {
		return nil, common.CodeDataError, errors.New("Dataset name must be string.")
	}

	name := strings.TrimSpace(req.Name)
	if name == "" {
		return nil, common.CodeDataError, errors.New("Dataset name can't be empty.")
	}
	if len(name) > entity.DatasetNameLimit {
		return nil, common.CodeDataError, fmt.Errorf("Dataset name length is %d which is large than %d", len(name), entity.DatasetNameLimit)
	}

	tenant, err := s.tenantDAO.GetByID(tenantID)
	if err != nil || tenant == nil {
		return nil, common.CodeDataError, errors.New("Tenant not found.")
	}

	parserID := ""
	permission := "me"
	embeddingModel := ""
	parserConfig := req.ParserConfig
	pipelineID := req.PipelineID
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
	if req.ChunkMethod != nil {
		parserID = strings.TrimSpace(*req.ChunkMethod)
		if err := validateParserID(parserID); err != nil {
			return nil, common.CodeDataError, err
		}
		pipelineID = nil
	}
	if req.ParseType != nil && (*req.ParseType < 0 || *req.ParseType > 64) {
		return nil, common.CodeDataError, fmt.Errorf("Input should be between 0 and 64")
	}
	if req.PipelineID != nil {
		normalizedPipelineID, err := normalizeDatasetPipelineID(*req.PipelineID)
		if err != nil {
			return nil, common.CodeDataError, err
		}
		pipelineID = normalizedPipelineID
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
	if err := validateParserExtension(req.Ext); err != nil {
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
				return nil, common.CodeDataError, errors.New("Dataset name can't be empty.")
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
		case "chunk_method", "parser_id":
			parserIDValue, ok := value.(string)
			if !ok {
				return nil, common.CodeDataError, validateParserID("")
			}
			parserIDValue = strings.TrimSpace(parserIDValue)
			if err := validateParserID(parserIDValue); err != nil {
				return nil, common.CodeDataError, err
			}
			parserID = parserIDValue
			if _, explicit := req.Ext["pipeline_id"]; !explicit {
				pipelineID = nil
			}
		case "pipeline_id":
			pipelineIDValue, ok := value.(string)
			if !ok {
				return nil, common.CodeDataError, errors.New("pipeline_id must be 32 hex characters")
			}
			normalizedPipelineID, err := normalizeDatasetPipelineID(pipelineIDValue)
			if err != nil {
				return nil, common.CodeDataError, err
			}
			pipelineID = normalizedPipelineID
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

	// parser_id wins when it is present; otherwise parse_type and pipeline_id must arrive together.
	if parserID == "" {
		if req.ParseType == nil && pipelineID == nil {
			parserID = "naive"
		} else if req.ParseType == nil || pipelineID == nil {
			missingFields := make([]string, 0, 2)
			if req.ParseType == nil {
				missingFields = append(missingFields, "parse_type")
			}
			if pipelineID == nil {
				missingFields = append(missingFields, "pipeline_id")
			}
			return nil, common.CodeDataError, fmt.Errorf("parser_id omitted -> required fields missing: %s", strings.Join(missingFields, ", "))
		}
	}

	if req.AutoMetadataConfig != nil {
		parserConfig = applyAutoMetadataConfig(parserConfig, req.AutoMetadataConfig)
	}

	if pipelineID == nil {
		parserConfig = common.GetParserConfig(parserID, parserConfig)
		parserConfig["llm_id"] = datasetChatModel(tenant)
		if err := validateDatasetParserConfigSize(parserConfig); err != nil {
			return nil, common.CodeDataError, err
		}
	} else if parserID == "" {
		// Retain a usable builtin when the dataset later leaves the pipeline.
		parserID = "naive"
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
		_, _, config, err := NewModelProviderService().getModelConfig(tenantID, embeddingModel, entity.ModelTypeEmbedding)
		if err != nil {
			return nil, common.CodeDataError, fmt.Errorf("Unauthorized model: <%s>", embeddingModel)
		}
		embdID = embeddingModel
		tenantEmbdID = nil
		if config != nil && config.RegisteredModelID != "" {
			id := config.RegisteredModelID
			tenantEmbdID = &id
		}
	}

	kbID := utility.GenerateToken()

	status := string(entity.StatusValid)
	// Deduplicate name within tenant
	duplicateName, err := common.DuplicateName(func(n, tid string) bool {
		existing, err := s.kbDAO.GetByName(n, tid)
		return err == nil && existing != nil
	}, name, tenantID)
	if err != nil {
		return nil, common.CodeDataError, err
	}

	kb := &entity.Knowledgebase{
		ID:           kbID,
		Name:         duplicateName,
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
		err = dao.DB.Transaction(func(tx *gorm.DB) error {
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
		err = s.kbDAO.Create(kb)
	}
	if errors.Is(err, errPipelineUnavailable) || errors.Is(err, errDatasetParserConfig) {
		return nil, common.CodeDataError, err
	}
	if err != nil {
		return nil, common.CodeServerError, errors.New("Failed to save dataset")
	}

	createdKB, err := s.kbDAO.GetByID(kbID)
	if err != nil || createdKB == nil {
		return nil, common.CodeServerError, errors.New("Dataset created failed")
	}

	return datasetToMap(createdKB), common.CodeSuccess, nil
}

// DeleteDatasets deletes multiple datasets.
func (s *DatasetService) DeleteDatasets(ids []string, deleteAll bool, tenantID string) (map[string]interface{}, common.ErrorCode, error) {
	normalizedIDs := make([]string, 0, len(ids))
	seenIDs := make(map[string]struct{}, len(ids))

	// Canonicalize ids once so every downstream DAO call sees the same 32-character hex format.
	for _, id := range ids {
		normalizedID, err := normalizeDatasetID(strings.TrimSpace(id))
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

		kbs, err := s.kbDAO.Query(map[string]interface{}{"tenant_id": tenantID})
		if err != nil {
			return nil, common.CodeServerError, errors.New("Database operation failed")
		}
		for _, kb := range kbs {
			normalizedIDs = append(normalizedIDs, kb.ID)
		}
	}

	kbs := make([]*entity.Knowledgebase, 0, len(normalizedIDs))
	unauthorizedIDs := make([]string, 0)
	for _, id := range normalizedIDs {
		kb, err := s.kbDAO.GetByIDAndTenantID(id, tenantID)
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
		if err := s.deleteDataset(tenantID, kb); err != nil {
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
	datasetID, err := normalizeDatasetID(strings.TrimSpace(datasetID))
	if err != nil {
		return nil, common.CodeDataError, err
	}
	kb, err := s.kbDAO.GetReadableByID(ctx, datasetID, userID)
	if errors.Is(err, gorm.ErrRecordNotFound) {
		return nil, common.CodeForbidden, ErrDatasetAccessDenied
	}
	if err != nil {
		return nil, common.CodeServerError, errors.New("Database operation failed")
	}
	size, err := s.documentDAO.SumSizeByDatasetID(ctx, datasetID)
	if err != nil {
		return nil, common.CodeServerError, errors.New("Database operation failed")
	}
	connectors, err := s.connectorDAO.ListByDatasetID(ctx, datasetID, kb.TenantID)
	if err != nil {
		return nil, common.CodeServerError, errors.New("Database operation failed")
	}
	data := datasetToMap(kb)
	data["size"], data["connectors"] = size, datasetConnectorsOrEmpty(connectors)
	return data, common.CodeSuccess, nil
}

func (s *DatasetService) deleteDataset(tenantID string, kb *entity.Knowledgebase) error {
	return dao.DB.Transaction(func(tx *gorm.DB) error {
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

// ParserEnabled mirrors the production document engine restriction on tags.
func ParserEnabled(id string) bool {
	cfg := server.GetConfig()
	return id != "tag" || cfg == nil || (cfg.DocEngine.Type != server.EngineMilvus && cfg.DocEngine.Type != server.EngineInfinity)
}

func validateParserExtension(ext map[string]any) error {
	_, parser := ext["parser_id"]
	_, chunk := ext["chunk_method"]
	if parser && chunk {
		return errors.New("Supply only one parser field in ext")
	}
	for _, key := range []string{"parser_id", "chunk_method"} {
		if value, ok := ext[key]; ok {
			id, _ := value.(string)
			return validateParserID(strings.TrimSpace(id))
		}
	}
	return nil
}

func validateParserID(id string) error {
	r, err := pipeline.DefaultRegistry()
	if err != nil {
		return fmt.Errorf("builtin pipeline registry unavailable: %w", err)
	}
	if !r.IsValid(id) {
		refs := r.Refs()
		if len(refs) == 1 {
			return fmt.Errorf("Input should be '%s'", refs[0])
		}
		return fmt.Errorf("Input should be '%s' or '%s'", strings.Join(refs[:len(refs)-1], "', '"), refs[len(refs)-1])
	}
	if !ParserEnabled(id) {
		return errors.New("The chunking method Tag is unsupported by this document engine.")
	}
	return nil
}

func validateDatasetAvatar(avatar string) error {
	if !strings.Contains(avatar, ",") {
		return errors.New("Missing MIME prefix. Expected format: data:<mime>;base64,<data>")
	}

	prefix, _, _ := strings.Cut(avatar, ",")
	if !strings.HasPrefix(prefix, "data:") {
		return errors.New("Invalid MIME prefix format. Must start with 'data:'")
	}

	mimeType, _, _ := strings.Cut(strings.TrimPrefix(prefix, "data:"), ";")
	if _, ok := datasetSupportedAvatarMIMETypes[mimeType]; !ok {
		return errors.New("Unsupported MIME type. Allowed: [image/jpeg image/png]")
	}

	return nil
}

func validateDatasetEmbeddingModel(embeddingModel string) error {
	if _, ok := registeredSelector(embeddingModel); ok {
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
		return errors.New("Both model_name and provider must be non-empty strings")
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
	raw, err := ownedPipelineDSL(tx, tenantID, id)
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
		if node.Obj.ComponentName == "Parser" {
			parsers[key] = true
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
	return &datasetPipeline{params: common.ExtractPipelineDefaults(dsl), parsers: parsers}, nil
}

// A save merges nested defaults. A later run replaces only the supplied
// top-level parameter keys of each component.
func (p datasetPipeline) parserConfig(base, patch map[string]any, seedModel string) (entity.JSONMap, error) {
	cfg := common.MergePipelineParameters(base, patch, p.params, p.parsers)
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
		return fmt.Errorf("Parser config exceeds size limit (max 65,535 characters). Current size: %d", len(data))
	}

	return nil
}

func applyAutoMetadataConfig(parserConfig map[string]interface{}, config *AutoMetadataConfig) map[string]interface{} {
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
		"chunk_method":    kb.ParserID,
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
		"chunk_method":             kb.ParserID,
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

func limitStrings(values []string, limit int) []string {
	if len(values) <= limit {
		return values
	}
	return values[:limit]
}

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

func datasetConnectorsOrEmpty(connectors []*dao.ConnectorDatasetListItem) []*dao.ConnectorDatasetListItem {
	if connectors == nil {
		return make([]*dao.ConnectorDatasetListItem, 0)
	}
	return connectors
}

func datasetUpdateParserID(req UpdateDatasetRequest) (string, bool, error) {
	if req.ParserID != nil && req.ChunkMethod != nil {
		return "", true, errors.New("Supply only one parser field")
	}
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
	if err := validateParserID(parserID); err != nil {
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
	if err := validateParserExtension(req.Ext); err != nil {
		return req, err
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

func (s *DatasetService) UpdateDataset(ctx context.Context, datasetID, tenantID string, req UpdateDatasetRequest, store engine.DocEngine) (map[string]any, common.ErrorCode, error) {
	req, err := normalizeDatasetUpdateExt(req)
	if err != nil {
		return nil, common.CodeDataError, err
	}
	var result map[string]any
	code := common.CodeServerError
	var rankWriteAttempted bool
	err = dao.DB.WithContext(ctx).Transaction(func(tx *gorm.DB) error {
		// A tenant lock serializes colliding renames across different datasets.
		var tenant entity.Tenant
		if err := tx.Clauses(clause.Locking{Strength: "UPDATE"}).Select("id", "llm_id", "tenant_llm_id").Where("id=? AND status=?", tenantID, "1").Take(&tenant).Error; err != nil {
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
		if err := updateDatasetParser(tx, &tenant, &kb, req, updates); err != nil {
			if errors.Is(err, errPipelineUnavailable) || errors.Is(err, errDatasetParserConfig) {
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
	filter := map[string]any{"kb_id": datasetID}
	fields := map[string]any{common.PAGERANK_FLD: rank}
	if rank == 0 {
		filter["exists"] = common.PAGERANK_FLD
		fields = map[string]any{"remove": common.PAGERANK_FLD}
	}
	return store.UpdateChunks(ctx, filter, fields, "multirag_"+tenantID, datasetID)
}

func (s *DatasetService) datasetUpdateFields(ctx context.Context, req UpdateDatasetRequest, kb *entity.Knowledgebase) (map[string]any, error) {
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
		updates["pipeline_id"] = (*string)(nil)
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

// Settings for dataset-wide indexes and metadata are independent of the
// selected canvas. Changing them must not require the old canvas to exist.
func datasetSettings(config map[string]any) map[string]any {
	var shared map[string]any
	for _, key := range []string{"llm_id", "raptor", "graphrag", "metadata", "built_in_metadata", "enable_metadata", "compilation_template_group_id"} {
		if value, exists := config[key]; exists {
			if shared == nil {
				shared = make(map[string]any)
			}
			shared[key] = value
		}
	}
	return shared
}

func updateDatasetParser(tx *gorm.DB, tenant *entity.Tenant, kb *entity.Knowledgebase, req UpdateDatasetRequest, updates map[string]any) error {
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
		if !explicit && len(datasetSettings(req.ParserConfig)) == len(req.ParserConfig) {
			if len(req.ParserConfig) > 0 {
				cfg, err := (datasetPipeline{}).parserConfig(kb.ParserConfig, req.ParserConfig, "")
				if err != nil {
					return err
				}
				updates["parser_config"] = cfg
			}
			return nil
		}
		defaults, err := datasetPipelineDefaults(tx, kb.TenantID, selected, req.ParserConfig)
		if err != nil {
			return err
		}
		base := map[string]any(kb.ParserConfig)
		model := ""
		if selected != current {
			base = common.DeepMergeMaps(defaults.params, datasetSettings(kb.ParserConfig))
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
	if current != "" {
		base = common.GetParserConfig(parser, datasetSettings(kb.ParserConfig))
	} else if switched {
		base = common.GetParserConfig(parser, nil)
	}
	patch := normalizeDatasetUpdateParserConfig(req.ParserConfig)
	cfg := common.DeepMergeMaps(base, patch)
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

func (s *DatasetService) newRaptorOrGraphRagTask(tx *gorm.DB, sampleDoc *entity.Document, taskType string, taskDocID string, queueDocID string, docIDs []string) (*entity.Task, map[string]interface{}, error) {
	if len(docIDs) == 0 {
		docIDs = make([]string, 0)
	}
	if taskType != "graphrag" && taskType != "raptor" && taskType != "mindmap" {
		return nil, nil, errors.New("type should be graphrag, raptor or mindmap")
	}

	chunkingConfig, err := s.documentDAO.GetChunkingConfig(tx, sampleDoc.ID)
	if err != nil {
		return nil, nil, err
	}

	hasher := xxhash.New()
	keys := make([]string, 0, len(chunkingConfig))
	for key := range chunkingConfig {
		keys = append(keys, key)
	}
	sort.Strings(keys)
	for _, key := range keys {
		_, _ = hasher.Write([]byte(key))
		_, _ = hasher.Write([]byte{0})
		v, mErr := json.Marshal(chunkingConfig[key])
		if mErr != nil {
			return nil, nil, mErr
		}
		_, _ = hasher.Write(v)
		_, _ = hasher.Write([]byte{0})
	}

	taskID := utility.GenerateUUID()
	beginAt := time.Now().Truncate(time.Second)
	progressMsg := beginAt.Format("15:04:05") + " created task " + taskType

	for _, field := range []interface{}{taskDocID, maximumTaskPageNumber, maximumTaskPageNumber, taskType} {
		_, _ = hasher.Write([]byte(fmt.Sprint(field)))
	}
	digest := fmt.Sprintf("%016x", hasher.Sum64())
	task := &entity.Task{
		ID:          taskID,
		DocID:       taskDocID,
		FromPage:    maximumTaskPageNumber,
		ToPage:      maximumTaskPageNumber,
		TaskType:    taskType,
		ProgressMsg: &progressMsg,
		BeginAt:     &beginAt,
		Digest:      &digest,
	}

	queueMessage := map[string]interface{}{
		"id":                taskID,
		"doc_id":            queueDocID,
		"from_page":         maximumTaskPageNumber,
		"to_page":           maximumTaskPageNumber,
		"task_type":         taskType,
		"progress_msg":      progressMsg,
		"begin_at":          beginAt.Format("2006-01-02 15:04:05"),
		"digest":            digest,
		"doc_ids":           docIDs,
		"dataset_commit_id": sampleDoc.KbID,
	}

	return task, queueMessage, nil
}

func datasetIndexTaskIDColumn(indexType string) string {
	switch indexType {
	case "graph":
		return "graphrag_task_id"
	case "raptor":
		return "raptor_task_id"
	case "mindmap":
		return "mindmap_task_id"
	default:
		return ""
	}
}

func datasetIndexTaskID(kb *entity.Knowledgebase, indexType string) string {
	if kb == nil {
		return ""
	}
	switch indexType {
	case "graph":
		if kb.GraphragTaskID != nil {
			return *kb.GraphragTaskID
		}
	case "raptor":
		if kb.RaptorTaskID != nil {
			return *kb.RaptorTaskID
		}
	case "mindmap":
		if kb.MindmapTaskID != nil {
			return *kb.MindmapTaskID
		}
	}
	return ""
}

const graphRaptorQueueDocID = "graph_raptor_x"
const maximumTaskPageNumber = int64(100000000)

var indexTypeToTaskType = map[string]string{"graph": "graphrag", "raptor": "raptor", "mindmap": "mindmap"}

func (s *DatasetService) RunIndex(ctx context.Context, userID, datasetID, indexType string) (map[string]any, common.ErrorCode, error) {
	kind, ok := indexTypeToTaskType[indexType]
	if !ok {
		return nil, common.CodeDataError, fmt.Errorf("Invalid index type '%s'. Must be one of [graph raptor mindmap]", indexType)
	}
	code := common.CodeServerError
	var taskID string
	err := dao.DB.WithContext(ctx).Transaction(func(tx *gorm.DB) error {
		// Some older datasets contain a progress document for the virtual queue
		// ID. Lock it before the dataset, matching document parse/delete order.
		var marker entity.Document
		found := tx.Clauses(clause.Locking{Strength: "UPDATE"}).Select("id").Where("id=? AND kb_id=?", graphRaptorQueueDocID, datasetID).Take(&marker).Error
		if found != nil && !errors.Is(found, gorm.ErrRecordNotFound) {
			return found
		}
		kb, err := AuthorizeDocumentDelete(tx, datasetID, userID, true)
		if err != nil {
			return err
		}
		existing := datasetIndexTaskID(kb, indexType)
		if existing != "" {
			var old entity.Task
			err := tx.Where("id=?", existing).Take(&old).Error
			if err == nil && old.Progress != 1 && old.Progress != -1 {
				code = common.CodeDataError
				return fmt.Errorf("Task %s is already running", existing)
			}
			if err != nil && !errors.Is(err, gorm.ErrRecordNotFound) {
				return err
			}
		}
		redis := redisengine.Get()
		if redis == nil {
			return errors.New("Redis unavailable")
		}
		if indexType == "graph" {
			active, err := redis.GetClient().Exists(ctx, "graphrag:writer:"+kb.TenantID+":"+kb.ID).Result()
			if err != nil {
				return err
			}
			if active != 0 {
				code = common.CodeDataError
				return errors.New("GraphRAG writer is still active")
			}
		}
		docs, _, err := s.documentDAO.GetByKBID(tx, kb.ID)
		if err != nil {
			return err
		}
		if len(docs) == 0 {
			code = common.CodeDataError
			return fmt.Errorf("No documents in Dataset %s", kb.ID)
		}
		ids := make([]string, len(docs))
		for i, doc := range docs {
			ids[i] = doc.ID
		}
		task, payload, err := s.newRaptorOrGraphRagTask(tx, docs[0], kind, docs[0].ID, graphRaptorQueueDocID, ids)
		if err != nil {
			return err
		}
		if err = tx.Create(task).Error; err != nil {
			return err
		}
		if marker.ID != "" {
			if err := tx.Model(&entity.Document{}).Where("id=? AND kb_id=?", marker.ID, datasetID).Updates(map[string]any{"progress_msg": "Task is queued...", "process_begin_at": task.BeginAt}).Error; err != nil {
				return err
			}
		}
		if err = tx.Model(&entity.Knowledgebase{}).Where("id=?", kb.ID).Update(datasetIndexTaskIDColumn(indexType), task.ID).Error; err != nil {
			return err
		}
		// The Redis consumer waits on the dataset lock and checks the committed task.
		if !redis.QueueProduct("te.0.common", payload) {
			return errors.New("Redis queue unavailable")
		}
		taskID = task.ID
		return nil
	})
	if err != nil {
		if errors.Is(err, ErrDocumentDeleteForbidden) {
			return nil, common.CodeDataError, ErrDatasetAccessDenied
		}
		if code == common.CodeServerError {
			return nil, code, errors.New("Failed to submit dataset index task")
		}
		return nil, code, err
	}
	return map[string]any{"task_id": taskID}, common.CodeSuccess, nil
}

func (s *DatasetService) TraceIndex(ctx context.Context, datasetID, userID, indexType string) (*entity.Task, common.ErrorCode, error) {
	if _, ok := indexTypeToTaskType[indexType]; !ok {
		return nil, common.CodeDataError, fmt.Errorf("Invalid index type '%s'. Must be one of [graph raptor mindmap]", indexType)
	}
	kb, err := s.kbDAO.GetReadableByID(ctx, datasetID, userID)
	if errors.Is(err, gorm.ErrRecordNotFound) {
		return nil, common.CodeDataError, ErrDatasetAccessDenied
	}
	if err != nil {
		return nil, common.CodeServerError, errors.New("Database operation failed")
	}
	id := datasetIndexTaskID(kb, indexType)
	if id == "" {
		return nil, common.CodeSuccess, nil
	}
	var task entity.Task
	err = dao.DB.WithContext(ctx).Model(&entity.Task{}).
		Joins("JOIN t_ai_documents AS doc ON doc.id=t_ai_tasks.doc_id").
		Where("t_ai_tasks.id=? AND t_ai_tasks.task_type=? AND doc.kb_id=?", id, indexTypeToTaskType[indexType], datasetID).Take(&task).Error
	if errors.Is(err, gorm.ErrRecordNotFound) {
		return nil, common.CodeSuccess, nil
	}
	if err != nil {
		return nil, common.CodeServerError, errors.New("Database operation failed")
	}
	return &task, common.CodeSuccess, nil
}

// normalizeDatasetID maps UUIDs of any version to the storage key. Nil is reserved.
func normalizeDatasetID(id string) (string, error) {
	parsed, err := uuid.Parse(id)
	if err != nil || parsed == uuid.Nil {
		return "", errors.New("Invalid UUID format")
	}
	return strings.ReplaceAll(parsed.String(), "-", ""), nil
}

// AggregateTags authorizes every dataset before querying any tenant's index.
func (s *DatasetService) AggregateTags(ctx context.Context, datasetIDs []string, userID string, store engine.DocEngine) ([]map[string]interface{}, common.ErrorCode, error) {
	seen := make(map[string]bool)
	datasetIDsByTenant := make(map[string][]string)
	for _, raw := range datasetIDs {
		if strings.TrimSpace(raw) == "" {
			continue
		}
		id, err := normalizeDatasetID(strings.TrimSpace(raw))
		if err != nil {
			return nil, common.CodeDataError, err
		}
		if seen[id] {
			continue
		}
		kb, err := s.kbDAO.GetReadableByID(ctx, id, userID)
		if errors.Is(err, gorm.ErrRecordNotFound) {
			return nil, common.CodeForbidden, ErrDatasetAccessDenied
		}
		if err != nil || kb == nil || kb.TenantID == "" {
			return nil, common.CodeServerError, errors.New("Database operation failed")
		}
		seen[id] = true
		if kb.DocNum > 0 {
			datasetIDsByTenant[kb.TenantID] = append(datasetIDsByTenant[kb.TenantID], id)
		}
	}
	if len(seen) == 0 {
		return nil, common.CodeDataError, errors.New("Lack of dataset_ids in query parameters")
	}
	if store == nil {
		return nil, common.CodeServerError, errors.New("Document engine is not initialized")
	}
	merged := map[string]int{}
	for tenantID, kbIDs := range datasetIDsByTenant {
		// Infinity applies offset to each physical table before truncating the
		// merged page. A shared offset would skip rows on the second page.
		groups := [][]string{kbIDs}
		if typed, ok := store.(interface{ Type() string }); (ok && typed.Type() == string(engine.EngineInfinity)) || (!ok && engine.GetEngineType() == engine.EngineInfinity) {
			groups = nil
			for _, id := range kbIDs {
				groups = append(groups, []string{id})
			}
		}
		for _, group := range groups {
			if err := datasetTagCounts(ctx, store, "multirag_"+tenantID, group, merged); err != nil {
				return nil, common.CodeServerError, fmt.Errorf("failed to aggregate tags: %w", err)
			}
		}
	}
	result := make([]map[string]interface{}, 0, len(merged))
	for tag, count := range merged {
		result = append(result, map[string]interface{}{"value": tag, "count": count})
	}
	sort.Slice(result, func(i, j int) bool { return result[i]["value"].(string) < result[j]["value"].(string) })
	return result, common.CodeSuccess, nil
}

// Keep the same scope and pagination checks for aggregation and listing. A
// tenant index may have the same chunk ID in two different datasets.
func datasetTagCounts(ctx context.Context, store engine.DocEngine, index string, ids []string, counts map[string]int) error {
	const pageSize = 10000
	scoped := make(map[string]bool, len(ids))
	for _, id := range ids {
		scoped[id] = true
	}
	seen := make(map[[2]string]bool)
	expected := int64(-1)
	for offset := 0; ; {
		if err := ctx.Err(); err != nil {
			return err
		}
		page, err := store.Search(ctx, &types.SearchRequest{
			IndexNames: []string{index}, KbIDs: ids, Offset: offset, Limit: pageSize,
			SelectFields: []string{"id", "kb_id", "tag_kwd"},
			OrderBy:      new(types.OrderByExpr).Asc("id").Asc("kb_id"),
		})
		if err != nil {
			return err
		}
		if err := ctx.Err(); err != nil {
			return err
		}
		if page == nil || page.Total < 0 || len(page.Chunks) > pageSize || (expected >= 0 && expected != page.Total) {
			return errors.New("invalid tag pagination")
		}
		expected = page.Total
		for _, row := range page.Chunks {
			kb, ok := tagScopeString(row["kb_id"])
			id, valid := tagScopeString(row["id"])
			key := [2]string{kb, id}
			if !ok || !scoped[kb] || !valid || id == "" || seen[key] {
				return errors.New("tag directory scope or identity mismatch")
			}
			if owner, exists := row["_index"]; exists && owner != index {
				return errors.New("tag directory owner index mismatch")
			}
			seen[key] = true
			if _, err := checkedTagValues(row["tag_kwd"]); err != nil {
				return err
			}
		}
		for _, agg := range store.GetAggregation(page.Chunks, "tag_kwd") {
			tag, _ := agg["key"].(string)
			if tag == "" {
				continue
			}
			var n int
			switch count := agg["count"].(type) {
			case int:
				n = count
			case int32:
				n = int(count)
			case int64:
				n = int(count)
			case float64:
				if count != math.Trunc(count) || count < 0 || count >= float64(math.MaxInt) {
					return errors.New("invalid tag count")
				}
				n = int(count)
			default:
				return errors.New("invalid tag count")
			}
			if n < 0 || counts[tag] > math.MaxInt-n {
				return errors.New("tag count overflow")
			}
			counts[tag] += n
		}
		offset += len(page.Chunks)
		if int64(offset) == expected {
			return nil
		}
		if int64(offset) > expected || len(page.Chunks) == 0 {
			return errors.New("inconsistent tag count total")
		}
	}
}

const (
	graphPhaseResolutionDone = "resolution_done"
	graphPhaseCommunityDone  = "community_done"
)

func datasetIndexTaskFinishAtColumn(indexType string) string {
	switch indexType {
	case "graph":
		return "graphrag_task_finish_at"
	case "raptor":
		return "raptor_task_finish_at"
	case "mindmap":
		return "mindmap_task_finish_at"
	}
	return ""
}

func clearGraphPhaseMarkers(ctx context.Context, redisClient *redisengine.Client, datasetID string) error {
	prefix := "graphrag:phase:" + datasetID + ":"
	return redisClient.GetClient().Del(ctx, prefix+graphPhaseResolutionDone, prefix+graphPhaseCommunityDone).Err()
}

// DeleteIndex invalidates the selected task and optionally removes its products.
// Keep the task and binding in SQL on external failure so cleanup is retryable.
func (s *DatasetService) DeleteIndex(ctx context.Context, userID, datasetID, indexType string, wipe bool, expectedTaskID string, store engine.DocEngine) (common.ErrorCode, error) {
	kind, ok := indexTypeToTaskType[indexType]
	if !ok {
		return common.CodeArgumentError, fmt.Errorf("Invalid index type '%s'", indexType)
	}
	if strings.TrimSpace(userID) == "" || datasetID == "" {
		return common.CodeDataError, errors.New("user_id and dataset_id are required")
	}
	if parsed, err := uuid.Parse(datasetID); err == nil {
		if parsed == uuid.Nil {
			return common.CodeDataError, errors.New("Invalid UUID format")
		}
		datasetID = strings.ReplaceAll(parsed.String(), "-", "")
	}
	authorized, err := s.kbDAO.GetReadableByID(ctx, datasetID, userID)
	if errors.Is(err, gorm.ErrRecordNotFound) {
		return common.CodeForbidden, ErrDatasetAccessDenied
	}
	if err != nil {
		return common.CodeServerError, err
	}
	if wipe && indexType != "mindmap" && store == nil {
		return common.CodeServerError, errors.New("Document engine is not initialized")
	}
	code := common.CodeServerError
	err = dao.DB.WithContext(ctx).Transaction(func(tx *gorm.DB) (result error) {
		var kb entity.Knowledgebase
		if err := tx.Clauses(clause.Locking{Strength: "UPDATE"}).Where("id=? AND tenant_id=? AND status=?", datasetID, authorized.TenantID, "1").Take(&kb).Error; err != nil {
			return err
		}
		taskID := datasetIndexTaskID(&kb, indexType)
		if expectedTaskID != "" && expectedTaskID != taskID {
			code = common.CodeDataError
			return errors.New("Task binding changed; refresh the trace before deleting")
		}
		redisClient := redisengine.Get()
		if (taskID != "" || wipe && indexType == "graph") && redisClient == nil {
			return errors.New("Redis unavailable")
		}
		if taskID != "" {
			// A stale or corrupt pointer must never cancel a different dataset's task.
			var task entity.Task
			err := tx.Clauses(clause.Locking{Strength: "UPDATE"}).Where("id=?", taskID).Take(&task).Error
			if err != nil && !errors.Is(err, gorm.ErrRecordNotFound) {
				return err
			}
			if err == nil {
				var count int64
				if err := tx.Model(&entity.Document{}).Where("id=? AND kb_id=?", task.DocID, kb.ID).Count(&count).Error; err != nil {
					return err
				}
				if task.TaskType != kind || count != 1 {
					code = common.CodeDataError
					return errors.New("Index task does not belong to this dataset and type")
				}
				if err := redisClient.GetClient().Set(ctx, taskID+"-cancel", "x", 0).Err(); err != nil {
					return err
				}
				if err := tx.Unscoped().Where("id=? AND doc_id=? AND task_type=?", taskID, task.DocID, kind).Delete(&entity.Task{}).Error; err != nil {
					return err
				}
			}
		}
		if wipe && indexType != "mindmap" {
			filter := map[string]any{"kb_id": kb.ID}
			var lease *documentGraphDeleteLease
			if indexType == "graph" {
				cleaner := DocumentDeleteService{redis: redisClient.GetClient()}
				var err error
				lease, err = cleaner.claimDocumentGraphLease(ctx, kb.TenantID, kb.ID)
				if err != nil {
					return err
				}
				defer func() { result = errors.Join(result, lease.release()) }()
				filter["knowledge_graph_kwd"] = []any{"graph", "subgraph", "entity", "relation", "community_report"}
			} else {
				filter["raptor_kwd"] = []any{"raptor"}
			}
			count, err := store.DeleteChunks(ctx, filter, "multirag_"+kb.TenantID, kb.ID)
			if err != nil {
				return err
			}
			if count < 0 {
				return errors.New("index deletion was not acknowledged")
			}
			if lease != nil {
				if err := lease.check(ctx); err != nil {
					return err
				}
				if err := clearGraphPhaseMarkers(ctx, redisClient, kb.ID); err != nil {
					return err
				}
			}
		}
		return tx.Model(&kb).Updates(map[string]any{
			datasetIndexTaskIDColumn(indexType):       "",
			datasetIndexTaskFinishAtColumn(indexType): nil,
		}).Error
	})
	if err != nil {
		return code, err
	}
	return common.CodeSuccess, nil
}

func (s *DatasetService) ListTags(ctx context.Context, datasetID, userID string, store engine.DocEngine) ([]map[string]interface{}, common.ErrorCode, error) {
	datasetID = strings.TrimSpace(datasetID)
	if datasetID == "" {
		return nil, common.CodeDataError, errors.New("Lack of \"Dataset ID\"")
	}

	normalizedID, err := normalizeDatasetID(datasetID)
	if err != nil {
		return nil, common.CodeDataError, err
	}
	datasetID = normalizedID

	kb, err := s.kbDAO.GetReadableByID(ctx, datasetID, userID)
	if errors.Is(err, gorm.ErrRecordNotFound) {
		return nil, common.CodeForbidden, ErrDatasetAccessDenied
	}
	if err != nil {
		return nil, common.CodeServerError, err
	}
	if store == nil {
		return nil, common.CodeServerError, errors.New("Document engine is not initialized")
	}
	indexName := "multirag_" + kb.TenantID
	ctx, cancel := context.WithTimeout(ctx, 30*time.Second)
	defer cancel()
	exists, err := store.ChunkStoreExists(ctx, indexName, datasetID)
	if err != nil {
		return nil, common.CodeServerError, fmt.Errorf("failed to inspect chunk store: %w", err)
	}
	if !exists {
		return []map[string]interface{}{}, common.CodeSuccess, nil
	}

	counts := make(map[string]int)
	if err := datasetTagCounts(ctx, store, indexName, []string{datasetID}, counts); err != nil {
		return nil, common.CodeServerError, fmt.Errorf("failed to list tags: %w", err)
	}
	if len(counts) == 0 {
		return []map[string]interface{}{}, common.CodeSuccess, nil
	}

	tags := make([]string, 0, len(counts))
	for tag := range counts {
		tags = append(tags, tag)
	}
	sort.Slice(tags, func(i, j int) bool {
		if counts[tags[i]] != counts[tags[j]] {
			return counts[tags[i]] > counts[tags[j]]
		}
		return tags[i] < tags[j]
	})

	result := make([]map[string]interface{}, 0, len(tags))
	for _, tag := range tags {
		result = append(result, map[string]interface{}{
			"key":   tag,
			"count": counts[tag],
		})
	}

	return result, common.CodeSuccess, nil
}

func (s *DatasetService) RenameTag(ctx context.Context, datasetID, userID, fromTag, toTag string, store engine.DocEngine) (map[string]interface{}, common.ErrorCode, error) {
	fromTag = strings.TrimSpace(fromTag)
	toTag = strings.TrimSpace(toTag)

	datasetID, err := normalizeDatasetID(datasetID)
	if err != nil {
		return nil, common.CodeDataError, err
	}
	if fromTag == "" || toTag == "" {
		return nil, common.CodeArgumentError, errors.New("from_tag and to_tag must not be empty")
	}
	kb, err := s.kbDAO.GetReadableByID(ctx, datasetID, userID)
	if errors.Is(err, gorm.ErrRecordNotFound) {
		return nil, common.CodeForbidden, ErrDatasetAccessDenied
	}
	if err != nil {
		return nil, common.CodeServerError, err
	}
	if store == nil {
		return nil, common.CodeServerError, errors.New("Document engine is not initialized")
	}
	indexName := "multirag_" + kb.TenantID
	condition := map[string]interface{}{
		"tag_kwd": fromTag,
		"kb_id":   datasetID,
	}
	newValue := map[string]interface{}{
		"remove": map[string]interface{}{
			"tag_kwd": fromTag,
		},
		"add": map[string]interface{}{
			"tag_kwd": toTag,
		},
	}

	err = store.UpdateChunks(ctx, condition, newValue, indexName, datasetID)
	if err != nil {
		return nil, common.CodeServerError, fmt.Errorf("failed to rename tag: %w", err)
	}

	return map[string]interface{}{
		"from": fromTag,
		"to":   toTag,
	}, common.CodeSuccess, nil
}

const defaultEmbeddingCheckNum = 5

type CheckEmbeddingRequest struct {
	EmbeddingID string `json:"embd_id" binding:"required"`
	CheckNum    *int   `json:"check_num,omitempty"`
}

type EmbeddingCheckSummary struct {
	KBID      string  `json:"kb_id"`
	Model     string  `json:"model"`
	Sampled   int     `json:"sampled"`
	Valid     int     `json:"valid"`
	AvgCosSim float64 `json:"avg_cos_sim"`
	MinCosSim float64 `json:"min_cos_sim"`
	MaxCosSim float64 `json:"max_cos_sim"`
	MatchMode string  `json:"match_mode"`
}

type EmbeddingCheckResult struct {
	ChunkID     string  `json:"chunk_id"`
	DocID       string  `json:"doc_id,omitempty"`
	DocName     string  `json:"doc_name,omitempty"`
	VectorField string  `json:"vector_field,omitempty"`
	VectorDim   int     `json:"vector_dim,omitempty"`
	CosSim      float64 `json:"cos_sim"`
	Reason      string  `json:"reason,omitempty"`
}

type EmbeddingCheckResponse struct {
	Summary EmbeddingCheckSummary  `json:"summary"`
	Results []EmbeddingCheckResult `json:"results"`
}

type embeddingCheckSample struct {
	ChunkID           string
	DocID             string
	DocName           string
	VectorField       string
	Vector            []float64
	ContentWithWeight string
	QuestionKeywords  []string
}

// CheckEmbedding checks whether a new embedding model is compatible with stored vectors.
func (s *DatasetService) CheckEmbedding(ctx context.Context, userID, datasetID string, req *CheckEmbeddingRequest, store engine.DocEngine) (*EmbeddingCheckResponse, common.ErrorCode, error) {
	datasetID, err := normalizeDatasetID(strings.TrimSpace(datasetID))
	if err != nil {
		return nil, common.CodeDataError, err
	}
	kb, err := s.kbDAO.GetReadableByID(ctx, datasetID, userID)
	if errors.Is(err, gorm.ErrRecordNotFound) {
		return nil, common.CodeForbidden, ErrDatasetAccessDenied
	}
	if err != nil {
		return nil, common.CodeServerError, errors.New("Database operation failed")
	}
	if req == nil || strings.TrimSpace(req.EmbeddingID) == "" {
		return nil, common.CodeDataError, errors.New("`embd_id` is required.")
	}
	embeddingID := strings.TrimSpace(req.EmbeddingID)
	checkNum := defaultEmbeddingCheckNum
	if req.CheckNum != nil {
		checkNum = *req.CheckNum
	}
	if checkNum < 1 || checkNum > 100 {
		return nil, common.CodeDataError, errors.New("check_num must be between 1 and 100")
	}
	if store == nil {
		return nil, common.CodeServerError, errors.New("Document engine is not initialized")
	}
	embeddingModel, err := NewModelProviderService().GetEmbeddingModelWithContext(ctx, kb.TenantID, embeddingID)
	if err != nil {
		return nil, common.CodeDataError, errors.New("Embedding model is unavailable")
	}
	samples, err := s.sampleRandomChunksWithVectors(ctx, kb.TenantID, datasetID, checkNum, store)
	if err != nil {
		if errors.Is(err, errInvalidEmbeddingSample) {
			return nil, common.CodeDataError, err
		}
		return nil, common.CodeServerError, errors.New("Failed to sample embedded chunks")
	}

	results := make([]EmbeddingCheckResult, 0, len(samples))
	effectiveSimilarities := make([]float64, 0, len(samples))
	matchMode := ""
	for _, sample := range samples {
		title := sample.DocName
		if strings.TrimSpace(title) == "" {
			title = "Title"
		}

		textInput := strings.Join(sample.QuestionKeywords, "\n")
		if strings.TrimSpace(textInput) == "" {
			textInput = sample.ContentWithWeight
		}
		textInput = datasetCleanEmbeddingText(textInput)
		if textInput == "" {
			results = append(results, EmbeddingCheckResult{ChunkID: sample.ChunkID, Reason: "no_text"})
			continue
		}
		if ctx.Err() != nil {
			return nil, common.CodeServerError, errors.New("Embedding check canceled")
		}
		vectors, err := datasetEncodeEmbedding(embeddingModel, []string{title, textInput})
		if err != nil || !validDatasetVector(vectors[0]) || !validDatasetVector(vectors[1]) {
			return nil, common.CodeDataError, errors.New("Embedding failure. Invalid embedding response")
		}
		if len(vectors[1]) != len(sample.Vector) {
			return nil, common.CodeDataError, fmt.Errorf("Embedding failure. The dimension (%d) of given embedding model is different from the original (%d)", len(vectors[1]), len(sample.Vector))
		}

		simContent := datasetCosSim(vectors[1], sample.Vector)
		simMix := datasetCosSim(datasetMixVectors(vectors[0], vectors[1], 0.1), sample.Vector)
		sim, mode := simContent, "content_only"
		if simMix > sim {
			sim, mode = simMix, "title+content"
		}
		if matchMode == "" {
			matchMode = mode
		} else if mode != matchMode {
			matchMode = "mixed"
		}
		effectiveSimilarities = append(effectiveSimilarities, sim)
		results = append(results, EmbeddingCheckResult{
			ChunkID:     sample.ChunkID,
			DocID:       sample.DocID,
			DocName:     sample.DocName,
			VectorField: sample.VectorField,
			VectorDim:   len(sample.Vector),
			CosSim:      datasetRoundFloat(sim, 6),
		})
	}

	summary := datasetEmbeddingCheckSummary(datasetID, embeddingID, len(samples), effectiveSimilarities, matchMode)
	average := summary.AvgCosSim
	summary.AvgCosSim = datasetRoundFloat(average, 6)
	response := &EmbeddingCheckResponse{Summary: summary, Results: results}
	if len(effectiveSimilarities) == 0 {
		return nil, common.CodeDataError, errors.New("No embedded chunks are available to compare.")
	}
	if average >= 0.9 {
		return response, common.CodeSuccess, nil
	}
	return response, common.CodeNotEffective, errors.New("Embedding model switch failed: the average similarity between old and new vectors is below 0.9, indicating incompatible vector spaces.")
}

func (s *DatasetService) sampleRandomChunksWithVectors(ctx context.Context, tenantID, datasetID string, n int, store engine.DocEngine) ([]embeddingCheckSample, error) {
	if n < 0 {
		return nil, errors.New("invalid embedding sample size")
	}
	if n == 0 {
		return nil, nil
	}
	indexName := "multirag_" + tenantID
	search := func(offset int) (*types.SearchResult, error) {
		return store.Search(ctx, &types.SearchRequest{
			IndexNames: []string{indexName}, KbIDs: []string{datasetID}, Offset: offset, Limit: 1,
			SelectFields: []string{"id", "kb_id"},
			Filter:       map[string]any{"kb_id": datasetID, "available_int": 1},
		})
	}
	first, err := search(0)
	if err != nil {
		return nil, err
	}
	if first == nil || first.Total <= 0 {
		return nil, nil
	}
	limit := int(min(first.Total, 1000))
	offsets := rand.Perm(limit)[:min(n, limit)]
	sort.Ints(offsets)
	samples := make([]embeddingCheckSample, 0, len(offsets))
	seen := make(map[string]bool, len(offsets))
	for _, offset := range offsets {
		result := first
		if offset != 0 {
			result, err = search(offset)
			if err != nil {
				return nil, err
			}
		}
		if result == nil || len(result.Chunks) != 1 {
			return nil, errInvalidEmbeddingSample
		}
		row := result.Chunks[0]
		chunkID := datasetChunkID(row)
		scope, _ := tagScopeString(row["kb_id"])
		if chunkID == "" || seen[chunkID] || scope != datasetID {
			return nil, errInvalidEmbeddingSample
		}
		seen[chunkID] = true
		fullChunk, err := store.GetChunk(ctx, indexName, chunkID, []string{datasetID})
		if err != nil {
			return nil, err
		}
		chunkMap, _ := fullChunk.(map[string]any)
		scope, _ = tagScopeString(chunkMap["kb_id"])
		if scope != datasetID || datasetChunkID(chunkMap) != chunkID {
			return nil, errInvalidEmbeddingSample
		}
		vectorField := datasetGuessVecField(chunkMap)
		if vectorField == "" {
			return nil, errInvalidEmbeddingSample
		}
		vector := datasetAsFloatVec(chunkMap[vectorField])
		if fmt.Sprintf("q_%d_vec", len(vector)) != vectorField || !validDatasetVector(vector) {
			return nil, errInvalidEmbeddingSample
		}
		samples = append(samples, embeddingCheckSample{
			ChunkID:           chunkID,
			DocID:             datasetString(chunkMap["doc_id"]),
			DocName:           datasetString(chunkMap["docnm_kwd"]),
			VectorField:       vectorField,
			Vector:            vector,
			ContentWithWeight: datasetString(chunkMap["content_with_weight"]),
			QuestionKeywords:  datasetStringSlice(chunkMap["question_kwd"]),
		})
	}
	return samples, nil
}

var errInvalidEmbeddingSample = errors.New("Invalid sampled chunk scope or embedding vector")
var datasetVectorField = regexp.MustCompile("^q_[0-9]+_vec$")

func datasetGuessVecField(src map[string]any) string {
	field := ""
	for k := range src {
		if datasetVectorField.MatchString(k) {
			if field != "" {
				return ""
			}
			field = k
		}
	}
	return field
}

func datasetAsFloatVec(v interface{}) []float64 {
	switch val := v.(type) {
	case string:
		parts := strings.Split(val, "\t")
		result := make([]float64, len(parts))
		for i, part := range parts {
			f, err := strconv.ParseFloat(part, 64)
			if err != nil {
				return nil
			}
			result[i] = f
		}
		return result
	case []float64:
		return val
	case []float32:
		res := make([]float64, len(val))
		for i, x := range val {
			res[i] = float64(x)
		}
		return res
	case []int:
		res := make([]float64, len(val))
		for i, x := range val {
			res[i] = float64(x)
		}
		return res
	case []any:
		res := make([]float64, len(val))
		for i, item := range val {
			switch v := item.(type) {
			case float64:
				res[i] = v
			case float32:
				res[i] = float64(v)
			case int:
				res[i] = float64(v)
			case string, json.Number:
				f, err := strconv.ParseFloat(fmt.Sprint(v), 64)
				if err != nil {
					return nil
				}
				res[i] = f
			default:
				return nil
			}
		}
		return res
	}
	return nil
}

func datasetVectorNorm(vector []float64) float64 {
	var sum float64
	for _, v := range vector {
		sum += v * v
	}
	return math.Sqrt(sum)
}

func validDatasetVector(vector []float64) bool {
	norm := datasetVectorNorm(vector)
	return norm > 1e-12 && !math.IsInf(norm, 0)
}

func datasetCosSim(a, b []float64) float64 {
	na, nb := datasetVectorNorm(a), datasetVectorNorm(b)
	if len(a) != len(b) || na <= 1e-12 || nb <= 1e-12 {
		return 0
	}
	var sim float64
	for i := range a {
		sim += (a[i] / na) * (b[i] / nb)
	}
	return max(-1, min(sim, 1))
}

var datasetTableTags = regexp.MustCompile("</?(table|td|caption|tr|th)( [^<>]{0,12})?>")

func datasetCleanEmbeddingText(s string) string {
	return strings.TrimSpace(datasetTableTags.ReplaceAllString(s, " "))
}

func datasetEncodeEmbedding(embeddingModel *models.EmbeddingModel, texts []string) ([][]float64, error) {
	data, err := embeddingModel.Embed(texts)
	if err != nil {
		return nil, err
	}
	return models.EmbeddingVectors(data, len(texts))
}

func datasetMixVectors(titleVector, contentVector []float64, titleWeight float64) []float64 {
	if len(titleVector) != len(contentVector) {
		return contentVector
	}
	mixed := make([]float64, len(contentVector))
	contentWeight := 1 - titleWeight
	for i := range contentVector {
		mixed[i] = titleWeight*titleVector[i] + contentWeight*contentVector[i]
	}
	return mixed
}

func datasetEmbeddingCheckSummary(datasetID, embeddingID string, sampled int, similarities []float64, matchMode string) EmbeddingCheckSummary {
	summary := EmbeddingCheckSummary{
		KBID:      datasetID,
		Model:     embeddingID,
		Sampled:   sampled,
		Valid:     len(similarities),
		MatchMode: matchMode,
	}
	if len(similarities) == 0 {
		return summary
	}
	minValue := similarities[0]
	maxValue := similarities[0]
	total := 0.0
	for _, value := range similarities {
		total += value
		if value < minValue {
			minValue = value
		}
		if value > maxValue {
			maxValue = value
		}
	}
	summary.AvgCosSim = total / float64(len(similarities))
	summary.MinCosSim = datasetRoundFloat(minValue, 6)
	summary.MaxCosSim = datasetRoundFloat(maxValue, 6)
	return summary
}

func datasetRoundFloat(value float64, places int) float64 {
	factor := math.Pow10(places)
	return math.Round(value*factor) / factor
}

func datasetChunkID(chunk map[string]interface{}) string {
	for _, key := range []string{"id", "_id"} {
		if value, _ := tagScopeString(chunk[key]); value != "" {
			return value
		}
	}
	return ""
}

func datasetString(value interface{}) string {
	switch typedValue := value.(type) {
	case string:
		return typedValue
	case fmt.Stringer:
		return typedValue.String()
	case nil:
		return ""
	default:
		return fmt.Sprint(typedValue)
	}
}

func datasetStringSlice(value interface{}) []string {
	switch typedValue := value.(type) {
	case []string:
		return typedValue
	case []interface{}:
		values := make([]string, 0, len(typedValue))
		for _, item := range typedValue {
			if s := strings.TrimSpace(datasetString(item)); s != "" {
				values = append(values, s)
			}
		}
		return values
	case string:
		if typedValue == "" {
			return nil
		}
		return []string{typedValue}
	default:
		return nil
	}
}

// SearchDatasetsRequest is the request structure for searching chunks across datasets.
type SearchDatasetsRequest struct {
	DatasetIDs             []string               `json:"dataset_ids" binding:"required"`
	TenantRerankID         *ModelReference        `json:"tenant_rerank_id,omitempty"`
	Highlight              *bool                  `json:"highlight,omitempty"`
	SearchMode             json.RawMessage        `json:"search_mode,omitempty"`
	ReferenceMetadata      json.RawMessage        `json:"reference_metadata,omitempty"`
	MetadataCondition      json.RawMessage        `json:"metadata_condition,omitempty"`
	Question               string                 `json:"question" binding:"required"`
	Page                   *int                   `json:"page,omitempty"`
	Size                   *int                   `json:"size,omitempty"`
	DocIDs                 []string               `json:"doc_ids,omitempty"`
	UseKG                  *bool                  `json:"use_kg,omitempty"`
	TopK                   *int                   `json:"top_k,omitempty"`
	CrossLanguages         []string               `json:"cross_languages,omitempty"`
	SearchID               *string                `json:"search_id,omitempty"`
	MetadataFilter         map[string]interface{} `json:"meta_data_filter,omitempty"`
	RerankID               *string                `json:"rerank_id,omitempty"`
	Keyword                *bool                  `json:"keyword,omitempty"`
	SimilarityThreshold    *float64               `json:"similarity_threshold,omitempty"`
	VectorSimilarityWeight *float64               `json:"vector_similarity_weight,omitempty"`
	ForceRefresh           bool                   `json:"force_refresh"`
}

// SearchDatasetsResponse is the response structure for dataset search results.
type SearchDatasetsResponse struct {
	Chunks  []map[string]interface{} `json:"chunks"`
	DocAggs []map[string]interface{} `json:"doc_aggs"`
	Labels  *map[string]float64      `json:"labels"`
	Total   int64                    `json:"total"`
}

// SearchDatasetRequest is the request structure for searching chunks within one dataset.
type SearchDatasetRequest struct {
	TenantRerankID         *ModelReference        `json:"tenant_rerank_id,omitempty"`
	Highlight              *bool                  `json:"highlight,omitempty"`
	SearchMode             json.RawMessage        `json:"search_mode,omitempty"`
	ReferenceMetadata      json.RawMessage        `json:"reference_metadata,omitempty"`
	MetadataCondition      json.RawMessage        `json:"metadata_condition,omitempty"`
	Question               string                 `json:"question"`
	Page                   *int                   `json:"page,omitempty"`
	Size                   *int                   `json:"size,omitempty"`
	DocIDs                 []string               `json:"doc_ids,omitempty"`
	UseKG                  *bool                  `json:"use_kg,omitempty"`
	TopK                   *int                   `json:"top_k,omitempty"`
	CrossLanguages         []string               `json:"cross_languages,omitempty"`
	SearchID               *string                `json:"search_id,omitempty"`
	MetadataFilter         map[string]interface{} `json:"meta_data_filter,omitempty"`
	RerankID               *string                `json:"rerank_id,omitempty"`
	Keyword                *bool                  `json:"keyword,omitempty"`
	SimilarityThreshold    *float64               `json:"similarity_threshold,omitempty"`
	VectorSimilarityWeight *float64               `json:"vector_similarity_weight,omitempty"`
}

// ToSearchDatasetsRequest converts a single-dataset search request into the multi-dataset form.
func (req *SearchDatasetRequest) ToSearchDatasetsRequest(datasetID string) *SearchDatasetsRequest {
	if req == nil {
		return &SearchDatasetsRequest{DatasetIDs: []string{datasetID}}
	}
	return &SearchDatasetsRequest{
		DatasetIDs:             []string{datasetID},
		TenantRerankID:         req.TenantRerankID,
		Highlight:              req.Highlight,
		SearchMode:             req.SearchMode,
		ReferenceMetadata:      req.ReferenceMetadata,
		MetadataCondition:      req.MetadataCondition,
		Question:               req.Question,
		Page:                   req.Page,
		Size:                   req.Size,
		DocIDs:                 req.DocIDs,
		UseKG:                  req.UseKG,
		TopK:                   req.TopK,
		CrossLanguages:         req.CrossLanguages,
		SearchID:               req.SearchID,
		MetadataFilter:         req.MetadataFilter,
		RerankID:               req.RerankID,
		Keyword:                req.Keyword,
		SimilarityThreshold:    req.SimilarityThreshold,
		VectorSimilarityWeight: req.VectorSimilarityWeight,
	}
}

// SearchDataset searches chunks within one knowledge base based on a question.
func (s *DatasetService) SearchDataset(ctx context.Context, datasetID, userID string, req *SearchDatasetRequest) (*SearchDatasetsResponse, error) {
	if datasetID == "" {
		return nil, fmt.Errorf("dataset_id is required")
	}
	return s.SearchDatasets(ctx, req.ToSearchDatasetsRequest(datasetID), userID)
}

// RetrievalRequest preserves the same model selectors and metadata values used
// by the shared chat, searchbot and dataset retrieval pipeline.
func (req *SearchDatasetsRequest) RetrievalRequest() *RetrievalTestRequest {
	topK := req.TopK
	if topK == nil {
		k := 1024
		topK = &k
	} else if *topK > 2048 {
		k := 2048
		topK = &k
	}
	return &RetrievalTestRequest{
		DatasetIDs: req.DatasetIDs, Question: req.Question, Page: req.Page, Size: req.Size,
		DocIDs: req.DocIDs, UseKG: req.UseKG, TopK: topK, CrossLanguages: req.CrossLanguages,
		SearchID: req.SearchID, Filter: req.MetadataFilter, TenantRerankID: req.TenantRerankID,
		RerankID: req.RerankID, Keyword: req.Keyword, SimilarityThreshold: req.SimilarityThreshold,
		VectorSimilarityWeight: req.VectorSimilarityWeight, Highlight: req.Highlight,
		SearchMode: req.SearchMode, ReferenceMetadata: req.ReferenceMetadata, MetadataCondition: req.MetadataCondition,
	}
}

// Dataset configuration compares base names across instances. Retrieval also
// verifies every active tenant binding before sharing one query vector. A
// registered reference always takes precedence over a cached display name.
func validateDatasetEmbeddingModels(ctx context.Context, kbs []*entity.Knowledgebase, provider *ModelProviderService, retrieval bool) (string, error) {
	var first string
	var space EmbeddingModelIdentity
	for i, kb := range kbs {
		selector := kb.EmbdID
		var resolved EmbeddingModelIdentity
		_, registered := registeredSelector(selector)
		switch {
		case kb.TenantEmbdID == nil && selector == "":
		// No embedding configured. Do not implicitly load a tenant default.
		case retrieval || registered || kb.TenantEmbdID != nil:
			var err error
			selector, err = retrievalModelSelector(ctx, kb.TenantID, entity.ModelTypeEmbedding, kb.TenantEmbdID, selector)
			if err != nil {
				return "", fmt.Errorf("embedding selector unavailable: %w", err)
			}
			if kb.TenantEmbdID != nil {
				resolved, err = provider.ResolvedEmbeddingIdentityByID(ctx, kb.TenantID, *kb.TenantEmbdID)
			} else {
				resolved, err = provider.ResolvedEmbeddingIdentity(ctx, kb.TenantID, selector)
			}
			if err != nil {
				return "", fmt.Errorf("embedding binding unavailable: %w", err)
			}
		case strings.Contains(selector, "@"):
			name, _, _, err := splitModelInstance(selector)
			if err != nil {
				return "", err
			}
			resolved.Model = name
		default:
			resolved.Model = selector
		}
		if i == 0 {
			first, space = selector, resolved
		} else if resolved.Model != space.Model || (retrieval && resolved != space) {
			return "", errMixedEmbeddingModels
		}
	}
	return first, nil
}

var errMixedEmbeddingModels = errors.New("datasets use different embedding models")
var errInvalidSearchID = errors.New("Invalid search_id")

// SearchDatasets searches chunks across one or more knowledge bases based on a question.
// It retrieves relevant chunks using embedding and optional reranking, applying filters,
// cross-language translation, and keyword extraction as configured.
func (s *DatasetService) SearchDatasets(ctx context.Context, req *SearchDatasetsRequest, userID string) (*SearchDatasetsResponse, error) {
	if req == nil {
		return nil, ErrRetrievalArgument
	}
	if s.Retrieval == nil {
		return nil, errors.New("dataset retrieval is not initialized")
	}
	retrieval := req.RetrievalRequest()
	if *retrieval.TopK < 1 {
		return nil, ErrRetrievalArgument
	}
	result, err := s.Retrieval.RetrievalTest(ctx, retrieval, userID)
	switch {
	case errors.Is(err, ErrSearchbotAccessDenied), errors.Is(err, ErrSearchbotArgument), errors.Is(err, errInvalidSearchID):
		return nil, errInvalidSearchID
	case errors.Is(err, ErrDatasetAccessDenied), errors.Is(err, errMixedEmbeddingModels), errors.Is(err, ErrRetrievalArgument), errors.Is(err, context.Canceled), errors.Is(err, context.DeadlineExceeded):
		return nil, err
	case err != nil:
		// Provider and store errors can include private details.
		return nil, errors.New("Retrieval failed")
	}
	return &SearchDatasetsResponse{Chunks: result.Chunks, DocAggs: result.DocAggs, Labels: result.Labels, Total: result.Total}, nil
}

// GetKnowledgebaseByID resolves a dataset entity without applying permission
// checks. Upload needs the same existence-then-auth ordering as Python.
func (s *DatasetService) GetKnowledgebaseByID(ctx context.Context, datasetID string) (*entity.Knowledgebase, error) {
	datasetID = strings.TrimSpace(datasetID)
	if datasetID == "" {
		return nil, errors.New("Lack of \"Dataset ID\"")
	}
	normalizedID, err := normalizeDatasetID(datasetID)
	if err != nil {
		return nil, err
	}
	return s.kbDAO.GetByIDContext(ctx, normalizedID)
}

// CheckKBTeamPermission mirrors Python check_kb_team_permission.
func (s *DatasetService) CheckKBTeamPermission(ctx context.Context, kb *entity.Knowledgebase, userID string) bool {
	return hasKBTeamPermission(dao.DB.WithContext(ctx), kb, userID) == nil
}

// UpdateMetadataSettingRequest represents the request for updating metadata settings
type UpdateMetadataSettingRequest struct {
	KBID           string                 `json:"kb_id" binding:"required"`
	Metadata       map[string]interface{} `json:"metadata" binding:"required"`
	EnableMetadata *bool                  `json:"enable_metadata,omitempty"`
}

// UpdateMetadataSetting updates the metadata settings for a knowledge base
func (s *DatasetService) UpdateMetadataSetting(ctx context.Context, req *UpdateMetadataSettingRequest, userID string) (map[string]interface{}, common.ErrorCode, error) {
	if userID == "" {
		return nil, common.CodeAuthenticationError, errors.New("No authorization.")
	}
	if req == nil || strings.TrimSpace(req.KBID) == "" || req.Metadata == nil {
		return nil, common.CodeArgumentError, errors.New("kb_id and metadata are required")
	}
	var kb entity.Knowledgebase
	code := common.CodeServerError
	err := dao.DB.WithContext(ctx).Transaction(func(tx *gorm.DB) error {
		// Lock membership before the dataset to serialize revocation with a write.
		var membership entity.UserTenant
		if err := tx.Clauses(clause.Locking{Strength: "SHARE"}).Where("user_id = ? AND status = ? AND role IN ? AND tenant_id = (SELECT tenant_id FROM t_ai_knowledgebases WHERE id = ?)", userID, "1", []string{"owner", "admin", "normal"}, req.KBID).Take(&membership).Error; err != nil {
			if errors.Is(err, gorm.ErrRecordNotFound) {
				code = common.CodeAuthenticationError
				return errors.New("No authorization.")
			}
			return err
		}
		if err := tx.Clauses(clause.Locking{Strength: "UPDATE"}).Where("id = ? AND status = ? AND (created_by = ? OR permission = ?)", req.KBID, string(entity.StatusValid), userID, string(entity.TenantPermissionTeam)).Take(&kb).Error; err != nil {
			if errors.Is(err, gorm.ErrRecordNotFound) {
				code = common.CodeAuthenticationError
				return errors.New("No authorization.")
			}
			return err
		}
		config := kb.ParserConfig
		if config == nil {
			config = entity.JSONMap{}
		}
		config["metadata"] = req.Metadata
		enabled := true
		if req.EnableMetadata != nil {
			enabled = *req.EnableMetadata
		}
		config["enable_metadata"] = enabled
		if err := tx.Model(&kb).Update("parser_config", config).Error; err != nil {
			return err
		}
		kb.ParserConfig = config
		return nil
	})
	if err != nil {
		if code == common.CodeAuthenticationError {
			return nil, code, errors.New("No authorization.")
		}
		return nil, code, errors.New("Unable to update metadata setting.")
	}
	return kb.ToMap(), common.CodeSuccess, nil
}
