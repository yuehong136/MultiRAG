package service

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"strings"

	"gorm.io/gorm"
	"gorm.io/gorm/clause"

	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/entity"
	"multirag/internal/utility"
)

type parserRegistration struct {
	provider string
	config   map[string]any
}

// Use the same field names and JSON defaults as TenantLLMService. A default
// alone is never a request to create a credential.
func configuredParsers() []parserRegistration {
	specs := []parserRegistration{
		{"MinerU", map[string]any{
			common.EnvMineruAPIServer: "", "MINERU_OUTPUT_DIR": "", common.EnvMineruBackend: "pipeline",
			"MINERU_SERVER_URL": "", "MINERU_DELETE_OUTPUT": 1,
		}},
		{"PaddleOCR", map[string]any{
			common.EnvPaddleOCRBaseURL: "", common.EnvPaddleOCRAPIURL: "",
			common.EnvPaddleOCRAccessToken: nil, common.EnvPaddleOCRAlgorithm: "PaddleOCR-VL",
		}},
		{"OpenDataLoader", map[string]any{common.EnvOpenDataLoaderAPIServer: ""}},
	}
	var active []parserRegistration
	for _, spec := range specs {
		found := false
		for k := range spec.config {
			if value := os.Getenv(k); value != "" {
				found = true
				spec.config[k] = value
			}
		}
		if found {
			active = append(active, spec)
		}
	}
	return active
}

// Serialize concurrent imports on the tenant, just like inventory edits.
// A shared inventory is read-only and must never bootstrap another tenant.
func registerEnvironmentParsers(ctx context.Context, userID, tenantID string) error {
	specs := configuredParsers()
	if len(specs) == 0 {
		return nil
	}
	return dao.DB.WithContext(ctx).Transaction(func(tx *gorm.DB) error {
		var owner entity.UserTenant
		if err := tx.Clauses(clause.Locking{Strength: "SHARE"}).Where("user_id=? AND tenant_id=? AND role=? AND status=?", userID, tenantID, "owner", "1").Take(&owner).Error; err != nil {
			return err
		}
		var tenant entity.Tenant
		if err := tx.Clauses(clause.Locking{Strength: "UPDATE"}).Where("id=? AND status=?", tenantID, "1").Take(&tenant).Error; err != nil {
			return err
		}
		for _, spec := range specs {
			if err := spec.register(tx, tenantID); err != nil {
				return err
			}
		}
		return nil
	})
}

// The Python writer may use different JSON whitespace or object ordering.
func sameParserConfig(stored string, canonical string) bool {
	if stored == canonical {
		return true
	}
	var config map[string]any
	if json.Unmarshal([]byte(stored), &config) != nil {
		return false
	}
	value, err := json.Marshal(config)
	return err == nil && string(value) == canonical
}

func (spec parserRegistration) register(tx *gorm.DB, tenantID string) error {
	data, err := json.Marshal(spec.config)
	if err != nil || len(data) > 512 {
		return errors.New("invalid parser environment configuration")
	}
	var provider entity.TenantModelProvider
	err = dao.TenantProviderByName(tx, tenantID, spec.provider).Take(&provider).Error
	if errors.Is(err, gorm.ErrRecordNotFound) {
		var matches int64
		if err := tx.Model(&entity.TenantModelProvider{}).Where("tenant_id = ? AND lower(provider_name) = ?", tenantID, strings.ToLower(spec.provider)).Count(&matches).Error; err != nil {
			return err
		}
		if matches != 0 {
			return errors.New("ambiguous parser provider")
		}
		provider = entity.TenantModelProvider{ID: utility.GenerateToken(), TenantID: tenantID, ProviderName: spec.provider}
		if err := tx.Create(&provider).Error; err != nil {
			return err
		}
	} else if err != nil {
		return err
	}
	var instances []entity.TenantModelInstance
	if err := tx.Where("provider_id=?", provider.ID).Order("instance_name, id").Find(&instances).Error; err != nil {
		return err
	}
	used := map[string]bool{}
	for _, instance := range instances {
		used[instance.InstanceName] = true
		if !sameParserConfig(instance.APIKey, string(data)) {
			continue
		}
		// An operator may have disabled or renamed this registration.
		// Do not create another live binding around that decision.
		var count int64
		if err := tx.Model(&entity.TenantModel{}).Where("provider_id=? AND instance_id=? AND (model_type & ?) <> 0", provider.ID, instance.ID, int(entity.ModelTypeOCR)).Count(&count).Error; err != nil {
			return err
		}
		if count > 0 || instance.Status != "active" {
			return nil
		}
		if strings.HasPrefix(instance.InstanceName, strings.ToLower(spec.provider)+"-from-env") {
			return registerParserModel(tx, instance)
		}
	}
	prefix := strings.ToLower(spec.provider) + "-from-env"
	name := prefix
	for index := 1; used[name]; index++ {
		name = fmt.Sprintf("%s-%d", prefix, index)
	}
	instance := entity.TenantModelInstance{ID: utility.GenerateToken(), ProviderID: provider.ID, InstanceName: name, APIKey: string(data), Status: "active", Extra: "{}"}
	if err := tx.Create(&instance).Error; err != nil {
		return err
	}
	return registerParserModel(tx, instance)
}

func registerParserModel(tx *gorm.DB, instance entity.TenantModelInstance) error {
	return tx.Create(&entity.TenantModel{
		ID: utility.GenerateToken(), ProviderID: instance.ProviderID, InstanceID: instance.ID,
		ModelName: instance.InstanceName, ModelType: int(entity.ModelTypeOCR), Status: "active", Extra: `{"max_tokens":0}`,
	}).Error
}
