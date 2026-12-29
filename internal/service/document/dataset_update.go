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

package document

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"path/filepath"
	"reflect"
	"slices"
	"sort"
	"strconv"
	"strings"
	"time"

	"gorm.io/gorm"
	"gorm.io/gorm/clause"

	"multirag/internal/common"
	redisengine "multirag/internal/engine/redis"
	"multirag/internal/entity"
	"multirag/internal/ingestion/component/schema"
	"multirag/internal/ingestion/knowledge_compile"
	"multirag/internal/ingestion/pipeline"
	coresvc "multirag/internal/service"
	"multirag/internal/storage"
	"multirag/internal/tokenizer"
	"multirag/internal/utility"
)

type UpdateDatasetDocumentRequest struct {
	Name         *string        `json:"name"`
	ParseType    *int           `json:"parse_type"`
	ParserID     *string        `json:"parser_id"`
	ChunkMethod  *string        `json:"chunk_method"`
	ChunkCount   *int64         `json:"chunk_count"`
	TokenCount   *int64         `json:"token_count"`
	PipelineID   *string        `json:"pipeline_id"`
	Enabled      *int           `json:"enabled"`
	Progress     *float64       `json:"progress"`
	ParserConfig map[string]any `json:"parser_config"`
	MetaFields   map[string]any `json:"meta_fields"`
}

// PATCH /api/v1/datasets/:dataset_id/documents/:document_id.
type UpdateDatasetDocumentResponse struct {
	ID              string                 `json:"id"`
	Thumbnail       *string                `json:"thumbnail,omitempty"`
	DatasetID       string                 `json:"dataset_id"`
	ParserID        string                 `json:"parser_id"`
	PipelineID      *string                `json:"pipeline_id"`
	ParserConfig    map[string]interface{} `json:"parser_config"`
	SourceType      string                 `json:"source_type"`
	Type            string                 `json:"type"`
	CreatedBy       string                 `json:"created_by"`
	Name            *string                `json:"name,omitempty"`
	Location        *string                `json:"location,omitempty"`
	Size            int64                  `json:"size"`
	TokenCount      int64                  `json:"token_count"`
	ChunkCount      int64                  `json:"chunk_count"`
	Progress        float64                `json:"progress"`
	ProgressMsg     *string                `json:"progress_msg,omitempty"`
	ProcessBeginAt  *time.Time             `json:"process_begin_at,omitempty"`
	ProcessDuration float64                `json:"process_duration"`
	ContentHash     *string                `json:"content_hash,omitempty"`
	MetaFields      map[string]interface{} `json:"meta_fields,omitempty"`
	Suffix          string                 `json:"suffix"`
	Run             string                 `json:"run"`
	Status          *string                `json:"status,omitempty"`
	CreateTime      *int64                 `json:"create_time,omitempty"`
	CreateDate      *time.Time             `json:"create_date,omitempty"`
	UpdateTime      *int64                 `json:"update_time,omitempty"`
	UpdateDate      *time.Time             `json:"update_date,omitempty"`
}

