package service

import (
	"gorm.io/gorm"
	"multirag/internal/entity"
)

// HasKBTeamPermission keeps file links and uploads on the same active
// membership and dataset visibility checks, including inside write transactions.
func HasKBTeamPermission(tx *gorm.DB, kb *entity.Knowledgebase, userID string) error {
	if kb == nil || kb.Status == nil || *kb.Status != "1" || userID == "" || (kb.CreatedBy != userID && kb.Permission != string(entity.TenantPermissionTeam)) {
		return ErrLinkUnavailable
	}
	return AuthorizeLinkTenant(tx, userID, kb.TenantID)
}
