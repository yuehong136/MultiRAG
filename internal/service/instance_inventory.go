package service

import (
	"context"
	"encoding/json"
	"errors"
	"maps"
	"strings"

	"gorm.io/gorm"
	"gorm.io/gorm/clause"
	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/entity"
	"multirag/internal/entity/models"
	"multirag/internal/utility"
)

type InstanceModelInfo struct {
	Name      string               `json:"model_name"`
	Types     []string             `json:"model_type"`
	MaxTokens *int                 `json:"max_tokens"`
	Extra     instanceModelOptions `json:"extra"`
	maxOutput *int                 // Catalog metadata, never accepted as a registration argument.
}

type InstanceChange struct {
	Name         *string                    `json:"instance_name"`
	Key          *string                    `json:"api_key"`
	BaseURL      *string                    `json:"base_url"`
	Region       *string                    `json:"region"`
	Models       []InstanceModelInfo        `json:"model_info"`
	ModelIDs     []string                   `json:"model_ids"`
	CustomModel  *CheckConnectionModelInfo  `json:"custom_model"`
	CustomModels []CheckConnectionModelInfo `json:"custom_models"`
	Clear        bool                       `json:"clear_api_key"`
	Verify       *bool                      `json:"verify"`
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

// A key rotation may contain only the new token, even when the stored PDF
// settings came from an environment registration or a nested form payload.
// Copy only the supported non-secret properties, never the previous token.
func rotateMistralOCRKey(previous, next string, keepEndpoint bool) (string, error) {
	decode := func(raw string) (map[string]any, error) {
		if !strings.HasPrefix(strings.TrimSpace(raw), "{") && !strings.HasPrefix(strings.TrimSpace(raw), "[") {
			return map[string]any{"api_key": raw}, nil
		}
		var fields map[string]any
		if json.Unmarshal([]byte(raw), &fields) != nil || fields == nil {
			return nil, errInvalidModelChange
		}
		if nested, ok := fields["api_key"].(map[string]any); ok {
			delete(fields, "api_key")
			maps.Copy(fields, nested)
		}
		return fields, nil
	}
	old, _ := decode(previous)
	fields, err := decode(next)
	if err != nil {
		return "", err
	}
	token := ""
	for _, key := range []string{"api_key", "mistral_ocr_api_key", "MISTRAL_OCR_API_KEY"} {
		if v, ok := fields[key]; ok {
			token, _ = v.(string)
			break
		}
	}
	if strings.TrimSpace(token) == "" || strings.TrimSpace(token) != token {
		return "", errInvalidModelChange
	}
	result := map[string]any{"api_key": token}
	for _, key := range []string{"mistral_ocr_table_format", "mistral_ocr_keep_header_footer", "mistral_ocr_base_url"} {
		for _, config := range []map[string]any{fields, old} {
			value, ok := config[key]
			if !ok {
				value, ok = config[strings.ToUpper(key)]
			}
			if ok {
				result[key] = value
				break
			}
			if !keepEndpoint && key == "mistral_ocr_base_url" {
				break
			}
		}
	}
	if len(result) == 1 {
		return token, nil
	}
	raw, err := json.Marshal(result)
	if err != nil || len(raw) > 512 {
		return "", errInvalidModelChange
	}
	return string(raw), nil
}

func (change InstanceChange) mistralKey(row *entity.TenantModelInstance, create bool) (string, error) {
	sameEndpoint := false
	if !create {
		previous, err := decodeProviderInstanceExtra(row.Extra)
		if err != nil {
			return "", errInvalidModelChange
		}
		sameEndpoint = (change.BaseURL == nil || strings.TrimRight(*change.BaseURL, "/") == strings.TrimRight(previous.BaseURL, "/")) && (change.Region == nil || *change.Region == previous.Region)
	}
	if change.Key == nil || *change.Key == "" {
		if !sameEndpoint && row.APIKey != "" && !change.Clear {
			return "", errInvalidModelChange
		}
		return row.APIKey, nil
	}
	token, voice, err := models.MistralCredentials(*change.Key)
	if err != nil {
		return "", errInvalidModelChange
	}
	if sameEndpoint && voice == "" {
		_, voice, _ = models.MistralCredentials(row.APIKey)
	}
	if voice == "" {
		return token, nil
	}
	raw, err := json.Marshal(map[string]string{"api_key": token, "voice_id": voice})
	return string(raw), err
}

func (change InstanceChange) apply(row *entity.TenantModelInstance, provider string, create bool) error {
	if change.Name != nil {
		row.InstanceName = *change.Name
	}
	if create && change.Key == nil && change.Region == nil && change.BaseURL == nil && change.Models == nil {
		row.Status = "inactive"
		return nil
	}
	if provider == "Mistral" {
		key, err := change.mistralKey(row, create)
		if err != nil {
			return err
		}
		row.APIKey = key
	} else if change.Key != nil && *change.Key != "" {
		if !create && provider == "Mistral OCR" {
			current, err := decodeProviderInstanceExtra(row.Extra)
			if err != nil {
				return errInvalidModelChange
			}
			key, err := rotateMistralOCRKey(row.APIKey, *change.Key, change.BaseURL == nil || *change.BaseURL == current.BaseURL)
			if err != nil {
				return err
			}
			row.APIKey = key
		} else {
			row.APIKey = *change.Key
		}
	}
	if change.Clear {
		row.APIKey = ""
	}
	if provider == "SoMark" && (create || change.Key != nil || change.BaseURL != nil || change.Clear || len(change.Models) > 0) {
		current, err := decodeProviderInstanceExtra(row.Extra)
		if err != nil {
			return errInvalidModelChange
		}
		endpoint := current.BaseURL
		if change.BaseURL != nil {
			endpoint = *change.BaseURL
		}
		if !validSoMarkConnection(endpoint, row.APIKey, change.Key != nil && *change.Key != "") {
			return errInvalidModelChange
		}
	} else if strings.TrimSpace(row.APIKey) == "" && !providerAllowsEmptyModelKey(provider) && (create || change.Clear || len(change.Models) > 0) {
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
		// Editing a regional or private destination requires a credential for that location,
		// even when the request skips verification or changes no model rows.
		if (provider == "StepFun" || provider == "HuggingFace" || provider == "SoMark") && !create && row.APIKey != "" && (change.Key == nil || *change.Key == "") {
			moved := change.Region != nil && normalizeModelRegion(*change.Region) != extra.Region
			if moved || (change.BaseURL != nil && strings.TrimRight(strings.TrimSpace(*change.BaseURL), "/") != strings.TrimRight(extra.BaseURL, "/")) {
				return errInvalidModelChange
			}
		}
		if change.Region != nil {
			extra.Region = *change.Region
		}
		if change.BaseURL != nil {
			extra.BaseURL = *change.BaseURL
		}
		if provider == "HuggingFace" && models.IsHuggingFaceInferenceRoot(extra.BaseURL) && !validDiscoveryURL(extra.BaseURL, row.APIKey != "") {
			return errInvalidModelChange
		}
		row.Extra, err = EncodeProviderInstanceExtra(extra.Region, extra.BaseURL)
		if err != nil || len(row.Extra) > 512 {
			return errInvalidModelChange
		}
	}
	return nil
}

// ProviderPresets returns catalog defaults, not the instance's registered rows.
// A public catalog may be browsed before the tenant creates its first instance.
func (m *ModelProviderService) ProviderPresets(ctx context.Context, userID, selector, region string) ([]map[string]any, error) {
	tenant, err := activeOwnedModelTenant(ctx, userID)
	if err != nil {
		return nil, err
	}
	var registered entity.TenantModelProvider
	err = dao.LookupTenantProvider(dao.DB.WithContext(ctx), tenant, selector, &registered)
	if err == nil {
		selector = registered.ProviderName
	} else if !errors.Is(err, gorm.ErrRecordNotFound) {
		return nil, err
	}
	if strings.EqualFold(selector, "SiliconFlow") || strings.EqualFold(selector, "Tongyi-Qianwen") {
		switch region {
		case "", "default", "cn", "intl":
		default:
			return nil, errInvalidModelChange
		}
	}
	entries, err := m.catalogInventory(selector, region)
	if err != nil {
		return nil, err
	}
	rows := make([]map[string]any, 0, len(entries))
	for _, entry := range entries {
		types := (entity.ModelTypeFromStrings(entry.Types) &^ entity.ModelTypeDocumentParse).HumanReadable()
		if len(types) == 0 {
			continue
		}
		row := map[string]any{"model_name": entry.Name, "context_length": *entry.MaxTokens, "model_types": types, "is_tools": entry.Extra.Tools != nil && *entry.Extra.Tools}
		if entry.maxOutput != nil {
			row["max_output"] = *entry.maxOutput
		}
		rows = append(rows, row)
	}
	return rows, nil
}

// catalogInventory applies only to a new active connection with no explicit
// model_info. Empty inventories and name-only drafts intentionally stay empty.
// A catalog declaration is not proof of a successful network verification.
func (m *ModelProviderService) catalogInventory(providerName, region string) ([]InstanceModelInfo, error) {
	if m.providerManager == nil {
		return nil, errInvalidModelChange
	}
	provider := m.providerManager.FindProvider(providerName)
	if region == "intl" && strings.EqualFold(providerName, "SiliconFlow") {
		if regional := m.providerManager.FindProvider("siliconflow_intl"); regional != nil {
			provider = regional
		}
	}
	if provider == nil {
		return nil, errInvalidModelChange
	}
	var entries []InstanceModelInfo
	for _, preset := range provider.Models {
		if preset == nil || preset.Name == "" || preset.MaxTokens < 0 || len(preset.ModelTypes) == 0 {
			return nil, errInvalidModelChange
		}
		types, err := normalizeCustomModelTypes("", preset.ModelTypes)
		if err != nil {
			return nil, err
		}
		entry := InstanceModelInfo{Name: preset.Name, Types: types, MaxTokens: &preset.MaxTokens, maxOutput: preset.MaxOutput}
		if preset.Tools != nil {
			entry.Extra.Tools = &preset.Tools.Support
		}
		if preset.Thinking != nil {
			entry.Extra.Thinking = &preset.Thinking.DefaultValue
		}
		entries = append(entries, entry)
	}
	return entries, nil
}

func (m *ModelProviderService) SaveInstance(ctx context.Context, userID, providerName, selector string, change InstanceChange) (map[string]any, common.ErrorCode, error) {
	create := selector == ""
	if change.ModelIDs != nil || change.CustomModel != nil || change.CustomModels != nil {
		if !create || change.Models != nil {
			return nil, common.CodeBadRequest, errInvalidModelChange
		}
		candidate := CheckConnectionRequest{ModelIDs: change.ModelIDs, CustomModel: change.CustomModel, CustomModels: change.CustomModels}
		if change.Region != nil {
			candidate.Region = *change.Region
		}
		selected, err := m.selectedModels(providerName, candidate)
		if err != nil {
			return nil, common.CodeBadRequest, errInvalidModelChange
		}
		change.Models = selected
	}
	if err := change.validate(create); err != nil {
		return nil, common.CodeBadRequest, err
	}
	var snapshot *entity.TenantModelInstance
	verified := make(map[string]string)
	// Do not hold SQL locks across a network probe. Recheck the credential and
	// instance under the owner lock before accepting the receipt.
	if len(change.Models) > 0 && (change.Verify == nil || *change.Verify) {
		owners, err := m.userTenantDAO.GetByUserIDAndRole(ctx, dao.DB, userID, "owner")
		if err != nil || len(owners) != 1 {
			return nil, common.CodeForbidden, errInvalidModelChange
		}
		provider, err := m.modelProviderDAO.GetByTenantSelector(ctx, dao.DB, owners[0].TenantID, providerName)
		if err != nil {
			return nil, common.CodeNotFound, err
		}
		var row entity.TenantModelInstance
		row.ProviderID = provider.ID
		if !create {
			if err := dao.LookupModelInstance(dao.DB.WithContext(ctx), provider.ID, selector, &row); err != nil {
				return nil, common.CodeNotFound, err
			}
		}
		old := row
		snapshot = &old
		if err := change.apply(&row, provider.ProviderName, create); err != nil {
			return nil, common.CodeBadRequest, err
		}
		if !create && row.Extra != old.Extra && old.APIKey != "" && (change.Key == nil || *change.Key == "") {
			return nil, common.CodeBadRequest, errInvalidModelChange
		}
		endpoint, err := decodeProviderInstanceExtra(row.Extra)
		if err != nil {
			return nil, common.CodeBadRequest, err
		}
		report, code, err := m.CheckConnection(ctx, provider.ProviderName, userID, CheckConnectionRequest{
			APIKey: &row.APIKey, Region: endpoint.Region, BaseURL: endpoint.BaseURL, ModelInfo: change.Models,
		})
		if err != nil {
			return nil, code, err
		}
		for _, result := range report.Results {
			if !result.Attempted {
				continue
			}
			verified[result.ModelName] = "fail"
			if result.Verified {
				verified[result.ModelName] = "success"
			}
		}
	}
	var result map[string]any
	code, err := m.mutateOwnedModelResources(ctx, providerName, userID, func(tx *gorm.DB, provider *entity.TenantModelProvider) error {
		row := entity.TenantModelInstance{ProviderID: provider.ID}
		if !create {
			if err := dao.LookupModelInstance(tx.Clauses(clause.Locking{Strength: "UPDATE"}), provider.ID, selector, &row); err != nil {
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
		if (provider.ProviderName == "Tencent Hunyuan" || provider.ProviderName == "StepFun") && (create || change.Region != nil || change.BaseURL != nil) {
			extra, err := decodeProviderInstanceExtra(row.Extra)
			if err != nil || !validRegionalEndpoint(m.providerManager.FindProvider(provider.ProviderName), extra) {
				return errInvalidModelChange
			}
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
		privateHF := provider.ProviderName == "HuggingFace" && change.BaseURL != nil && models.IsHuggingFaceInferenceRoot(*change.BaseURL)
		if create && row.Status == "active" && change.Models == nil && !privateHF {
			region := ""
			if change.Region != nil {
				region = strings.TrimSpace(*change.Region)
			}
			defaults, err := m.catalogInventory(provider.ProviderName, region)
			if err != nil {
				return err
			}
			change.Models = defaults
		}
		changed := !create && (row.APIKey != before.APIKey || row.Extra != before.Extra)
		if change.Models != nil || changed {
			if err := replaceInstanceModels(tx, provider, &row, change.Models, verified, changed, before.APIKey); err != nil {
				return err
			}
		}
		var err error
		result, err = instanceProjection(provider, &row)
		return err
	})
	if errors.Is(err, errProviderInstanceExists) {
		return nil, common.CodeConflict, err
	}
	if err != nil {
		return nil, code, err
	}
	return result, code, nil
}

// registeredModelProjection contains only public registration metadata. In
// particular, do not return arbitrary instance or model extra fields.
func (m *ModelProviderService) registeredModelProjection(provider *entity.TenantModelProvider, instance *entity.TenantModelInstance, model *entity.TenantModel) (map[string]any, error) {
	if instance.ProviderID != provider.ID || model.ProviderID != provider.ID || model.InstanceID != instance.ID {
		return nil, errModelSelectorMismatch
	}
	// Zero is a manageable, unclassified registration. Execution still uses
	// storedModelTypes, which rejects both zero and unsupported nonzero bits.
	types := []string{}
	if model.ModelType != 0 {
		var err error
		types, err = storedModelTypes(model)
		if err != nil {
			return nil, err
		}
	}
	maxTokens, tools, rank := 0, false, 500
	if m.providerManager != nil {
		definition := m.providerManager.FindModel(m.providerManager.FindProvider(provider.ProviderName), model.ModelName)
		if definition != nil {
			maxTokens, tools, rank = definition.MaxTokens, definition.Tools != nil && definition.Tools.Support, definition.CatalogRank()
		}
	}
	properties := map[string]any{}
	options := map[string]any{}
	if provider.ProviderName == "SoMark" {
		_, defaults, _ := soMarkCredential(instance.APIKey)
		maps.Copy(options, defaults)
		maps.Copy(options, soMarkModelOptions(model.Extra))
	}
	verify := "unknown"
	if model.Extra != "" && model.Extra != "{}" {
		extra, err := decodeCustomModelExtra(model.Extra)
		if err != nil {
			return nil, err
		}
		maxTokens = extra.MaxTokens
		if extra.Tools != nil {
			tools = *extra.Tools
			options["is_tools"] = tools
		}
		properties["max_dimension"], properties["dimensions"] = extra.MaxDimension, extra.Dimensions
		if extra.Thinking != nil {
			properties["thinking"] = *extra.Thinking
			options["thinking"] = *extra.Thinking
		}
		if extra.Verify == "success" || extra.Verify == "fail" {
			verify = extra.Verify
		}
	}
	options["verify"] = verify
	features := []string{}
	if tools {
		features = append(features, "is_tools")
	}
	if properties["thinking"] == true {
		features = append(features, "thinking")
	}
	effective := "inactive"
	if len(types) > 0 && instance.Status == "active" && model.Status == "active" {
		effective = "active"
	}
	maps.Copy(properties, map[string]any{
		"id": model.ID, "model_id": model.ID, "name": model.ModelName, "reference": model.ID,
		"tenant_id": provider.TenantID, "provider_name": provider.ProviderName, "provider_id": provider.ID,
		"instance_name": instance.InstanceName, "instance_id": instance.ID,
		"status": model.Status, "effective_status": effective, "model_types": types, "verify": verify, "features": features,
		"max_tokens": maxTokens, "is_tools": tools, "rank": rank, "extra": options,
	})
	return properties, nil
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

func replaceInstanceModels(tx *gorm.DB, provider *entity.TenantModelProvider, row *entity.TenantModelInstance, entries []InstanceModelInfo, verified map[string]string, changed bool, previousKey string) error {
	var defaults map[string]any
	if provider.ProviderName == "SoMark" && previousKey != row.APIKey {
		_, defaults, _ = soMarkCredential(previousKey)
	}
	var rows []entity.TenantModel
	if err := tx.Clauses(clause.Locking{Strength: "UPDATE"}).Where("provider_id = ? AND instance_id = ?", provider.ID, row.ID).Find(&rows).Error; err != nil {
		return err
	}
	existing := map[string]entity.TenantModel{}
	for _, model := range rows {
		if len(defaults) > 0 {
			saved := make(map[string]any)
			if model.Extra != "" && (json.Unmarshal([]byte(model.Extra), &saved) != nil || saved == nil) {
				return errInvalidModelChange
			}
			for name, value := range defaults {
				if _, ok := saved[name]; !ok {
					saved[name] = value
				}
			}
			data, err := json.Marshal(saved)
			if err != nil {
				return errInvalidModelChange
			}
			model.Extra = string(data)
		}
		if entries == nil && changed {
			var extra map[string]any
			if model.Extra == "" {
				continue
			}
			if err := json.Unmarshal([]byte(model.Extra), &extra); err != nil {
				return err
			}
			if _, ok := extra["verify"]; ok || len(defaults) > 0 {
				extra["verify"] = "unknown"
				raw, err := json.Marshal(extra)
				if err != nil {
					return err
				}
				if len(raw) > 1024 {
					return errInvalidModelChange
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
		if !entry.Extra.valid(provider.ProviderName, entry.Types) {
			return errInvalidModelChange
		}
		parser := soMarkModelOptions(model.Extra)
		for name, value := range entry.Extra.parser {
			if parser[name] != value {
				extra.Verify = "unknown"
			}
		}
		if changed || mask != model.ModelType || extra.Verify == "" {
			extra.Verify = "unknown"
		}
		if status, attempted := verified[entry.Name]; attempted {
			extra.Verify = status
		}
		extra.MaxTokens, extra.ModelTypes = *entry.MaxTokens, entry.Types
		if entry.Extra.Thinking != nil {
			extra.Thinking = entry.Extra.Thinking
		}
		if entry.Extra.Tools != nil {
			extra.Tools = entry.Extra.Tools
		}
		raw, err := encodeModelOptions(extra, entry.Extra.parser)
		if err != nil {
			return err
		}
		if ok && model.Extra != "" {
			// Updates must not discard provider-specific registration metadata.
			var oldFields, newFields map[string]json.RawMessage
			if json.Unmarshal([]byte(model.Extra), &oldFields) != nil || oldFields == nil || json.Unmarshal(raw, &newFields) != nil {
				return errInvalidModelChange
			}
			maps.Copy(oldFields, newFields)
			raw, err = json.Marshal(oldFields)
			if err != nil {
				return err
			}
		}
		if len(raw) > 1024 {
			return errInvalidModelChange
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
