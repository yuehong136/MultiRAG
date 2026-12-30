package service

import (
	"cmp"
	"context"
	"errors"
	"fmt"
	"gorm.io/gorm"
	"gorm.io/gorm/clause"
	"multirag/internal/dao"
	"multirag/internal/entity"
	modelsPackage "multirag/internal/entity/models"
	"slices"
	"strings"
)

// TenantModelItem is a credential-free numeric binding inventory.
type TenantModelItem struct {
	ID       int64  `json:"id"`
	Provider string `json:"provider_name"`
	Name     string `json:"model_name"`
	Type     string `json:"model_type"`
}

var ErrModelInventoryDenied = errors.New("model inventory unavailable")

// A shared inventory grants read-only access to active registrations, never
// access to inference, default writes, or the owner's legacy credential rows.
func resolveModelListTenant(ctx context.Context, user, owner string) (entity.Tenant, bool, error) {
	var tenant entity.Tenant
	query := dao.DB.WithContext(ctx).Model(&entity.Tenant{}).
		Select("t_ai_tenants.id, t_ai_tenants.name, t_ai_user_tenants.role").
		Joins("INNER JOIN t_ai_user_tenants ON t_ai_user_tenants.tenant_id = t_ai_tenants.id").
		Where("t_ai_tenants.status = ? AND t_ai_user_tenants.status = ? AND t_ai_user_tenants.user_id = ?", "1", "1", user)
	if owner == "" {
		query = query.Where("t_ai_user_tenants.role = ?", "owner")
	} else {
		query = query.Where("t_ai_tenants.id = ? AND t_ai_user_tenants.role IN ?", owner, []string{"owner", "admin", "normal"})
	}
	var row struct {
		ID   string
		Name *string
		Role string
	}
	err := query.Order("t_ai_user_tenants.id").Take(&row).Error
	if errors.Is(err, gorm.ErrRecordNotFound) {
		return tenant, false, ErrModelInventoryDenied
	}
	tenant.ID, tenant.Name = row.ID, row.Name
	return tenant, row.Role != "owner", err
}

func modelTypesForAPI(types []string) []string {
	result := slices.Clone(types)
	for i, typ := range result {
		switch typ {
		case "image2text":
			result[i] = "vision"
		case "speech2text":
			result[i] = "asr"
		}
	}
	return result
}

func (m *ModelProviderService) ListTenantModels(ctx context.Context, user, modelType, owner string) ([]map[string]any, error) {
	return m.listModelInventory(ctx, user, modelType, owner, false, true)
}

// ListRegisteredModels lists editable registrations, including disabled rows for
// their owner. Shared readers can only select fully active registrations.
func (m *ModelProviderService) ListRegisteredModels(ctx context.Context, user, modelType, owner string, activeOnly bool) ([]map[string]any, error) {
	return m.listModelInventory(ctx, user, modelType, owner, true, activeOnly)
}

