package service

import (
	"gorm.io/gorm"
	"multirag/internal/entity"
)

// hasKBTeamPermission keeps file links and uploads on the same active
// membership and dataset visibility checks, including inside write transactions.
func hasKBTeamPermission(tx *gorm.DB, kb *entity.Knowledgebase, userID string) error {
	if kb == nil || kb.Status == nil || *kb.Status != "1" || userID == "" || (kb.CreatedBy != userID && kb.Permission != string(entity.TenantPermissionTeam)) {
		return ErrLinkUnavailable
	}
	return authorizeLinkTenant(tx, userID, kb.TenantID)
}