func (s *DocumentService) validateDatasetDocumentUpdate(ctx context.Context, tx *gorm.DB, doc *entity.Document, req *UpdateDatasetDocumentRequest, present map[string]bool) (common.ErrorCode, error) {
	if req == nil {
		return common.CodeDataError, errors.New("Invalid request payload")
	}
	if present["chunk_count"] && req.ChunkCount != nil && *req.ChunkCount != doc.ChunkNum {
		return common.CodeDataError, errors.New("Can't change `chunk_count`.")
	}
	if present["token_count"] && req.TokenCount != nil && *req.TokenCount != doc.TokenNum {
		return common.CodeDataError, errors.New("Can't change `token_count`.")
	}
	if present["progress"] && req.Progress != nil && *req.Progress > 1 {
		value := strconv.FormatFloat(*req.Progress, 'g', -1, 64)
		if !strings.ContainsAny(value, ".e") {
			value += ".0"
		}
		return common.CodeDataError, fmt.Errorf("Field: <progress> - Message: <Input should be less than or equal to 1> - Value: <%s>", value)
	}
	// Match math.isclose with relative tolerance only. An explicit zero
	// cannot replace even a very small nonzero progress value.
	if present["progress"] && req.Progress != nil && math.Abs(*req.Progress-doc.Progress) > 1e-9*math.Max(math.Abs(*req.Progress), math.Abs(doc.Progress)) {
		return common.CodeDataError, errors.New("Can't change `progress`.")
	}

	if present["enabled"] {
		if req.Enabled == nil || (*req.Enabled != 0 && *req.Enabled != 1) {
			return common.CodeDataError, errors.New("`enabled` value invalid, only accept 0 or 1")
		}
	}

	if present["chunk_method"] {
		if present["parse_type"] || present["parser_id"] || present["pipeline_id"] {
			return common.CodeDataError, errors.New("chunk_method cannot be combined with another parser selection")
		}
		if req.ChunkMethod == nil || strings.TrimSpace(*req.ChunkMethod) == "" {
			return common.CodeDataError, errors.New("chunk_method is required for a builtin parser")
		}
		// The public shortcut uses the same registry, file-family checks and
		// reset path as an explicit builtin selection.
		req.ParseType, req.ParserID = new(1), req.ChunkMethod
	}
	if req.ParseType == nil && (present["parse_type"] || present["parser_id"] || present["pipeline_id"]) {
		return common.CodeDataError, errors.New("parse_type is required when selecting a parser")
	}
	parser, _, err := coresvc.SelectDatasetParser(req.ParseType, req.ParserID, req.PipelineID)
	if err != nil {
		return common.CodeDataError, err
	}
	if parser != nil {
		id := strings.TrimSpace(*parser)
		if err := coresvc.ValidateParserID(id); err != nil {
			return common.CodeDataError, err
		}
		filename := ""
		if doc.Name != nil {
			filename = *doc.Name
		}
		kind := utility.FileType(doc.Type)
		if kind != utility.FileTypeVISUAL && kind != utility.FileTypeAURAL {
			kind = utility.GetFileType(filename)
		}
		// Enforce format constraints only when a caller explicitly switches
		// parsers. Inheriting a dataset selection must leave it intact.
		var required string
		switch kind {
		case utility.FileTypeVISUAL, utility.FileTypeVIDEO:
			required = "picture"
		case utility.FileTypeAURAL:
			required = "audio"
		default:
			switch strings.ToLower(filepath.Ext(strings.TrimSpace(filename))) {
			case ".ppt", ".pptx", ".pages":
				required = "presentation"
			case ".msg", ".eml":
				required = "email"
			}
		}
		if required != "" && id != required {
			return common.CodeDataError, fmt.Errorf("This document requires the %s builtin parser", required)
		}
	}
	if present["name"] {
		if req.Name == nil {
			return common.CodeDataError, errors.New("Field: <name> - Message: <Input should be a valid string> - Value: <None>")
		}
		if code, err := s.validateDocumentName(ctx, tx, doc, *req.Name); err != nil {
			return code, err
		}
	}

	if present["meta_fields"] {
		if err := validateMetaFields(req.MetaFields); err != nil {
			return common.CodeDataError, err
		}
	}

	return common.CodeSuccess, nil
}

func (s *DocumentService) validateDocumentName(ctx context.Context, tx *gorm.DB, doc *entity.Document, newName string) (common.ErrorCode, error) {
	if strings.TrimSpace(newName) == "" {
		return common.CodeDataError, errors.New("File name can't be empty.")
	}
	if len(newName) > 255 {
		return common.CodeArgumentError, errors.New("File name must be 255 bytes or less.")
	}

	oldName := ""
	if doc.Name != nil {
		oldName = *doc.Name
	}

	if strings.ToLower(filepath.Ext(newName)) != strings.ToLower(filepath.Ext(oldName)) {
		return common.CodeArgumentError, errors.New("The extension of file can't be changed")
	}

	docs, err := s.documentDAO.GetByNameAndKBID(ctx, tx, newName, doc.KbID)
	if err != nil {
		return common.CodeServerError, err
	}
	for _, d := range docs {
		if d.ID != doc.ID && d.Name != nil && *d.Name == newName {
			return common.CodeDataError, errors.New("Duplicated document name in the same dataset.")
		}
	}

	return common.CodeSuccess, nil
}

func validateMetaFields(meta map[string]any) error {
	if meta == nil {
		return nil
	}

	for _, v := range meta {
		switch typed := v.(type) {
		case string, bool, json.Number, float64, int, int64, float32:
			continue
		case []any:
			for _, item := range typed {
				switch item.(type) {
				case string, bool, json.Number, float64, int, int64, float32:
					continue
				default:
					return errors.New("Field: <meta_fields> - Message: <Expected a list of JSON scalars>")
				}
			}
		default:
			return errors.New("Field: <meta_fields> - Message: <Expected JSON scalars or lists of scalars>")
		}
	}

	return nil
}

