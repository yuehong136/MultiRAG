package service

import (
	"context"
	"encoding/json"
	"errors"
	"strings"

	"gorm.io/gorm"
	"gorm.io/gorm/clause"
	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/entity"
	"multirag/internal/utility"
)

type InstanceModelInfo struct {
	Name      string   `json:"model_name"`
	Types     []string `json:"model_type"`
	MaxTokens *int     `json:"max_tokens"`
	Extra     struct {
		Tools    *bool `json:"is_tools"`
		Thinking *bool `json:"thinking"`
	} `json:"extra"`
}

type InstanceChange struct {
	Name    *string             `json:"instance_name"`
	Key     *string             `json:"api_key"`
	BaseURL *string             `json:"base_url"`
	Region  *string             `json:"region"`
	Models  []InstanceModelInfo `json:"model_info"`
	Clear   bool                `json:"clear_api_key"`
	Verify  *bool               `json:"verify"`
}

func (change *InstanceChange) validate(create bool) error {
	if create && (change.Name == nil || change.Clear || change.Verify != nil) || len(change.Models) > 100 || change.Clear && change.Key != nil && *change.Key != "" {
		return errInvalidModelChange
	}
	if name := change.Name; name != nil && (*name == "" || *name != strings.TrimSpace(*name) || len(*name) > 128 || strings.ContainsAny(*name, "@/")) {
		return errInvalidModelChange
	}
	if change.Key != nil && len(*change.Key) > 512 {
		return errInvalidModelChange
	}
	seen := map[string]bool{}
	for i, item := range change.Models {
		types, err := normalizeCustomModelTypes("", item.Types)
		if err != nil || seen[item.Name] || item.Name == "" || len(item.Name) > 128 || item.Name != strings.TrimSpace(item.Name) || strings.Contains(item.Name, "@") || item.MaxTokens == nil || *item.MaxTokens < 0 || *item.MaxTokens > 2147483647 {
			return errInvalidModelChange
		}
		seen[item.Name] = true
		change.Models[i].Types = types
	}
	return nil
}

func instanceLookup(tx *gorm.DB, providerID, selector string, row *entity.TenantModelInstance) error {
	// An exact ID wins over an ambiguous display name, within this provider only.
	err := tx.Session(&gorm.Session{}).Where("provider_id = ? AND id = ?", providerID, selector).Take(row).Error
	if errors.Is(err, gorm.ErrRecordNotFound) {
		return tx.Where("provider_id = ? AND instance_name = ?", providerID, selector).Take(row).Error
	}
	return err
}

func (change InstanceChange) apply(row *entity.TenantModelInstance, provider string, create bool) error {
	if change.Name != nil {
		row.InstanceName = *change.Name
	}
	if create && change.Key == nil && change.Region == nil && change.BaseURL == nil && change.Models == nil {
		row.Status = "inactive"
		return nil
	}
	if change.Key != nil && *change.Key != "" {
		row.APIKey = *change.Key
	}
	if change.Clear {
		row.APIKey = ""
	}
	if strings.TrimSpace(row.APIKey) == "" && !providerAllowsEmptyModelKey(provider) && (create || change.Clear || len(change.Models) > 0) {
		return errInvalidModelChange
	}
	if create || change.Key != nil && *change.Key != "" || len(change.Models) > 0 {
		row.Status = "active"
	}
	if create || change.Region != nil || change.BaseURL != nil {
		extra, err := decodeProviderInstanceExtra(row.Extra)
		if err != nil {
			return errInvalidModelChange
		}
		if change.Region != nil {
			extra.Region = *change.Region
		}
		if change.BaseURL != nil {
			extra.BaseURL = *change.BaseURL
		}
		row.Extra, err = encodeProviderInstanceExtra(extra.Region, extra.BaseURL)
		if err != nil || len(row.Extra) > 512 {
			return errInvalidModelChange
		}
	}
	return nil
}

