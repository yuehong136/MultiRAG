//
//  Copyright 2026 The InfiniFlow Authors. All Rights Reserved.
//
//  Licensed under the Apache License, Version 2.0 (the "License");
//  you may not use this file except in compliance with the License.
//  You may obtain a copy of the License at
//
//      http://www.apache.org/licenses/LICENSE-2.0
//
//  Unless required by applicable law or agreed to in writing, software
//  distributed under the License is distributed on an "AS IS" BASIS,
//  WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
//  See the License for the specific language governing permissions and
//  limitations under the License.
//

package dataset

import (
	"context"
	"errors"
	"strings"

	"gorm.io/gorm"
	"gorm.io/gorm/clause"

	"multirag/internal/dao"
	"multirag/internal/entity"
	coresvc "multirag/internal/service"
)

// GetKnowledgebaseByID resolves a dataset entity without applying permission
// checks. Upload needs the same existence-then-auth ordering as Python.
func (s *DatasetService) GetKnowledgebaseByID(ctx context.Context, datasetID string) (*entity.Knowledgebase, error) {
	datasetID = strings.TrimSpace(datasetID)
	if datasetID == "" {
		return nil, errors.New("lack of \"Dataset ID\"")
	}
	normalizedID, err := coresvc.NormalizeDatasetID(datasetID)
	if err != nil {
		return nil, err
	}
	return s.kbDAO.GetByID(ctx, dao.DB, normalizedID)
}

// CheckKBTeamPermission mirrors Python check_kb_team_permission.
func (s *DatasetService) CheckKBTeamPermission(ctx context.Context, kb *entity.Knowledgebase, userID string) bool {
	return coresvc.HasKBTeamPermission(dao.DB.WithContext(ctx), kb, userID) == nil
}

type datasetSettingsAccess struct {
	kb     entity.Knowledgebase
	tenant entity.Tenant
	owner  bool
}

// Private dataset settings are owner-only. The separate per-document
// template endpoint also allows the tenant's administrators.
func (a *datasetSettingsAccess) canEditSettings() bool {
	return a.owner || a.kb.Permission == string(entity.TenantPermissionTeam)
}

// Resolve the actor separately from the resource tenant. Lock membership before
// tenant and dataset so a concurrent revocation cannot slip past the check.
func datasetForSettings(tx *gorm.DB, id, actor string, write bool) (*datasetSettingsAccess, error) {
	actor = strings.TrimSpace(actor)
	if id == "" || actor == "" {
		return nil, gorm.ErrRecordNotFound
	}
	var member entity.UserTenant
	var access datasetSettingsAccess
	query := func(strength string) *gorm.DB {
		if write {
			return tx.Clauses(clause.Locking{Strength: strength})
		}
		return tx
	}
	if err := query("SHARE").Select("tenant_id", "role").
		Where("user_id = ? AND status = ? AND role IN ? AND tenant_id = (SELECT tenant_id FROM t_ai_knowledgebases WHERE id = ?)", actor, "1", []string{"owner", "admin", "normal"}, id).Take(&member).Error; err != nil {
		return nil, err
	}
	// Serialize competing renames in the owning namespace.
	if err := query("UPDATE").Select("id", "llm_id", "tenant_llm_id").Where("id = ? AND status = ?", member.TenantID, "1").Take(&access.tenant).Error; err != nil {
		return nil, err
	}
	kb := query("UPDATE").Where("id = ? AND tenant_id = ? AND status = ? AND permission IN ?", id, member.TenantID, "1", []string{"me", "team"})
	if member.Role == "normal" {
		kb = kb.Where("created_by = ? OR permission = ?", actor, string(entity.TenantPermissionTeam))
	}
	if err := kb.Take(&access.kb).Error; err != nil {
		return nil, err
	}
	access.owner = member.Role == "owner" || (member.TenantID == actor && access.kb.CreatedBy == actor)
	return &access, nil
}