func chunkImageStorageKey(defaultBucket string, chunk map[string]interface{}) (string, bool) {
	imgID := firstStringField(chunk, "img_id")
	if imgID != "" {
		prefix := defaultBucket + "-"
		if strings.HasPrefix(imgID, prefix) && len(imgID) > len(prefix) {
			return strings.TrimPrefix(imgID, prefix), true
		}
		return imgID, true
	}

	chunkID := firstStringField(chunk, "id", "_id")
	if chunkID == "" {
		return "", false
	}
	return chunkID, true
}

func firstStringField(m map[string]interface{}, keys ...string) string {
	for _, key := range keys {
		if value, ok := m[key]; ok {
			if s, ok := value.(string); ok {
				return s
			}
		}
	}
	return ""
}

func (s *DocumentService) toUpdateDatasetDocumentResponse(doc *entity.Document, metaFields map[string]interface{}) *UpdateDatasetDocumentResponse {
	if metaFields == nil {
		metaFields = map[string]interface{}{}
	}
	return &UpdateDatasetDocumentResponse{
		ID:              doc.ID,
		Thumbnail:       doc.Thumbnail,
		DatasetID:       doc.KbID,
		ParserID:        doc.ParserID,
		PipelineID:      doc.PipelineID,
		ParserConfig:    map[string]interface{}(doc.ParserConfig),
		SourceType:      doc.SourceType,
		Type:            doc.Type,
		CreatedBy:       doc.CreatedBy,
		Name:            doc.Name,
		Location:        doc.Location,
		Size:            doc.Size,
		TokenCount:      doc.TokenNum,
		ChunkCount:      doc.ChunkNum,
		Progress:        doc.Progress,
		ProgressMsg:     doc.ProgressMsg,
		ProcessBeginAt:  doc.ProcessBeginAt,
		ProcessDuration: doc.ProcessDuration,
		ContentHash:     doc.ContentHash,
		MetaFields:      metaFields,
		Suffix:          doc.Suffix,
		Run:             coresvc.MapDocumentRunStatus(doc.Run),
		Status:          doc.Status,
		CreateTime:      doc.CreateTime,
		CreateDate:      doc.CreateDate,
		UpdateTime:      doc.UpdateTime,
		UpdateDate:      doc.UpdateDate,
	}
}

