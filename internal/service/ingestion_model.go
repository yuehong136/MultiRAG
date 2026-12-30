package service

import (
	"context"
	"errors"
	"strings"

	"github.com/cloudwego/eino/components/model"
	"gorm.io/gorm"

	"multirag/internal/dao"
	"multirag/internal/entity"
	"multirag/internal/entity/models"
)

// A display name may be rebound to a different registration. Cache keys
// must identify the model actually authorized for this invocation.
type ingestionChat struct {
	*models.EinoChatModel
	id string
}

func (m *ingestionChat) RegistrationID() string { return m.id }

// ResolveIngestionModel enforces the same tenant model bindings as agent runs.
func ResolveIngestionModel(ctx context.Context, db *gorm.DB, tenantID, modelID string) (model.ToolCallingChatModel, error) {
	modelID = strings.TrimSpace(modelID)
	if strings.Contains(modelID, "@") {
		id, err := ingestionChatRegistration(ctx, db, tenantID, modelID)
		if err != nil {
			return nil, err
		}
		bound, err := authorizedAgentChat(ctx, db, tenantID, id)
		if err != nil {
			return nil, err
		}
		return &ingestionChat{EinoChatModel: models.NewEinoChatModel(bound, nil), id: id}, nil
	}
	return resolveAgentModel(ctx, db, tenantID, modelID)
}

// ingestionChatRegistration resolves a saved pipeline name without copying
// provider credentials into the DSL. Live model binding still checks the ID.
func ingestionChatRegistration(ctx context.Context, db *gorm.DB, tenantID, selector string) (string, error) {
	unavailable := errors.New("ingestion chat model unavailable")
	name, instanceName, providerName, err := splitModelInstance(selector)
	if err != nil || tenantID == "" {
		return "", unavailable
	}
	if err := requireActiveModelTenant(ctx, db, tenantID); err != nil {
		return "", err
	}
	db = db.WithContext(ctx)
	var provider entity.TenantModelProvider
	if err := dao.TenantProviderByName(db, tenantID, providerName).Take(&provider).Error; err != nil {
		return "", unavailable
	}
	var instance entity.TenantModelInstance
	err = db.Where("provider_id = ? AND instance_name = ?", provider.ID, instanceName).Take(&instance).Error
	if errors.Is(err, gorm.ErrRecordNotFound) && instanceName == "default" {
		// A missing default may resolve to the sole active connection.
		// Never reinterpret a disabled or explicitly named connection.
		rows, lookupErr := dao.NewTenantModelInstanceDAO().GetByProviderIDs(ctx, db, []string{provider.ID}, true)
		if lookupErr != nil || len(rows) != 1 {
			return "", unavailable
		}
		instance = *rows[0]
	} else if err != nil || instance.Status != "active" {
		return "", unavailable
	}
	record, err := dao.NewTenantModelDAO().GetModelByProviderIDAndInstanceIDAndModelName(ctx, db, provider.ID, instance.ID, name)
	if err != nil || record.Status != "active" || !entity.ModelType(record.ModelType).Has(entity.ModelTypeChat) || !models.IsRegisteredModelID(record.ID) {
		return "", unavailable
	}
	return record.ID, nil
}

// IngestionEmbeddingModel binds the dataset model using the same active tenant
// and registered model identity checks as the tokenizer component.
func IngestionEmbeddingModel(ctx context.Context, db *gorm.DB, kb *entity.Knowledgebase) (*models.EmbeddingModel, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	if kb == nil || kb.TenantID == "" {
		return nil, errors.New("missing dataset tenant")
	}
	if kb.TenantEmbdID == nil && kb.EmbdID == "" {
		tenant, err := dao.NewTenantDAO().GetByID(ctx, db, kb.TenantID)
		if err != nil || tenant == nil || tenant.Status == nil || *tenant.Status != "1" {
			return nil, errors.New("dataset tenant unavailable")
		}
		fallback := *kb
		fallback.TenantEmbdID, fallback.EmbdID = tenant.TenantEmbdID, tenant.EmbdID
		kb = &fallback
	}
	provider := NewModelProviderService()
	var bound *models.EmbeddingModel
	var err error
	if kb.TenantEmbdID != nil {
		bound, err = provider.getEmbeddingModelByID(ctx, db, kb.TenantID, *kb.TenantEmbdID)
	} else {
		bound, err = provider.getEmbeddingModel(ctx, db, kb.TenantID, kb.EmbdID)
	}
	if err != nil || bound == nil {
		return nil, errors.New("dataset embedding model unavailable")
	}
	return bound, nil
}

// ResolveIngestionPDFModel binds page rendering to an active tenant's image model.
func ResolveIngestionPDFModel(ctx context.Context, db *gorm.DB, tenantID, modelID string) (models.ModelDriver, string, *models.APIConfig, error) {
	if err := ctx.Err(); err != nil {
		return nil, "", nil, err
	}
	if tenantID == "" {
		return nil, "", nil, errors.New("image model requires a tenant")
	}
	if err := requireActiveModelTenant(ctx, db, tenantID); err != nil {
		return nil, "", nil, err
	}
	provider := NewModelProviderService()
	if id, ok := strings.CutPrefix(modelID, "model:"); ok {
		if !models.IsRegisteredModelID(id) {
			return nil, "", nil, errors.New("invalid registered image model ID")
		}
		return provider.getRegisteredModelConfigByID(ctx, db, tenantID, id, entity.ModelTypeImage2Text)
	}
	return provider.getModelConfig(ctx, db, tenantID, modelID, entity.ModelTypeImage2Text)
}