func (m *ModelProviderService) SaveInstance(ctx context.Context, userID, providerName, selector string, change InstanceChange) (common.ErrorCode, error) {
	create := selector == ""
	if err := change.validate(create); err != nil {
		return common.CodeBadRequest, err
	}
	var snapshot *entity.TenantModelInstance
	verified := "unknown"
	// Do not hold SQL locks across a network probe. Recheck the credential and
	// instance under the owner lock before accepting the receipt.
	if len(change.Models) > 0 && (change.Verify == nil || *change.Verify) {
		owners, err := m.userTenantDAO.GetByUserIDAndRole(userID, "owner")
		if err != nil || len(owners) != 1 {
			return common.CodeForbidden, errInvalidModelChange
		}
		provider, err := m.modelProviderDAO.GetByTenantIDAndProviderName(owners[0].TenantID, providerName)
		if err != nil {
			return common.CodeNotFound, err
		}
		var row entity.TenantModelInstance
		row.ProviderID = provider.ID
		if !create {
			if err := instanceLookup(dao.DB.WithContext(ctx), provider.ID, selector, &row); err != nil {
				return common.CodeNotFound, err
			}
		}
		old := row
		snapshot = &old
		if err := change.apply(&row, providerName, create); err != nil {
			return common.CodeBadRequest, err
		}
		if !create && row.Extra != old.Extra && old.APIKey != "" && (change.Key == nil || *change.Key == "") {
			return common.CodeBadRequest, errInvalidModelChange
		}
		endpoint, err := decodeProviderInstanceExtra(row.Extra)
		if err != nil {
			return common.CodeBadRequest, err
		}
		if code, err := m.CheckConnection(ctx, provider.ProviderName, userID, CheckConnectionRequest{APIKey: &row.APIKey, Region: endpoint.Region, BaseURL: endpoint.BaseURL}); err != nil {
			return code, err
		}
		verified = "success"
	}
	code, err := m.mutateOwnedModelResources(providerName, userID, func(tx *gorm.DB, provider *entity.TenantModelProvider) error {
		tx = tx.WithContext(ctx)
		row := entity.TenantModelInstance{ProviderID: provider.ID}
		if !create {
			if err := instanceLookup(tx.Clauses(clause.Locking{Strength: "UPDATE"}), provider.ID, selector, &row); err != nil {
				return err
			}
		}
		if snapshot != nil && (snapshot.ProviderID != provider.ID || snapshot.ID != row.ID || snapshot.InstanceName != row.InstanceName || snapshot.APIKey != row.APIKey || snapshot.Extra != row.Extra || snapshot.Status != row.Status) {
			return errInvalidModelChange
		}
		before := row
		if err := change.apply(&row, provider.ProviderName, create); err != nil {
			return err
		}
		if create || before.InstanceName != row.InstanceName {
			var count int64
			if err := tx.Model(&entity.TenantModelInstance{}).Where("provider_id = ? AND instance_name = ?", provider.ID, row.InstanceName).Count(&count).Error; err != nil {
				return err
			}
			if count != 0 {
				return errProviderInstanceExists
			}
		}
		if create {
			row.ID = utility.GenerateToken()
			if err := tx.Create(&row).Error; err != nil {
				return err
			}
		} else {
			if before.InstanceName != row.InstanceName {
				if err := renameInstanceDefaults(tx, provider, before.InstanceName, row.InstanceName); err != nil {
					return err
				}
			}
			if err := tx.Model(&row).Where("provider_id = ?", provider.ID).Select("instance_name", "api_key", "extra", "status").Updates(&row).Error; err != nil {
				return err
			}
		}
		changed := !create && (row.APIKey != before.APIKey || row.Extra != before.Extra)
		if change.Models == nil && !changed {
			return nil
		}
		return replaceInstanceModels(tx, provider, &row, change.Models, verified, changed)
	})
	if errors.Is(err, errProviderInstanceExists) {
		return common.CodeConflict, err
	}
	return code, err
}

func protectDefaultModels(tx *gorm.DB, tenantID string, models []entity.TenantModel) error {
	if len(models) == 0 {
		return nil
	}
	var tenant entity.Tenant
	if err := tx.Where("id = ?", tenantID).Take(&tenant).Error; err != nil {
		return err
	}
	for _, model := range models {
		for _, id := range []*string{tenant.TenantLLMID, tenant.TenantEmbdID, tenant.TenantImg2TxtID, tenant.TenantASRID, tenant.TenantTTSID, tenant.TenantOCRID, tenant.TenantRerankID} {
			if id != nil && *id == model.ID {
				return errInvalidModelChange
			}
		}
	}
	return nil
}

func replaceInstanceModels(tx *gorm.DB, provider *entity.TenantModelProvider, row *entity.TenantModelInstance, entries []InstanceModelInfo, verified string, changed bool) error {
	var rows []entity.TenantModel
	if err := tx.Clauses(clause.Locking{Strength: "UPDATE"}).Where("provider_id = ? AND instance_id = ?", provider.ID, row.ID).Find(&rows).Error; err != nil {
		return err
	}
	existing := map[string]entity.TenantModel{}
	for _, model := range rows {
		if entries == nil && changed {
			var extra map[string]any
			if model.Extra == "" {
				continue
			}
			if err := json.Unmarshal([]byte(model.Extra), &extra); err != nil {
				return err
			}
			if _, ok := extra["verify"]; ok {
				extra["verify"] = "unknown"
				raw, err := json.Marshal(extra)
				if err != nil {
					return err
				}
				if err := tx.Model(&model).Update("extra", string(raw)).Error; err != nil {
					return err
				}
			}
			continue
		}
		existing[model.ModelName] = model
	}
	for _, entry := range entries {
		model, ok := existing[entry.Name]
		delete(existing, entry.Name)
		mask := int(entity.ModelTypeFromStrings(entry.Types))
		extra := customModelExtra{}
		if !ok {
			model = entity.TenantModel{ID: utility.GenerateToken(), InstanceID: row.ID, ProviderID: provider.ID, ModelName: entry.Name, Status: "active"}
		} else {
			if model.ModelType&^mask != 0 {
				if err := protectDefaultModels(tx, provider.TenantID, []entity.TenantModel{model}); err != nil {
					return err
				}
			}
			if model.Extra != "" {
				if err := json.Unmarshal([]byte(model.Extra), &extra); err != nil {
					return err
				}
			}
		}
		extra.MaxTokens, extra.ModelTypes, extra.Verify = *entry.MaxTokens, entry.Types, verified
		if entry.Extra.Thinking != nil {
			extra.Thinking = entry.Extra.Thinking
		}
		if entry.Extra.Tools != nil {
			extra.Tools = entry.Extra.Tools
		}
		raw, err := json.Marshal(extra)
		if err != nil {
			return err
		}
		model.ModelType, model.Extra = mask, string(raw)
		if ok {
			err = tx.Model(&model).Select("model_type", "extra").Updates(&model).Error
		} else {
			err = tx.Create(&model).Error
		}
		if err != nil {
			return err
		}
	}
	for _, model := range existing {
		if err := protectDefaultModels(tx, provider.TenantID, []entity.TenantModel{model}); err != nil {
			return err
		}
		if err := tx.Unscoped().Where("provider_id = ? AND instance_id = ?", provider.ID, row.ID).Delete(&model).Error; err != nil {
			return err
		}
	}
	return nil
}