// UpdateDatasetDocument locks the owning dataset before checking names and
// composes every SQL change against the same, locked document version.
func (s *DocumentService) UpdateDatasetDocument(ctx context.Context, userID, datasetID, documentID string, req *UpdateDatasetDocumentRequest, present map[string]bool) (*UpdateDatasetDocumentResponse, common.ErrorCode, error) {
	if req == nil {
		return nil, common.CodeDataError, errors.New("Invalid request payload")
	}
	selection := *req
	req = &selection
	var response *UpdateDatasetDocumentResponse
	var event *knowledgecompile.Event
	code := common.CodeServerError
	if err := ctx.Err(); err != nil {
		return nil, code, err
	}
	// Keep SQL ownership locks while an accepted index or object operation
	// drains, even for native drivers that do not observe HTTP cancellation.
	owned := context.WithoutCancel(ctx)
	err := s.db.WithContext(owned).Transaction(func(tx *gorm.DB) error {
		var kb entity.Knowledgebase
		err := tx.Clauses(clause.Locking{Strength: "UPDATE"}).
			Where("id = ? AND tenant_id = ? AND status = ?", datasetID, userID, "1").
			Where("EXISTS (SELECT 1 FROM t_ai_tenants t WHERE t.id = t_ai_knowledgebases.tenant_id AND t.status = '1')").
			Take(&kb).Error
		if errors.Is(err, gorm.ErrRecordNotFound) {
			code = common.CodeDataError
			return errors.New("you don't own the dataset")
		}
		if err != nil {
			return err
		}
		doc, err := s.documentDAO.GetByDocumentIDAndDatasetID(ctx, tx, documentID, datasetID)
		if errors.Is(err, gorm.ErrRecordNotFound) {
			code = common.CodeDataError
			return errors.New("the dataset doesn't own the document")
		}
		if err != nil {
			return err
		}
		if validationCode, err := s.validateDatasetDocumentUpdate(ctx, tx, doc, req, present); err != nil {
			code = validationCode
			return err
		}
		switchedConfig, err := documentPipelineSwitch(tx, &kb, doc, req)
		if err != nil {
			if errors.Is(err, ErrPipelineUnavailable) || errors.Is(err, errDocumentPipelineConfig) {
				code = common.CodeDataError
			}
			return err
		}
		if s.docEngine == nil {
			return errors.New("Document index unavailable.")
		}
		oldMeta, err := s.readPatchMetadata(ctx, &kb, doc.ID)
		if err != nil {
			return err
		}
		updates := map[string]any{}
		renamed := present["name"] && req.Name != nil && (doc.Name == nil || *doc.Name != *req.Name)
		if renamed {
			if err := s.updateDocumentNameOnly(tx, doc, kb.TenantID, *req.Name); err != nil {
				return err
			}
			updates["name"] = *req.Name
		}
		config := req.ParserConfig
		reset := false
		switch {
		case req.ParseType != nil && *req.ParseType == 2:
			updates["pipeline_id"] = strings.TrimSpace(*req.PipelineID)
			updates["parser_id"] = ""
			reset = ResolveIngestionPipelineID(doc, &kb) != strings.TrimSpace(*req.PipelineID)
		case req.ParseType != nil && *req.ParseType == 1:
			parserID := strings.TrimSpace(*req.ParserID)
			changed := common.CanonicalParserID(parserID) != common.CanonicalParserID(doc.ParserID)
			if changed || ResolveIngestionPipelineID(doc, &kb) != "" {
				updates["parser_id"] = parserID
			}
			updates["pipeline_id"] = ""
			reset = changed || ResolveIngestionPipelineID(doc, &kb) != ""
		}
		if switchedConfig != nil {
			updates["parser_config"] = switchedConfig
		} else if reset || len(config) > 0 {
			selected := *doc
			if id, ok := updates["parser_id"].(string); ok {
				selected.ParserID = id
			}
			if v, ok := updates["pipeline_id"].(string); ok {
				selected.PipelineID = &v
			}
			if ResolveIngestionPipelineID(&selected, &kb) == "" {
				if selected.ParserID == "" {
					selected.ParserID = kb.ParserID
					if selected.ParserID == "" {
						selected.ParserID = "naive"
					}
					updates["parser_id"] = selected.ParserID
				}
				base := map[string]any(doc.ParserConfig)
				if reset {
					base = coresvc.DatasetSettings(base)
				}
				cfg, err := coresvc.BuiltinParserConfig(selected.ParserID, base, config)
				if err != nil {
					code = common.CodeDataError
					return errDocumentPipelineConfig
				}
				updates["parser_config"] = cfg
			} else {
				updates["parser_config"] = common.DeepMergeMaps(doc.ParserConfig, config)
			}
		}
		syncStatus := present["enabled"] && req.Enabled != nil
		statusChanged := syncStatus && (doc.Status == nil || *doc.Status != strconv.Itoa(*req.Enabled))
		if statusChanged {
			updates["status"] = strconv.Itoa(*req.Enabled)
		}
		if reset {
			if err := s.decrementDocumentAndKBCountersForReparse(tx, &kb, doc, updates); err != nil {
				return err
			}
		}
		if len(updates) > 0 || present["meta_fields"] {
			now := time.Now()
			stamp := now.UnixMilli()
			if doc.UpdateTime != nil {
				stamp = max(stamp, *doc.UpdateTime+1)
			}
			updates["update_time"], updates["update_date"] = stamp, now
			if err := tx.Model(&entity.Document{}).Where("id = ? AND kb_id = ?", doc.ID, kb.ID).Updates(updates).Error; err != nil {
				return err
			}
		}
		updatedDoc, err := s.documentDAO.GetByDocumentIDAndDatasetID(ctx, tx, doc.ID, kb.ID)
		if err != nil {
			return err
		}
		if err := ctx.Err(); err != nil {
			return err
		}
		if reset {
			event, err = knowledgecompile.Withdraw(tx, kb.TenantID, kb.ID, []string{doc.ID})
		} else if statusChanged {
			event, err = knowledgecompile.RefreshDocument(tx, kb.TenantID, kb.ID, doc.ID)
		}
		if err != nil {
			return err
		}
		meta := oldMeta
		if present["meta_fields"] {
			if err = s.replaceDocumentMetadata(owned, &kb, doc.ID, common.SplitCombinedMetadataValues(req.MetaFields)); err == nil {
				meta, err = s.readPatchMetadata(owned, &kb, doc.ID)
			}
		}
		if err == nil && (reset || renamed || syncStatus) {
			err = s.updateDatasetDocumentChunks(owned, tx, &kb, doc, req, reset, renamed, syncStatus)
		}
		if err != nil {
			if present["meta_fields"] {
				// Infinity replaces its row in two operations. Restore the old
				// metadata on an unacknowledged replacement or later failure.
				return errors.Join(err, s.replaceDocumentMetadata(owned, &kb, doc.ID, oldMeta))
			}
			return err
		}
		response = s.toUpdateDatasetDocumentResponse(updatedDoc, meta)
		return nil
	})
	if err != nil {
		if code == common.CodeServerError {
			return nil, code, errors.New("Unable to update dataset document.")
		}
		return nil, code, err
	}
	knowledgecompile.Notify(owned, event)
	return response, common.CodeSuccess, nil
}