func (m *ModelProviderService) listModelInventory(ctx context.Context, user, modelType, owner string, registeredOnly, activeOnly bool) ([]map[string]any, error) {
	info, shared, err := resolveModelListTenant(ctx, user, owner)
	if err != nil {
		return nil, err
	}
	tenant := info.ID
	var filter entity.ModelType
	if modelType != "" {
		typ, err := normalizeCustomModelType(modelType)
		if err != nil {
			return nil, err
		}
		filter = typ
	}
	if !shared {
		if err := registerEnvironmentParsers(ctx, user, tenant); err != nil {
			return nil, err
		}
		if err := m.repairMissingModelTypes(dao.DB.WithContext(ctx), tenant, "", ""); err != nil {
			return nil, err
		}
	}
	bindings := []TenantModelItem{}
	if !shared && !registeredOnly {
		err = dao.DB.WithContext(ctx).Model(&entity.TenantLLM{}).Select("id, llm_factory AS provider, llm_name AS name, mdl_type AS type").Where("tenant_id = ? AND status = ? AND mdl_type IS NOT NULL AND llm_name IS NOT NULL", tenant, "1").Order("id").Scan(&bindings).Error
		if err != nil {
			return nil, err
		}
	}
	rows := []map[string]any{}
	for _, b := range bindings {
		if filter != 0 && !modelTypeMatches(b.Type, filter) {
			continue
		}
		rows = append(rows, map[string]any{"id": b.ID, "model_id": b.ID, "provider_name": b.Provider, "llm_factory": b.Provider, "model_name": b.Name, "llm_name": b.Name, "model_type": modelTypesForAPI([]string{b.Type}), "model_types": []string{b.Type}})
	}
	providers, err := m.modelProviderDAO.GetByTenantID(ctx, dao.DB, tenant)
	if err != nil {
		return nil, err
	}
	ids := []string{}
	byProvider := map[string]*entity.TenantModelProvider{}
	for _, p := range providers {
		ids = append(ids, p.ID)
		byProvider[p.ID] = p
	}
	activeOnly = activeOnly || shared
	instances, err := m.modelInstanceDAO.GetByProviderIDs(ctx, dao.DB, ids, activeOnly)
	if err != nil {
		return nil, err
	}
	instanceIDs := []string{}
	for _, instance := range instances {
		instanceIDs = append(instanceIDs, instance.ID)
	}
	overrides, err := m.modelDAO.GetModelsByProviderIDsAndInstanceIDs(ctx, dao.DB, ids, instanceIDs)
	if err != nil {
		return nil, err
	}
	byInstance := map[string][]*entity.TenantModel{}
	for _, override := range overrides {
		byInstance[override.InstanceID] = append(byInstance[override.InstanceID], override)
	}
	for _, instance := range instances {
		provider := byProvider[instance.ProviderID]
		if provider == nil {
			return nil, fmt.Errorf("model instance provider unavailable")
		}
		if m.providerManager == nil {
			return nil, fmt.Errorf("provider catalog unavailable")
		}
		definition := m.providerManager.FindProvider(provider.ProviderName)
		if definition == nil && !registeredOnly && !strings.EqualFold(provider.ProviderName, "OpenDataLoader") {
			continue
		}
		for _, stored := range byInstance[instance.ID] {
			if stored.ProviderID != instance.ProviderID {
				return nil, fmt.Errorf("model binding provider mismatch")
			}
			if activeOnly && stored.Status != "active" || stored.ModelType == 0 && (activeOnly || shared) {
				continue
			}
			if (shared || registeredOnly) && !modelsPackage.IsRegisteredModelID(stored.ID) {
				continue
			}
			item, err := m.registeredModelProjection(provider, instance, stored)
			if err != nil {
				return nil, err
			}
			if !modelsPackage.IsRegisteredModelID(stored.ID) {
				delete(item, "model_id")
				delete(item, "id")
				delete(item, "reference")
			}
			name := stored.ModelName
			types := item["model_types"].([]string)
			if registeredOnly {
				types = slices.DeleteFunc(types, func(s string) bool { return s == "doc_parse" })
				if len(types) == 0 && stored.ModelType != 0 {
					continue
				}
				item["model_types"] = modelTypesForAPI(types)
			}
			if filter != 0 && !entity.ModelTypeFromStrings(types).Has(filter) {
				continue
			}
			item["llm_factory"], item["model_name"], item["llm_name"] = provider.ProviderName, name, name
			item["model_type"] = modelTypesForAPI(types)
			rows = append(rows, item)
		}
	}
	ranks := map[string]int{}
	if m.providerManager != nil {
		for _, provider := range m.providerManager.Providers {
			ranks[strings.ToLower(provider.Name)] = provider.Rank
		}
	}
	for _, row := range rows {
		row["tenant_id"], row["tenant_name"], row["name"] = info.ID, info.Name, row["model_name"]
		if row["rank"] == nil {
			row["rank"] = 500
		}
	}
	// Tenant-owned registrations can outlive a catalog entry. Keep those
	// alongside default-rank providers without replacing an explicit zero.
	providerRank := func(name string) int {
		if rank, ok := ranks[name]; ok {
			return rank
		}
		return 500
	}
	slices.SortStableFunc(rows, func(a, b map[string]any) int {
		left, right := strings.ToLower(a["provider_name"].(string)), strings.ToLower(b["provider_name"].(string))
		first, _ := a["instance_name"].(string)
		second, _ := b["instance_name"].(string)
		return cmp.Or(cmp.Compare(providerRank(right), providerRank(left)), cmp.Compare(left, right), cmp.Compare(first, second), compareModelInventory(a, b))
	})
	return rows, nil
}

func compareModelInventory(a, b map[string]any) int {
	return cmp.Or(cmp.Compare(b["rank"].(int), a["rank"].(int)), cmp.Compare(a["name"].(string), b["name"].(string)))
}