// ResolveIngestionPDFOCR binds an OCR parser to the exact tenant instance.
// Registered image models keep using the vision resolver. No registered
// selection may silently fall back to server credentials or another tenant.
func ResolveIngestionPDFOCR(ctx context.Context, db *gorm.DB, tenantID, id string) (method, endpoint, key string, options map[string]any, err error) {
	if err := ctx.Err(); err != nil {
		return "", "", "", nil, err
	}
	unavailable := errors.New("registered PDF model unavailable")
	if tenantID == "" || !models.IsRegisteredModelID(id) {
		return "", "", "", nil, unavailable
	}
	if err := requireActiveModelTenant(ctx, db, tenantID); err != nil {
		return "", "", "", nil, err
	}
	stored, instance, provider, err := getModelInstanceAndProviderByID(ctx, db, tenantID, id, entity.ModelTypeOCR|entity.ModelTypeImage2Text)
	if err != nil {
		return "", "", "", nil, unavailable
	}
	if !entity.ModelType(stored.ModelType).Has(entity.ModelTypeOCR) {
		return "", "", "", nil, nil
	}
	if strings.EqualFold(provider.ProviderName, "Mistral OCR") {
		return "mistral ocr", "", "", nil, nil
	}
	extra, err := decodeProviderInstanceExtra(instance.Extra)
	if err != nil || extra.BaseURL == "" || provider.ProviderName == "" {
		return "", "", "", nil, unavailable
	}
	if provider.ProviderName == "SoMark" {
		key, options, err = soMarkCredential(instance.APIKey)
		if err != nil {
			return "", "", "", nil, unavailable
		}
		for name, value := range soMarkModelOptions(stored.Extra) {
			options[name] = value
		}
		return "somark", extra.BaseURL, key, options, nil
	}
	return strings.ToLower(provider.ProviderName), extra.BaseURL, instance.APIKey, nil, nil
}

// ResolveIngestionMediaModel uses the active tenant's registered default.
func ResolveIngestionMediaModel(ctx context.Context, db *gorm.DB, tenantID string, t entity.ModelType) (models.ModelDriver, string, *models.APIConfig, error) {
	if t != entity.ModelTypeImage2Text && t != entity.ModelTypeSpeech2Text {
		return nil, "", nil, errors.New("invalid media model type")
	}
	if err := requireActiveModelTenant(ctx, db, tenantID); err != nil {
		return nil, "", nil, err
	}
	return NewModelProviderService().getModelConfig(ctx, db, tenantID, "", t)
}

// ResolveIngestionMistralOCR requires the tenant's active OCR registration even for configured defaults.
func ResolveIngestionMistralOCR(ctx context.Context, db *gorm.DB, tenantID, selector string) (*models.MistralOCRModel, string, *models.APIConfig, error) {
	if err := ctx.Err(); err != nil {
		return nil, "", nil, err
	}
	if err := requireActiveModelTenant(ctx, db, tenantID); err != nil {
		return nil, "", nil, err
	}
	provider := NewModelProviderService()
	var driver models.ModelDriver
	var config *models.APIConfig
	var name string
	var err error
	if models.IsRegisteredModelID(selector) {
		driver, name, config, err = provider.getRegisteredModelConfigByID(ctx, db, tenantID, selector, entity.ModelTypeOCR)
	} else {
		driver, name, config, err = provider.getModelConfig(ctx, db, tenantID, selector, entity.ModelTypeOCR)
	}
	ocr, ok := driver.(*models.MistralOCRModel)
	if err != nil || !ok || config == nil || config.TenantID != tenantID || config.RegisteredModelID == "" || config.ProviderName != "Mistral OCR" {
		return nil, "", nil, errors.New("Mistral OCR registration unavailable")
	}
	return ocr, name, config, nil
}

// ResolveIngestionPaddleOCR binds an explicit image OCR ID to the task tenant.
func ResolveIngestionPaddleOCR(ctx context.Context, db *gorm.DB, tenantID, id string) (*models.PaddleOCRModel, string, *models.APIConfig, error) {
	if err := ctx.Err(); err != nil {
		return nil, "", nil, err
	}
	unavailable := errors.New("PaddleOCR registration unavailable")
	if db == nil || tenantID == "" || !models.IsRegisteredModelID(id) {
		return nil, "", nil, unavailable
	}
	if err := requireActiveModelTenant(ctx, db, tenantID); err != nil {
		return nil, "", nil, err
	}
	driver, name, config, err := NewModelProviderService().getRegisteredModelConfigByID(ctx, db, tenantID, id, entity.ModelTypeOCR)
	ocr, ok := driver.(*models.PaddleOCRModel)
	if err != nil || !ok || ocr == nil || config == nil || config.TenantID != tenantID || config.RegisteredModelID != id || config.ProviderName != "PaddleOCR" || name == "" {
		return nil, "", nil, unavailable
	}
	return ocr, name, config, nil
}