func (s *DocumentService) readPatchMetadata(ctx context.Context, kb *entity.Knowledgebase, docID string) (map[string]any, error) {
	exists, err := s.docEngine.MetadataStoreExists(ctx, kb.TenantID)
	if err != nil || !exists {
		return nil, err
	}
	metadata := coresvc.NewMetadataService(s.docEngine)
	result, err := metadata.SearchMetadataContext(ctx, kb.ID, kb.TenantID, []string{docID}, 1)
	if err != nil {
		return nil, err
	}
	if len(result.Chunks) == 0 {
		return nil, nil
	}
	if len(result.Chunks) != 1 || result.Chunks[0]["kb_id"] != kb.ID || result.Chunks[0]["id"] != docID {
		return nil, errors.New("Document metadata scope mismatch.")
	}
	return coresvc.DecodeDocumentMetadata(result.Chunks[0]["meta_fields"])
}

// patchDocumentMetadata only touches fields changed by the batch operation.
// Unrelated writes made after the selection snapshot must survive.
func (s *DocumentService) patchDocumentMetadata(ctx context.Context, kb *entity.Knowledgebase, id string, before, after map[string]any) error {
	var removed []string
	for key := range before {
		if _, present := after[key]; !present {
			removed = append(removed, key)
		}
	}
	changed := make(map[string]any)
	for key, value := range after {
		if old, present := before[key]; !present || !reflect.DeepEqual(old, value) {
			changed[key] = value
		}
	}
	if len(changed) == 0 && len(removed) == 0 {
		return nil
	}
	sort.Strings(removed)
	if len(changed) > 0 {
		if err := coresvc.NewMetadataService(s.docEngine).EnsureMetadataStore(ctx, kb.TenantID); err != nil {
			return err
		}
	}
	return s.docEngine.PatchMetadata(ctx, id, kb.ID, changed, removed, kb.TenantID)
}

func (s *DocumentService) replaceDocumentMetadata(ctx context.Context, kb *entity.Knowledgebase, docID string, meta map[string]any) error {
	if len(meta) == 0 {
		exists, err := s.docEngine.MetadataStoreExists(ctx, kb.TenantID)
		if err != nil || !exists {
			return err
		}
		_, err = s.docEngine.DeleteMetadata(ctx, map[string]any{"id": docID, "kb_id": kb.ID}, kb.TenantID)
		return err
	}
	if _, err := coresvc.DecodeDocumentMetadata(meta); err != nil {
		return err
	}
	if err := coresvc.NewMetadataService(s.docEngine).EnsureMetadataStore(ctx, kb.TenantID); err != nil {
		return err
	}
	return s.docEngine.UpdateMetadata(ctx, docID, kb.ID, meta, kb.TenantID)
}

func (s *DocumentService) updateDocumentNameOnly(tx *gorm.DB, doc *entity.Document, tenantID, newName string) error {
	files, err := readDocumentDeleteFiles(tx, tenantID, []string{doc.ID}, true)
	if err != nil {
		return err
	}
	for _, file := range files.files {
		if err := tx.Model(&entity.File{}).Where("id = ? AND tenant_id = ?", file.ID, tenantID).Update("name", newName).Error; err != nil {
			return err
		}
	}
	return nil
}

var errDocumentPipelineConfig = errors.New("Invalid document pipeline parameters.")