func (s *TenantService) SetTenantDefaultModelByID(ctx context.Context, user, kind string, id int64) error {
	columns := map[entity.ModelType]string{
		entity.ModelTypeChat: "tenant_llm_id", entity.ModelTypeEmbedding: "tenant_embd_id", entity.ModelTypeRerank: "tenant_rerank_id",
		entity.ModelTypeSpeech2Text: "tenant_asr_id", entity.ModelTypeImage2Text: "tenant_img2txt_id", entity.ModelTypeTTS: "tenant_tts_id", entity.ModelTypeOCR: "tenant_ocr_id",
	}
	column, ok := columns[entity.ModelTypeFromString(kind)]
	if !ok || id <= 0 {
		return fmt.Errorf("positive binding ID and supported model_type required")
	}
	return dao.DB.WithContext(ctx).Transaction(func(tx *gorm.DB) error {
		var owner entity.UserTenant
		if err := tx.Clauses(clause.Locking{Strength: "UPDATE"}).Where("user_id = ? AND role = ? AND status = ?", user, "owner", "1").First(&owner).Error; err != nil {
			return err
		}
		var tenant entity.Tenant
		if err := tx.Clauses(clause.Locking{Strength: "UPDATE"}).Where("id = ? AND status = ?", owner.TenantID, "1").First(&tenant).Error; err != nil {
			return err
		}
		var binding entity.TenantLLM
		if err := tx.Clauses(clause.Locking{Strength: "UPDATE"}).Where("id = ? AND tenant_id = ? AND status = ?", id, owner.TenantID, "1").First(&binding).Error; err != nil {
			return err
		}
		if binding.ModelType == nil || !modelTypeMatches(*binding.ModelType, entity.ModelTypeFromString(kind)) || binding.LLMName == nil || *binding.LLMName == "" {
			return fmt.Errorf("typed model binding unavailable")
		}
		return tx.Model(&tenant).Update(column, fmt.Sprint(id)).Error
	})
}

// ListTenantDefaultModelsWithContext includes numeric defaults without credentials.
func (s *TenantService) ListTenantDefaultModelsWithContext(ctx context.Context, user string) ([]ModelItem, error) {
	tenantID, err := activeOwnedModelTenant(ctx, user)
	if err != nil {
		return nil, err
	}
	var tenant entity.Tenant
	if err := dao.DB.WithContext(ctx).Where("id = ?", tenantID).First(&tenant).Error; err != nil {
		return nil, err
	}
	if err := s.tenantModels().repairMissingModelTypes(dao.DB.WithContext(ctx), tenantID, "", ""); err != nil {
		return nil, err
	}
	legacy, err := s.ListTenantDefaultModels(ctx, user)
	if err != nil {
		return nil, err
	}
	result := make([]ModelItem, 0, 6)
	for _, kind := range []string{"chat", "embedding", "rerank", "asr", "image2text", "tts", "ocr"} {
		id := tenantDefaultBindingID(&tenant, entity.ModelTypeFromString(kind))
		responseKind := kind
		if kind == "chat" {
			responseKind = "llm"
		}
		if id == nil || *id == "" {
			for _, item := range legacy {
				if item.ModelType == responseKind {
					result = append(result, item)
				}
			}
			continue
		}
		item := ModelItem{ModelID: (*ModelReference)(id), ModelType: responseKind}
		if modelsPackage.IsRegisteredModelID(*id) {
			stored, instance, provider, err := getModelInstanceAndProviderByID(ctx, dao.DB, tenantID, *id, entity.ModelTypeFromString(kind))
			if err == nil {
				item.ModelProvider = &provider.ProviderName
				item.ModelInstance = &instance.InstanceName
				item.ModelName = &stored.ModelName
				item.Enable = true
			} else if err != gorm.ErrRecordNotFound {
				return nil, err
			}
			result = append(result, item)
			continue
		}
		numeric, err := legacyBindingID(*id)
		if err != nil {
			return nil, err
		}
		var row entity.TenantLLM
		err = dao.DB.WithContext(ctx).Where("id = ? AND tenant_id = ?", numeric, tenantID).First(&row).Error
		if err != nil {
			if err == gorm.ErrRecordNotFound {
				result = append(result, item)
				continue
			}
			return nil, err
		}
		item.ModelProvider = &row.LLMFactory
		item.ModelName = row.LLMName
		item.Enable = row.Status == "1" && row.ModelType != nil && modelTypeMatches(*row.ModelType, entity.ModelTypeFromString(kind))
		result = append(result, item)
	}
	return result, nil
}

