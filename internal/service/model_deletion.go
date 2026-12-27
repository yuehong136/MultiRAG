package service

import (
	"context"
	"errors"
	"fmt"
	"sort"
	"strings"

	"gorm.io/gorm"
	"gorm.io/gorm/clause"
	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/entity"
)

var errModelSelectorMismatch = errors.New("model ID does not match model name")
var errCatalogModelDeletion = errors.New("deleting a disabled catalog model would re-enable it")

func deletionNames(names []string) ([]string, error) {
	unique := make(map[string]bool, len(names))
	for _, name := range names {
		if strings.TrimSpace(name) == "" {
			return nil, fmt.Errorf("empty names are not allowed")
		}
		unique[name] = true
	}
	result := make([]string, 0, len(unique))
	for name := range unique {
		result = append(result, name)
	}
	sort.Strings(result)
	return result, nil
}

// Hold the active tenant and its provider throughout the mutation. Creation
// and deletion serialize on the provider before locking individual instances.
func (m *ModelProviderService) mutateOwnedModelResources(providerName, userID string, operation func(*gorm.DB, *entity.TenantModelProvider) error) (common.ErrorCode, error) {
	return m.mutateOwnedModelResourcesWithContext(context.Background(), providerName, userID, operation)
}

func (m *ModelProviderService) mutateOwnedModelResourcesWithContext(ctx context.Context, providerName, userID string, operation func(*gorm.DB, *entity.TenantModelProvider) error) (common.ErrorCode, error) {
	if strings.TrimSpace(providerName) == "" || strings.TrimSpace(userID) == "" {
		return common.CodeBadRequest, fmt.Errorf("provider and user are required")
	}
	err := dao.DB.WithContext(ctx).Transaction(func(tx *gorm.DB) error {
		var owner entity.UserTenant
		if err := tx.Clauses(clause.Locking{Strength: "SHARE"}).Where("user_id = ? AND role = ? AND status = ?", userID, "owner", "1").First(&owner).Error; err != nil {
			return err
		}
		var tenant entity.Tenant
		if err := tx.Clauses(clause.Locking{Strength: "UPDATE"}).Where("id = ? AND status = ?", owner.TenantID, "1").Take(&tenant).Error; err != nil {
			return err
		}
		var provider entity.TenantModelProvider
		if err := dao.LookupTenantProvider(tx.Clauses(clause.Locking{Strength: "UPDATE"}), owner.TenantID, providerName, &provider); err != nil {
			return err
		}
		return operation(tx, &provider)
	})
	if errors.Is(err, gorm.ErrRecordNotFound) {
		return common.CodeNotFound, err
	}
	if errors.Is(err, errInvalidModelChange) || errors.Is(err, errDuplicateInstance) || errors.Is(err, errCatalogModelDeletion) || errors.Is(err, errModelSelectorMismatch) {
		return common.CodeBadRequest, err
	}
	if err != nil {
		return common.CodeServerError, err
	}
	return common.CodeSuccess, nil
}