// Only a different, nonempty canvas can inherit stale per-node overrides.
// The old canvas might have been deleted. Inspect only the authorized target.
func documentPipelineSwitch(tx *gorm.DB, kb *entity.Knowledgebase, doc *entity.Document, req *UpdateDatasetDocumentRequest) (entity.JSONMap, error) {
	if err := common.ValidateParserRaptor(req.ParserConfig); err != nil {
		return nil, errDocumentPipelineConfig
	}
	if req.ParseType != nil && *req.ParseType == 1 {
		return nil, nil
	}
	selected := *doc
	if req.ParseType != nil && *req.ParseType == 2 {
		selected.PipelineID = req.PipelineID
	}
	target := ResolveIngestionPipelineID(&selected, kb)
	if target == "" {
		return nil, nil
	}
	same := target == ResolveIngestionPipelineID(doc, kb)
	if same {
		componentEdit := false
		for key := range req.ParserConfig {
			if !common.IsDocumentParserSetting(key) {
				componentEdit = true
				break
			}
		}
		if !componentEdit {
			if req.ParseType != nil && *req.ParseType == 2 {
				return nil, requireOwnedPipeline(tx, kb.TenantID, target)
			}
			return nil, nil
		}
	}
	raw, err := OwnedPipelineDSL(tx, kb.TenantID, target)
	if err != nil {
		return nil, err
	}
	dsl := map[string]any(raw)
	if inner, ok := dsl["dsl"].(map[string]any); ok {
		dsl = inner
	}
	components, _ := dsl["components"].(map[string]any)
	base := common.DeepMergeMaps(doc.ParserConfig, nil)
	inherit := target == ResolveIngestionPipelineID(nil, kb)
	defaults := common.ExtractPipelineDefaults(dsl)
	parsers := make(map[string]bool)
	for id := range req.ParserConfig {
		if _, known := components[id]; !known && !common.IsDocumentParserSetting(id) {
			return nil, errDocumentPipelineConfig
		}
	}
	for id, raw := range components {
		_, stored := base[id]
		saved, hasSaved := kb.ParserConfig[id]
		incoming, explicit := req.ParserConfig[id]
		if common.IsDocumentParserSetting(id) && (stored || explicit || inherit && hasSaved) {
			return nil, errDocumentPipelineConfig
		}
		if !same {
			delete(base, id)
		}
		node, _ := raw.(map[string]any)
		obj, _ := node["obj"].(map[string]any)
		if !same && inherit && hasSaved {
			if !validDocumentNodeParams(obj, saved) {
				return nil, errDocumentPipelineConfig
			}
			base[id] = saved
		}
		kind, _ := obj["component_name"].(string)
		if kind == "Parser" {
			parsers[id] = true
		}
		if !explicit {
			continue
		}
		if !validDocumentNodeParams(obj, incoming) {
			return nil, errDocumentPipelineConfig
		}
		fields, _ := defaults[id].(map[string]any)
		params := common.DeepMergeMaps(nil, incoming.(map[string]any))
		if parsers[id] {
			common.FlattenParserSetups(params)
		}
		for key := range params {
			if _, declared := fields[key]; !declared && !optionalDocumentParameter(kind, key) {
				return nil, errDocumentPipelineConfig
			}
		}
	}
	// Runtime replaces a complete file family. Seed a missing family from the
	// selected canvas only. A saved partial (even empty) family wins as a unit.
	cfg := common.MergePipelineParameters(base, req.ParserConfig, defaults, parsers)
	if err := pipeline.NormalizeParserConfigPages(cfg, parsers); err != nil {
		return nil, errDocumentPipelineConfig
	}
	return cfg, nil
}

func validDocumentNodeParams(obj map[string]any, value any) bool {
	params, ok := value.(map[string]any)
	_, outputs := params["outputs"]
	kind, _ := obj["component_name"].(string)
	if !ok || params == nil || outputs || kind == "" || kind == "File" || kind == "Begin" {
		return false
	}
	if raw, exists := params["setups"]; exists && kind == "Parser" {
		families, ok := raw.(map[string]any)
		_, outputs := families["outputs"]
		if !ok || families == nil || outputs {
			return false
		}
	}
	if raw, exists := params["llm_id"]; exists && kind == "Extractor" {
		_, ok := raw.(string)
		return ok
	}
	return true
}

