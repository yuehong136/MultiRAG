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
	"fmt"

	coresvc "multirag/internal/service"
)

// SearchDataset searches chunks within one knowledge base based on a question.
func (s *DatasetService) SearchDataset(ctx context.Context, datasetID, userID string, req *coresvc.SearchDatasetRequest) (*coresvc.SearchDatasetsResponse, error) {
	if datasetID == "" {
		return nil, fmt.Errorf("dataset_id is required")
	}
	return s.SearchDatasets(ctx, req.ToSearchDatasetsRequest(datasetID), userID)
}

// SearchDatasets searches chunks across one or more knowledge bases based on a question.
// It retrieves relevant chunks using embedding and optional reranking, applying filters,
// cross-language translation, and keyword extraction as configured.
func (s *DatasetService) SearchDatasets(ctx context.Context, req *coresvc.SearchDatasetsRequest, userID string) (*coresvc.SearchDatasetsResponse, error) {
	if req == nil {
		return nil, coresvc.ErrRetrievalArgument
	}
	if s.Retrieval == nil {
		return nil, errors.New("dataset retrieval is not initialized")
	}
	retrieval := req.RetrievalRequest()
	if *retrieval.TopK < 1 {
		return nil, coresvc.ErrRetrievalArgument
	}
	result, err := s.Retrieval.RetrievalTest(ctx, retrieval, userID)
	switch {
	case errors.Is(err, coresvc.ErrSearchbotAccessDenied), errors.Is(err, coresvc.ErrSearchbotArgument), errors.Is(err, coresvc.ErrInvalidSearchID):
		return nil, coresvc.ErrInvalidSearchID
	case errors.Is(err, coresvc.ErrDatasetAccessDenied), errors.Is(err, coresvc.ErrMixedEmbeddingModels), errors.Is(err, coresvc.ErrRetrievalArgument), errors.Is(err, context.Canceled), errors.Is(err, context.DeadlineExceeded):
		return nil, err
	case err != nil:
		// Provider and store errors can include private details.
		return nil, errors.New("Retrieval failed")
	}
	return &coresvc.SearchDatasetsResponse{Chunks: result.Chunks, DocAggs: result.DocAggs, Labels: result.Labels, Total: result.Total}, nil
}
