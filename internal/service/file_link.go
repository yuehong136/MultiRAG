package service

import (
	"errors"

	"gorm.io/gorm"
	"gorm.io/gorm/clause"

	"multirag/internal/entity"
)

var (
	ErrLinkArgument    = errors.New("provide file_ids and kb_ids with disjoint removals in replace mode")
	ErrLinkUnavailable = errors.New("source file or dataset is unavailable or unauthorized")
	ErrLinkChanged     = errors.New("source file or references changed; retry conversion")
)

type LinkToDatasetsRequest struct {
	FileIDs []string `json:"file_ids"`
	KBIDs   []string `json:"kb_ids"`
	// nil selects full replacement. A non-nil empty list explicitly keeps other links.
	RemoveKBIDs []string `json:"remove_kb_ids,omitzero"`
}

func AuthorizeLinkTenant(tx *gorm.DB, actor, tenant string) error {
	var user entity.User
	if err := tx.Clauses(clause.Locking{Strength: "SHARE"}).Where("id=? AND status='1' AND is_active=true", actor).Take(&user).Error; err != nil {
		return LinkAccessError(err)
	}
	var owner entity.Tenant
	if err := tx.Clauses(clause.Locking{Strength: "SHARE"}).Where("id=? AND status='1'", tenant).Take(&owner).Error; err != nil {
		return LinkAccessError(err)
	}
	if actor == tenant {
		return nil
	}
	var membership entity.UserTenant
	return LinkAccessError(tx.Clauses(clause.Locking{Strength: "SHARE"}).Where("tenant_id=? AND user_id=? AND status='1' AND role IN ?", tenant, actor, []string{"owner", "admin", "normal"}).Take(&membership).Error)
}

func LinkAccessError(err error) error {
	if errors.Is(err, gorm.ErrRecordNotFound) {
		return ErrLinkUnavailable
	}
	return err
}