// Imported canvases may omit options with a runtime default. Use the same
// names as the component decoder instead of guessing from a node ID prefix.
func optionalDocumentParameter(kind, key string) bool {
	var param any
	switch kind {
	case "Parser":
		_, allowed := schema.ParserParam{}.Defaults().AllowedOutputFormat[key]
		return allowed
	case "TokenChunker":
		param = schema.TokenChunkerParam{}
	case "TitleChunker":
		param = schema.TitleChunkerParam{}
	case "Extractor":
		if key == "sys_prompt" || key == "prompts" {
			return true
		}
		param = schema.ExtractorParam{}
	case "Tokenizer":
		param = schema.TokenizerParam{}
	default:
		return false
	}
	typ := reflect.TypeOf(param)
	for i := range typ.NumField() {
		name, _, _ := strings.Cut(typ.Field(i).Tag.Get("json"), ",")
		if name == key && name != "" && name != "-" {
			return true
		}
	}
	return false
}

func (s *DocumentService) decrementDocumentAndKBCountersForReparse(tx *gorm.DB, kb *entity.Knowledgebase, doc *entity.Document, updates map[string]any) error {
	updates["run"], updates["progress"], updates["progress_msg"] = string(entity.TaskStatusUnstart), 0, ""
	updates["process_duration"], updates["token_num"], updates["chunk_num"] = 0, 0, 0
	if doc.TokenNum == 0 && doc.ChunkNum == 0 {
		return nil
	}
	if doc.TokenNum < 0 || doc.ChunkNum < 0 || kb.TokenNum < doc.TokenNum || kb.ChunkNum < doc.ChunkNum {
		return errors.New("Dataset counters are inconsistent with the document.")
	}
	return tx.Model(&entity.Knowledgebase{}).Where("id = ? AND tenant_id = ?", kb.ID, kb.TenantID).Updates(map[string]any{
		"token_num": gorm.Expr("token_num - ?", doc.TokenNum),
		"chunk_num": gorm.Expr("chunk_num - ?", doc.ChunkNum),
	}).Error
}

func (s *DocumentService) updateDatasetDocumentChunks(ctx context.Context, tx *gorm.DB, kb *entity.Knowledgebase, doc *entity.Document, req *UpdateDatasetDocumentRequest, reset, renamed, statusChanged bool) error {
	cleanup := s.deletion
	if cleanup == nil {
		cleanup = NewDocumentDeleteService(s.db, nil, s.docEngine, storage.GetStorageFactory().GetStorage(), s.engineType)
		if client := redisengine.Get(); client != nil {
			cleanup.redis = client.GetClient()
		}
	}
	base, err := cleanup.documentDeleteBase(kb)
	if err != nil {
		return err
	}
	exists, err := s.docEngine.ChunkStoreExists(ctx, base, kb.ID)
	if err != nil {
		return err
	}
	if !exists && doc.ChunkNum > 0 {
		return errors.New("Document chunk store unavailable.")
	}
	if reset {
		return s.resetDocumentForReparse(ctx, tx, cleanup, kb, doc, base, exists)
	}
	if !exists {
		return nil
	}
	fields := map[string]any{}
	if renamed {
		title, err := tokenizer.Tokenize(*req.Name)
		if err != nil {
			return err
		}
		fine, err := tokenizer.FineGrainedTokenize(title)
		if err != nil {
			return err
		}
		fields["docnm_kwd"], fields["title_tks"], fields["title_sm_tks"] = *req.Name, title, fine
	}
	if statusChanged {
		fields["available_int"] = *req.Enabled
	}
	return s.docEngine.UpdateChunks(ctx, map[string]any{"doc_id": doc.ID}, fields, base, kb.ID)
}

// A retry may see no chunks after a successful delete followed by a storage
// outage. Keep the image addresses in the existing runtime store until the
// index deletion has been verified and storage has acknowledged every removal.
func reparseImageKey(kb *entity.Knowledgebase, docID string) string {
	return fmt.Sprintf("document-reparse-images:%q:%q:%q", kb.TenantID, kb.ID, docID)
}

