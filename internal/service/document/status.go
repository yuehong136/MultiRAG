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

package document

import (
	"context"
	"database/sql"
	"errors"
	"fmt"
	"strings"

	"gorm.io/gorm"
	"gorm.io/gorm/clause"

	"multirag/internal/common"
	"multirag/internal/engine"
	"multirag/internal/engine/types"
	"multirag/internal/entity"
	"multirag/internal/ingestion/knowledge_compile"
	serverconfig "multirag/internal/server/config"
)

const documentStatusRecoveryError = "Document status recovery could not be confirmed; retry to reconcile."

// NewDocumentStatusService supplies explicit storage dependencies for isolated hosts.
func NewDocumentStatusService(db *gorm.DB, store engine.DocEngine, engineType serverconfig.EngineType) *DocumentService {
	svc := NewDocumentService(store)
	svc.db, svc.engineType = db, engineType
	return svc
}

func writableStatusDataset(tx *gorm.DB, datasetID, userID string) (*entity.Knowledgebase, error) {
	var kb entity.Knowledgebase
	if err := tx.Where("id = ? AND status = ?", datasetID, "1").Take(&kb).Error; err != nil {
		if errors.Is(err, gorm.ErrRecordNotFound) {
			return nil, ErrDocumentStatusForbidden
		}
		return nil, err
	}
	if kb.TenantID == userID {
		return &kb, nil
	}
	var count int64
	if err := tx.Table("t_ai_user_tenants").Where("tenant_id = ? AND user_id = ? AND status = ? AND role IN ?", kb.TenantID, userID, "1", []string{"owner", "admin"}).Count(&count).Error; err != nil {
		return nil, err
	}
	if count != 1 {
		return nil, ErrDocumentStatusForbidden
	}
	return &kb, nil
}

// BatchUpdateDocumentStatus commits each distinct ID separately. An accepted
// write must finish before releasing its row lock even on client disconnect.
func (s *DocumentService) BatchUpdateDocumentStatus(ctx context.Context, userID, datasetID, status string, documentIDs []string) (map[string]interface{}, common.ErrorCode, error) {
	if (status != "0" && status != "1") || len(documentIDs) == 0 || strings.TrimSpace(datasetID) == "" || strings.TrimSpace(userID) == "" {
		return nil, common.CodeArgumentError, errors.New("invalid document status request")
	}
	for _, id := range documentIDs {
		if strings.TrimSpace(id) == "" {
			return nil, common.CodeArgumentError, errors.New("invalid document ID")
		}
	}
	owned := context.WithoutCancel(ctx)
	if _, err := writableStatusDataset(s.db.WithContext(owned), datasetID, userID); err != nil {
		if errors.Is(err, ErrDocumentStatusForbidden) {
			return nil, common.CodeAuthenticationError, ErrDocumentStatusForbidden
		}
		return nil, common.CodeServerError, errors.New(documentStatusError)
	}
	results := make(map[string]interface{}, len(documentIDs))
	failed := false
	for _, id := range documentIDs {
		if _, exists := results[id]; exists {
			continue
		}
		if msg := s.changeDocumentStatus(owned, datasetID, userID, id, status); msg != "" {
			failed = true
			results[id] = map[string]string{"error": msg}
		} else {
			results[id] = map[string]string{"status": status}
		}
	}
	if failed {
		return results, common.CodeServerError, errors.New("Partial failure")
	}
	return results, common.CodeSuccess, nil
}

func (s *DocumentService) changeDocumentStatus(ctx context.Context, datasetID, userID, id, status string) (message string) {
	tx := s.db.WithContext(ctx).Begin()
	if tx.Error != nil {
		return documentStatusError
	}
	var doc entity.Document
	if err := tx.Clauses(clause.Locking{Strength: "UPDATE"}).Where("id = ? AND kb_id = ?", id, datasetID).Take(&doc).Error; err != nil {
		tx.Rollback()
		if errors.Is(err, gorm.ErrRecordNotFound) {
			return "Document not found in this dataset."
		}
		return documentStatusError
	}
	kb, err := writableStatusDataset(tx, datasetID, userID)
	if err != nil {
		tx.Rollback()
		return "No authorization."
	}
	prefix := fmt.Sprintf("multirag_%s_%s", kb.TenantID, kb.Name)

	// Some documents have stale SQL counts. Check the exact index scope on
	// every retry, including when the requested status is already committed.
	var count int64
	var update func(context.Context, map[string]interface{}, map[string]interface{}, string, string) error
	if s.docEngine == nil {
		err = errors.New("document store unavailable")
	} else if s.engineType == serverconfig.EngineInfinity {
		factory, ok := s.docEngine.(interface {
			OpenDocumentStatusStore() (types.DocumentStatusStore, error)
		})
		if !ok {
			err = errors.New("isolated status connection unavailable")
		} else {
			var store types.DocumentStatusStore
			store, err = factory.OpenDocumentStatusStore()
			if err == nil {
				defer func() {
					if store.Close() != nil {
						message = documentStatusRecoveryError
					}
				}()
				count, err = store.DocumentChunkCount(ctx, prefix, datasetID, id)
				update = store.UpdateDataset
			}
		}
	} else if counter, ok := s.docEngine.(interface {
		DocumentChunkCount(context.Context, string, string, string) (int64, error)
	}); ok {
		if s.engineType == serverconfig.EngineElasticsearch || s.engineType == serverconfig.EngineSereneDB {
			prefix = "multirag_" + kb.TenantID
		}
		count, err = counter.DocumentChunkCount(ctx, prefix, datasetID, id)
		update = s.docEngine.UpdateChunks
	} else {
		err = errors.New("document status store unavailable")
	}
	if err == nil && (count < 0 || doc.ChunkNum > 0 && count == 0) {
		err = errors.New("indexed document rows unavailable")
	}
	write := func(target string) error {
		return update(ctx, map[string]interface{}{"doc_id": id}, map[string]interface{}{"available_int": statusInt(target)}, prefix, datasetID)
	}
	var event *knowledgecompile.Event
	if err == nil && (doc.Status == nil || *doc.Status != status) {
		event, err = knowledgecompile.RefreshDocument(tx, kb.TenantID, kb.ID, id)
	}
	attempted := err == nil && count > 0
	if attempted {
		err = write(status)
	}
	if err == nil {
		err = s.documentDAO.UpdateStatus(ctx, tx, id, datasetID, status)
	}
	if err == nil {
		err = tx.Commit().Error
	}
	if err == nil {
		knowledgecompile.Notify(ctx, event)
		return ""
	}
	if rollback := tx.Rollback().Error; rollback != nil && !errors.Is(rollback, gorm.ErrInvalidTransaction) && !errors.Is(rollback, sql.ErrTxDone) {
		return documentStatusRecoveryError
	}
	if attempted {
		// Re-lock and restore the current SQL winner after an uncertain write/commit.
		recovery := s.db.WithContext(context.WithoutCancel(ctx)).Begin()
		if recovery.Error != nil {
			return documentStatusRecoveryError
		}
		defer recovery.Rollback()
		var current entity.Document
		if recovery.Clauses(clause.Locking{Strength: "UPDATE"}).Where("id = ? AND kb_id = ?", id, datasetID).Take(&current).Error != nil {
			return documentStatusRecoveryError
		}
		target := "1"
		if current.Status != nil && *current.Status == "0" {
			target = "0"
		}
		if write(target) != nil {
			return documentStatusRecoveryError
		}
		if recovery.Rollback().Error != nil {
			return documentStatusRecoveryError
		}
	}
	return documentStatusError
}
