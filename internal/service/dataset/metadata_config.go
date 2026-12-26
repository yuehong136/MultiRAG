package dataset

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"strings"

	"gorm.io/gorm"
	"gorm.io/gorm/clause"

	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/entity"
	coresvc "multirag/internal/service"
)

func metadataConfigView(config entity.JSONMap) map[string]any {
	result := map[string]any{"metadata": []any{}, "built_in_metadata": []any{}, "enabled": false}
	for _, key := range []string{"metadata", "built_in_metadata"} {
		if config[key] != nil {
			result[key] = config[key]
		}
	}
	if v, ok := config["enable_metadata"].(bool); ok {
		result["enabled"] = v
	}
	// Match the production read projection while retaining extension attributes.
	if fields, ok := result["metadata"].([]any); ok {
		for _, item := range fields {
			if field, ok := item.(map[string]any); ok {
				if _, present := field["key"]; !present && field["name"] != nil {
					field["key"] = field["name"]
					delete(field, "name")
				}
				if field["restrict_values"] == true && field["examples"] != nil && field["enum"] == nil {
					field["enum"] = field["examples"]
				}
			}
		}
	}
	return result
}

// readMetadataParserConfig retains JSON numbers while merging unrelated parser settings.
func readMetadataParserConfig(tx *gorm.DB, id string) (entity.JSONMap, error) {
	var raw []byte
	if err := tx.Model(&entity.Knowledgebase{}).Select("parser_config").Where("id = ?", id).Row().Scan(&raw); err != nil {
		return nil, err
	}
	config := entity.JSONMap{}
	if len(raw) == 0 || string(raw) == "null" {
		return config, nil
	}
	decoder := json.NewDecoder(bytes.NewReader(raw))
	decoder.UseNumber()
	if err := decoder.Decode(&config); err != nil {
		return nil, err
	}
	return config, nil
}

func (s *DatasetService) GetMetadataConfig(ctx context.Context, id, userID string) (map[string]any, common.ErrorCode, error) {
	id, err := coresvc.NormalizeDatasetID(strings.TrimSpace(id))
	if err != nil {
		return nil, common.CodeArgumentError, errors.New("Invalid dataset ID.")
	}
	kb, err := s.kbDAO.GetReadableByID(ctx, id, userID)
	if errors.Is(err, gorm.ErrRecordNotFound) {
		return nil, common.CodeForbidden, coresvc.ErrDatasetAccessDenied
	}
	if err != nil {
		return nil, common.CodeServerError, errors.New("Unable to read metadata configuration.")
	}
	var active int64
	if err := dao.DB.WithContext(ctx).Model(&entity.Tenant{}).Where("id = ? AND status = ?", kb.TenantID, "1").Count(&active).Error; err != nil {
		return nil, common.CodeServerError, errors.New("Unable to read metadata configuration.")
	}
	if active != 1 {
		return nil, common.CodeForbidden, coresvc.ErrDatasetAccessDenied
	}
	config, err := readMetadataParserConfig(dao.DB.WithContext(ctx), kb.ID)
	if err != nil {
		return nil, common.CodeServerError, errors.New("Unable to read metadata configuration.")
	}
	return metadataConfigView(config), common.CodeSuccess, nil
}

func (s *DatasetService) UpdateMetadataConfig(ctx context.Context, id, userID string, req coresvc.MetadataConfigRequest) (map[string]any, common.ErrorCode, error) {
	id, err := coresvc.NormalizeDatasetID(strings.TrimSpace(id))
	if err != nil {
		return nil, common.CodeArgumentError, errors.New("Invalid dataset ID.")
	}
	updates := entity.JSONMap{}
	for key, raw := range map[string]json.RawMessage{"metadata": req.Metadata, "built_in_metadata": req.BuiltInMetadata} {
		if raw != nil {
			value, err := coresvc.ValidateMetadataFields(raw, key == "metadata")
			if err != nil {
				return nil, common.CodeArgumentError, err
			}
			updates[key] = value
		}
	}
	if req.Enabled != nil {
		updates["enable_metadata"] = *req.Enabled
	}
	var result map[string]any
	err = dao.DB.WithContext(ctx).Transaction(func(tx *gorm.DB) error {
		var kb entity.Knowledgebase
		err := tx.Clauses(clause.Locking{Strength: "UPDATE"}).Where("id = ? AND status = ?", id, "1").
			Where("EXISTS (SELECT 1 FROM t_ai_user_tenants m WHERE m.tenant_id = t_ai_knowledgebases.tenant_id AND m.user_id = ? AND m.status = ? AND m.role IN ('owner','admin','normal'))", userID, "1").
			Where("EXISTS (SELECT 1 FROM t_ai_tenants t WHERE t.id = t_ai_knowledgebases.tenant_id AND t.status = ?)", "1").
			Where("created_by = ? OR EXISTS (SELECT 1 FROM t_ai_user_tenants m WHERE m.tenant_id = t_ai_knowledgebases.tenant_id AND m.user_id = ? AND m.status = ? AND m.role IN ('owner','admin'))", userID, userID, "1").Take(&kb).Error
		if err != nil {
			return err
		}
		kb.ParserConfig, err = readMetadataParserConfig(tx, kb.ID)
		if err != nil {
			return err
		}
		for key, value := range updates {
			kb.ParserConfig[key] = value
		}
		if len(updates) > 0 {
			if err := tx.Model(&kb).Update("parser_config", kb.ParserConfig).Error; err != nil {
				return err
			}
		}
		result = metadataConfigView(kb.ParserConfig)
		return nil
	})
	if errors.Is(err, gorm.ErrRecordNotFound) {
		return nil, common.CodeForbidden, coresvc.ErrDatasetAccessDenied
	}
	if err != nil {
		return nil, common.CodeServerError, errors.New("Unable to update metadata configuration.")
	}
	return result, common.CodeSuccess, nil
}