func (s *DocumentService) resetDocumentForReparse(ctx context.Context, tx *gorm.DB, cleanup *DocumentDeleteService, kb *entity.Knowledgebase, doc *entity.Document, base string, exists bool) error {
	if cleanup.redis == nil {
		return errors.New("Document image recovery store unavailable.")
	}
	receipt := reparseImageKey(kb, doc.ID)
	filter := map[string]any{"doc_id": doc.ID}
	if exists {
		keys := []string{}
		if err := cleanup.walkDocumentDeleteRows(ctx, kb, filter, func(row map[string]any) error {
			if row["doc_id"] != doc.ID || row["kb_id"] != kb.ID {
				return errors.New("Chunk scope mismatch.")
			}
			key, ok := chunkImageStorageKey(kb.ID, row)
			if !ok || !validDocumentDeleteObject(documentDeleteObject{kb.ID, key}) {
				return errors.New("Invalid chunk image address.")
			}
			keys = append(keys, key)
			return nil
		}); err != nil {
			return err
		}
		if len(keys) > 0 {
			if err := cleanup.redis.SAdd(ctx, receipt, keys).Err(); err != nil {
				return err
			}
		}
	}
	keys, err := cleanup.redis.SMembers(ctx, receipt).Result()
	if err != nil {
		return err
	}
	sort.Strings(keys)
	objects := make([]documentDeleteObject, 0, len(keys))
	for _, key := range keys {
		obj := documentDeleteObject{kb.ID, key}
		if !validDocumentDeleteObject(obj) {
			return errors.New("Invalid pending image address.")
		}
		if (doc.Location == nil || *doc.Location != key) && (doc.Thumbnail == nil || *doc.Thumbnail != key) {
			objects = append(objects, obj)
		}
	}
	// The dataset is already locked for rename serialization. Avoid waiting
	// on an image producer that could itself be waiting for this dataset.
	if err := tryLockDocumentDeleteObjects(tx, objects); err != nil {
		return err
	}
	if exists {
		if _, err := s.docEngine.DeleteChunks(ctx, filter, base, kb.ID); err != nil {
			return err
		}
		if err := cleanup.walkDocumentDeleteRows(ctx, kb, filter, func(map[string]any) error { return errors.New("Document chunks remain after reparse reset.") }); err != nil {
			return err
		}
	}
	if len(keys) == 0 {
		return nil
	}
	if err := s.deleteChunkImages(ctx, tx, cleanup, kb, doc, objects); err != nil {
		return err
	}
	return cleanup.redis.Del(ctx, receipt).Err()
}

func (s *DocumentService) deleteChunkImages(ctx context.Context, tx *gorm.DB, cleanup *DocumentDeleteService, kb *entity.Knowledgebase, doc *entity.Document, objects []documentDeleteObject) error {
	// All SQL documents and files survive a reparse. Their source and
	// thumbnail addresses must therefore remain protected, including this doc.
	var sourceKeys []string
	if err := tx.Table("t_ai_files f").Select("f.location").Joins("JOIN t_ai_file2documents l ON l.file_id=f.id").Where("l.document_id=? AND f.location IS NOT NULL", doc.ID).Pluck("f.location", &sourceKeys).Error; err != nil {
		return err
	}
	objects = slices.DeleteFunc(objects, func(obj documentDeleteObject) bool { return slices.Contains(sourceKeys, obj.key) })
	available, err := cleanup.unreferencedDocumentObjects(ctx, tx, kb, objects, []string{doc.ID}, nil)
	if err != nil {
		return err
	}
	if len(available) > 0 && cleanup.objects == nil {
		return errors.New("Chunk image storage unavailable.")
	}
	for _, obj := range available {
		err := cleanup.objects.Remove(ctx, obj.bucket, obj.key, kb.TenantID)
		if err != nil && !errors.Is(err, storage.ErrNotFound) && !errors.Is(err, storage.ErrBucketNotFound) {
			return err
		}
	}
	return nil
}

var ErrDocumentStatusForbidden = errors.New("dataset unavailable or no authorization")

const documentStatusError = "Failed to update document status; retry to reconcile."

// SyncLinkedTitle applies a linked file rename or its compensation to indexed chunks.
func (s *DocumentService) SyncLinkedTitle(ctx context.Context, tx *gorm.DB, kb *entity.Knowledgebase, doc *entity.Document, title *string) error {
	if s.docEngine == nil && doc.ChunkNum == 0 {
		return nil
	}
	if s.docEngine == nil || doc.Name == nil || title == nil {
		return errors.New("Document chunk store unavailable.")
	}
	return s.updateDatasetDocumentChunks(ctx, tx, kb, doc, &UpdateDatasetDocumentRequest{Name: title}, false, true, false)
}
