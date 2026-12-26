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
	"fmt"

	"multirag/internal/common"
	"multirag/internal/entity"
	coresvc "multirag/internal/service"
)

// StopParsing cancels active tasks while preserving indexed history.
func (s *DocumentService) StopParsing(ctx context.Context, userID, datasetID string, req coresvc.StopParsingRequest) (*coresvc.StopParsingResponse, common.ErrorCode, error) {
	ids, duplicates := coresvc.CheckDuplicateIDs(req.DocumentIDs, "document")
	selected, err := normalizedDocumentDeleteIDs(ids, false)
	if err != nil || len(selected) == 0 {
		return nil, common.CodeDataError, errors.New("`document_ids` is required")
	}
	docs := s
	if _, err := AuthorizeDocumentDelete(docs.db.WithContext(ctx), datasetID, userID, false); err != nil {
		if errors.Is(err, ErrDocumentDeleteForbidden) {
			return nil, common.CodeDataError, fmt.Errorf("You don't own the dataset %s", datasetID)
		}
		return nil, common.CodeServerError, errors.New("Document authorization unavailable")
	}
	code, err := docs.applyDocumentRun(ctx, userID, map[string][]string{datasetID: selected}, documentRun{run: string(entity.TaskStatusCancel), strictStop: true})
	switch {
	case errors.Is(err, ErrDocumentStopInactive):
		return &coresvc.StopParsingResponse{Data: map[string]any{"error_code": "DOC_STOP_PARSING_INVALID_STATE"}}, common.CodeDataError, errors.New("Can't stop parsing document that has not started or already completed")
	case err != nil:
		return nil, code, err
	case len(duplicates) > 0:
		return &coresvc.StopParsingResponse{Message: fmt.Sprintf("Partially stopped %d documents with %d errors", len(ids), len(duplicates)), Data: map[string]any{"success_count": len(ids), "errors": duplicates}}, common.CodeSuccess, nil
	default:
		return nil, common.CodeSuccess, nil
	}
}