func providerAllowsEmptyModelKey(name string) bool {
	switch strings.ToLower(name) {
	case "funasr", "vllm", "ollama", "lm-studio", "localai", "xinference", "mineru_local", "paddleocr_local", "modelscope":
		return true
	}
	return false
}

func isExcludedTenantProvider(name string) bool {
	switch strings.ToLower(name) {
	case "youdao", "fastembed", "baai", "builtin", "siliconflow_intl":
		return true
	}
	return false
}

// ErrModelInventoryRepair separates a failed migration from an unknown model.
// Never return the underlying SQL text, which may identify a private instance.
var ErrModelInventoryRepair = errors.New("model inventory repair failed")

// repairMissingModelTypes repairs only the authorized owner's matching
// registrations. Numeric tenant_llm bindings are a separate inventory. A
// shared reader, an unknown catalog entry or a partial declaration cannot
// change a persisted model type.
func (m *ModelProviderService) repairMissingModelTypes(db *gorm.DB, tenantID, instanceID, modelID string) error {
	err := db.Transaction(func(tx *gorm.DB) error {
		query := tx.Table("tenant_model AS m").
			Select("m.id,m.model_name,m.provider_id,m.instance_id,p.provider_name,i.extra").
			Joins("JOIN tenant_model_instance i ON i.id=m.instance_id AND i.provider_id=m.provider_id").
			Joins("JOIN tenant_model_provider p ON p.id=m.provider_id").
			Where("p.tenant_id = ? AND m.model_type = 0", tenantID).
			Where("NOT EXISTS (SELECT 1 FROM tenant_model other WHERE other.instance_id=m.instance_id AND other.model_name=m.model_name AND other.id<>m.id)")
		if instanceID != "" {
			query = query.Where("m.instance_id = ?", instanceID)
		}
		if modelID != "" {
			query = query.Where("m.id = ?", modelID)
		}
		var candidates []struct{ ID, ModelName, InstanceID, ProviderID, ProviderName, Extra string }
		if err := query.Order("m.provider_id,m.instance_id,m.id").Clauses(clause.Locking{Strength: "UPDATE"}).Find(&candidates).Error; err != nil {
			return err
		}
		for _, row := range candidates {
			mask := m.catalogRepairMask(row.ProviderName, row.ModelName, row.Extra)
			if mask == 0 {
				continue
			}
			if err := tx.Model(&entity.TenantModel{}).
				Where("id = ? AND provider_id = ? AND instance_id = ? AND model_name = ? AND model_type = 0", row.ID, row.ProviderID, row.InstanceID, row.ModelName).
				UpdateColumn("model_type", int(mask)).Error; err != nil {
				return err
			}
		}
		return nil
	})
	if err != nil {
		return ErrModelInventoryRepair
	}
	return nil
}

func (m *ModelProviderService) catalogRepairMask(providerName, modelName, raw string) entity.ModelType {
	if m.providerManager == nil || modelName == "" || providerName == "" {
		return 0
	}
	extra, err := decodeProviderInstanceExtra(raw)
	if err != nil {
		return 0
	}
	if strings.EqualFold(providerName, "SiliconFlow") || strings.EqualFold(providerName, "Tongyi-Qianwen") {
		switch extra.Region {
		case "default", "cn":
		case "intl":
			if strings.EqualFold(providerName, "SiliconFlow") {
				providerName = "siliconflow_intl"
			}
		default:
			return 0
		}
	}
	var match *modelsPackage.Provider
	for i := range m.providerManager.Providers {
		provider := &m.providerManager.Providers[i]
		if strings.EqualFold(provider.Name, providerName) {
			if match != nil {
				return 0
			}
			match = provider
		}
	}
	if match == nil {
		return 0
	}
	var declaration *modelsPackage.Model
	for _, item := range match.Models {
		if item != nil && strings.EqualFold(item.Name, modelName) {
			if declaration != nil || item.Name != modelName {
				return 0
			}
			declaration = item
		}
	}
	if declaration == nil || declaration.MaxTokens < 0 {
		return 0
	}
	var mask entity.ModelType
	for _, name := range declaration.ModelTypes {
		bit := entity.ModelTypeFromString(name)
		if bit == 0 {
			return 0
		}
		mask |= bit
	}
	return mask
}
