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
	"errors"
	"multirag/internal/dao"
	"slices"

	"gorm.io/gorm"

	redisengine "multirag/internal/engine/redis"
	"multirag/internal/entity"
	coresvc "multirag/internal/service"
	"multirag/internal/storage"
)

// GetDocumentByID get document by ID
func (s *DocumentService) GetDocumentByID(ctx context.Context, userID, id string) (*DocumentResponse, error) {
	var document entity.Document
	if err := s.documentDAO.ReadableDocuments(ctx, dao.DB, userID).Where("id = ?", id).Take(&document).Error; err != nil {
		return nil, err
	}
	return s.toResponse(&document), nil
}

// UpdateDocument only allows the authenticated dataset owner to mutate a document.
func (s *DocumentService) UpdateDocument(ctx context.Context, userID, id string, req *UpdateDocumentRequest) error {
	changes := map[string]any{}
	if req.Name != nil {
		changes["name"] = *req.Name
	}
	if req.Run != nil {
		changes["run"] = *req.Run
	}
	if req.TokenNum != nil {
		changes["token_num"] = *req.TokenNum
	}
	if req.ChunkNum != nil {
		changes["chunk_num"] = *req.ChunkNum
	}
	if req.Progress != nil {
		changes["progress"] = *req.Progress
	}
	if req.ProgressMsg != nil {
		changes["progress_msg"] = *req.ProgressMsg
	}
	if len(changes) == 0 {
		return coresvc.ErrInvalidChunkScope
	}
	err := s.documentDAO.UpdateOwnedDocument(ctx, dao.DB, userID, id, changes)
	if errors.Is(err, gorm.ErrRecordNotFound) {
		return coresvc.ErrDatasetAccessDenied
	}
	return err
}

// SetDocumentDeleteService supplies explicit lifecycle dependencies before serving.
func (s *DocumentService) SetDocumentDeleteService(deletion *DocumentDeleteService) {
	s.deletion = deletion
}

func (s *DocumentService) DeleteDocuments(ctx context.Context, datasetID, userID string, ids []string, deleteAll bool) (int, error) {
	if s.deletion != nil {
		return s.deletion.DeleteDocuments(ctx, datasetID, userID, ids, deleteAll)
	}
	client := redisengine.Get()
	if client == nil {
		return 0, ErrDocumentDeleteRetryable
	}
	deletion := NewDocumentDeleteService(s.db, client.GetClient(), s.docEngine, storage.GetStorageFactory().GetStorage(), s.engineType)
	return deletion.DeleteDocuments(ctx, datasetID, userID, ids, deleteAll)
}

// ListDocuments list documents
func (s *DocumentService) ListDocuments(ctx context.Context, userID string, page, pageSize int) ([]*DocumentResponse, int64, error) {
	offset := (page - 1) * pageSize
	var documents []*entity.Document
	var total int64
	scope := s.documentDAO.ReadableDocuments(ctx, dao.DB, userID)
	if err := scope.Count(&total).Error; err != nil {
		return nil, 0, err
	}
	if err := scope.Order("id").Offset(offset).Limit(pageSize).Find(&documents).Error; err != nil {
		return nil, 0, err
	}

	responses := make([]*DocumentResponse, len(documents))
	for i, doc := range documents {
		responses[i] = s.toResponse(doc)
	}

	return responses, total, nil
}

// toResponse convert entity.Document to DocumentResponse
func (s *DocumentService) toResponse(doc *entity.Document) *DocumentResponse {
	createdAt := ""
	if doc.CreateTime != nil {
		createdAt = entity.TimeFromTimestamp(*doc.CreateTime).Format("2006-01-02 15:04:05")
	}
	updatedAt := ""
	if doc.UpdateTime != nil {
		updatedAt = entity.TimeFromTimestamp(*doc.UpdateTime).Format("2006-01-02 15:04:05")
	}
	return &DocumentResponse{
		ID:              doc.ID,
		Name:            doc.Name,
		KbID:            doc.KbID,
		ParserID:        doc.ParserID,
		PipelineID:      doc.PipelineID,
		Type:            doc.Type,
		SourceType:      doc.SourceType,
		CreatedBy:       doc.CreatedBy,
		Location:        doc.Location,
		Size:            doc.Size,
		TokenNum:        doc.TokenNum,
		ChunkNum:        doc.ChunkNum,
		Progress:        doc.Progress,
		ProgressMsg:     doc.ProgressMsg,
		ProcessDuration: doc.ProcessDuration,
		Suffix:          doc.Suffix,
		Run:             doc.Run,
		Status:          doc.Status,
		CreatedAt:       createdAt,
		UpdatedAt:       updatedAt,
	}
}

// ListDocumentsByKBID reads only active documents after fresh actor/dataset authorization.
func (s *DocumentService) ListDocumentsByKBID(ctx context.Context, kbID, userID string, page, pageSize int) ([]*DocumentResponse, int64, error) {
	if _, err := s.readableMetadataKB(ctx, kbID, userID); err != nil {
		return nil, 0, err
	}
	if page < 1 || pageSize < 1 || pageSize > 100 {
		return nil, 0, coresvc.ErrInvalidChunkScope
	}
	query := s.db.WithContext(ctx).Model(&entity.Document{}).Where("kb_id=? AND status=?", kbID, string(entity.StatusValid))
	var total int64
	if err := query.Count(&total).Error; err != nil {
		return nil, 0, err
	}
	var documents []entity.Document
	if err := query.Order("id").Offset((page - 1) * pageSize).Limit(pageSize).Find(&documents).Error; err != nil {
		return nil, 0, err
	}
	responses := make([]*DocumentResponse, 0, len(documents))
	for i := range documents {
		responses = append(responses, s.toResponse(&documents[i]))
	}
	return responses, total, ctx.Err()
}

// prepareDocumentRerunWithDelete fences only the parsing tasks this run will
// replace. The enclosing transaction owns counter resets and queue publication.
func (s *DocumentService) prepareDocumentRerunWithDelete(ctx context.Context, batch *documentRunBatch, op documentRun, stopper *DocumentStopService, receipts *[]documentCancelReceipt) error {
	kinds := op.replacedTaskTypes()
	tasks := make([]entity.Task, 0, len(batch.previous))
	for _, task := range batch.previous {
		if slices.Contains(kinds, task.TaskType) {
			tasks = append(tasks, task)
		}
	}
	return (&DocumentDeleteService{redis: stopper.redis}).fenceDocumentTasks(ctx, batch.kb, batch.documents, tasks, receipts)
}
