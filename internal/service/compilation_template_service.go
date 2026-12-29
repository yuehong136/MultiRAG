package service

import (
	"context"
	"errors"
	"net/http"

	"gorm.io/gorm"

	catalog "multirag/api/db/init_data/compilation_templates"
	"multirag/internal/dao"
	"multirag/internal/entity"
	"multirag/internal/entity/models"
)

// CompilationError describes a client-visible failure without disclosing a
// database name, storage path or model registration from another tenant.
type CompilationError struct {
	Status  int
	Message string
}

func (err *CompilationError) Error() string { return err.Message }
func invalidCompilation(message string) error {
	return &CompilationError{http.StatusUnprocessableEntity, message}
}
func missingCompilation(message string) error { return &CompilationError{http.StatusNotFound, message} }

func compilationDefault(db *gorm.DB, tenant string) (string, error) {
	var owner entity.Tenant
	err := db.Select("id,tenant_llm_id").Where("id=? AND status=?", tenant, "1").Take(&owner).Error
	if errors.Is(err, gorm.ErrRecordNotFound) {
		return "", missingCompilation("Tenant not found")
	}
	if err != nil {
		return "", err
	}
	if owner.TenantLLMID == nil || !models.IsRegisteredModelID(*owner.TenantLLMID) {
		return "", nil
	}
	id := *owner.TenantLLMID
	count, err := dao.CompilationChatIDs(db, tenant, []string{id})
	if err != nil || count != 1 {
		return "", err
	}
	return id, nil
}

func fillCompilationModel(item map[string]any, model string) error {
	cfg, ok := item["config"].(map[string]any)
	if !ok || cfg == nil {
		return errors.New("invalid stored template")
	}
	if cfg["llm_id"] == nil || cfg["llm_id"] == "" {
		cfg["llm_id"] = model
	}
	return nil
}

func CompilationCatalog(ctx context.Context, db *gorm.DB, tenant string, presets bool) (any, error) {
	model, err := compilationDefault(db.WithContext(ctx), tenant)
	if err != nil {
		return nil, err
	}
	if presets {
		return catalog.WikiPresets()
	}
	items, err := catalog.Builtins()
	if err != nil {
		return nil, err
	}
	for _, item := range items {
		if err := fillCompilationModel(item, model); err != nil {
			return nil, err
		}
	}
	return items, nil
}
